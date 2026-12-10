"""完整版新增功能的测试：开场说明只发一次、会话改名同步、关服务取消任务、设置接口、关网页自动退出。
运行方式：python tests/test_full_version.py"""
import http.client
import importlib.util
import io
import json
import re
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import agents  # noqa: E402
import sandbox_tmp  # noqa: E402,F401  （Windows 沙箱下让 tempfile 建的临时目录可写）
from agents import AgentCancelled, AgentError, ConversationSessions  # noqa: E402
from orchestrator import Job, Orchestrator, SHUTDOWN_MSG  # noqa: E402


def sessions(data=None, label=""):
    return ConversationSessions(data if data is not None else {}, lambda: None, label)


class PreambleOnlyOnFirstMessage(unittest.TestCase):
    def ask_claude(self, store):
        a = agents.ClaudeAgent({})
        a.find = mock.Mock(return_value="claude.exe")
        a.build_cmd = mock.Mock(return_value=(["claude"], "."))
        with mock.patch.object(agents, "_run_stream", return_value=('{"type":"result","result":"ok"}', "")) as run:
            a.ask("任务", ".", False, 5, model="claude-opus-5-5@low", sessions=store, preamble="开场说明")
        return run

    def test_claude_new_session_gets_preamble_resume_does_not(self):
        store = sessions()
        run = self.ask_claude(store)
        self.assertEqual(run.call_args.args[1], "开场说明\n\n任务")
        self.assertIn("--session-id", run.call_args.args[0])
        run = self.ask_claude(store)
        self.assertEqual(run.call_args.args[1], "任务")
        self.assertIn("--resume", run.call_args.args[0])
        self.assertNotIn("--name", run.call_args.args[0])  # 名字没变：不带 --name

    def test_claude_missing_session_falls_back_with_preamble(self):
        store = sessions({"claude|claude-opus-5-5": {"id": "gone", "name": "圆桌-claude-opus-5-5"}})
        a = agents.ClaudeAgent({})
        a.find = mock.Mock(return_value="claude.exe")
        a.build_cmd = mock.Mock(return_value=(["claude"], "."))
        with mock.patch.object(agents, "_run_stream", side_effect=[AgentError("No conversation found"),
                                                            ('{"type":"result","result":"ok"}', "")]) as run:
            a.ask("任务", ".", False, 5, model="claude-opus-5-5@low", sessions=store, preamble="开场说明")
        self.assertEqual(run.call_args_list[1].args[1], "开场说明\n\n任务")

    def test_claude_uses_full_prompt_only_when_native_session_is_new(self):
        a = agents.ClaudeAgent({})
        a.find = mock.Mock(return_value="claude.exe")
        a.build_cmd = mock.Mock(return_value=(["claude"], "."))
        store = sessions({"claude|claude-opus-5-5": {"id": "gone"}})
        ok = ('{"type":"result","result":"ok"}', "")
        with mock.patch.object(agents, "_run_stream", side_effect=[AgentError("No conversation found"), ok, ok, ok]) as run:
            a.ask("简短任务", ".", False, 5, model="claude-opus-5-5@low", sessions=store,
                  preamble="开场", fresh_prompt="历史和任务")
            a.ask("下一条", ".", False, 5, model="claude-opus-5-5@low", sessions=store,
                  preamble="开场", fresh_prompt="其他历史和下一条")
            a.ask("独立任务", ".", False, 5, model="claude-opus-5-5@low", sessions=sessions(), preamble="开场")
        self.assertEqual([c.args[1] for c in run.call_args_list],
                         ["简短任务", "开场\n\n历史和任务", "下一条", "开场\n\n独立任务"])

    def test_claude_renamed_session_passes_name_once(self):
        store = sessions({"claude|claude-opus-5-5": {"id": "s1", "name": "圆桌-claude-opus-5-5｜旧"}}, label="新标题")
        run = self.ask_claude(store)
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("--name") + 1], "圆桌-claude-opus-5-5｜新标题")
        self.assertEqual(store.name("claude|claude-opus-5-5"), "圆桌-claude-opus-5-5｜新标题")
        run = self.ask_claude(store)
        self.assertNotIn("--name", run.call_args.args[0])

    def gemini(self):
        a = agents.AntigravityAgent({})
        a.find = mock.Mock(return_value="ls.exe")
        a._hub = mock.Mock(return_value={"httpPort": 1})  # 本测试模拟已就绪的服务，另有用例覆盖真实就绪判断。
        a._steps = mock.Mock(return_value=[])
        a._transcript = mock.Mock(return_value="t.jsonl")
        a._wait_transcript = mock.Mock(return_value="回复")
        return a

    def test_gemini_preamble_only_for_new_conversation(self):
        store = sessions()
        a = self.gemini()
        a._agentapi = mock.Mock(return_value={"response": {"newConversation": {"conversationId": "c1"}}})
        a.ask("任务", "ws", False, 5, model="flash", sessions=store, preamble="开场说明")
        self.assertIn("开场说明", a._agentapi.call_args.args[0][-1])
        a._agentapi = mock.Mock(return_value={})
        a.ask("下一条", "ws", False, 5, model="flash", sessions=store, preamble="开场说明")
        args = a._agentapi.call_args.args[0]
        self.assertEqual(args[0], "send-message")
        self.assertNotIn("开场说明", args[-1])
        self.assertFalse(any(x.startswith("--title") for x in args))

    def test_gemini_rename_uses_title_and_falls_back_without_new_conversation(self):
        store = sessions({"antigravity|flash": {"id": "c1", "name": "圆桌-flash｜旧"}}, label="新标题")
        a = self.gemini()
        a._agentapi = mock.Mock(side_effect=[AgentError("unknown flag --title"), {}])
        self.assertEqual(a.ask("下一条", "ws", False, 5, model="flash", sessions=store, preamble="x"), "回复")
        calls = [c.args[0] for c in a._agentapi.call_args_list]
        self.assertEqual(calls[0][:2], ["send-message", "--title=圆桌-flash｜新标题"])
        self.assertEqual(calls[1][:2], ["send-message", "c1"])  # 带标题发不出去：原样再发，不新开对话
        self.assertEqual(store.name("antigravity|flash"), "圆桌-flash｜旧")  # 没改成功，下次再试

    def test_codex_new_thread_gets_preamble(self):
        a = agents.CodexAgent({"register_project": False})
        a.find = mock.Mock(return_value="codex.exe")
        rpc = mock.Mock()
        sent = []

        def request(method, params, timeout):
            if method == "thread/start":
                return {"thread": {"id": "t1"}, "sandbox": {"type": "readOnly"}}
            if method == "turn/start":
                sent.append(params["input"][0]["text"])
                return {"turn": {"id": "u1"}}
            return {}
        rpc.request.side_effect = request
        rpc.next_notification.return_value = {"method": "turn/completed",
                                              "params": {"threadId": "t1", "turn": {"id": "u1", "status": "completed"}}}
        with mock.patch.object(agents, "_JsonRpc", return_value=rpc), \
                mock.patch.object(agents, "_sandbox_type", return_value="readOnly"):
            store = sessions()
            a.ask("任务", ".", False, 5, model="gpt-x@low", sessions=store, preamble="开场说明")
            rpc.request.side_effect = lambda m, p, t: ({"sandbox": {"type": "readOnly"}} if m == "thread/resume"
                                                       else request(m, p, t))
            a.ask("下一条", ".", False, 5, model="gpt-x@low", sessions=store, preamble="开场说明")
        self.assertEqual(sent, ["开场说明\n\n任务", "下一条"])

    def test_codex_retry_after_registering_new_thread_keeps_full_task(self):
        a = agents.CodexAgent({"register_project": False})
        a.find = mock.Mock(return_value="codex.exe")
        a.project_dir = mock.Mock(return_value=".")
        store = sessions({"codex|gpt-x": {"id": "old"}})
        full = "角色：审查者\n前轮的完整讨论\n任务：核对交付结果"
        stats, sent = {}, []
        rpc = mock.Mock()

        def request(method, params, timeout):
            if method == "thread/resume":
                if params["threadId"] == "old":
                    raise agents.RpcError("线程不存在", message="thread not found")
                self.assertEqual(params["threadId"], "new")
                return {"sandbox": {"type": "readOnly"}}
            if method == "thread/start":
                return {"thread": {"id": "new"}, "sandbox": {"type": "readOnly"}}
            if method == "turn/start":
                self.assertNotIn("_session_id", stats)
                sent.append(params["input"][0]["text"])
                if len(sent) == 1:
                    raise agents.AgentError("failed to start turn")
                return {"turn": {"id": "t"}}
            return {}

        rpc.request.side_effect = request
        rpc.next_notification.return_value = {"method": "turn/completed",
            "params": {"threadId": "new", "turn": {"id": "t", "status": "completed"}}}
        with mock.patch.object(agents, "_JsonRpc", return_value=rpc), mock.patch.object(agents.time, "sleep"):
            a.ask("短指令", ".", False, 5, model="gpt-x@low", sessions=store, stats=stats,
                  preamble="开场", fresh_prompt=full, expected_session_id="old")
        self.assertEqual(sent, ["开场\n\n" + full, full])
        self.assertEqual(stats["_session_id"], "new")


class RenameSync(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = os.path.join(self._tmp.name, "jobs")

    def engine(self):
        codex, claude = mock.Mock(label="Codex"), mock.Mock(label="Claude")
        codex.rename.return_value = True
        claude.rename.return_value = False
        return Orchestrator({"codex": codex, "claude": claude}, self._tmp.name, {}, self.store), codex, claude

    def test_rename_syncs_codex_now_and_leaves_claude_for_next_turn(self):
        eng, codex, claude = self.engine()
        job = Job("direct", "第一条指令", ["codex", "claude"], [], {}, self.store)
        job.state = "done"
        eng.jobs[job.id] = job
        job.agent_sessions.set("codex|gpt-x", "t1", "圆桌-gpt-x｜第一条指令")
        job.agent_sessions.set("claude|claude-opus-5-5", "s1", "圆桌-claude-opus-5-5｜第一条指令")
        with mock.patch("threading.Thread") as thread:
            eng.update_meta(job.id, title="新标题")
            thread.assert_called_once()
        self.assertEqual(job.agent_sessions.label, "新标题")
        done = eng.sync_session_names(job)
        codex.rename.assert_called_once_with("t1", "圆桌-gpt-x｜新标题")
        self.assertEqual(done, ["codex|gpt-x"])
        snap = job.agent_sessions.snapshot()
        self.assertEqual(snap["codex|gpt-x"]["name"], "圆桌-gpt-x｜新标题")
        self.assertEqual(snap["claude|claude-opus-5-5"]["name"], "圆桌-claude-opus-5-5｜第一条指令")
        # 重新加载后标签仍是新标题
        reloaded = Job.load(os.path.join(self.store, job.id + ".json"), self.store)
        self.assertEqual(reloaded.agent_sessions.label, "新标题")

    def test_same_title_or_pin_only_does_not_rename(self):
        eng, codex, _ = self.engine()
        job = Job("direct", "x", ["codex"], [], {}, self.store)
        job.state = "done"
        job.title = "同名"
        eng.jobs[job.id] = job
        job.agent_sessions.set("codex|gpt-x", "t1", "n")
        with mock.patch("threading.Thread") as thread:
            eng.update_meta(job.id, title="同名")
            eng.update_meta(job.id, pinned=True)
            thread.assert_not_called()

    def test_rename_preserves_fork_and_session_registration_times(self):
        eng, codex, _ = self.engine()
        job = Job("direct", "改名", ["codex"], [], {}, self.store)
        with mock.patch("agents.time.time", return_value=10):
            job.agent_sessions.set("codex|forked", "original", "旧名")
            job.agent_sessions.set("codex|stable", "kept", "旧名")

        def rename(sid, name):
            if sid == "original":
                # 原生改名已发出，此时另一个回合已经登记分叉会话，接着原生改名才返回。
                with mock.patch("agents.time.time", return_value=20):
                    job.agent_sessions.set("codex|forked", "fork", "分叉名")
            return True

        codex.rename.side_effect = rename
        changed = eng.sync_session_names(job)
        reloaded = Job.load(os.path.join(self.store, job.id + ".json"), self.store)
        entries = reloaded.agent_sessions.snapshot()
        self.assertEqual(entries["codex|forked"], {"id": "fork", "name": "分叉名", "updated": 20})
        self.assertEqual(entries["codex|stable"], {"id": "kept", "name": "圆桌-stable｜改名", "updated": 10})
        self.assertEqual(changed, ["codex|stable"])

    def test_rename_failure_is_harmless(self):
        eng, codex, _ = self.engine()
        codex.rename.side_effect = AgentError("app-server down")
        job = Job("direct", "x", ["codex"], [], {}, self.store)
        job.title = "t"
        job._bind_sessions()
        job.agent_sessions.set("codex|gpt-x", "t1", "old")
        self.assertEqual(eng.sync_session_names(job), [])
        self.assertEqual(job.agent_sessions.name("codex|gpt-x"), "old")


class ShutdownCancelsRunningJobs(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        # 先等这个测试起的工作线程都收完尾（写完任务文件）再删临时目录，否则偶尔删到一半文件被占用而报错
        before = set(threading.enumerate())
        self.addCleanup(lambda: [t.join(5) for t in set(threading.enumerate()) - before if t is not threading.current_thread()])
        self.store = os.path.join(self._tmp.name, "jobs")

    def blocking_agent(self, started, stops_on_cancel=True):
        a = mock.Mock(label="A")
        a.default_model.return_value = "m"
        release = threading.Event()
        self.addCleanup(release.set)  # 测试结束时放掉“不理会取消”的那个线程

        def ask(prompt, ws, write, timeout, handle, **kw):
            started.set()
            while not (stops_on_cancel and handle.cancelled) and not release.is_set():
                time.sleep(0.02)
            raise AgentCancelled("已取消")
        a.ask.side_effect = ask
        return a

    def test_shutdown_cancels_and_records(self):
        started = threading.Event()
        eng = Orchestrator({"a": self.blocking_agent(started)}, self._tmp.name, {}, self.store)
        job = eng.start("direct", "任务", ["a"], [], {})
        self.assertTrue(started.wait(5))
        self.assertEqual(eng.shutdown(timeout=5), [job.id])
        self.assertEqual(job.state, "cancelled")
        self.assertEqual(job.events[-1]["text"], SHUTDOWN_MSG)
        self.assertEqual(sum(1 for e in job.events if e["text"] == SHUTDOWN_MSG), 1)
        with open(os.path.join(self.store, job.id + ".json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["state"], "cancelled")
        with self.assertRaises(ValueError):
            eng.start("direct", "新任务", ["a"], [], {})
        # 下次启动不会再标成“已中断”
        self.assertEqual(Orchestrator({}, self._tmp.name, {}, self.store).jobs[job.id].state, "cancelled")

    def test_stuck_job_is_force_finished_once(self):
        started = threading.Event()
        eng = Orchestrator({"a": self.blocking_agent(started, stops_on_cancel=False)}, self._tmp.name, {}, self.store)
        job = eng.start("direct", "任务", ["a"], [], {})
        self.assertTrue(started.wait(5))
        eng.shutdown(timeout=0.2)
        self.assertEqual(job.state, "cancelled")
        self.assertEqual(job.events[-1]["text"], SHUTDOWN_MSG)
        self.assertFalse(job.finish("error", "error", "晚到的收尾"))  # 工作线程晚到的收尾被忽略
        self.assertEqual(job.events[-1]["text"], SHUTDOWN_MSG)


class ServerFeatures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        site = Path(temp.name)
        shutil.copy(ROOT / "server.py", site)
        (site / "static").mkdir()
        shutil.copy(ROOT / "static/index.html", site / "static")
        shutil.copy(ROOT / "static/icon.png", site / "static")
        (site / "config.json").write_text(json.dumps({"port": 8765, "custom_key": 1,
                                                      "agents": {"claude": {"allow_mcp": ["x"]}}}), encoding="utf-8")
        spec = importlib.util.spec_from_file_location("server_full_test", site / "server.py")
        cls.app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.app)
        cls.site = site
        cls.httpd = cls.app.open_server(0)
        cls.addClassCleanup(lambda: cls.app.release_data_lock())
        cls.addClassCleanup(cls.httpd.server_close)

    def test_image_preview_thumbnail(self):
        from PIL import Image
        path = self.site / "pic.png"
        Image.new("RGB", (1200, 600), (10, 120, 200)).save(path)
        r = self.app.image_preview(str(path), 300)
        self.assertTrue(r["data"].startswith("data:image/png;base64,"))
        self.assertEqual((r["w"], r["h"]), (1200, 600))
        thumb = Image.open(io.BytesIO(__import__("base64").b64decode(r["data"].split(",", 1)[1])))
        self.assertLessEqual(max(thumb.size), 300)
        txt = self.site / "note.txt"; txt.write_text("x", encoding="utf-8")
        with self.assertRaises(self.app.RequestError):
            self.app.image_preview(str(txt))

    def call(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=10)
        t = threading.Thread(target=self.httpd.handle_request); t.start()
        data = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, data, {"Content-Type": "application/json", "X-Roundtable-Token": self.app.TOKEN})
        r = conn.getresponse()
        out = (r.status, json.loads(r.read().decode("utf-8") or "{}"))
        conn.close(); t.join(5)
        return out

    def test_templates_and_memory_endpoints(self):
        tp = self.site / "tpl.json"
        with mock.patch.object(self.app, "TEMPLATES_PATH", str(tp)):
            t = {"name": "安全评审", "mode": "debate", "targets": ["claude", "codex", "nope"], "lead": "codex",
                 "rounds": 2, "write": False, "roles": {"claude": "安全审查", "nope": "x"}, "models": {"claude": "不存在的模型"}}
            st, body = self.call("POST", "/api/templates", {"template": t})
            self.assertEqual(st, 200)
            saved = body["templates"][0]
            self.assertEqual(saved["targets"], ["claude", "codex"])               # 不认识的成员丢掉
            self.assertEqual(saved["roles"], {"claude": "安全审查"}); self.assertEqual(saved["models"], {})
            st, body = self.call("POST", "/api/templates/export", {})
            self.assertEqual(st, 200)
            exported = json.loads(Path(body["path"]).read_text(encoding="utf-8"))
            st, _ = self.call("POST", "/api/templates/delete", {"name": "安全评审"})
            self.assertEqual(self.call("GET", "/api/templates")[1]["templates"], [])
            st, body = self.call("POST", "/api/templates/import", {"data": json.dumps(exported, ensure_ascii=False)})
            self.assertEqual((st, body["count"]), (200, 1))
            self.assertEqual(body["templates"][0]["name"], "安全评审")
            st, body = self.call("POST", "/api/templates", {"template": {"name": "", "mode": "direct"}})
            self.assertEqual(st, 400)
            st, body = self.call("POST", "/api/templates/import", {"data": "不是 JSON"})
            self.assertEqual(st, 400)
        mem = self.app.ORCH.memory_path()
        try:
            st, _ = self.call("POST", "/api/memory", {"text": "约定：用中文"})
            self.assertEqual(st, 200)
            self.assertEqual(self.call("GET", "/api/memory")[1]["text"], "约定：用中文")
        finally:
            if os.path.exists(mem):
                os.remove(mem)

    def test_data_migration_and_version(self):
        d = self.site / "mig-data"
        (d / "jobs").mkdir(parents=True)
        (d / "jobs" / "x.json").write_text('{"id": "x"}', encoding="utf-8")
        self.assertEqual(self.app.migrate_data(str(d)), (1, 1))          # 第 1 版：不用迁移，只写下版本
        self.assertEqual(json.loads((d / "version.json").read_text(encoding="utf-8"))["schema"], 1)
        seen = []
        with mock.patch.dict(self.app.MIGRATIONS, {1: lambda dd: seen.append(dd)}), \
             mock.patch.object(self.app, "ROOT", str(self.site)):
            self.assertEqual(self.app.migrate_data(str(d), target=2), (1, 2))
        self.assertEqual(seen, [str(d)])
        self.assertEqual(json.loads((d / "version.json").read_text(encoding="utf-8"))["schema"], 2)
        backups = list((self.site / "backups").glob("迁移前备份-格式1-*"))
        self.assertTrue(backups and (backups[0] / "jobs" / "x.json").exists())   # 迁移前先备份了对话记录
        with self.assertRaises(RuntimeError):
            self.app.migrate_data(str(d), target=3)                      # 不知道怎么迁就停下，不乱改
        self.assertEqual(self.app._ver("1.10.0") > self.app._ver("v1.9.3"), True)
        v = self.app.read_version()
        self.assertIn("version", v); self.assertIn("repo", v)

    def test_online_update_stays_off_even_with_repo_configured(self):
        for repo in ("", "example/local-test"):
            with self.subTest(repo=repo), mock.patch.object(self.app, "read_version", return_value={"version": "1.1.0", "repo": repo}), \
                    mock.patch.object(self.app.urllib.request, "urlopen") as network, mock.patch.object(self.app, "start_update") as launch:
                status, body = self.call("POST", "/api/update/check", {})
                self.assertEqual(status, 200)
                self.assertFalse(body["configured"])
                self.assertEqual(body["current"], "1.1.0")
                status, _ = self.call("POST", "/api/update/run", {"how": "github"})
                self.assertEqual(status, 400)
                network.assert_not_called()
                launch.assert_not_called()

    def test_bom_config_at_startup_and_when_saving_settings(self):
        path = self.site / "settings-with-bom.json"
        config = {"custom_key": "保留", "agents": {}}
        with mock.patch.object(self.app, "CFG_PATH", str(path)):
            for operation in ("load", "save"):
                with self.subTest(operation=operation):
                    path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8-sig")
                    if operation == "load":
                        self.assertEqual(self.app.load_cfg(), config)
                    else:
                        self.app.apply_settings({})
                        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), config)

    def test_host_receives_startup_error_once(self):
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, ROUNDTABLE_HOST_REPORTS_STARTUP="1"), \
             mock.patch.object(self.app, "APP_MODE", True), \
             mock.patch.object(self.app, "SERVER_PORT", None), \
             mock.patch.object(sys, "stderr", stderr), \
             mock.patch.dict(sys.modules, ctypes=mock.MagicMock()) as modules:
            self.app.alert("测试启动错误")
            self.assertEqual(stderr.getvalue().strip(), "测试启动错误")
            modules["ctypes"].windll.user32.MessageBoxW.assert_not_called()

    def test_settings_roundtrip_keeps_other_keys_and_applies_live(self):
        app = self.app
        model = app.AGENTS["claude"].models()[1]
        settings, restart = app.apply_settings({"default_mode": "review", "timeout": 600,
                                                "agents": {"claude": {"model": model, "allow_bash": True},
                                                           "antigravity": {"model": "flash"}}})
        self.assertEqual(settings["default_mode"], "review")
        self.assertEqual(settings["agents"]["claude"]["model"], model)
        self.assertEqual(restart, [])
        disk = json.loads((self.site / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(disk["custom_key"], 1)
        self.assertEqual(disk["agents"]["claude"]["allow_mcp"], ["x"])
        self.assertEqual(disk["agents"]["antigravity"]["agentapi_model"], "flash")
        # 马上生效：智能体读到新默认模型和开关，调度器读到新超时
        self.assertEqual(app.AGENTS["claude"].default_model(), model)
        self.assertTrue(app.AGENTS["claude"].cfg["allow_bash"])
        self.assertEqual(app.AGENTS["antigravity"].default_model(), "flash")
        self.assertEqual(app.ORCH.cfg["timeout"], 600)

    def test_settings_validation_leaves_file_untouched(self):
        before = (self.site / "config.json").read_bytes()
        for bad in ({"timeout": 5}, {"timeout": True}, {"port": 80}, {"default_mode": "x"}, {"browser": "ie"},
                    {"auto_exit": "yes"}, {"agents": {"claude": {"model": "nope"}}},
                    {"agents": {"codex": {"allow_bash": True}}}, {"agents": {"zzz": {}}}, {"agents": []}):
            with self.subTest(bad=bad), self.assertRaises(self.app.RequestError):
                self.app.apply_settings(bad)
        self.assertEqual((self.site / "config.json").read_bytes(), before)

    def test_port_change_needs_restart(self):
        old = self.app.SERVER_PORT
        self.app.SERVER_PORT = 8765
        try:
            _, restart = self.app.apply_settings({"port": 8799})
            self.assertEqual(restart, ["port"])
        finally:
            self.app.apply_settings({"port": 8765})
            self.app.SERVER_PORT = old

    def test_shutdown_endpoint_stops_server(self):
        """圆桌.exe 关窗口时调用 /api/shutdown：回复成功，然后服务停止（不在请求线程里卡住）。"""
        import http.client
        app = self.app
        with mock.patch.object(self.httpd, "shutdown") as stop:
            conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=5)
            t = threading.Thread(target=self.httpd.handle_request)
            t.start()
            conn.request("POST", "/api/shutdown", b"{}", {"X-Roundtable-Token": app.TOKEN, "Content-Type": "application/json"})
            resp = conn.getresponse()
            self.assertEqual((resp.status, json.loads(resp.read())), (200, {"ok": True}))
            conn.close()
            t.join(5)
            for _ in range(50):
                if stop.called:
                    break
                time.sleep(0.02)
            stop.assert_called_once()
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=5)
        t = threading.Thread(target=self.httpd.handle_request)
        t.start()
        conn.request("POST", "/api/shutdown", b"{}", {"Content-Type": "application/json"})
        self.assertEqual(conn.getresponse().status, 403)   # 没有令牌不能关
        conn.close()
        t.join(5)

    def test_parent_watcher_follows_window_program(self):
        srv = mock.Mock()
        states = iter([True, True, False])
        with mock.patch.object(self.app, "log"):
            self.app.parent_watcher(srv, 1234, alive=lambda pid: next(states), sleep=lambda s: None)
        srv.shutdown.assert_called_once()
        self.assertEqual(self.app.parent_pid_arg(["server.py", "--app", "--parent-pid", "4321"]), 4321)
        self.assertIsNone(self.app.parent_pid_arg(["server.py", "--app"]))
        self.assertIsNone(self.app.parent_pid_arg(["server.py", "--parent-pid", "x"]))

    def test_login_endpoints(self):
        import http.client
        app = self.app

        def post(path, body):
            conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=5)
            t = threading.Thread(target=self.httpd.handle_request); t.start()
            conn.request("POST", path, json.dumps(body).encode(), {"X-Roundtable-Token": app.TOKEN, "Content-Type": "application/json"})
            r = conn.getresponse(); data = json.loads(r.read()); conn.close(); t.join(5)
            return r.status, data
        with mock.patch.object(app.AGENTS["claude"], "start_login", return_value="已打开登录窗口"):
            self.assertEqual(post("/api/login", {"agent": "claude"}), (200, {"ok": True, "note": "已打开登录窗口", "checkable": True}))
        with mock.patch.object(app.AGENTS["antigravity"], "start_login", return_value="已打开 Antigravity"):
            self.assertFalse(post("/api/login", {"agent": "antigravity"})[1]["checkable"])
        self.assertEqual(post("/api/login", {"agent": "nope"})[0], 400)
        agents.AUTH.mark("antigravity", "x")
        self.assertEqual(post("/api/auth/check", {"agent": "antigravity"})[1]["ok"], None)
        self.assertTrue(agents.AUTH.get("antigravity"))
        self.assertEqual(post("/api/auth/check", {"agent": "antigravity", "confirm": True})[1], {"ok": True, "auth": None, "login": None})

    def test_ui_language_setting(self):
        """界面语言：设置里能改（只认 zh / en），页面里带上当前语言。"""
        app = self.app
        shutil.copy(ROOT / "static/index.html", self.site / "static")
        old = app.CFG.get("language")
        try:
            st, body = self.call("POST", "/api/settings", {"language": "fr"})
            self.assertEqual(st, 400)
            st, body = self.call("POST", "/api/settings", {"language": "en"})
            self.assertEqual((st, body["settings"]["language"]), (200, "en"))
            conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=10)
            t = threading.Thread(target=self.httpd.handle_request); t.start()
            conn.request("GET", "/"); page = conn.getresponse().read().decode("utf-8"); conn.close(); t.join(5)
            self.assertIn('<meta name="roundtable-lang" content="en">', page)
            self.assertIn("/static/i18n.js", page)
        finally:
            self.call("POST", "/api/settings", {"language": old or "zh"})

    def test_accounts_logout_install(self):
        """设置 → 账号与安装：装没装、登录状态、退出登录（后台命令 / 打开应用）、一键安装只装这一家。"""
        app = self.app

        class Fake(agents.Agent):
            key, label, color = "fake", "Fake CLI", "#123456"
            def find(self): return "fake.exe"
            def check_login(self, timeout=30): return True
            def login_command(self): return ["fake.exe", "login"]
            def logout_command(self): return ["fake.exe", "logout"]

        class Missing(agents.Agent):
            key, label, INSTALL_KEY = "miss", "Missing", "deepseek"
            def find(self): return None

        class InApp(agents.Agent):
            key, label, LOGOUT_IN_APP = "inapp", "InApp", True
            def find(self): return "x.exe"
            def start_login(self): return "opened"

        (self.site / "setup_gui.ps1").write_text("#", encoding="utf-8")
        fakes = {"fake": Fake({}), "miss": Missing({}), "inapp": InApp({})}
        with mock.patch.dict(app.AGENTS, fakes, clear=True), mock.patch.dict(app.INSTALLS, {}, clear=True):
            st, body = self.call("GET", "/api/accounts")
            acc = {a["key"]: a for a in body["accounts"]}
            self.assertEqual((acc["fake"]["installed"], acc["fake"]["logged_in"], acc["fake"]["logout"], acc["fake"]["can_login"]),
                             (True, True, "cli", True))
            self.assertEqual((acc["miss"]["installed"], acc["miss"]["logout"], acc["miss"]["installing"]), (False, None, False))
            self.assertEqual((acc["inapp"]["logged_in"], acc["inapp"]["logout"]), (None, "app"))
            ok = mock.Mock(returncode=0, stdout=b"", stderr=b"")
            with mock.patch.object(agents.subprocess, "run", return_value=ok) as run:
                st, body = self.call("POST", "/api/logout", {"agent": "fake"})
            self.assertEqual(st, 200)
            self.assertEqual(run.call_args[0][0], ["fake.exe", "logout"])
            self.assertEqual(run.call_args[1]["creationflags"], agents.CREATE_NO_WINDOW)     # 不弹命令行窗口
            self.assertTrue(agents.AUTH.get("fake")["bad"])                                     # 右上角马上显示“需要登录”
            agents.AUTH.clear("fake")
            with mock.patch.object(agents.subprocess, "run", return_value=mock.Mock(returncode=1, stdout=b"", stderr=b"boom")):
                st, body = self.call("POST", "/api/logout", {"agent": "fake"})
            self.assertEqual(st, 500); self.assertIn("boom", body["error"])
            st, body = self.call("POST", "/api/logout", {"agent": "inapp"})
            self.assertIn("在它的设置里退出", body["note"])
            with mock.patch.object(app.subprocess, "Popen") as po:
                po.return_value.poll.return_value = None
                st, body = self.call("POST", "/api/agent/install", {"agent": "miss"})
                self.assertEqual(st, 200)
                args = po.call_args[0][0]
                self.assertEqual(args[args.index("-Agents") + 1], "deepseek")
                self.assertIn("-Auto", args); self.assertEqual(po.call_args[1]["creationflags"], 0x08000000)
                self.assertTrue({a["key"]: a for a in self.call("GET", "/api/accounts")[1]["accounts"]}["miss"]["installing"])
                st, body = self.call("POST", "/api/agent/install", {"agent": "miss"})
                self.assertEqual(po.call_count, 1); self.assertIn("已经开着", body["note"])
            self.assertEqual(self.call("POST", "/api/logout", {"agent": "nope"})[0], 400)

    def test_gemini_cli_logout_removes_login_file(self):
        """Gemini CLI 没有退出命令：用户同意后，退出登录 = 删掉 ~/.gemini/oauth_creds.json（只删不读）。"""
        home = Path(tempfile.mkdtemp(prefix="roundtable-home-"))
        try:
            (home / ".gemini").mkdir()
            f = home / ".gemini" / "oauth_creds.json"; f.write_text("{}", encoding="utf-8")
            other = home / ".gemini" / "settings.json"; other.write_text("{}", encoding="utf-8")
            g = agents.GeminiCliAgent({})
            with mock.patch.object(agents.os.path, "expanduser", lambda p: str(home) if p == "~" else p),                  mock.patch.object(agents.GeminiCliAgent, "find", return_value="gemini.cmd"),                  mock.patch.dict(agents.os.environ, {"GEMINI_API_KEY": "", "GOOGLE_API_KEY": ""}):
                self.assertEqual(g.logout_kind(), "cli")
                self.assertIn("Signed out", g.logout())
                self.assertFalse(f.exists()); self.assertTrue(other.exists())     # 只删登录文件
                self.assertTrue(agents.AUTH.get("gemini")["bad"])
                self.assertIsNone(g.logout_kind())                                # 没登录就不显示退出按钮
                with self.assertRaises(agents.AgentError):
                    g.logout()
            agents.AUTH.clear("gemini")
        finally:
            shutil.rmtree(home, ignore_errors=True)

    def test_hidden_login_process_state(self):
        """登录在后台跑（不弹命令行窗口）；再点一次会结束上一次；网页能知道登录进程结束了没有。"""
        a = agents.CodexAgent({"register_project": False})
        procs = []

        class P:
            def __init__(self, cmd, **kw):
                self.cmd, self.kw, self.code = cmd, kw, None
                self.stdin = mock.Mock()
                procs.append(self)

            def poll(self):
                return self.code
        with mock.patch.object(agents.CodexAgent, "find", return_value="codex.exe"), \
             mock.patch.object(agents.subprocess, "Popen", P), mock.patch.object(agents, "_kill_tree") as kill, \
             mock.patch.dict(agents.Agent._login_procs, {}, clear=True):
            a.start_login()
            self.assertEqual(procs[0].cmd, ["codex.exe", "login"])
            self.assertEqual(procs[0].kw["creationflags"], agents.CREATE_NO_WINDOW)      # 不弹命令行窗口
            self.assertEqual(a.login_state(), {"running": True, "code": None})
            a.start_login()                                                               # 再点一次：结束上一次
            kill.assert_called_once_with(procs[0])
            procs[1].code = 1
            self.assertEqual(a.login_state(), {"running": False, "code": 1})
            g = agents.GeminiCliAgent({"project_dir": tempfile.gettempdir()})
            with mock.patch.object(agents.GeminiCliAgent, "find", return_value="gemini.exe"):
                g.start_login()
            procs[-1].stdin.write.assert_called_once_with(b"Y\n")                       # 自动回答“打开浏览器登录？”
            self.assertIn("-p", procs[-1].cmd)

    def test_file_open_endpoint(self):
        import http.client
        app = self.app
        ws = Path(app.WORKSPACE); ws.mkdir(parents=True, exist_ok=True)
        for name in ("r.docx", "note.txt", "run.py", "unknown.custom", "no_suffix"):
            (ws / name).write_bytes(b"x")

        def post(body):
            conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=5)
            t = threading.Thread(target=self.httpd.handle_request); t.start()
            conn.request("POST", "/api/file", json.dumps(body).encode(), {"X-Roundtable-Token": app.TOKEN, "Content-Type": "application/json"})
            r = conn.getresponse(); data = json.loads(r.read()); conn.close(); t.join(5)
            return r.status, data
        with mock.patch.object(app.os, "startfile", create=True) as start, mock.patch.object(app, "reveal_in_explorer") as reveal:
            self.assertEqual(post({"path": "note.txt", "how": "open"}), (200, {"ok": True}))
            self.assertEqual(Path(start.call_args.args[0]).name, "note.txt")
            for name in ("run.py", "r.docx", "unknown.custom", "no_suffix"):
                code, data = post({"path": str(ws / name), "how": "open"})
                self.assertEqual(code, 200)
                self.assertTrue(data["revealed"])
                self.assertEqual(Path(reveal.call_args.args[0]).name, name)
            start.assert_called_once()
            self.assertEqual(post({"path": "r.docx", "how": "reveal"})[0], 200)
            self.assertEqual(reveal.call_count, 5)
            with tempfile.TemporaryDirectory() as other:
                Path(other, "x.txt").write_text("x", encoding="utf-8")
                self.assertEqual(post({"path": str(Path(other, "x.txt")), "how": "open"})[0], 403)
            self.assertEqual(post({"path": "../server.py", "how": "open"})[0], 403)
            self.assertEqual(post({"path": "missing.docx", "how": "open"})[0], 404)
            self.assertEqual(post({"path": "r.docx", "how": "run"})[0], 400)
        with tempfile.TemporaryDirectory() as out:
            dest = str(Path(out, "副本.docx"))
            fake = mock.Mock(stdout=json.dumps([dest]).encode("utf-8"))
            with mock.patch.object(app.subprocess, "run", return_value=fake):
                self.assertEqual(post({"path": "r.docx", "how": "saveas"}), (200, {"ok": True, "saved": dest}))
            self.assertEqual(Path(dest).read_bytes(), b"x")
            with mock.patch.object(app.subprocess, "run", return_value=mock.Mock(stdout=b"[]")):
                self.assertEqual(post({"path": "r.docx", "how": "saveas"})[1], {"ok": False, "cancelled": True})

    def test_icon_inlined(self):
        self.assertTrue(self.app.ICON_B64)

    def run_watcher(self, script, auto_exit=True, busy=lambda now: False):
        """按脚本推进假时钟：script = [(时刻, 动作)]，返回退出时的时刻（没退出返回 None）。"""
        app = self.app
        clock = {"t": 0.0}
        events = sorted(script)
        srv = mock.Mock()
        app.CFG["auto_exit"] = auto_exit
        app.PAGES.clear()
        app.PAGES_EVER = False

        def sleep(dt):
            clock["t"] += dt
            while events and events[0][0] <= clock["t"]:
                events.pop(0)[1]()
            if clock["t"] > 2000:
                raise StopIteration

        with mock.patch.object(app.ORCH, "running_jobs", side_effect=lambda: [1] if busy(clock["t"]) else []), \
                mock.patch.object(app, "PAGE_STALE", 150):
            try:
                with mock.patch("time.time", side_effect=lambda: clock["t"]):
                    app.idle_watcher(srv, 0.0, check=5, clock=lambda: clock["t"], sleep=sleep)
            except StopIteration:
                return None
            finally:
                app.CFG["auto_exit"] = True
        srv.shutdown.assert_called_once()
        return clock["t"]

    def test_exits_after_last_page_closes(self):
        t = self.run_watcher([(1, lambda: self.app.page_seen("p1")), (40, lambda: self.app.page_gone("p1"))])
        self.assertTrue(55 <= t <= 65, t)

    def test_reload_is_not_close(self):
        beats = [(t, lambda: self.app.page_seen("p2")) for t in range(42, 300, 20)]  # 新页面每 20 秒一次心跳
        t = self.run_watcher([(1, lambda: self.app.page_seen("p1")), (40, lambda: self.app.page_gone("p1"))]
                             + beats + [(300, lambda: self.app.page_gone("p2"))])
        self.assertTrue(300 <= t <= 325, t)

    def test_page_without_heartbeat_counts_as_closed(self):
        # 浏览器崩溃 / 被杀掉，没来得及说再见：心跳超时后也会退出
        t = self.run_watcher([(1, lambda: self.app.page_seen("p1"))])
        self.assertTrue(151 <= t <= 180, t)

    def test_waits_for_running_task(self):
        t = self.run_watcher([(1, lambda: self.app.page_seen("p1")), (40, lambda: self.app.page_gone("p1"))],
                             busy=lambda now: now < 500)
        self.assertTrue(500 <= t <= 525, t)

    def test_auto_exit_off_never_exits(self):
        self.assertIsNone(self.run_watcher([(1, lambda: self.app.page_seen("p1")),
                                            (40, lambda: self.app.page_gone("p1"))], auto_exit=False))

    def test_brief_page_between_checks_still_counts(self):
        # 网页在两次检查之间连上又关掉：也算连上过，不用等满“首个网页”的等待时间
        t = self.run_watcher([(1, lambda: self.app.page_seen("p1")), (2, lambda: self.app.page_gone("p1"))])
        self.assertTrue(15 <= t <= 25, t)

    def test_no_page_ever_exits_after_wait(self):
        t = self.run_watcher([])
        self.assertTrue(self.app.FIRST_PAGE_WAIT <= t <= self.app.FIRST_PAGE_WAIT + 25, t)


class DesktopWindow(unittest.TestCase):
    def fake_webview(self):
        wv = mock.MagicMock()
        win = mock.MagicMock()
        handlers = {}

        class Ev:
            def __init__(self, name): self.name = name
            def __iadd__(self, fn): handlers[self.name] = fn; return self
        win.events.closing = Ev("closing")
        win.events.shown = Ev("shown")
        wv.create_window.return_value = win
        wv.settings = {}
        return wv, handlers

    def test_close_asks_when_tasks_running_and_shuts_server_down(self):
        import desktop
        wv, handlers = self.fake_webview()
        closed = mock.Mock()
        running = {"n": 2}
        with mock.patch.dict(sys.modules, {"webview": wv}),                 mock.patch.object(desktop, "ask_close", return_value=False) as ask:
            desktop.run("http://127.0.0.1:1", lambda: running["n"], closed)
            self.assertIs(handlers["closing"](), False)      # 有任务、用户选“否”：不关
            ask.assert_called_once_with(2)
            ask.return_value = True
            self.assertIs(handlers["closing"](), True)       # 选“是”：关
            running["n"] = 0
            ask.reset_mock()
            self.assertIs(handlers["closing"](), True)       # 没任务：直接关，不问
            ask.assert_not_called()
        closed.assert_called_once()                          # 窗口结束后关服务
        self.assertTrue(wv.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"])

    def test_window_that_never_opened_reports_window_failed(self):
        import desktop
        wv, _ = self.fake_webview()
        wv.start.side_effect = RuntimeError("WebView2 missing")
        closed = mock.Mock()
        with mock.patch.dict(sys.modules, {"webview": wv}), self.assertRaises(desktop.WindowFailed):
            desktop.run("http://127.0.0.1:1", lambda: 0, closed)
        closed.assert_not_called()  # 服务留着，由 server 改用浏览器

    def test_crash_after_window_shown_is_not_window_failed(self):
        import desktop
        wv, handlers = self.fake_webview()

        def start(**kw):
            handlers["shown"]()
            raise RuntimeError("later crash")
        wv.start.side_effect = start
        with mock.patch.dict(sys.modules, {"webview": wv}), mock.patch.object(desktop, "_set_icon"),                 self.assertRaises(RuntimeError) as cm:
            desktop.run("http://127.0.0.1:1", lambda: 0, mock.Mock())
        self.assertNotIsInstance(cm.exception, desktop.WindowFailed)

    def test_use_window_rules(self):
        app = self.app
        cases = [(True, "window", True, True), (False, "window", True, False), (True, "app", True, False),
                 (True, "window", False, False), (True, None, True, True)]
        for app_mode, browser, avail, want in cases:
            with self.subTest(app_mode=app_mode, browser=browser, avail=avail),                     mock.patch.object(app, "APP_MODE", app_mode),                     mock.patch.object(app.desktop, "available", return_value=avail),                     mock.patch.dict(app.CFG, {} if browser is None else {"browser": browser}):
                if browser is None:
                    app.CFG.pop("browser", None)
                self.assertEqual(app.use_window(), want)

    def test_settings_accept_window(self):
        app = self.app
        settings, _ = app.apply_settings({"browser": "window"})
        self.assertEqual(settings["browser"], "window")
        self.assertIn("window_available", settings)



class GeminiWaitTests(unittest.TestCase):
    """Gemini 等待：后台任务完成的判断、按“有没有进展”算超时。"""
    A = agents.AntigravityAgent

    def bg_steps(self, finished, final=True):
        steps = [
            {"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "",
             "tool_calls": [{"name": "run_command"}]},
            {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "RUNNING",
             "content": "Tool is running as a background task with task id: conv-1/task-2\nTask Description: x"},
            {"step_index": 3, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "正在后台运行，等待完成。"},
        ]
        if finished:
            steps.append({"step_index": 4, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "status": "DONE",
                          "content": 'sender=conv-1/task-2 content=Task id "conv-1/task-2" finished with result: ok'})
            if final:
                steps.append({"step_index": 5, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "全部完成"})
        return steps

    def test_background_task_blocks_until_its_finished_message(self):
        self.assertFalse(self.A._turn_finished(self.bg_steps(finished=False)))   # 任务还在跑：中间那句“等待完成”不算结束
        self.assertFalse(self.A._turn_finished(self.bg_steps(finished=True, final=False)))
        self.assertTrue(self.A._turn_finished(self.bg_steps(finished=True)))      # 收到 finished 消息、又有最终回复：结束

    def test_other_task_finish_does_not_count(self):
        steps = self.bg_steps(finished=True)
        steps[3]["content"] = 'Task id "conv-1/task-99" finished'
        self.assertFalse(self.A._turn_finished(steps))

    def test_canceled_background_task_releases_final_reply(self):
        for status in ("was canceled", "canceled", "was cancelled", "cancelled"):
            with self.subTest(status=status):
                steps = self.bg_steps(finished=True)
                steps[3]["content"] = f'Task id "conv-1/task-2" {status} with result:\nTool execution was canceled'
                self.assertTrue(self.A._turn_finished(steps))

    def test_stop_only_keeps_current_final_written_before_stop(self):
        agent = self.A({})
        old = {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "上一轮"}
        question = {"source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE", "content": "本轮问题"}
        pending = self.bg_steps(finished=False)
        final = self.bg_steps(finished=True)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "transcript.jsonl"
            for body, mtime, keep in (
                    ([], 990, False),
                    ([old], 990, False),
                    ([question, *pending], 990, False),
                    ([question, *final], 1010, False),
                    ([*pending, question, *final], 990, True)):
                with self.subTest(body=len(body), mtime=mtime):
                    path.write_text("\n".join(json.dumps(row) for row in [old, *body]), encoding="utf-8")
                    os.utime(path, (mtime, mtime))
                    handle = agents.RunHandle()
                    with mock.patch.object(agents.time, "time", return_value=1000):
                        handle.cancel()
                    if keep:
                        self.assertEqual(agent._wait_transcript("conv", 20, handle, 1, path), "全部完成")
                    else:
                        with self.assertRaisesRegex(AgentCancelled, "已放弃"):
                            agent._wait_transcript("conv", 20, handle, 1, path)

    def run_wait(self, sizes, timeout=60, steps=None):
        """sizes(t) -> 日志大小（模拟有没有进展），返回 (结果或异常, 用了多少秒)。"""
        a = self.A({"stable_seconds": 2})
        clock = {"t": 0.0}
        steps = steps if steps is not None else [{"step_index": 1, "source": "MODEL", "type": "GENERIC", "status": "RUNNING"}]
        with mock.patch.object(agents.time, "time", side_effect=lambda: clock["t"]),                 mock.patch.object(agents.time, "sleep", side_effect=lambda s: clock.__setitem__("t", clock["t"] + s)),                 mock.patch.object(agents.os.path, "exists", return_value=True),                 mock.patch.object(agents.os.path, "getsize", side_effect=lambda p: sizes(clock["t"])),                 mock.patch.object(a, "_read_steps", return_value=steps):
            try:
                return a._wait_transcript("conv", timeout, None, path="x"), clock["t"]
            except AgentError as e:
                return e, clock["t"]

    def test_keeps_waiting_while_gemini_makes_progress(self):
        # 日志一直在变（每 10 秒变一次），持续 150 秒后停住：不应在 60 秒就放弃，而是停住后再等满 60 秒
        res, t = self.run_wait(lambda now: int(min(now, 150) // 10), timeout=60)
        self.assertIsInstance(res, agents.AgentTimeout)
        self.assertIn("没有新进展", str(res))
        self.assertTrue(200 <= t <= 215, t)

    def test_hard_cap(self):
        res, t = self.run_wait(lambda now: int(now // 5), timeout=60)   # 一直有进展
        self.assertIsInstance(res, agents.AgentTimeout)
        self.assertIn("倍", str(res))
        self.assertTrue(240 <= t <= 245, t)

    def test_idle_timeout_unchanged_when_nothing_happens(self):
        res, t = self.run_wait(lambda now: 100, timeout=60)
        self.assertIsInstance(res, agents.AgentTimeout)
        self.assertTrue(60 <= t <= 63, t)

    def test_no_deadline_collects_a_final_after_a_long_silence_and_allows_stop(self):
        agent = self.A({})
        final = {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": "最终答复"}
        for stop in (False, True):
            with self.subTest(stop=stop):
                handle = agents.RunHandle()
                now = [100.0]
                def advance(_):
                    now[0] += 8000
                    if stop:
                        handle.cancel()
                with mock.patch.object(agents.time, "time", side_effect=lambda: now[0]), \
                        mock.patch.object(agents.time, "sleep", side_effect=advance), \
                        mock.patch.object(agent, "_read_steps", side_effect=[[], [] if stop else [final]]):
                    if stop:
                        with self.assertRaises(AgentCancelled):
                            agent._wait_transcript("conv", None, handle, path="missing.jsonl")
                    else:
                        self.assertEqual(agent._wait_transcript("conv", None, handle, path="missing.jsonl"), "最终答复")


class FriendlyErrors(unittest.TestCase):
    """登录失效等报错：换成一句怎么处理的提示，原始输出折叠保留。"""
    CLAUDE_RAW = ('{"type":"assistant","message":{"content":[{"type":"text","text":"Failed to authenticate: OAuth token revoked. '
                  'Please log in again or contact your administrator."}]},"error":"authentication_failed",'
                  '"is_api_error_message":true,"api_error_status":401}\n{"type":"result","is_error":true}')

    def test_claude_oauth_revoked(self):
        e = agents.explain_error("claude", "退出码 1" + agents.RAW_MARK + self.CLAUDE_RAW)
        head, raw = str(e).split(agents.RAW_MARK)
        self.assertIn("/login", head)
        self.assertNotIn("{", head)
        self.assertIn("authentication_failed", raw)

    def test_claude_other_api_error_is_summarised(self):
        raw = '{"type":"assistant","message":{"content":[{"type":"text","text":"API Error: 529 Overloaded"}]},"is_api_error_message":true}'
        e = agents.explain_error("claude", "退出码 1" + agents.RAW_MARK + raw)
        self.assertTrue(str(e).startswith("Claude 出错：API Error: 529 Overloaded"))

    def test_codex_and_gemini_auth(self):
        self.assertIn("codex login", str(agents.explain_error("codex", 'Codex 报错：{"message":"401 Unauthorized"}')))
        self.assertIn("Antigravity", str(agents.explain_error("antigravity", "退出码 2" + agents.RAW_MARK + "UNAUTHENTICATED")))

    def test_unrelated_errors_unchanged(self):
        for k, t in (("codex", "Codex 回合没有正常完成（状态：interrupted）"), ("claude", "退出码 1" + agents.RAW_MARK + "boom"),
                     ("antigravity", "Antigravity 运行出错：工具失败")):
            self.assertIsNone(agents.explain_error(k, t))

    def test_ask_wraps_adapter_errors(self):
        a = agents.ClaudeAgent({})
        a.find = mock.Mock(return_value="claude.exe")
        a.build_cmd = mock.Mock(return_value=(["claude"], "."))
        with mock.patch.object(agents, "_run_stream", side_effect=AgentError("退出码 1" + agents.RAW_MARK + self.CLAUDE_RAW)):
            with self.assertRaises(AgentError) as cm:
                a.ask("x", ".", False, 5, model="claude-opus-5-5@low", sessions=sessions(), preamble="p")
        self.assertTrue(str(cm.exception).startswith("Claude 登录已失效"))
        with mock.patch.object(agents, "_run_stream", side_effect=agents.AgentTimeout("超时")):
            with self.assertRaises(agents.AgentTimeout):   # 超时、取消不改写
                a.ask("x", ".", False, 5, model="claude-opus-5-5@low", sessions=sessions(), preamble="p")


class LoginState(unittest.TestCase):
    """右上角登录提示：遇到登录失效就标记，成功或查到已登录就清除；登录接口打开对应的登录。"""
    def setUp(self):
        agents.AUTH.clear("claude"); agents.AUTH.clear("codex"); agents.AUTH.clear("antigravity")
        self.addCleanup(agents.AUTH.clear, "claude")

    def claude(self):
        a = agents.ClaudeAgent({})
        a.find = mock.Mock(return_value="claude.exe")
        a.build_cmd = mock.Mock(return_value=(["claude"], "."))
        return a

    def test_auth_failure_marks_and_success_clears(self):
        a = self.claude()
        bad = AgentError("退出码 1" + agents.RAW_MARK + '{"error":"authentication_failed"}')
        with mock.patch.object(agents, "_run_stream", side_effect=bad), self.assertRaises(AgentError):
            a.ask("x", ".", False, 5, model="claude-opus-5-5@low", sessions=sessions(), preamble="p")
        self.assertTrue(a.status([])["auth"]["bad"])
        with mock.patch.object(agents, "_run_stream", return_value=('{"type":"result","result":"ok"}', "")):
            a.ask("x", ".", False, 5, model="claude-opus-5-5@low", sessions=sessions(), preamble="p")
        self.assertIsNone(a.status([])["auth"])

    def test_other_errors_do_not_mark(self):
        a = self.claude()
        with mock.patch.object(agents, "_run_stream", side_effect=AgentError("退出码 1" + agents.RAW_MARK + "boom")), \
                self.assertRaises(AgentError):
            a.ask("x", ".", False, 5, model="claude-opus-5-5@low", sessions=sessions(), preamble="p")
        self.assertIsNone(agents.AUTH.get("claude"))

    def run_result(self, out, rc=0):
        r = mock.Mock(); r.stdout = out.encode(); r.stderr = b""; r.returncode = rc
        return r

    def test_check_login_parsing(self):
        a = self.claude()
        with mock.patch.object(agents.subprocess, "run", return_value=self.run_result('{"loggedIn": false}')):
            self.assertIs(a.refresh_login(), False)
        self.assertTrue(agents.AUTH.get("claude")["bad"])
        with mock.patch.object(agents.subprocess, "run", return_value=self.run_result('{"loggedIn": true}')):
            self.assertIs(a.refresh_login(), True)
        self.assertIsNone(agents.AUTH.get("claude"))
        with mock.patch.object(agents.subprocess, "run", return_value=self.run_result("garbage")):
            self.assertIsNone(a.check_login())
        x = agents.CodexAgent({"register_project": False}); x.find = mock.Mock(return_value="codex.exe")
        with mock.patch.object(agents.subprocess, "run", return_value=self.run_result("Logged in using ChatGPT")):
            self.assertIs(x.check_login(), True)
        with mock.patch.object(agents.subprocess, "run", return_value=self.run_result("Not logged in", 1)):
            self.assertIs(x.check_login(), False)
        with mock.patch.object(agents.subprocess, "run", return_value=self.run_result("weird failure", 1)):
            self.assertIsNone(x.check_login())
        self.assertIsNone(agents.AntigravityAgent({}).check_login())

    def test_login_commands(self):
        self.assertEqual(self.claude().login_command(), ["claude.exe", "auth", "login"])
        x = agents.CodexAgent({"register_project": False}); x.find = mock.Mock(return_value="codex.exe")
        self.assertEqual(x.login_command(), ["codex.exe", "login"])
        with mock.patch.object(agents.subprocess, "Popen") as popen:
            self.assertIn("浏览器", self.claude().start_login())
            self.assertEqual(popen.call_args.args[0], ["claude.exe", "auth", "login"])


class FilesReader(unittest.TestCase):
    """Claude 的只读“读任意文件”工具。"""
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("docreader_mcp", ROOT / "tools" / "docreader_mcp.py")
        cls.d = importlib.util.module_from_spec(spec); spec.loader.exec_module(cls.d)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(); self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        os.environ["ROUNDTABLE_DOC_ROOTS"] = str(self.root)
        self.addCleanup(os.environ.pop, "ROUNDTABLE_DOC_ROOTS", None)

    def make_zip(self, name, files):
        import zipfile
        p = self.root / name
        with zipfile.ZipFile(p, "w") as z:
            for k, v in files.items():
                z.writestr(k, v)
        return p

    def test_docx_with_heading_and_table(self):
        W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
        doc = (f'<w:document {W}><w:body><w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>結果</w:t></w:r></w:p>'
               '<w:p><w:r><w:t>本文です</w:t></w:r></w:p><w:tbl><w:tr><w:tc><w:p><w:r><w:t>No.</w:t></w:r></w:p></w:tc>'
               '<w:tc><w:p><w:r><w:t>T</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>')
        p = self.make_zip("a.docx", {"word/document.xml": doc})
        text = self.d.read_any(str(p))[0]["text"]
        self.assertIn("# 結果", text); self.assertIn("本文です", text); self.assertIn("| No. | T |", text)

    def test_xlsx_and_pptx(self):
        S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
        R = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
        p = self.make_zip("b.xlsx", {
            "xl/workbook.xml": f'<workbook {S} {R}><sheets><sheet name="表1" sheetId="1" r:id="rId1"/></sheets></workbook>',
            "xl/_rels/workbook.xml.rels": '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                                          '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>',
            "xl/sharedStrings.xml": f'<sst {S}><si><t>温度</t></si></sst>',
            "xl/worksheets/sheet1.xml": f'<worksheet {S}><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1"><v>293.2</v></c></row></sheetData></worksheet>'})
        text = self.d.read_any(str(p))[0]["text"]
        self.assertIn("工作表：表1", text); self.assertIn("温度\t293.2", text)
        A = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'
        p = self.make_zip("c.pptx", {"ppt/slides/slide1.xml": f'<p:sld xmlns:p="x" {A}><a:p><a:r><a:t>タイトル</a:t></a:r></a:p></p:sld>',
                                     "ppt/slides/slide2.xml": f'<p:sld xmlns:p="x" {A}><a:p><a:r><a:t>二枚目</a:t></a:r></a:p></p:sld>'})
        text = self.d.read_any(str(p))[0]["text"]
        self.assertLess(text.index("第 1 页"), text.index("タイトル")); self.assertIn("二枚目", text)

    def test_legacy_office_returns_conversion_hint_without_office(self):
        with mock.patch.dict(sys.modules, {"win32com.client": None, "pythoncom": None, "xlrd": None}), \
             mock.patch("builtins.__import__", wraps=__import__) as imports, \
             mock.patch.object(subprocess, "Popen") as process:
            for ext in (".doc", ".xls", ".ppt"):
                path = self.root / ("sample" + ext.upper())
                path.write_bytes(b"fixture")
                response = self.d.handle({"id": 1, "method": "tools/call", "params": {
                    "name": "read_any_file", "arguments": {"path": str(path)}}})["result"]
                self.assertTrue(response["isError"])
                self.assertIn(ext + "x", response["content"][0]["text"])
            self.assertFalse(any(c.args[0].split(".")[0] in {"win32com", "pythoncom"}
                                 for c in imports.call_args_list))
            process.assert_not_called()

    @unittest.skipUnless(importlib.util.find_spec("xlrd"), "requires the xlrd reader")
    def test_legacy_excel_reads_cached_cells_and_reports_invalid_input(self):
        # Minimal BIFF2 worksheet with one text cell, A1 = "sample".
        path = self.root / "sheet.xls"
        path.write_bytes(bytes.fromhex("0900040002001000 04000e00000000000000000673616d706c65 0a000000"))
        self.assertIn("sample", self.d.read_any(str(path))[0]["text"])
        path.write_bytes(b"invalid workbook")
        with self.assertRaisesRegex(self.d.ReadError, r"\.xlsx"):
            self.d.read_any(str(path))

    def test_text_image_binary_paging_and_limits(self):
        (self.root / "t.txt").write_bytes("中文内容".encode("gb18030"))
        self.assertIn("中文内容", self.d.read_any(str(self.root / "t.txt"))[0]["text"])
        (self.root / "long.md").write_text("x" * 5000, encoding="utf-8")
        first = self.d.read_any("long.md", max_chars=1000)[0]["text"]   # 相对路径按第一个允许的文件夹算
        self.assertIn("offset=1000", first)
        (self.root / "b.bin").write_bytes(b"\x00\x01HELLO_WORLD_STRING\x00\x02")
        self.assertIn("HELLO_WORLD_STRING", self.d.read_any(str(self.root / "b.bin"))[0]["text"])
        import base64 as b64
        png = b64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
        (self.root / "p.png").write_bytes(png)
        self.assertEqual([c["type"] for c in self.d.read_any(str(self.root / "p.png"))], ["text", "image"])
        with tempfile.TemporaryDirectory() as other:
            Path(other, "x.txt").write_text("secret", encoding="utf-8")
            with self.assertRaises(self.d.ReadError):
                self.d.read_any(str(Path(other, "x.txt")))   # 不在允许的文件夹里
        with self.assertRaises(self.d.ReadError):
            self.d.read_any(str(self.root / "missing.docx"))

    def test_zip_members_read_through_mcp_with_pagination_and_formulas(self):
        xml = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
        rel = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
        book = self.make_zip("book.xlsx", {
            "xl/workbook.xml": f'<workbook {xml} {rel}><sheets><sheet name="表" r:id="r1"/></sheets></workbook>',
            "xl/_rels/workbook.xml.rels": '<Relationships><Relationship Id="r1" Target="worksheets/s.xml"/></Relationships>',
            "xl/worksheets/s.xml": f'<worksheet {xml}><sheetData><row r="1"><c r="B1"><f>2+3</f><v>5</v></c></row></sheetData></worksheet>',
        })
        member = "資料/振動の計算.xlsx"
        text_member = "資料/本文.txt"
        archive = self.make_zip("講義.zip", {member: book.read_bytes(), text_member: ("a" * 1000 + "振動本文").encode()})
        def call(**kwargs):
            args = {"path": str(archive), **kwargs}
            return self.d.handle({"method": "tools/call", "id": 1, "params": {"name": "read_any_file", "arguments": args}})["result"]
        self.assertIn(member, call()["content"][0]["text"])
        self.assertIn("=2+3", call(member=member)["content"][0]["text"])
        self.assertIn("振動本文", call(member=text_member, offset=1000)["content"][0]["text"])
        self.assertTrue(call(member="不存在.txt")["isError"])
        self.assertEqual({p.name for p in self.root.iterdir()}, {archive.name, book.name})
        with tempfile.TemporaryDirectory() as other:
            denied = Path(other, archive.name)
            shutil.copyfile(archive, denied)
            self.assertTrue(call(path=str(denied), member=text_member)["isError"])

    def test_zip_member_choice_rejects_ambiguous_and_large_items(self):
        path = self.make_zip("files.zip", {"notes/a.txt": "one", "sample.txt": "1234"})
        with zipfile.ZipFile(path, "a") as archive, self.assertWarns(UserWarning):
            archive.writestr("notes/a.txt", "two")
        with self.assertRaises(self.d.ReadError):
            self.d.read_any(str(path), member="notes/a.txt")
        with mock.patch.object(self.d, "ZIP_MEMBER_LIMIT", 3):
            with self.assertRaises(self.d.ReadError):
                self.d.read_any(str(path), member="sample.txt")

    def test_zip_member_legacy_japanese_names_and_inner_office_limits(self):
        name = "配布/はじめに.txt"
        encoded = zipfile.ZipInfo(name.encode("cp932").decode("cp437"))
        self.assertEqual(self.d.zip_member_name(encoded), name)
        inner = self.make_zip("inside.xlsx", {"xl/workbook.xml": "test"})
        outer = self.make_zip("material.zip", {"workbook.xlsx": inner.read_bytes()})
        with mock.patch.object(self.d, "OFFICE_EXPANDED_LIMIT", 3):
            with self.assertRaisesRegex(self.d.ReadError, "Office"):
                self.d.read_any(str(outer), member="workbook.xlsx")

    def test_mcp_protocol(self):
        init = self.d.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.assertIsNone(self.d.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        self.assertEqual(self.d.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"][0]["name"], "read_any_file")
        bad = self.d.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "read_any_file", "arguments": {"path": "nope.docx"}}})
        self.assertTrue(bad["result"]["isError"])

    def test_claude_cmd_gets_reader_in_both_modes(self):
        a = agents.ClaudeAgent({})
        for write in (False, True):
            cmd, _ = a.build_cmd("claude.exe", "claude-opus-5-5@low", write, str(self.root))
            cfg = json.loads(cmd[cmd.index("--mcp-config") + 1])
            self.assertIn(agents.FILES_SERVER, cfg["mcpServers"])
            allowed = cmd[cmd.index("--allowedTools") + 1:]
            self.assertIn(agents.FILES_TOOL, allowed)
            if not write:
                self.assertIn("Edit", cmd)   # 只读时改文件仍然禁用
                self.assertIn("Bash(git:*)", allowed)   # 命令只放行 git，由钩子核对只读子命令
        a2 = agents.ClaudeAgent({"files_reader": False})
        self.assertNotIn("--mcp-config", a2.build_cmd("claude.exe", "m@low", False, str(self.root))[0])


class DeepSeekAdapter(unittest.TestCase):
    """DeepSeek Harness（dsh headless）适配器。"""
    def setUp(self):
        agents.AUTH.clear("deepseek")
        self.addCleanup(agents.AUTH.clear, "deepseek")
        self._tmp = tempfile.TemporaryDirectory(); self.addCleanup(self._tmp.cleanup)
        self.ws = self._tmp.name

    def agent(self, **cfg):
        a = agents.DeepSeekAgent(dict({"project_dir": os.path.join(self.ws, "proj"), "register_project": False}, **cfg))
        a.find = mock.Mock(return_value="dsh.exe")
        return a

    OK = ('{"type":"session","sessionId":"session-1","cwd":"x"}\n{"type":"status","phase":"turn_end"}\n'
          '{"type":"final","sessionId":"session-1","reason":{"kind":"stop"},"text":"答案"}')

    def run_ask(self, a, store, write=False, outs=None, prompt="问题", fresh_prompt=None):
        calls = []

        def fake_run(cmd, text, cwd, timeout, handle, env=None):
            patch = cmd[cmd.index("--patch") + 1]
            calls.append({"cmd": cmd, "text": text, "cwd": cwd, "env": env, "patch": Path(patch).read_text(encoding="utf-8")})
            out = (outs or [self.OK]).pop(0)
            if isinstance(out, Exception):
                raise out
            return out, ""
        with mock.patch.object(agents, "_run", side_effect=fake_run):
            self.notices = []
            res = a.ask(prompt, self.ws, write, 30, model="deepseek-v4-pro", sessions=store, preamble="开场说明",
                        notices=self.notices, fresh_prompt=fresh_prompt)
        return res, calls

    def test_readonly_first_call_then_resume(self):
        store = sessions()
        res, calls = self.run_ask(self.agent(), store)
        self.assertEqual(res, "答案")
        c = calls[0]
        self.assertIn("read-only", c["cmd"]); self.assertNotIn("workspace-write", c["cmd"]); self.assertNotIn("--add-dir", c["cmd"])
        self.assertIn("never", c["cmd"]); self.assertEqual(c["cmd"][-1], "-")
        self.assertEqual(c["text"], "开场说明\n\n问题")            # 新会话带开场说明
        self.assertEqual(c["env"]["ELECTRON_RUN_AS_NODE"], "1")
        self.assertIn("model: deepseek-v4-pro", c["patch"])
        self.assertNotIn("credentials", c["patch"])              # 没同意就不沿用桌面登录
        self.assertEqual(store.snapshot()["deepseek|deepseek-v4-pro"]["id"], "session-1")
        res, calls = self.run_ask(self.agent(), store, prompt="接着问")
        self.assertIn("--session-id", calls[0]["cmd"])
        self.assertEqual(calls[0]["cmd"][calls[0]["cmd"].index("--session-id") + 1], "session-1")
        self.assertEqual(calls[0]["text"], "接着问")             # 续接不再带开场说明

    def test_write_mode_and_desktop_login_patch(self):
        res, calls = self.run_ask(self.agent(use_desktop_login=True), sessions(), write=True)
        c = calls[0]
        self.assertIn("workspace-write", c["cmd"])
        self.assertEqual(c["cmd"][c["cmd"].index("--add-dir") + 1], self.ws)
        self.assertIn("- id: credentials", c["patch"])

    def test_missing_credential_marks_login(self):
        err = ('{"type":"final","reason":{"kind":"error","error":{"message":"no API key for provider route","code":"MISSING_CREDENTIAL"}},"text":""}')
        with self.assertRaises(AgentError) as cm:
            self.run_ask(self.agent(), sessions(), outs=[agents.AgentError("退出码 1" + agents.RAW_MARK + err)])
        self.assertTrue(str(cm.exception).startswith("DeepSeek 没有可用的登录"))
        self.assertTrue(agents.AUTH.get("deepseek")["bad"])

    def test_other_error_and_unknown_session_recovery(self):
        err = '{"type":"final","reason":{"kind":"error","error":{"message":"rate limited","code":"RATE_LIMIT"}},"text":""}'
        with self.assertRaises(AgentError) as cm:
            self.run_ask(self.agent(), sessions(), outs=[err])
        self.assertIn("RATE_LIMIT", str(cm.exception))
        self.assertIsNone(agents.AUTH.get("deepseek"))
        store = sessions({"deepseek|deepseek-v4-pro": {"id": "gone", "name": "n"}})
        res, calls = self.run_ask(self.agent(), store, outs=[agents.AgentError("unknown session id: gone"), self.OK])
        self.assertEqual(res, "答案"); self.assertNotIn("--session-id", calls[1]["cmd"])
        self.assertEqual(calls[1]["text"], "开场说明\n\n问题")

    def test_effort_levels_and_provider(self):
        a = self.agent()
        self.assertIn("deepseek-flash@off", a.models()); self.assertIn("deepseek-v4-pro@max", a.models())
        self.assertEqual(a.default_model(), "deepseek-flash@high")
        self.assertEqual(agents.DeepSeekAgent({"model": "deepseek-v4-pro"}).default_model(), "deepseek-v4-pro@high")  # 旧设置
        fam = a.status()["families"][0]
        self.assertEqual((fam["levels"], fam["label"], fam["short"]), (["off", "low", "high", "max"], "DeepSeek-V4.1-Flash", "V4.1 Flash"))
        store = sessions()
        with mock.patch.object(agents, "_run", side_effect=lambda cmd, *a, **k: (calls.append(Path(cmd[cmd.index("--patch") + 1]).read_text(encoding="utf-8")), (self.OK, ""))[1]):
            calls = []
            a.ask("问", self.ws, False, 30, model="deepseek-flash@max", sessions=store, preamble="")
            a.ask("问", self.ws, False, 30, model="deepseek-flash@off", sessions=store, preamble="")
        self.assertIn("reasoningEffort: max", calls[0]); self.assertIn("reasoningEffort: off", calls[1])
        self.assertIn("provider: deepseek-official", calls[0])
        self.assertEqual(list(store.snapshot()), ["deepseek|deepseek-flash"])    # 换强度不换会话
        with mock.patch.object(agents, "_run", side_effect=lambda cmd, *a, **k: (calls.append(Path(cmd[cmd.index("--patch") + 1]).read_text(encoding="utf-8")), (self.OK, ""))[1]):
            self.agent(use_desktop_login=True).ask("问", self.ws, False, 30, model="deepseek-flash@low", sessions=sessions(), preamble="")
        self.assertIn("provider: deepseek-account", calls[-1])                    # 沿用桌面登录：走账号通道
        with self.assertRaises(AgentError):
            a.ask("问", self.ws, False, 30, model="deepseek-flash@ultra", sessions=sessions(), preamble="")

    def test_running_needs_desktop_window(self):
        a = self.agent()
        exe = os.path.normcase(a._paths()[0]).lower()
        self.assertFalse(a.running([], windows=set())[0])                       # 没开
        self.assertFalse(a.running([exe], windows=set())[0])                    # 只有圆桌自己起的命令行进程（没窗口）
        self.assertEqual(a.running([exe, "x.exe"], windows={exe}), (True, ""))  # 桌面版开着（缩到托盘也有窗口）
        self.assertIn("没有在后台打开", a.running([], windows=set())[1])

    def test_opening_budget_is_per_call_and_keeps_selected_reasoning(self):
        a, store = self.agent(), sessions()
        patches = []
        def capture(cmd, *args, **kwargs):
            patches.append(Path(cmd[cmd.index("--patch") + 1]).read_text(encoding="utf-8"))
            return self.OK, ""
        with mock.patch.object(agents, "_run", side_effect=capture):
            for opening, timeout in ((True, 900), (True, 30), (False, 900), (True, None)):
                a.ask("问", self.ws, False, timeout, model="deepseek-flash@max", sessions=store,
                      deepseek_debate_opening=opening, deepseek_web_first=(timeout in (900, None)))
        plugin = (ROOT / "tools" / "dsh_debate_opening.mjs").resolve().as_uri()
        self.assertIn(plugin, patches[0])
        self.assertIn("budgetSeconds: 180", patches[0])
        self.assertIn("budgetSeconds: 15", patches[1])
        self.assertIn("webFirst: true", patches[0])
        self.assertNotIn("webFirst:", patches[1])
        self.assertNotIn("webFirst:", patches[2])
        self.assertNotIn(plugin, patches[2])
        self.assertIn(plugin, patches[3])
        self.assertIn("budgetSeconds: null", patches[3])
        self.assertIn("webFirst: true", patches[3])
        self.assertTrue(all("reasoningEffort: max" in p for p in patches))

    def write_old_session(self, sid):
        d = Path(self.ws) / ".dsh" / "sessions" / "--D-proj--" / sid
        d.mkdir(parents=True)
        rows = [
            {"type": "user/message", "data": {"source": {"kind": "user"}, "content": [{"type": "text", "text": "你是“圆桌”中的一员，开场说明。\n\n第一个问题"}]}},
            {"type": "user/message", "data": {"source": {"kind": "runtime-context"}, "content": [{"type": "text", "text": "<system-reminder>…"}]}},
            {"type": "assistant/message", "data": {"message": {"content": [{"type": "reasoning", "text": "想一想"}, {"type": "text", "text": "先看看"}]}}},
            {"type": "assistant/message", "data": {"message": {"content": [{"type": "text", "text": "第一个回答"}]}}},
            {"type": "user/message", "data": {"source": {"kind": "user"}, "content": [{"type": "text", "text": "第二个问题"}]}},
            {"type": "assistant/message", "data": {"message": {"content": [{"type": "text", "text": "第二个回答"}]}}},
        ]
        (d / "session.v4.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows), encoding="utf-8")

    def test_session_locked_by_desktop_continues_in_new_session_with_history(self):
        self.write_old_session("session-x")
        a = self.agent(dsh_home=str(Path(self.ws) / ".dsh"))
        self.assertEqual(a.read_turns(a.session_file("session-x")),
                         [{"user": "第一个问题", "answer": "第一个回答"}, {"user": "第二个问题", "answer": "第二个回答"}])
        store = sessions({"deepseek|deepseek-v4-pro": {"id": "session-x", "name": "n"}})
        locked = agents.AgentError("退出码 1" + agents.RAW_MARK + 'dsh: session "session-x" is already owned by an active write handle')
        new = '{"type":"session","sessionId":"session-new"}\n{"type":"final","reason":{"kind":"stop"},"text":"接着答"}'
        res, calls = self.run_ask(a, store, outs=[locked, new], prompt="简短指令", fresh_prompt="完整的第三个问题")
        self.assertEqual(res, "接着答"); self.assertIn("已经开了一个新对话接着聊", self.notices[0])
        first = calls[1]["text"]
        self.assertNotIn("--session-id", calls[1]["cmd"])
        self.assertEqual(calls[0]["text"], "简短指令")
        for part in ("开场说明", "第一个问题", "第一个回答", "第二个回答", "这次的问题：\n完整的第三个问题"):
            self.assertIn(part, first)
        self.assertNotIn("想一想", first)                                  # 不带思考过程
        self.assertEqual(store.snapshot()["deepseek|deepseek-v4-pro"]["id"], "session-new")   # 以后接着新对话聊
        saved = Path(a.project_dir(self.ws)) / "接续记录" / "session-x.md"
        self.assertIn("第二个回答", saved.read_text(encoding="utf-8"))

    def test_session_locked_copies_whole_session_and_resumes_it(self):
        try:
            from compression import zstd
        except ImportError:  # 3.10–3.13 原生支持未压缩的 Harness 记录。
            zstd = None
        d = Path(self.ws) / ".dsh" / "sessions" / "--D-proj--" / "session-x"
        d.mkdir(parents=True)
        head = '{"type":"session","version":4,"id":"session-x","cwd":"D:\\\\p"}\n'
        rest = ('{"type":"session/title","seq":1,"data":{"title":"冒烟测试"}}\n'
                '{"type":"user/message","seq":2,"data":{"sessionId":"session-x","content":[{"type":"text","text":"问"}]}}\n')
        name = "session.v4.jsonl.zstd" if zstd else "session.v4.jsonl"
        original = zstd.compress(head.encode()) + zstd.compress(rest.encode()) if zstd else (head + rest).encode()
        (d / name).write_bytes(original)
        a = self.agent(dsh_home=str(Path(self.ws) / ".dsh"))
        store = sessions({"deepseek|deepseek-v4-pro": {"id": "session-x", "name": "n"}})
        locked = agents.AgentError("退出码 1" + agents.RAW_MARK + 'dsh: session "session-x" is already owned by an active write handle')
        res, calls = self.run_ask(a, store, outs=[locked, self.OK], prompt="接着问", fresh_prompt="完整历史和问题")
        self.assertEqual(res, "答案")
        self.assertTrue(self.notices[0].startswith("原来的 DeepSeek 对话正在 DeepSeek Harness 桌面版里打开着"))
        new = calls[1]["cmd"][calls[1]["cmd"].index("--session-id") + 1]
        self.assertTrue(new.startswith("session-") and new != "session-x")
        self.assertEqual(calls[1]["text"], "接着问")                       # 完整上下文都在复制的会话里，不用再塞摘要
        raw = (d.parent / new / name).read_bytes()
        text = zstd.decompress(raw).decode() if zstd else raw.decode()
        first = zstd.decompress(raw[: raw.index(b"\x28\xb5\x2f\xfd", 4)]).decode() if zstd else text.splitlines(True)[0]
        self.assertEqual(first, head.replace("session-x", new))           # 第一帧正好是会话头
        self.assertNotIn("session-x", text); self.assertIn("冒烟测试（续）", text)
        self.assertEqual((d / name).read_bytes(), original)

    def test_plain_cli_error_is_one_sentence(self):
        other = agents.AgentError("退出码 1" + agents.RAW_MARK + "dsh: something odd happened")
        with self.assertRaises(AgentError) as cm:
            self.run_ask(self.agent(), sessions(), outs=[other])
        self.assertTrue(str(cm.exception).startswith("DeepSeek 出错：something odd happened"))

    def test_check_login_without_key(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEEPSEEK_API_KEY", None)
            self.assertIs(self.agent().check_login(), False)
            self.assertIsNone(self.agent(use_desktop_login=True).check_login())
            with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "x"}):
                self.assertIsNone(self.agent().check_login())


class DshProjectsTests(unittest.TestCase):
    """DeepSeek 会话挂进 DeepSeek Harness 桌面版的项目（workspace.json）。"""
    def setUp(self):
        p = mock.patch.object(agents.DshProjects, "start_waiter", return_value=True)
        self.waiter = p.start(); self.addCleanup(p.stop)
        self._tmp = tempfile.TemporaryDirectory(); self.addCleanup(self._tmp.cleanup)
        t = Path(self._tmp.name)
        self.home = t / ".dsh"; (self.home / "storages").mkdir(parents=True)
        self.proj = t / "圆桌" / "圆桌deepseek"; self.proj.mkdir(parents=True)
        self.pending = t / "pending.json"
        self.wsfile = self.home / "storages" / "workspace.json"
        self.wsfile.write_text(json.dumps({
            "unit": {"name": "workspace", "version": 2},
            "global": {"initialized": True, "workspaceIds": ["w-default"], "archivedSessionIds": [],
                       "pinnedSessionIds": [], "defaultWorkspaceId": "w-default"},
            "tables": {"workspaces": {"w-default": {"path": str(t), "title": "default", "sessionIds": ["s-old"],
                                                     "createdAt": "x", "updatedAt": "x"}}}}), encoding="utf-8")

    def make(self):
        return agents.DshProjects(str(self.proj), "圆桌deepseek", home=str(self.home), pending_file=str(self.pending))

    def data(self):
        return json.loads(self.wsfile.read_text(encoding="utf-8"))

    def test_relocates_project_after_folder_move(self):
        """圆桌文件夹搬家后：桌面版里旧路径的项目改成新路径，会话和标题都留着；小助手也认这件事。"""
        old = str(Path(self._tmp.name) / "旧位置" / "圆桌deepseek")
        d = self.data()
        d["tables"]["workspaces"]["w-old"] = {"path": old, "title": "我的标题", "sessionIds": ["s-a", "s-b"],
                                              "createdAt": "x", "updatedAt": "x"}
        self.wsfile.write_text(json.dumps(d), encoding="utf-8")
        pr = self.make()
        Path(pr.relocate_file).write_text(json.dumps({"from": old, "to": str(self.proj)}), encoding="utf-8")
        pr._save_pending(["s-a", "s-b"])
        self.assertTrue(pr.missing())
        with mock.patch.object(agents.DshProjects, "desktop_running", return_value=False):
            self.assertTrue(pr.flush())
        w = self.data()["tables"]["workspaces"]["w-old"]
        self.assertEqual((w["path"], w["title"], w["sessionIds"]), (str(self.proj), "我的标题", ["s-a", "s-b"]))
        self.assertEqual(len(self.data()["tables"]["workspaces"]), 2)   # 没有另建一个项目
        self.assertFalse(os.path.exists(pr.relocate_file)); self.assertEqual(pr._pending(), [])

    def test_switch_project_language_without_pending_chats(self):
        data = self.data()
        original = data["tables"]["workspaces"]["w-default"]
        original.update(path=str(self.proj), title="三方会谈deepseek")
        self.wsfile.write_text(json.dumps(data), encoding="utf-8")
        a = agents.DeepSeekAgent({"project_dir": str(self.proj), "dsh_home": str(self.home),
                                  "projects_pending_file": str(self.pending)})
        a.app_config = {"language": "en"}
        pr = a.projects()
        self.assertEqual(pr.missing(), ["(title)"])
        self.assertFalse(pr.flush(running=True, title_only=True))
        self.assertEqual(self.data(), data)
        self.assertTrue(pr.flush(running=False, title_only=True))
        updated = self.data()
        self.assertEqual(updated["tables"]["workspaces"]["w-default"]["title"], "Roundtable – DeepSeek")
        self.assertEqual(updated["tables"]["workspaces"]["w-default"]["sessionIds"], ["s-old"])
        self.assertEqual(updated["global"], data["global"])
        self.assertFalse(self.pending.exists())
        self.assertEqual(pr.missing(), [])
        updated["tables"]["workspaces"]["w-default"]["title"] = "My own title"
        self.wsfile.write_text(json.dumps(updated), encoding="utf-8")
        self.assertFalse(pr.flush(running=False, title_only=True))
        self.assertEqual(self.data(), updated)
        a.cfg["project_dir"] = str(self.proj / "no-project-here")
        self.assertFalse(a.projects(a.project_path()).flush(running=False, title_only=True))
        self.assertEqual(self.data(), updated)

    def test_creates_project_and_attaches_when_desktop_closed(self):
        pr = self.make()
        with mock.patch.object(agents.DshProjects, "desktop_running", return_value=False):
            self.assertEqual(pr.add("s-1"), ["s-1"])
            self.assertEqual(pr.add("s-2"), ["s-2"])
            pr.add("s-old")                                   # 已经属于别的项目：不重复登记
        d = self.data()
        wid = d["global"]["workspaceIds"][0]
        self.assertNotEqual(wid, "w-default")
        w = d["tables"]["workspaces"][wid]
        self.assertEqual(w["title"], "圆桌deepseek")
        self.assertEqual(os.path.normcase(w["path"]), os.path.normcase(os.path.realpath(self.proj)))
        self.assertEqual(w["sessionIds"], ["s-2", "s-1"])     # 新的在前
        self.assertEqual(d["tables"]["workspaces"]["w-default"]["sessionIds"], ["s-old"])
        self.assertEqual(d["global"]["defaultWorkspaceId"], "w-default")
        self.assertFalse(self.pending.exists())
        self.assertTrue(Path(str(self.wsfile) + ".bak-roundtable").exists())
        self.waiter.assert_not_called()                        # 写进去了就不用小助手

    def test_waits_while_desktop_running_then_flushes(self):
        pr = self.make()
        before = self.wsfile.read_text(encoding="utf-8")
        with mock.patch.object(agents.DshProjects, "desktop_running", return_value=True):
            self.assertEqual(pr.add("s-1"), [])
        self.assertEqual(self.wsfile.read_text(encoding="utf-8"), before)   # 桌面版开着：一个字都不改
        self.assertEqual(json.loads(self.pending.read_text(encoding="utf-8")), ["s-1"])
        self.waiter.assert_called_once()                       # 叫起后台小助手等桌面版退出
        with mock.patch.object(agents.DshProjects, "desktop_running", return_value=False):
            self.assertEqual(pr.flush(), ["s-1"])
        self.assertFalse(self.pending.exists())

    def test_leaves_file_alone_when_unsafe(self):
        d = self.data(); d["global"]["pendingMutation"] = {"kind": "create"}
        self.wsfile.write_text(json.dumps(d), encoding="utf-8")
        before = self.wsfile.read_text(encoding="utf-8")
        with mock.patch.object(agents.DshProjects, "desktop_running", return_value=False):
            self.assertEqual(self.make().add("s-1"), [])
        self.assertEqual(self.wsfile.read_text(encoding="utf-8"), before)
        self.wsfile.unlink()                                   # 桌面版没初始化过：不自己造文件
        with mock.patch.object(agents.DshProjects, "desktop_running", return_value=False):
            self.assertEqual(self.make().flush(), [])
        self.assertFalse(self.wsfile.exists())

    def test_reuses_existing_project(self):
        d = self.data()
        d["tables"]["workspaces"]["w-mine"] = {"path": str(self.proj), "title": "我的", "sessionIds": ["s-0"],
                                               "createdAt": "x", "updatedAt": "x"}
        d["global"]["workspaceIds"].append("w-mine")
        self.wsfile.write_text(json.dumps(d), encoding="utf-8")
        with mock.patch.object(agents.DshProjects, "desktop_running", return_value=False):
            self.make().add("s-1")
        d = self.data()
        self.assertEqual(len(d["tables"]["workspaces"]), 2)
        self.assertEqual(d["tables"]["workspaces"]["w-mine"]["sessionIds"], ["s-1", "s-0"])
        self.assertEqual(d["tables"]["workspaces"]["w-mine"]["title"], "我的")    # 用户改的名字不动

    def load_waiter(self):
        spec = importlib.util.spec_from_file_location("dsh_flush", os.path.join(ROOT, "tools", "dsh_project_flush.pyw"))
        mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
        return mod

    def test_waiter_writes_while_desktop_open_and_repairs_overwrite(self):
        mod = self.load_waiter()
        pr = self.make()
        self.pending.write_text('["s-7"]', encoding="utf-8")
        before = self.wsfile.read_text(encoding="utf-8")
        t = [1000.0]
        starts = {"v": 900}                                   # 桌面版在我们写之前就开着
        steps = []

        def sleep(_):
            t[0] += 1
            steps.append(t[0])
            if len(steps) == 3:                               # 桌面版把文件整份写回（覆盖掉我们加的）
                self.wsfile.write_text(before, encoding="utf-8")
                os.utime(self.wsfile, ns=(int(t[0] * 1e9), int(t[0] * 1e9)))
            if len(steps) == 10:
                starts["v"] = int(t[0])                       # 桌面版重启了（在我们补写之后）
            if len(steps) > 400:
                raise AssertionError("没有结束")
        with mock.patch.object(mod, "START_CHECK", 1):
            self.assertEqual(mod.run(pr, clock=lambda: t[0], sleep=sleep, started_at=lambda: starts["v"]), 0)
        w = [w for k, w in self.data()["tables"]["workspaces"].items() if k != "w-default"][0]
        self.assertEqual(w["sessionIds"], ["s-7"])            # 被覆盖后又补回来了
        self.assertFalse(self.pending.exists())               # 桌面版启动后 30 秒还在：清掉清单
        self.assertGreaterEqual(len(steps), 10 + mod.SETTLE)

    def test_waiter_picks_up_sessions_added_later(self):
        """小助手已经在等的时候圆桌又开了新对话：项目列表文件没变，也要把新对话补进去。"""
        mod = self.load_waiter()
        pr = self.make()
        self.pending.write_text('["s-1"]', encoding="utf-8")
        t = [1000.0]
        steps = []

        def sleep(_):
            t[0] += 1
            steps.append(1)
            if len(steps) == 5:
                self.pending.write_text('["s-1", "s-2"]', encoding="utf-8")
                os.utime(self.pending, ns=(int(t[0] * 1e9) + 7, int(t[0] * 1e9) + 7))
        with mock.patch.object(mod, "MAX_HOURS", 60 / 3600):
            mod.run(pr, clock=lambda: t[0], sleep=sleep, started_at=lambda: 900)
        w = [w for k, w in self.data()["tables"]["workspaces"].items() if k != "w-default"][0]
        self.assertEqual(set(w["sessionIds"]), {"s-1", "s-2"})

    def test_waiter_keeps_waiting_until_desktop_restarts(self):
        mod = self.load_waiter()
        pr = self.make()
        self.pending.write_text('["s-8"]', encoding="utf-8")
        t = [1000.0]

        def sleep(_):
            t[0] += 1
        with mock.patch.object(mod, "MAX_HOURS", 100 / 3600):
            mod.run(pr, clock=lambda: t[0], sleep=sleep, started_at=lambda: 900)
        self.assertTrue(self.pending.exists())                # 桌面版一直没重启：清单保留（下次还会补）
        self.assertEqual(pr.missing(), [])                    # 文件里已经写好了

    def test_agent_registers_new_session_only(self):
        a = agents.DeepSeekAgent({"project_dir": str(self.proj)})
        with mock.patch.object(agents.DshProjects, "add") as add, \
             mock.patch.object(agents, "_store") as st, mock.patch.object(agents, "_stats"):
            st.return_value.get.return_value = None
            a._parse_events('{"type":"session","sessionId":"s-9"}\n{"type":"final","reason":{"kind":"stop"},"text":"ok"}', "k", "m")
            add.assert_called_once_with("s-9")
            st.return_value.get.return_value = "s-9"
            a._parse_events('{"type":"session","sessionId":"s-9"}\n{"type":"final","reason":{"kind":"stop"},"text":"ok"}', "k", "m")
            add.assert_called_once()


class AutoProjects(unittest.TestCase):
    """四家都自动建项目：项目文件夹默认在圆桌文件夹里，各家应用里没有项目就建，有就沿用。"""
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(); self.addCleanup(self._tmp.cleanup)
        self.t = Path(self._tmp.name)

    def test_default_folders_inside_root(self):
        with mock.patch.object(agents, "ROOT", str(self.t)):
            for cls, folder in [(agents.ClaudeAgent, "圆桌claude"), (agents.CodexAgent, "圆桌codex"),
                                (agents.AntigravityAgent, "圆桌gemini"), (agents.DeepSeekAgent, "圆桌deepseek")]:
                d = cls({}).project_dir(str(self.t / "ws"))
                self.assertEqual(d, os.path.join(str(self.t), folder))
                self.assertTrue(os.path.isdir(d))
            mine = str(self.t / "我自己的")
            self.assertEqual(agents.ClaudeAgent({"project_dir": mine}).project_dir("ws"), mine)   # 手动设的优先
            self.assertTrue(os.path.isdir(mine))

    def fake_rpc(self, projects, unassigned=()):
        calls = []

        class R:
            def __init__(self, cmd, cwd, handle):
                pass

            def request(self, method, params, timeout):
                calls.append((method, params))
                if method == "project/list":
                    return {"data": projects, "nextCursor": None}
                if method == "project/create":
                    return {"project": {"id": "new", "name": params["name"], "roots": params["roots"]}}
                if method == "thread/list":
                    return {"data": [{"id": t} for t in unassigned]}
                return {}

            def notify(self, *a):
                pass

            def close(self):
                pass
        return R, calls

    def fresh_codex_state(self):
        return (mock.patch.object(agents.CodexAgent, "_project_ids", {}), mock.patch.object(agents.CodexAgent, "_assigned", set()))

    def test_codex_reuses_project_assigns_threads_and_backfills(self):
        d = self.t / "圆桌codex"; d.mkdir()
        a = agents.CodexAgent({})
        R, calls = self.fake_rpc([{"id": "p1", "name": "我改的名", "roots": [{"path": str(d)}]}], unassigned=["old-1", "old-2"])
        p1, p2 = self.fresh_codex_state()
        with mock.patch.object(agents, "_JsonRpc", R), p1, p2:
            self.assertEqual(a.ensure_project("codex.exe", str(d), "t-1"), "p1")
            self.assertNotIn("project/create", [m for m, _ in calls])
            self.assertTrue(calls[0][1]["capabilities"]["experimentalApi"])
            lst = [p for m, p in calls if m == "thread/list"][0]
            self.assertEqual((lst["cwd"], lst["projectId"]), ([os.path.realpath(str(d))], None))   # 补挂这个文件夹里没挂的
            assigned = [p["threadId"] for m, p in calls if m == "thread/metadata/update"]
            self.assertEqual(assigned, ["old-1", "old-2", "t-1"])
            self.assertTrue(all(p["projectId"] == "p1" for m, p in calls if m == "thread/metadata/update"))
            n = len(calls)
            a.ensure_project("codex.exe", str(d), "t-1")           # 挂过的不再重复
            self.assertEqual(len(calls), n)
            a.ensure_project("codex.exe", str(d), "t-2")           # 新会话：只挂它，不再查项目
            self.assertEqual([m for m, _ in calls[n:]], ["initialize", "thread/metadata/update"])

    def test_legacy_project_folders_kept_after_rename(self):
        """改名（三方会谈 -> 圆桌）后：老用户已有旧文件夹、还没有新文件夹时继续用旧的（各家应用里的历史项目不断开）；
        新安装用新名字；新旧都有时用新的。"""
        with mock.patch.object(agents, "ROOT", str(self.t)):
            for cls, new, old, old_name in [(agents.ClaudeAgent, "圆桌claude", "三方会谈claude", "三方会谈claude"),
                                            (agents.CodexAgent, "圆桌codex", "三方会谈codex", "三方会谈-codex"),
                                            (agents.AntigravityAgent, "圆桌gemini", "三方会谈gemini", "三方会谈gemini"),
                                            (agents.GeminiCliAgent, "圆桌gemini", "三方会谈gemini", "三方会谈gemini"),
                                            (agents.DeepSeekAgent, "圆桌deepseek", "三方会谈deepseek", "三方会谈deepseek")]:
                (self.t / old).mkdir(exist_ok=True)
                a = cls({})
                self.assertEqual(a.project_dir("ws"), str(self.t / old))
                self.assertEqual(a.project_name(), f"圆桌 – {a.short}")
                self.assertIn(old_name, a.default_project_names())
                self.assertFalse((self.t / new).exists())                       # 没有平白多建一个新文件夹
                mine = str(self.t / "手动")
                self.assertEqual(cls({"project_dir": mine}).project_dir("ws"), mine)   # 手动设的优先
            for cls, new in [(agents.ClaudeAgent, "圆桌claude")]:
                (self.t / new).mkdir()
                self.assertEqual(cls({}).project_dir("ws"), str(self.t / new))   # 新旧都有：用新的
                self.assertEqual(cls({}).project_name(), "圆桌 – Claude")

    def test_ui_language_renames_builtin_labels_but_preserves_paths_and_configured_names(self):
        with mock.patch.object(agents, "ROOT", str(self.t)), mock.patch.dict(agents.PLUGIN_REPORT, {"_done": True}):
            for backend in ("cli", "antigravity"):
                cfg = {"language": "en", "gemini_backend": backend, "agents": {}}
                for a in agents.build_agents(cfg).values():
                    if not a.PROJECT_NAME or a.PLUGIN:
                        continue
                    path = a.project_path()
                    self.assertEqual(a.project_name(), f"Roundtable – {a.short}")
                    self.assertFalse(os.path.exists(path))
                    cfg["language"] = "zh"
                    self.assertEqual(a.project_name(), f"圆桌 – {a.short}")
                    self.assertEqual(a.project_path(), path)
                    a.cfg["project_name"] = "My 项目"
                    cfg["language"] = "en"
                    self.assertEqual(a.project_name(), "My 项目")

    def test_codex_title_switch_only_updates_name_for_same_root(self):
        d = self.t / "old"; d.mkdir()
        a = agents.CodexAgent({})
        a.app_config = {"language": "en"}
        metadata = {"id": "p1", "name": "三方会谈-codex", "roots": [{"path": str(d)}]}
        R, calls = self.fake_rpc([metadata])
        p1, p2 = self.fresh_codex_state()
        with mock.patch.object(agents, "_JsonRpc", R), p1, p2:
            a.ensure_project("codex.exe", str(d), existing_only=True)
            self.assertEqual([p for m, p in calls if m == "project/update"],
                             [{"projectId": "p1", "name": "Roundtable – Codex"}])
            self.assertFalse([m for m, p in calls if m.startswith("thread/") or m == "project/create"])
            calls.clear()
            metadata["name"] = "my renamed project"
            a.ensure_project("codex.exe", str(d), existing_only=True)
            a.ensure_project("codex.exe", str(self.t / "other"), existing_only=True)
            self.assertFalse([m for m, p in calls if m in ("project/update", "project/create")])

    def test_old_preamble_stripped(self):
        """读旧会话时，改名前的开场白（“三方会谈”）和新的（“圆桌”）都能去掉。"""
        self.assertTrue("你是“三方会谈”中的一员，其他成员是别家公司的编程智能体。".startswith(agents.PREAMBLE_HEADS))
        self.assertTrue("你是“圆桌”中的一员，其他成员是别家公司的编程智能体。".startswith(agents.PREAMBLE_HEADS))
        import orchestrator
        self.assertTrue(orchestrator.PREAMBLE.startswith(agents.PREAMBLE_HEADS[0]))

    def test_codex_creates_project_when_missing(self):
        d = self.t / "圆桌codex"; d.mkdir()
        R, calls = self.fake_rpc([{"id": "p9", "name": "别的", "roots": [{"path": str(self.t)}]}])
        p1, p2 = self.fresh_codex_state()
        with mock.patch.object(agents, "_JsonRpc", R), p1, p2, mock.patch.object(agents, "ROOT", str(self.t)):
            self.assertEqual(agents.CodexAgent({}).ensure_project("codex.exe", str(d), "t-1"), "new")
        create = [p for m, p in calls if m == "project/create"][0]
        self.assertEqual(create["name"], "圆桌 – Codex")
        self.assertEqual(create["roots"], [{"path": os.path.realpath(str(d))}])
        self.assertTrue(create["idempotencyKey"].startswith("roundtable-"))

    def test_codex_project_failure_does_not_block(self):
        class Bad:
            def __init__(self, *a):
                raise agents.AgentError("起不来")
        p1, p2 = self.fresh_codex_state()
        with mock.patch.object(agents, "_JsonRpc", Bad), p1, p2:
            self.assertIsNone(agents.CodexAgent({}).ensure_project("codex.exe", str(self.t), "t-1"))

    def test_antigravity_folder_uri_matches_app_format(self):
        self.assertEqual(agents.AntigravityAgent.folder_uri(r"Q:\样例\圆桌gemini"),
                         "file:///q%3A/%E6%A0%B7%E4%BE%8B/%E5%9C%86%E6%A1%8Cgemini")

    def test_antigravity_find_by_name_dir_or_create(self):
        pdir = self.t / "projects"; pdir.mkdir()
        folder = self.t / "圆桌gemini"; folder.mkdir()
        with mock.patch.object(agents.AntigravityAgent, "PROJECTS_DIR", str(pdir)):
            a = agents.AntigravityAgent({"project_dir": str(folder)})
            pid = a._project_id()                                  # 没有：新建
            f = json.loads((pdir / f"{pid}.json").read_text(encoding="utf-8"))
            self.assertEqual(f["name"], "圆桌 – Gemini")
            self.assertEqual(f["projectResources"]["resources"][0]["gitFolder"]["folderUri"], a.folder_uri(str(folder)))
            self.assertEqual(a._project_id(), pid)                 # 再找：按名字找到，不重复建
            a.app_config = {"language": "en"}
            self.assertEqual(a._project_id(), pid)
            translated = json.loads((pdir / f"{pid}.json").read_text(encoding="utf-8"))
            self.assertEqual(translated, {**f, "name": "Roundtable – Gemini"})
            f["name"] = "我改的名"; (pdir / f"{pid}.json").write_text(json.dumps(f), encoding="utf-8")
            self.assertEqual(a._project_id(), pid)                 # 改了名：按文件夹认出来
            self.assertEqual(json.loads((pdir / f"{pid}.json").read_text(encoding="utf-8"))["name"], "我改的名")
            a.sync_project_title(str(self.t / "other"))
            self.assertEqual(len(list(pdir.glob("*.json"))), 1)


@unittest.skipUnless(shutil.which("node"), "需要 Node.js")
class DshDebateOpening(unittest.TestCase):
    def test_native_turn_keeps_three_model_steps_then_finishes_without_tools(self):
        script = r"""
import assert from "node:assert/strict";
import { apply } from "./tools/dsh_debate_opening.mjs";
const run = async (nativeTurn, seconds, waitAt = 0, early = false, webReady = undefined) => {
  const events = new Map();
  const session = {header:{id:"chosen"}};
  const all = webReady ? ["read", ...webReady] : ["read"];
  let available = [...all], wrap = "";
  const agent = {id:"chosen", session, ctx:{
    get(key) { if (key === "web") return {searchReady: () => all.includes("web_search"),
                                          fetchReady: () => all.includes("web_fetch")}; },
    tools:{get(name) { return all.includes(name) ? {name} : undefined; }, restrict({allow}) {
      assert.ok(allow.every(name => all.includes(name))); available = [...allow]; return () => {available = [...all]};
    }},
    systemPrompt:{context({text}) {wrap = text; return () => {wrap = ""};}}
  }};
  const ctx = {headlessStartup: {sessionId: nativeTurn > 1 ? "chosen" : undefined},
    on(name, callback) { events.set(name, callback); return () => events.delete(name); }};
  apply(ctx, {budgetSeconds:seconds, webFirst:webReady !== undefined});
  const fire = (name, ...args) => events.get(name)?.(...args);
  const emit = (type, turn, step, source=session) => fire("session/event", source, {type,data:{turn,step}});
  const child = {id:"child",session:{header:{origin:"subagent"}},ctx:{}};
  await fire("agent/created", {agent:child}); await fire("agent/created", {agent});
  emit("turn/start",nativeTurn);
  emit("turn/start",38,undefined,child.session);
  for (let i=1;i<=5;i++) emit("step/end",38,i,child.session);
  const handed = [], answers = [];
  for (let step=1;step<=4;step++) {
    if (step===waitAt) await new Promise(resolve => setTimeout(resolve, 60));
    const tools = [...available]; handed.push(tools);
    if (!tools.length) { assert.match(wrap, /最终|答复/); answers.push("fixture final"); }
    else if (early) { assert.equal(wrap, ""); answers.push("fixture final"); }
    emit("step/end",nativeTurn,step);
    if (answers.length) break;
  }
  assert.deepEqual(answers, ["fixture final"]);
  emit("turn/end",nativeTurn);
  assert.deepEqual(available, all);
  emit("turn/start",nativeTurn+1);
  for (let i=1;i<=5;i++) emit("step/end",nativeTurn+1,i);
  assert.deepEqual(available, all);
  fire("dispose");
  return handed;
};
assert.deepEqual(await run(1,60), [["read"],["read"],["read"],[]]);
assert.deepEqual(await run(17,60), [["read"],["read"],["read"],[]]);
assert.deepEqual(await run(22,0.03,2), [["read"],[]]);
assert.deepEqual(await run(23,60,0,true), [["read"]]);
const both = ["web_search","web_fetch"];
const all = ["read",...both];
assert.deepEqual(await run(7,null,1,false,both), [both,all,all,[]]);
assert.deepEqual(await run(1,60,0,false,both), [both,all,all,[]]);
assert.deepEqual(await run(18,60,0,false,["web_fetch"]), [["web_fetch"],["read","web_fetch"],["read","web_fetch"],[]]);
assert.deepEqual(await run(1,60,0,false,[]), [["read"],["read"],["read"],[]]);
assert.deepEqual(await run(2,0.03,1,false,both), [[]]);
"""
        result = subprocess.run([shutil.which("node"), "--input-type=module", "-e", script],
                                cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=12)
        self.assertEqual(result.returncode, 0, result.stderr)


class DeepSeekBalance(unittest.TestCase):
    """DeepSeek 按量付费：用量面板显示账户余额。"""
    OUT = ('noise\n{"type":"roundtable-balance","signedIn":true,"balance":{"status":"ready",'
           '"value":[{"currency":"USD","balance":"0E-16"},{"currency":"CNY","balance":"8.2500000000000000"}],'
           '"bonusWallets":[{"currency":"USD","balance":"0"},{"currency":"CNY","balance":"1.5000000000000000"}]},'
           '"links":{"topUpUrl":"https://platform.deepseek.com/top_up"}}\n')

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(); self.addCleanup(self._tmp.cleanup)
        p = mock.patch.object(agents, "USAGE", agents.UsageStore(os.path.join(self._tmp.name, "u.json")))
        p.start(); self.addCleanup(p.stop)
        agents.DeepSeekAgent._balance_stale = False
        agents.DeepSeekAgent._last_usage_fail = None

    def test_parse_plugin_output_and_view(self):
        b = agents.DeepSeekAgent.parse_balance(self.OUT)
        self.assertEqual(b["wallets"][0], {"currency": "CNY", "topped_up": 8.25, "granted": 1.5, "total": 9.75})
        v = agents.DeepSeekAgent.balance_view(b)
        self.assertTrue(v["ok"])
        self.assertEqual(v["windows"], [{"name": "余额", "value": "¥9.75（充值 8.25 + 赠送 1.50）", "low": False}])  # 空的美元钱包不显示
        self.assertEqual(v["top_up"], "https://platform.deepseek.com/top_up")
        low = agents.DeepSeekAgent.balance_view({"wallets": [{"currency": "CNY", "total": 3.1, "topped_up": 3.1, "granted": 0}]})
        self.assertEqual(low["windows"][0]["value"], "¥3.10"); self.assertTrue(low["windows"][0]["low"])

    def test_parse_errors(self):
        self.assertIsNone(agents.DeepSeekAgent.parse_balance('{"type":"roundtable-balance","signedIn":false}'))
        with self.assertRaises(AgentError):
            agents.DeepSeekAgent.parse_balance('{"type":"roundtable-balance","error":"timeout"}')
        with self.assertRaises(AgentError):
            agents.DeepSeekAgent.parse_balance("nothing")

    def test_usage_caches_and_refreshes_after_answer(self):
        a = agents.DeepSeekAgent({"use_desktop_login": True})
        with mock.patch.object(agents.DeepSeekAgent, "balance", return_value=agents.DeepSeekAgent.parse_balance(self.OUT)) as bal:
            self.assertTrue(a.usage()["ok"]); a.usage()
            self.assertEqual(bal.call_count, 1)                   # 5 分钟内不重复查
            with mock.patch.object(agents, "_store"), mock.patch.object(agents, "_stats"):
                a._parse_events('{"type":"final","reason":{"kind":"stop"},"text":"ok"}', "k", "m")
            a.usage()
            self.assertEqual(bal.call_count, 2)                   # 回答完（花了钱）重新查

    def test_usage_without_login_and_failure_backoff(self):
        a = agents.DeepSeekAgent({})
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("DEEPSEEK_API_KEY", None)
            u = a.usage()
        self.assertFalse(u["ok"]); self.assertIn("登录", u["note"])
        a._last_usage_fail = None
        with mock.patch.object(agents.DeepSeekAgent, "balance", side_effect=AgentError("断网")) as bal:
            self.assertIn("断网", a.usage()["note"]); a.usage()
            self.assertEqual(bal.call_count, 1)                   # 失败后 1 分钟内不反复重试

    def test_api_key_path(self):
        class R:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self):
                return json.dumps({"is_available": True, "balance_infos": [
                    {"currency": "CNY", "total_balance": "9.75", "granted_balance": "1.50", "topped_up_balance": "8.25"}]}).encode()
        seen = {}

        def fake_open(req, timeout):
            seen["url"] = req.full_url; seen["auth"] = req.get_header("Authorization")
            return R()
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test"}), mock.patch("urllib.request.urlopen", fake_open):
            b = agents.DeepSeekAgent({}).balance()
        self.assertEqual(seen, {"url": "https://api.deepseek.com/user/balance", "auth": "Bearer sk-test"})
        self.assertEqual(agents.DeepSeekAgent.balance_view(b)["windows"][0]["value"], "¥9.75（充值 8.25 + 赠送 1.50）")


class P0Stability(unittest.TestCase):
    """调研文档 P0 / P1：会话锁排队、统一状态、单家重试、启动前检查、冷启动重试、占用说明单独显示。"""
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(); self.addCleanup(self._tmp.cleanup)
        before = set(threading.enumerate())
        self.addCleanup(lambda: [t.join(5) for t in set(threading.enumerate()) - before if t is not threading.current_thread()])
        self.store = os.path.join(self._tmp.name, "jobs")

    class Fake(agents.Agent):
        key, label = "fake", "Fake"

        def __init__(self, behave):
            super().__init__({})
            self.behave, self.calls = behave, 0

        def models(self):
            return ["m"]

        def default_model(self):
            return "m"

        def _ask(self, prompt, workspace, write, timeout, handle, model, key):
            self.calls += 1
            return self.behave(self, handle)

    def test_session_lock_queues_and_cancel_while_queued(self):
        gate = threading.Event()
        def slow(a, h):
            gate.wait(5)
            return "ok"
        a = self.Fake(slow)
        store = sessions()
        states, res = [], {}
        t = threading.Thread(target=lambda: res.setdefault("first", a.ask("p", self._tmp.name, False, 30, sessions=store)))
        t.start(); time.sleep(0.2)
        h = agents.RunHandle()
        def second():
            try:
                a.ask("p2", self._tmp.name, False, 30, handle=h, sessions=store, on_state=lambda s, n="": states.append(s))
            except agents.AgentCancelled as e:
                res["second"] = str(e)
        t2 = threading.Thread(target=second); t2.start(); time.sleep(0.3)
        self.assertEqual(states, ["queued"])                     # 同一会话：第二条排队
        h.cancel(); t2.join(3)
        self.assertIn("排队", res["second"])                      # 排队时能被停止打断
        gate.set(); t.join(3)
        self.assertEqual(res["first"], "ok")
        self.assertEqual(a.calls, 1)                              # 被取消的那条根本没开始

    def test_precheck_and_transient_retry(self):
        a = self.Fake(lambda a, h: "ok")
        a.precheck = lambda: "应用没开"
        with self.assertRaises(AgentError) as cm:
            a.ask("p", self._tmp.name, False, 30, sessions=sessions())
        self.assertEqual(str(cm.exception), "应用没开"); self.assertEqual(a.calls, 0)
        tries = []
        def flaky(a, h):
            tries.append(1)
            if len(tries) == 1:
                raise AgentError("启动 Codex app-server 失败：[WinError 2]")
            return "ok"
        b = self.Fake(flaky)
        with mock.patch.object(agents.time, "sleep"):
            self.assertEqual(b.ask("p", self._tmp.name, False, 30, sessions=sessions()), "ok")
        self.assertEqual(len(tries), 2)                           # 冷启动失败自动重试一次
        c = self.Fake(lambda a, h: (_ for _ in ()).throw(AgentError("模型说不行")))
        with self.assertRaises(AgentError):
            c.ask("p", self._tmp.name, False, 30, sessions=sessions())
        self.assertEqual(c.calls, 1)                              # 别的错误不重试

    def engine(self, behaviors):
        ags = {}
        for k, fn in behaviors.items():
            a = mock.Mock(label=k.upper())
            a.default_model.return_value = "m"
            a.ask.side_effect = fn
            ags[k] = a
        return Orchestrator(ags, self._tmp.name, {}, self.store), ags

    def wait(self, job, n=200):
        for _ in range(n):
            if job.state != "running":
                return
            time.sleep(0.02)

    def test_states_notice_and_single_retry(self):
        fails = {"n": 0}
        def good(prompt, ws, write, timeout, handle, **kw):
            kw["on_state"]("running"); kw["notices"].append("对话被桌面版占用，已改用分叉")
            return "好"
        def bad(prompt, ws, write, timeout, handle, **kw):
            fails["n"] += 1
            if fails["n"] == 1:
                raise AgentError("登录失效")
            return "重试成功"
        eng, ags = self.engine({"a": good, "b": bad})
        job = eng.start("direct", "问题", ["a", "b"], [], {})
        self.wait(job)
        self.assertEqual(job.state, "partial")
        st = job.summary()["agent_state"]
        self.assertEqual((st["a"]["state"], st["b"]["state"]), ("done", "failed"))
        self.assertEqual(st["b"]["turn"], 1)
        kinds = [(e["agent"], e["kind"]) for e in job.events]
        self.assertLess(kinds.index(("a", "notice")), kinds.index(("a", "output")))   # 说明单独显示在回答前面
        with self.assertRaises(ValueError):
            eng.retry(job.id, "a")                                # 答好的那家不用重试
        eng.retry(job.id, "b")
        self.wait(job)
        self.assertEqual(job.state, "done")
        self.assertEqual(job.summary()["agent_state"]["b"]["state"], "done")
        self.assertEqual(ags["a"].ask.call_count, 1)              # 其他家不重跑
        self.assertEqual([e["text"] for e in job.events if e["agent"] == "b" and e["kind"] == "output"], ["重试成功"])
        job2 = eng.start("collab", "分工", ["a", "b"], [], {"lead": "a"})
        self.wait(job2)
        with self.assertRaises(ValueError):
            eng.retry(job2.id, "b")                               # 只有直接模式能单独重试

    def test_gemini_cancel_marks_abandoned(self):
        def gem(prompt, ws, write, timeout, handle, **kw):
            raise agents.AgentCancelled(agents.GEMINI_STOPPED)
        eng, _ = self.engine({"g": gem})
        job = eng.start("direct", "问题", ["g"], [], {})
        self.wait(job)
        self.assertEqual(job.summary()["agent_state"]["g"]["state"], "abandoned")
        self.assertTrue(agents.GEMINI_STOPPED.startswith("已放弃，之后的结果将忽略"))

    def test_stop_keeps_finished_gemini_reply_without_advancing_debate(self):
        path = Path(self._tmp.name) / "transcript.jsonl"
        path.write_text(json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                                    "content": "本轮最终答复"}), encoding="utf-8")
        agent = agents.AntigravityAgent({})
        def gem(prompt, ws, write, timeout, handle, **kw):
            handle.cancel()
            with mock.patch.object(agents._LOCAL, "stats", kw["stats"], create=True):
                return agent._wait_transcript("conv", timeout, handle, path=path)
        eng, seats = self.engine({"g": gem, "other": lambda *a, **kw: "另一席答复"})
        job = eng.start("debate", "问题", ["g", "other"], [], {"rounds": 5})
        self.wait(job)
        self.assertEqual(job.state, "cancelled")
        self.assertEqual([e["text"] for e in job.events if e["agent"] == "g" and e["kind"] == "output"],
                         ["本轮最终答复"])
        self.assertEqual(job.summary()["agent_state"]["g"]["state"], "done")
        self.assertEqual(seats["g"].ask.call_count, 1)
        self.assertLessEqual(seats["other"].ask.call_count, 1)

    def test_antigravity_precheck(self):
        a = agents.AntigravityAgent({"use_agentapi": True})
        with mock.patch.object(agents.AntigravityAgent, "_hub", return_value=None):
            self.assertIn("Antigravity 没有开着", a.precheck())
        with mock.patch.object(agents.AntigravityAgent, "_hub", return_value={"httpPort": 1}):
            self.assertIsNone(a.precheck())


class DebateMode(unittest.TestCase):
    """辩论：第 1 轮各自答 → 反驳与修正 → 主席综合；全程只读。"""
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(); self.addCleanup(self._tmp.cleanup)
        before = set(threading.enumerate())
        self.addCleanup(lambda: [t.join(5) for t in set(threading.enumerate()) - before if t is not threading.current_thread()])

    def run_debate(self, behave, targets=("a", "b", "c"), opts=None):
        calls = []
        ags = {}
        for k in targets:
            a = mock.Mock(label=k.upper())
            a.default_model.return_value = "m"
            def ask(prompt, ws, write, timeout, handle, _k=k, **kw):
                calls.append((_k, prompt, write))
                return behave(_k, prompt)
            a.ask.side_effect = ask
            ags[k] = a
        eng = Orchestrator(ags, self._tmp.name, {}, os.path.join(self._tmp.name, "jobs"))
        job = eng.start("debate", "哪个方案好？", list(targets), [], dict({"write": True}, **(opts or {})))
        job._thread.join(6)
        self.assertFalse(job._thread.is_alive(), "模拟辩论未在时限内结束并保存")
        return job, calls

    def test_two_rounds_and_chair_synthesis(self):
        def behave(k, prompt):
            if "辩论的主席" in prompt:
                return "## 共识\n…"
            if "第 2 轮" in prompt:
                return f"{k} 修正\n立场：改变——被说服"
            return f"{k} 初答\n核心结论：{k}"
        job, calls = self.run_debate(behave, opts={"lead": "b", "rounds": 1})
        self.assertEqual(job.state, "done")
        self.assertTrue(all(w is False for _, _, w in calls))            # 勾了允许改文件也只读
        r1 = [c for c in calls if "多方辩论的第 1 轮" in c[1]]
        r2 = [c for c in calls if "辩论的第 2 轮" in c[1]]
        self.assertEqual((len(r1), len(r2)), (3, 3))
        a2 = [p for k, p, _ in r2 if k == "a"][0]
        self.assertIn("b 初答", a2); self.assertIn("c 初答", a2); self.assertIn("你上一轮的答案：\na 初答", a2)
        chair = [c for c in calls if "辩论的主席" in c[1]]
        self.assertEqual(len(chair), 1); self.assertEqual(chair[0][0], "b")
        self.assertIn("a 修正", chair[0][1]); self.assertIn("立场变化", chair[0][1])
        titles = [e["title"] for e in job.events if e["kind"] == "output"]
        self.assertTrue(any(t.startswith("第 2 轮 · 反驳与修正") for t in titles))
        self.assertTrue(any(t.startswith("主席综合") for t in titles))

    def test_failures(self):
        def only_a(k, p):
            if k != "a":
                raise AgentError("坏")
            return "答"
        job, calls = self.run_debate(only_a, targets=("a", "b"))
        self.assertEqual(job.state, "partial")                           # 只剩一家：没法辩论
        self.assertNotIn("辩论的第 2 轮", "".join(p for _, p, _ in calls))

        def behave(k, prompt):
            if k == "c" and "第 2 轮" in prompt:
                raise AgentError("超额")
            return "主席综合内容" if "辩论的主席" in prompt else f"{k} 答"
        job, calls = self.run_debate(behave, opts={"lead": "c", "rounds": 2})
        self.assertEqual(job.state, "partial")
        self.assertFalse([c for c in calls if c[0] == "c" and "辩论的第 3 轮" in c[1]])   # 失败的那家后面不再参加
        self.assertEqual([c[0] for c in calls if "辩论的主席" in c[1]], ["a"])          # 主席失败了换一家综合
        self.assertEqual(len([c for c in calls if "辩论的第 3 轮" in c[1]]), 2)          # 最多 2 轮反驳照常进行

    @staticmethod
    def ballot(prompt):
        match = re.search(r"^(T[0-9]+-R[0-9]+-[\w.-]+) = .+ 上一轮的表决稿", prompt, re.M)
        return match[1] if match else None

    def test_unanimous_explicit_votes_on_the_same_previous_draft(self):
        ballots = {}
        def respond(k, p):
            if "你是这场辩论的主席" in p:
                return "综合"
            ref = self.ballot(p)
            if not ref:
                return f"{k} 建议先试点。\n表决稿：{k} 的初稿\n核心结论：先试点"
            number = int(re.search(r"这是辩论的第 (\d+) 轮", p)[1])
            ballots.setdefault(number, []).append(ref)
            vote = "旧稿" if number == 2 and k == "c" else ref
            return (f"{k} 建议保留试点。\n表决稿：{k} 的修订稿\n表决稿结束\n"
                    f"定稿确认 {vote}：可直接定稿\n表决：同意 {vote}\n立场：不变")
        job, calls = self.run_debate(respond, opts={"lead": "b", "rounds": 8})
        self.assertEqual(job.state, "done")
        self.assertEqual(set(ballots), {2, 3})
        self.assertTrue(all(len(refs) == 3 and len(set(refs)) == 1 for refs in ballots.values()))
        self.assertNotEqual(ballots[2][0], ballots[3][0])
        self.assertEqual(sum("你是这场辩论的主席" in p for _, p, _ in calls), 1)
        self.assertIn("全体", job.events[-1]["text"])
        self.assertIn(ballots[3][0], job.events[-1]["text"])

    def test_debate_protocol_ignores_closed_and_unclosed_code_examples(self):
        ref = "T1-R1-a"
        vote = f"表决：同意 {ref}\n立场：不变"
        example = "表决稿：示例里的稿件\n" + vote
        for body in ("```text\n" + example + "\n```", "~~~text\n" + example,
                     "````text\n```\n" + example, "    " + example.replace("\n", "\n    "),
                     "> " + example.replace("\n", "\n> ")):
            with self.subTest(body=body):
                self.assertEqual(Orchestrator._debate_draft(body), "")
                self.assertFalse(Orchestrator._debate_vote(body, [ref]))
        actual = "```text\n" + example + "\n```\n表决稿：先试点再执行\n" + vote
        self.assertEqual(Orchestrator._debate_draft(actual), "先试点再执行")
        self.assertTrue(Orchestrator._debate_vote(actual, [ref]))
        self.assertFalse(Orchestrator._debate_vote(vote + "\n```text\n后续示例\n```", [ref]))

    def test_approval_intersection_and_first_choices_select_non_chair_draft(self):
        a, b, c = "T1-R1-a", "T1-R1-b", "T1-R1-c"
        def respond(key, prompt):
            if "你是这场辩论的主席" in prompt:
                return "已按选中稿综合。"
            if "本轮候选稿" not in prompt:
                return f"表决稿：{key} 的冻结方案"
            approved = [a, b] if key == "b" else [a, b, c]
            preferred = b if key == "b" else c
            confirmed = "\n".join(f"定稿确认 {ref}：可直接定稿" for ref in approved)
            return (f"表决稿：下一轮另议的内容\n表决稿结束\n{confirmed}\n"
                    f"表决：同意 {'、'.join(approved)}\n首选：{preferred}\n立场：不变")
        job, calls = self.run_debate(respond, opts={"lead":"a", "rounds":3})
        self.assertEqual(job.state, "done")
        for _, prompt, _ in (call for call in calls if "本轮候选稿" in call[1]):
            for ref in (a, b, c):
                self.assertIn(ref + " = ", prompt)
        tally = next(e["text"] for e in job.events if "计票" in e["title"])
        self.assertIn(f"{c}：认可 2/3，首选 2 票", tally)
        for report in (job.events[-1]["text"], next(p for _, p, _ in calls if "你是这场辩论的主席" in p)):
            self.assertIn(f"本次选中 {b}（首选 1 票）", report)
            self.assertIn(f"{b}（首选 1 票）：b 的冻结方案", report)

    def test_tied_first_choices_pause_without_single_draft_even_after_reload(self):
        a, b = "T1-R1-a", "T1-R1-b"
        for missing in (False, True):
            with self.subTest(missing=missing):
                def respond(key, prompt):
                    if key == "c":
                        raise AgentError("离席")
                    if "本轮候选稿" not in prompt:
                        return f"表决稿：保留 {key} 的方案"
                    return f"表决：同意 {a}、{b}\n首选：T1-R1-{key}\n立场：不变"
                targets = ("a", "b", "c") if missing else ("a", "b")
                job, calls = self.run_debate(respond, targets, {"rounds": 3})
                self.assertEqual(job.state, "needs_input")
                self.assertFalse(any("你是这场辩论的主席" in p for _, p, _ in calls))
                question = job.events[-1]["text"]
                self.assertIn(("在场" if missing else "全体") + "席位", question)
                for ref in (a, b):
                    self.assertIn(ref + "（首选 1 票）", question)
                self.assertNotIn("pending_ballot", job.opts)
                loaded = Orchestrator({}, self._tmp.name, {}, job.store_dir)
                with self.assertRaisesRegex(ValueError, "并列"):
                    loaded.start("debate", "采纳现有表决稿", targets, [], {"rounds": 3}, conv_id=job.id)
                self.assertEqual(loaded.jobs[job.id].state, "needs_input")

    def test_malformed_preference_invalidates_the_whole_ballot(self):
        refs = ("T1-R1-a", "T1-R1-b")
        yes = "表决：同意 " + "、".join(refs)
        for marks in [yes, yes + "\n首选：旧稿", yes + "\n首选：" + "、".join(refs),
                      yes + "\n首选：" + refs[0] + "\n首选：" + refs[1],
                      "表决：同意 " + refs[0] + "、旧稿\n首选：" + refs[0],
                      "表决：同意 " + refs[0] + "（如果预算足够）",
                      "表决：同意 " + refs[0] + "\n首选：" + refs[1],
                      "表决：仍有分歧\n首选：" + refs[0]]:
            with self.subTest(marks=marks):
                self.assertIsNone(Orchestrator._debate_vote(marks + "\n立场：不变", refs))

    def test_unchanged_stances_and_ambiguous_votes_do_not_stop_at_three(self):
        def respond(k, p):
            if "你是这场辩论的主席" in p:
                return "综合"
            ref = self.ballot(p)
            if not ref:
                return "建议集中采购。\n表决稿：全部物料集中采购\n核心结论：同意"
            lines = {"a": f"表决：同意 {ref}", "b": f"例如：表决：同意 {ref}",
                     "c": f"表决：仍有分歧 {ref}\n表决：同意 {ref}"}
            return f"我们大致同意\n表决稿：全部物料集中采购\n{lines[k]}\n立场：不变"
        job, calls = self.run_debate(respond, opts={"rounds": 5})
        self.assertEqual(job.state, "done")
        self.assertEqual(sum("这是辩论的第 6 轮" in p for _, p, _ in calls), 3)
        self.assertIn("上限", job.events[-1]["text"])
        self.assertNotIn("全体同意", job.events[-1]["text"])

    def test_user_question_stops_before_a_new_round_or_extra_chair_call(self):
        for phase in ("初答", "反驳", "综合"):
            with self.subTest(phase=phase):
                def respond(k, p):
                    stage = ("综合" if "你是这场辩论的主席" in p else
                             "反驳" if "这是辩论的第" in p else "初答")
                    if k == "a" and stage == phase:
                        return "缺少预算。\n需要用户决定：本月预算上限是多少？"
                    return "建议先试点。\n核心结论：先试点"
                job, calls = self.run_debate(respond, targets=("a", "b"), opts={"rounds": 1})
                self.assertIn("本月预算上限是多少", job.events[-1]["text"])
                self.assertEqual(len(calls), {"初答": 2, "反驳": 4, "综合": 5}[phase])

    def test_missing_seat_cannot_vote_and_replacement_supplies_next_draft(self):
        def respond(k, p):
            if k == "b":
                raise AgentError("不可用")
            ref = self.ballot(p)
            vote = "同意" if k == "a" else "仍有分歧"
            return (f"表决稿：{k} 的方案\n表决：{vote} {ref}\n立场：不变" if ref else f"表决稿：{k} 的方案")
        job, calls = self.run_debate(respond, opts={"lead": "b", "rounds": 4})
        self.assertEqual(job.state, "partial")
        late = [p for _, p, _ in calls if "这是辩论的第 5 轮" in p]
        self.assertEqual(len(late), 2)
        self.assertTrue(all(self.ballot(p).endswith("-a") for p in late))
        self.assertNotIn("全体同意", job.events[-1]["text"])

    def test_long_meeting_chair_gets_bounded_excerpts_and_verified_archive_paths(self):
        from orchestrator import _debate_coverage
        def respond(k, p):
            if "你是这场辩论的主席" in p:
                return "主席综合"
            stage = re.search(r"这是辩论的第 (\d+) 轮", p)
            n = int(stage[1]) if stage else 1
            return f"{k}{n}初段" + "甲" * 2700 + f"{k}{n}中段" + "乙" * 2700 + f"{k}{n}末段\n立场：不变"
        job, calls = self.run_debate(respond, targets=("a", "b"), opts={"rounds": 6})
        self.assertEqual(job.state, "done")
        chair = next(p for _, p, _ in calls if "你是这场辩论的主席" in p)
        self.assertLess(len(chair), 60000)
        for k in ("a", "b"):
            self.assertIn(f"{k}7末段", chair)
            self.assertIn(f"{k}1初段", chair)
            self.assertNotIn(f"{k}1中段", chair)
        folder = Path(self._tmp.name) / ".roundtable" / job.id / "t1"
        self.assertIn(str(folder), chair)
        self.assertIn("a1中段", (folder / "r1_a.md").read_text(encoding="utf8"))
        own = [e for e in job.events if e["kind"] == "output" and e["agent"] == "a"]
        self.assertIn("长会节选", own[-1]["title"])
        self.assertEqual(_debate_coverage(job.events, own[-1:]), {})
        other_round_six = next(e for e in job.events if e["kind"] == "output" and
                               e["agent"] == "b" and e["title"].startswith("第 6 轮"))
        self.assertEqual(_debate_coverage(job.events, own)[other_round_six["i"]], 6000)

    OLD_CHAIR = ("~~~markdown\n## 共识\n示例不能入议程\n## 分歧\n另一段示例\n~~~\n"
                 "### **共识：已核实**\n一致保留版本锚点。\n### **分歧：仍待验证**\n"
                 "是检查本地分支还是全部引用？\n### 建议结论\n主席个人建议对所有引用扫描。")

    def previous_debate(self, summary=None):
        store = os.path.join(self._tmp.name, "jobs")
        os.makedirs(store, exist_ok=True)
        job = Job("debate", "审查交付版本的可恢复性", ["a", "b"], [], {}, store)
        job.turns = 1
        job.emit("user", "user", job.prompt, "辩论")
        job.emit("a", "start", "", "主席综合 · m")
        job.emit("a", "output", self.OLD_CHAIR if summary is None else summary, "主席综合 · m（12 秒）", session_id="native-a")
        job.finish("done", "info", "辩论结束")
        return job

    def test_continuation_sends_shared_agenda_once_and_restores_it_for_fresh_seats(self):
        job = self.previous_debate()
        job.agent_sessions.set("a|m", "native-a", "上一场主席")
        calls, seats = [], {}
        for key in ("a", "b"):
            seat = mock.Mock(label=key)
            seat.default_model.return_value = "m@max"
            seat.session_key.side_effect = lambda model, k=key: f"{k}|{model.split('@')[0]}"
            def respond(prompt, ws, write, timeout, handle, _k=key, **kw):
                calls.append((_k, prompt, kw["fresh_prompt"], kw["model"], write))
                kw["sessions"].set(f"{_k}|m", f"native-{_k}", "n")
                return f"{_k} 的判断\n表决稿：先核对本地分支\n核心结论：待核实"
            seat.ask.side_effect = respond
            seats[key] = seat
        eng = Orchestrator(seats, self._tmp.name, {}, job.store_dir)
        eng.jobs[job.id] = job
        current = "保留共识，继续讨论分歧。补充约束：只看新到的 B 版报告。"
        result = eng.start("debate", current, list(seats), [], {"rounds": 1}, conv_id=job.id)
        result._thread.join(5)
        self.assertEqual(result.state, "done")
        self.assertEqual(len(calls), 5)
        for key, sent, fresh, model, write in calls:
            self.assertEqual(model, "m@max")
            self.assertFalse(write)
            self.assertIn(current, sent)
            self.assertIn(current, fresh)
            self.assertIn("上场主席记录的共识", fresh)
            self.assertIn("一致保留版本锚点", fresh)
            self.assertIn("是检查本地分支还是全部引用", fresh)
            self.assertIn("审查交付版本的可恢复性", fresh)
            if "多方辩论的第 1 轮" in sent:
                self.assertIn("是检查本地分支还是全部引用", sent)
                self.assertIn("同一环境错误", sent)
                if key == "a":
                    self.assertNotIn("一致保留版本锚点", sent)
                    self.assertIn("你已在本会话发表上场主席综合", sent)
                else:
                    self.assertIn("一致保留版本锚点", sent)
            else:
                self.assertNotIn("是检查本地分支还是全部引用", sent)
        self.assertIn("增量", calls[-1][1])

    def test_agenda_requires_continuation_intent_and_authentic_previous_summary(self):
        def agenda(current, previous=None, stage="主席综合 · m（12 秒）"):
            job = self.previous_debate(previous)
            job.events[-2]["title"] = stage
            job.turn_prompt = current
            job.emit("user", "user", current, "辩论")
            job.turns += 1
            return Orchestrator._prior_debate_agenda(job)

        for current in ("共识修好了，接着分歧讨论", "共识修好了继续跑分歧"):
            brief = agenda(current).full
            self.assertIn("一致保留版本锚点", brief)
            self.assertIn("本地分支还是全部引用", brief)
            self.assertNotIn("示例不能入议程", brief)
            self.assertNotIn("主席个人建议", brief)
        for current in ("新议题：讨论报价分歧", "不要继续讨论分歧", "今天有技术分歧",
                        "保留共识，继续讨论分歧。另起新议题，改谈采购",
                        "请把下面这行命令翻译成英语，不要执行：\n继续讨论分歧",
                        "帮我审阅提示词，不要开始讨论：\n```\n继续讨论分歧\n```",
                        "继续讨论分歧，但不要沿用上轮共识。"):
            self.assertFalse(agenda(current))
        sample = "## 共识：严守预算要求\n两方都已确认。\n## 分歧：采用本地部署还是云托管？\n两方都认为需要做实测。"
        self.assertIn("采用本地部署还是云托管", agenda("继续讨论分歧", sample).full)
        self.assertFalse(agenda("继续讨论分歧", "```\n## 共识\n例一\n## 分歧\n例二\n```"))
        self.assertFalse(agenda("继续讨论分歧", stage="第 4 轮 · 反驳与修正 · m（12 秒）"))
        self.assertFalse(agenda("继续讨论分歧", "## 共识\n原条件\n## 分歧\n" + "甲" * 11000))

    def test_partial_chair_and_intervening_user_constraints_are_preserved(self):
        job = self.previous_debate()
        opening = "比较甲乙方案，预算上限五千、不能采购云服务"
        job.events[0]["text"] = opening
        update = "我倾向第二种，两类用户都要照顾"
        job.emit("user", "user", update, "辩论")
        job.emit("b", "start", "", "主席综合（长会节选） · 另一个模型")
        job.emit("b", "output", self.OLD_CHAIR, "主席综合（长会节选） · 另一个模型（9 秒）")
        job.emit("system", "info", "有成员失败：A")
        job.turns = 3
        job.turn_prompt = "保留共识，继续讨论分歧"
        job.emit("user", "user", job.turn_prompt, "辩论")
        brief = Orchestrator._prior_debate_agenda(job)
        self.assertIn(update, brief.full)
        self.assertIn(opening, brief.full)
        self.assertIn("不能代表缺席席位", brief.full)
        self.assertIn("不能代表缺席席位", brief.chair_brief)
        self.assertIn(str(Path(job.store_dir) / (job.id + ".json")), brief.full)
        self.assertEqual(job.events[brief.chair_index]["agent"], "b")
        job.store_dir = None
        self.assertFalse(Orchestrator._prior_debate_agenda(job))

    def cancelled_continuation(self, request="保留共识，继续讨论分歧", terminal="已取消", with_replies=True):
        job = self.previous_debate()
        job.emit("user", "user", request, "辩论")
        titles = ("第 1 轮 · 各自回答 · m", "第 2 轮 · 反驳与修正 · m")
        for n, title in enumerate(titles):
            for k in ("a", "b", "c") if n == 0 else ("b", "c"):
                job.emit(k, "start", "", title)
                if k == "a":
                    job.emit(k, "error", "等待 A 超时", title)
                elif with_replies:
                    vote = ("表决：同意 T2-R1-b" if k == "b" else
                            "表决：同意 T2-R1-b、T2-R1-c\n首选：T2-R1-c")
                    text = (f"表决稿：{k} 对旧锚点的方案\n核心结论：先核实" if n == 0 else
                            f"第 2 轮的新发现。\n表决稿：{k} 的新锚点方案\n{vote}\n立场：不变")
                    job.emit(k, "output", text, title + "（10 秒）")
        job.emit("system", "info", terminal)
        job.turn_prompt = "继续讨论分歧"
        job.emit("user", "user", job.turn_prompt, "辩论")
        job.turns = 3
        return job

    def test_cancelled_continuation_keeps_each_latest_reply_and_earlier_chair(self):
        job = self.cancelled_continuation()
        agenda = Orchestrator._prior_debate_agenda(job)
        self.assertTrue(agenda)
        for context in (agenda.full, agenda.chair_brief):
            self.assertIn("已取消", context)
            self.assertIn("第 2 轮", context)
            self.assertIn("4 条", context)
            self.assertIn("T2-R1-b", context)
            self.assertIn("表决：同意 T2-R1-b、T2-R1-c；首选：T2-R1-c", context)
            self.assertIn("c 对旧锚点的方案", context)
            self.assertIn("b 对旧锚点的方案", context)
            self.assertIn("b 的新锚点方案", context)
            self.assertIn("c 的新锚点方案", context)
            self.assertIn("超时", context)
            self.assertIn("不能算全员同意", context)
            self.assertIn("本地分支还是全部引用", context)
        self.assertIn("一致保留版本锚点", agenda.full)
        self.assertEqual(job.events[agenda.chair_index]["agent"], "a")

    def test_cancelled_new_topic_pending_question_and_empty_round_do_not_bridge(self):
        for job in (self.cancelled_continuation("另起新议题：明年的采购"),
                    self.cancelled_continuation(terminal="待你决定\n• 谁批准？"),
                    self.cancelled_continuation(with_replies=False)):
            self.assertFalse(Orchestrator._prior_debate_agenda(job))


class AdapterInterface(unittest.TestCase):
    """四家走同一套适配器接口：检测 / 启动 / 状态 / 取消 / 续接；设置项由适配器声明。"""
    def test_registry_and_contract(self):
        self.assertEqual([c.key for c in agents.ADAPTERS], ["claude", "codex", "antigravity", "gemini", "deepseek"])
        keys = ["claude", "codex", "antigravity", "deepseek"]          # 老配置（没写 gemini_backend）：照旧走 Antigravity
        cfg = {"agents": {}}
        built = agents.build_agents(cfg)
        self.assertEqual(list(built), keys)
        self.assertEqual(list(agents.build_agents({"gemini_backend": "cli"})), ["claude", "codex", "gemini", "deepseek"])
        for k, a in built.items():
            self.assertIs(a.cfg, cfg["agents"][k])                     # 设置页改了马上生效
            self.assertTrue(a.short and a.label and a.color.startswith("#"))
            self.assertIn(a.CANCEL, ("kill", "abandon"))
            for m in ("find", "models", "default_model", "_ask", "detect", "session_id", "precheck", "running", "check_login"):
                self.assertTrue(callable(getattr(a, m)), (k, m))
            self.assertIsNot(type(a)._ask, agents.Agent._ask, k)        # 每家都实现了“启动”
            d = a.detect([])
            self.assertEqual(set(d), {"installed", "path", "note", "running", "running_note", "auth"})
            st = a.status([])
            self.assertEqual((st["short"], st["cancel"]), (a.short, a.CANCEL))
        self.assertEqual(built["antigravity"].CANCEL, "abandon")
        self.assertEqual(built["antigravity"].MODEL_FIELD, "agentapi_model")
        self.assertEqual(set(built["claude"].SETTINGS), {"allow_bash", "allow_readonly_web"})
        self.assertEqual(set(built["deepseek"].SETTINGS), {"use_desktop_login", "prefer_next"})

    def test_session_id_resume(self):
        a = agents.DeepSeekAgent({})
        store = sessions({"deepseek|deepseek-flash": {"id": "s-1", "name": "n"}})
        self.assertEqual(a.session_id(store, "deepseek-flash@max"), "s-1")   # 换思考强度也是同一个会话
        self.assertIsNone(a.session_id(store, "deepseek-v4-pro"))


class CollabScopes(unittest.TestCase):
    """分工：按文件路径给每家划范围，重叠时提醒。"""
    def test_overlaps(self):
        f = Orchestrator.scope_overlaps
        self.assertEqual(f({"a": ["src/a.py"], "b": ["src/b.py"]}), [])
        self.assertEqual([(a, b) for a, b, _ in f({"a": ["docs/"], "b": ["./docs/readme.md"]})], [("a", "b")])
        self.assertEqual([(a, b) for a, b, _ in f({"a": ["tests/*.py"], "b": ["tests\\test_x.py"]})], [("a", "b")])
        self.assertEqual([(a, b) for a, b, _ in f({"a": ["SRC/A.py"], "b": ["src/a.py"]})], [("a", "b")])
        self.assertEqual(f({"a": [], "b": ["x"]}), [])

    def run_collab(self, plan, write=True):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        before = set(threading.enumerate())
        self.addCleanup(lambda: [t.join(5) for t in set(threading.enumerate()) - before if t is not threading.current_thread()])
        prompts = {}
        ags = {}
        for k in ("a", "b"):
            m = mock.Mock(label=k.upper())
            m.default_model.return_value = "m"
            def ask(prompt, ws, w, timeout, handle, _k=k, **kw):
                if "主持人" in prompt and "拆分" in prompt:
                    return plan
                prompts.setdefault(_k, []).append(prompt)
                return "完成"
            m.ask.side_effect = ask
            ags[k] = m
        eng = Orchestrator(ags, tmp.name, {}, os.path.join(tmp.name, "jobs"))
        job = eng.start("collab", "做个东西", ["a", "b"], [], {"lead": "a", "write": write})
        for _ in range(300):
            if job.state != "running":
                break
            time.sleep(0.02)
        return job, prompts

    def test_scope_in_prompts_and_overlap_notice(self):
        plan = '```json\n{"plan":"x","tasks":[{"agent":"a","task":"写代码","files":["src/"]},' \
               '{"agent":"b","task":"写测试","files":["src/test_x.py","tests/"]}]}\n```'
        job, prompts = self.run_collab(plan)
        self.assertEqual(job.state, "done")
        notices = [e["text"] for e in job.events if e["kind"] == "notice"]
        self.assertEqual(len(notices), 1); self.assertIn("A 和 B 都负责", notices[0])
        a_work = [p for p in prompts["a"] if "你的分工" in p][0]
        self.assertIn("你负责的文件 / 目录：src/", a_work); self.assertIn("B：src/test_x.py、tests/", a_work)
        info = [e["text"] for e in job.events if e["kind"] == "info" and e["text"].startswith("分工：")][0]
        self.assertIn("负责：src/", info)

    def test_no_overlap_no_notice_and_missing_scope(self):
        plan = '```json\n{"tasks":[{"agent":"a","task":"前端","files":["web/"]},{"agent":"b","task":"后端","files":["api/"]}]}\n```'
        job, _ = self.run_collab(plan)
        self.assertFalse([e for e in job.events if e["kind"] == "notice"])
        plan2 = '```json\n{"tasks":[{"agent":"a","task":"前端","files":["web/"]},{"agent":"b","task":"后端"}]}\n```'
        job, _ = self.run_collab(plan2)
        self.assertIn("没写负责范围：B", [e["text"] for e in job.events if e["kind"] == "notice"][0])
        job, _ = self.run_collab(plan2, write=False)
        self.assertFalse([e for e in job.events if e["kind"] == "notice"])   # 只读时不提醒


@unittest.skipUnless(shutil.which("git"), "需要 Git")
class WorktreeSaveGuards(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "来源 仓库"
        self.repo.mkdir()
        self.git(self.repo, "init", "-q", "-b", "source")
        self.git(self.repo, "config", "user.name", "test")
        self.git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "a").write_bytes(b"base\n")
        (self.repo / " 旧稿.txt").write_bytes(b"old name\n")
        self.git(self.repo, "add", "-A")
        self.git(self.repo, "commit", "-qm", "base")
        self.work = self.root / "成员 工作树"
        self.branch = "roundtable/guard/t1/member"
        self.git(self.repo, "worktree", "add", "-q", "-b", self.branch, str(self.work))
        self.eng = Orchestrator({}, tmp.name, {}, str(self.root / "jobs"))
        self.job = Job("collab", "test", ["member"], [], {})
        self.job.board = [{"turn": self.job.turns, "agent": "member"}]
        self.iso = {"wt": {"member": str(self.work)}, "tag": "roundtable/guard/t1",
                    "repo": str(self.repo), "common_dir": str(self.repo / ".git"),
                    "base": self.git(self.repo, "rev-parse", "HEAD").decode().strip()}

    @staticmethod
    def git(directory, *args):
        return subprocess.run(["git", *args], cwd=directory, capture_output=True, check=True).stdout

    def assert_preserved(self, directory=None):
        directory = directory or self.work
        self.iso["wt"]["member"] = str(directory)
        def snapshot():
            return (self.git(directory, "rev-parse", "HEAD"),
                    self.git(directory, "ls-files", "--stage", "-z"),
                    self.git(directory, "status", "--porcelain=v1", "-z", "-uall"))
        before = snapshot()
        kind, note = self.eng._save_worktree(self.job, self.iso, "member", "auto")
        self.assertEqual(kind, "dir", note)
        self.assertEqual(snapshot(), before)
        self.assertEqual(self.job.board[0]["saved_where"], str(directory))
        self.assertEqual(self.job.kept_dirs[-1]["path"], str(directory))

    def test_mixed_edit_preserves_index_and_file(self):
        (self.work / "a").write_bytes(b"staged\n")
        self.git(self.work, "add", "a")
        (self.work / "a").write_bytes(b"later\n")
        self.assert_preserved()

    def test_staged_deletion_and_recreated_file(self):
        self.git(self.work, "rm", "--cached", "a")
        self.assert_preserved()

    def test_unmerged_index_without_operation_marker_is_preserved(self):
        blob = self.git(self.work, "rev-parse", "HEAD:a").strip()
        rows = [b"0 " + b"0" * len(blob) + b"\ta\0"]
        for stage in (b"1", b"2", b"3"):
            rows.append(b"100644 " + blob + b" " + stage + b"\ta\0")
        subprocess.run(["git", "update-index", "-z", "--index-info"], cwd=self.work,
                       input=b"".join(rows), capture_output=True, check=True)
        self.assertIn(b"UU a\0", self.git(self.work, "status", "--porcelain", "-z"))
        self.assert_preserved()

    def test_staged_rename_and_recreated_old_name(self):
        self.git(self.work, "mv", " 旧稿.txt", " 新名.txt")
        (self.work / " 旧稿.txt").write_bytes(b"replacement\n")
        self.assertIn("R   新名.txt\0 旧稿.txt\0".encode(), self.git(self.work, "status", "--porcelain", "-z"))
        self.assert_preserved()

    def test_staged_file_deletion_and_untracked_directory(self):
        self.git(self.work, "rm", "a")
        (self.work / "a").mkdir()
        (self.work / "a" / "child.txt").write_bytes(b"nested\n")
        self.assert_preserved()

    def test_staged_child_deletion_and_untracked_parent_file(self):
        sub = self.work / "folder"
        sub.mkdir()
        (sub / "child.txt").write_bytes(b"nested\n")
        self.git(self.work, "add", "folder/child.txt")
        self.git(self.work, "commit", "-qm", "track child")
        self.git(self.work, "rm", "folder/child.txt")
        sub.write_bytes(b"now a file\n")
        self.assert_preserved()

    def test_different_paths_with_shared_name_prefix_can_be_saved(self):
        (self.work / "a").write_bytes(b"staged change\n")
        self.git(self.work, "add", "a")
        (self.work / "ab").mkdir()
        (self.work / "ab" / "child.txt").write_bytes(b"new file\n")
        kind, note = self.eng._save_worktree(self.job, self.iso, "member", "auto")
        self.assertEqual(kind, "branch", note)
        self.assertEqual(self.git(self.work, "show", "HEAD:ab/child.txt"), b"new file\n")
        self.assertEqual(self.git(self.work, "show", "HEAD:a"), b"staged change\n")

    def stage_deletion_beside_nested_repo(self, deleted_parent):
        tracked_dir = self.work / deleted_parent
        tracked_dir.mkdir()
        (tracked_dir / "x").write_bytes(b"tracked\n")
        self.git(self.work, "add", f"{deleted_parent}/x")
        self.git(self.work, "commit", "-qm", "track child")
        self.git(self.work, "rm", f"{deleted_parent}/x")
        nested = self.work / "subrepo"
        nested.mkdir()
        self.git(nested, "init", "-q")
        self.git(nested, "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                 "commit", "--allow-empty", "-qm", "nested root")
        status = self.git(self.work, "status", "--porcelain=v1", "-z", "-uall")
        self.assertIn(f"D  {deleted_parent}/x\0".encode(), status)
        self.assertIn(b"?? subrepo/\0", status)

    def test_nested_repo_replacing_staged_child_is_preserved_before_add(self):
        self.stage_deletion_beside_nested_repo("subrepo")
        with mock.patch.object(self.eng, "_git", wraps=self.eng._git) as git:
            self.assert_preserved()
        self.assertFalse(any("add" in call.args[0] for call in git.call_args_list))
        self.assertIn("覆盖已有暂存路径", self.job.board[0]["saved_error"])

    def test_nested_repo_and_similarly_named_staged_deletion_do_not_overlap(self):
        self.stage_deletion_beside_nested_repo("subrepo2")
        self.eng._check_auto_stage(str(self.work))

    def test_member_commit_with_unchanged_files_is_delivered_once(self):
        self.git(self.work, "commit", "--allow-empty", "-qm", "member approved the review")
        member = self.git(self.work, "rev-parse", "HEAD").decode().strip()
        kind, note = self.eng._save_worktree(self.job, self.iso, "member", "auto")
        self.assertEqual(kind, "branch", note)
        self.assertEqual(self.job.board[0]["commit"], member)
        self.assertEqual(self.git(self.work, "rev-parse", self.branch).decode().strip(), member)

    def test_member_guard_and_save_use_the_same_physical_object_view(self):
        (self.work / "a").write_bytes(b"staged\n")
        self.git(self.work, "add", "a")
        (self.work / "documentation.txt").write_bytes(b"notes\n")
        with mock.patch("orchestrator.subprocess.run", wraps=subprocess.run) as run:
            kind, note = self.eng._save_worktree(self.job, self.iso, "member", "auto")
        self.assertEqual(kind, "branch", note)
        commands = [call.args[0] for call in run.call_args_list]
        for cmd in commands:
            if any(subcmd in cmd for subcmd in ("status", "add", "commit", "diff", "merge-base")):
                self.assertIn("--no-replace-objects", cmd)
        self.assertEqual(self.git(self.work, "show", "HEAD:documentation.txt"), b"notes\n")

    def test_late_file_after_member_commit_keeps_worktree_for_collection(self):
        (self.work / "a").write_bytes(b"work\n")
        git = self.eng._git
        def with_late_file(args, cwd):
            out = git(args, cwd)
            if "commit" in args:
                (self.work / "report.txt").write_bytes(b"final report\n")
            return out
        with mock.patch.object(self.eng, "_git", side_effect=with_late_file):
            kind, note = self.eng._save_worktree(self.job, self.iso, "member", "auto")
        self.assertEqual(kind, "dir", note)
        self.assertEqual(self.job.kept_dirs[-1]["path"], str(self.work))
        self.assertEqual((self.work / "report.txt").read_bytes(), b"final report\n")

    def test_subdirectory_is_not_its_enclosing_worktree(self):
        child = self.work / "child"
        child.mkdir()
        (child / "file.txt").write_bytes(b"private\n")
        self.assert_preserved(child)

    def test_another_repository_on_the_same_named_branch_is_preserved(self):
        other = self.root / "另一仓库"
        self.git(self.root, "clone", "-q", str(self.repo), str(other))
        self.git(other, "checkout", "-qb", self.branch)
        (other / "a").write_bytes(b"foreign\n")
        self.assert_preserved(other)

    def test_pending_merge_in_linked_worktree_stays_open(self):
        (self.repo / "source.txt").write_bytes(b"source\n")
        self.git(self.repo, "add", "source.txt")
        self.git(self.repo, "commit", "-qm", "source change")
        self.git(self.work, "merge", "--no-ff", "--no-commit", "source")
        merge_head = self.git(self.work, "rev-parse", "MERGE_HEAD")
        self.assert_preserved()
        self.assertEqual(self.git(self.work, "rev-parse", "MERGE_HEAD"), merge_head)


@unittest.skipUnless(shutil.which("git"), "需要 Git")
class CleanupEvidence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        self.repo.mkdir()
        self.work = Path(tmp.name) / "成员 工作树"
        self.eng = Orchestrator({"a": mock.Mock(label="甲")}, tmp.name, {}, str(Path(tmp.name) / "jobs"))
        self.git = self.eng._git
        self.git(["init", "-q"], self.repo)
        self.git(["config", "user.name", "test"], self.repo)
        self.git(["config", "user.email", "test@example.invalid"], self.repo)
        for name in ("清单.txt", "旧稿.txt"):
            (self.repo / name).write_text(name, encoding="utf-8")
        self.git(["add", "."], self.repo)
        self.git(["commit", "-qm", "base"], self.repo)
        self.git(["worktree", "add", "-qb", "roundtable/test/a", str(self.work)], self.repo)
        self.iso = {"tag": "roundtable/test", "repo": str(self.repo), "common_dir": self.eng._git_common_dir(self.repo),
                    "wt": {"a": str(self.work)}}
        self.job = Job("collab", "test", ["a"], [], {})
        self.card = {"turn": self.job.turns, "agent": "a", "state": "done", "saved": "none", "iso": True}
        self.job.board = [self.card]

    def cleanup(self, action=None):
        calls = []
        def git(args, cwd, *rest):
            if "worktree" in args and "remove" in args:
                calls.append(args)
                if action:
                    action()
            return self.git(args, cwd, *rest)
        with mock.patch.object(self.eng, "_git", side_effect=git):
            self.eng._worktrees_cleanup(self.job, self.iso, skip_host=True)
        return calls

    def assert_shared_detail(self, *phrases):
        detail = self.card["cleanup_detail"]
        self.assertIn(detail, self.iso["cleanup_note"])
        for phrase in phrases:
            self.assertIn(phrase, detail)
        self.assertIn(str(self.work), self.iso["cleanup_note"])

    def test_git_refuses_late_untracked_even_with_local_config_hiding_it(self):
        self.git(["config", "status.showUntrackedFiles", "no"], self.repo)
        report = self.work / "复核.md"
        calls = self.cleanup(lambda: report.write_text("late", encoding="utf-8"))
        self.assertTrue(report.is_file(), "迟到的报告被回收")
        self.assertEqual(calls, [["-c", "status.showUntrackedFiles=normal", "worktree", "remove", "--", str(self.work)]])
        self.assert_shared_detail("复核.md", "未跟踪", self.card["cleanup_error"])
        self.assertTrue(self.card["cleanup_error"])
        self.assertFalse(self.iso["cleanup_unverified"])
        self.assertIn(str(self.work), [r["path"] for r in self.job.kept_dirs])

    def test_clean_after_refusal_reports_original_error_and_recheck(self):
        def refuse():
            raise RuntimeError("原始错误首行\n原始错误末行")
        self.assertEqual(len(self.cleanup(refuse)), 1)
        self.assert_shared_detail("原始错误首行\n原始错误末行", "复查时目录干净")
        self.assertFalse(self.iso["cleanup_unverified"])
        self.assertNotIn("占用", self.card["cleanup_detail"])

    def test_tracked_change_after_refusal_is_unverified(self):
        def late_edit():
            (self.work / "清单.txt").write_text("late edit", encoding="utf-8")
        self.assertEqual(len(self.cleanup(late_edit)), 1)
        self.assertTrue(self.work.is_dir())
        self.assert_shared_detail("清单.txt", "修改", "目录待核实", self.card["cleanup_error"])
        self.assertTrue(self.iso["cleanup_unverified"] and self.card["extra_unverified"])

    def test_recheck_identity_after_remove_error(self):
        def switch_branch():
            self.git(["switch", "-c", "other-work"], self.work)
            raise RuntimeError("git remove failed")
        self.assertEqual(len(self.cleanup(switch_branch)), 1)
        self.assert_shared_detail("git remove failed", "other-work", "目录待核实")
        self.assertTrue(self.iso["cleanup_unverified"])
        self.assertTrue(self.work.is_dir())

    def test_staged_deletion_recreated_path_rename_and_ignored_directory(self):
        self.git(["rm", "--cached", "--", "清单.txt"], self.work)
        self.git(["mv", "旧稿.txt", "新稿.txt"], self.work)
        (self.repo / ".git" / "info" / "exclude").write_text("缓存/\n", encoding="utf-8")
        (self.work / "缓存").mkdir()
        (self.work / "缓存" / "隐藏条目").write_bytes(b"x")
        self.assertEqual(self.cleanup(), [])
        self.assert_shared_detail('已暂存删除', '未跟踪文件', "重命名", "旧稿.txt", "新稿.txt", "忽略目录", "缓存/")
        self.assertEqual(self.card["extra_files"].count("清单.txt"), 2)
        self.assertNotIn("隐藏条目", self.card["extra_files"])
        self.assertTrue(self.card["extra_unverified"])

    def test_counts_complete_records_and_classifies_entries_past_display_limit(self):
        binary = self.eng._git_bytes
        def records(args, cwd, *rest):
            if "status" in args:
                return b"?? a\0?? b\0?? c\0?? d\0C  new\0old\0 D gone\0"
            return binary(args, cwd, *rest)
        with mock.patch.object(self.eng, "_git_bytes", side_effect=records):
            self.assertEqual(self.cleanup(), [])
        self.assert_shared_detail("复制", "old", "new", "共 6 条", "目录待核实")
        self.assertNotIn("gone", self.card["extra_files"])
        self.assertTrue(self.iso["cleanup_unverified"])

    def test_host_and_member_cleanup_remain_separate_on_the_same_card(self):
        host = self.work.parent / "主持人 工作树"
        self.git(["worktree", "add", "-qb", "roundtable/test/host", str(host)], self.repo)
        base = self.git(["rev-parse", "HEAD"], self.repo)
        self.iso.update(host=str(host), merged=str(host), last_verified=base, host_started=True,
                        verified_ref="refs/roundtable/test/verified", delivered_ref="refs/roundtable/test/delivered")
        self.git(["update-ref", self.iso["verified_ref"], base, ""], self.repo)
        (self.repo / ".git" / "info" / "exclude").write_text("*.report\n", encoding="utf-8")
        (self.work / "member.report").write_text("member", encoding="utf-8")
        (host / "host.report").write_text("host", encoding="utf-8")
        self.eng._worktrees_cleanup(self.job, self.iso, host_ok=True, lead="a")
        self.assertEqual(self.iso["delivered"], base)
        self.assertEqual(self.card["cleanup_path"], str(self.work))
        self.assert_shared_detail("member.report")
        self.assertEqual(self.card["host_cleanup_path"], str(host))
        self.assertIn("host.report", self.card["host_cleanup_detail"])
        self.assertIn(self.card["host_cleanup_detail"], self.iso["cleanup_note"])
        self.assertNotIn("host.report", self.card["cleanup_detail"])


class IsolationSourceLayouts(unittest.TestCase):
    @unittest.skipUnless(shutil.which("git"), "需要 Git")
    def test_workspace_repository_allowed_and_rejected_layouts_leave_no_git_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = Path(tmp) / "install"
            ws = install / "workspace"
            ws.mkdir(parents=True)
            eng = Orchestrator({"a": mock.Mock(label="a")}, str(ws), {}, str(Path(tmp) / "jobs"), service_root=install)
            git = eng._git
            for repo in (install, ws):
                git(["init", "-q"], repo)
                git(["-c", "user.name=test", "-c", "user.email=test@example.invalid", "commit",
                     "--allow-empty", "-qm", "base"], repo)
            nested = ws / "folder"
            nested.mkdir()
            for rejected in (install, nested):
                with self.subTest(rejected=rejected):
                    before = git(["show-ref"], rejected)
                    with self.assertRaises(ValueError):
                        eng.start("collab", "整理资料", ["a"], [], {"write":True, "isolate":True, "paths":[str(rejected)]})
                    self.assertEqual(git(["show-ref"], rejected), before)
                    self.assertFalse((install / "worktrees").exists())
            job = Job("collab", "整理资料", ["a"], [], {"paths":[str(ws)]}, str(Path(tmp) / "jobs"))
            job.turns = 1
            iso = eng._worktrees_setup(job, ["a"])
            self.assertIsNotNone(iso, job.events)
            self.assertEqual(Path(iso["root"]), install / "worktrees" / job.id / "t1")
            self.assertEqual(git(["rev-parse", "HEAD"], iso["wt"]["a"]), git(["rev-parse", "HEAD"], ws))
            self.assertEqual(git(["status", "--porcelain"], ws), "")

    def test_move_installation_preserves_old_and_registered_worktree_paths(self):
        from tools import move_root
        with tempfile.TemporaryDirectory() as tmp:
            old, new = Path(tmp) / "旧圆桌", Path(tmp) / "新圆桌"
            entries = [old / "worktrees" / ("a" * 32) / "t3" / "codex",
                       old / "custom" / ".roundtable" / "worktrees" / "12345678" / "t1" / "merged"]
            for tree in entries:
                tree.mkdir(parents=True)
                (tree / "保留.txt").write_text("还未交付", encoding="utf8")
            jobs = old / "data" / "jobs"
            jobs.mkdir(parents=True)
            record = jobs / "test.json"
            data = {"kept_dirs":[{"path":str(p)} for p in entries],
                    "board":[{"dirs":[str(entries[-1])]}], "paths":[str(old / "workspace" / "notes.txt")]}
            record.write_text(json.dumps(data), encoding="utf8")
            with (mock.patch.object(move_root, "HERE", str(old)),
                  mock.patch.object(sys, "argv", ["move_root", "--to", str(new)]),
                  mock.patch.object(os.path, "expanduser", return_value=str(Path(tmp) / "empty-profile")),
                  mock.patch.object(move_root, "codex_projects"), mock.patch.object(move_root, "ps", return_value=""),
                  mock.patch.object(move_root, "say")):
                move_root.main()
            saved = json.loads((new / record.relative_to(old)).read_text(encoding="utf8"))
            self.assertEqual(saved["kept_dirs"], data["kept_dirs"])
            self.assertEqual(saved["board"], data["board"])
            self.assertEqual(saved["paths"], [str(new / "workspace" / "notes.txt")])
            for tree in entries:
                self.assertTrue((tree / "保留.txt").is_file())
                self.assertFalse((new / tree.relative_to(old)).exists())


@unittest.skipUnless(shutil.which("git"), "需要 Git")
class VerifiedRoundMerge(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "source"
        self.repo.mkdir()
        seats = {k: mock.Mock(label=k) for k in ("a", "b", "c")}
        self.eng = Orchestrator(seats, tmp.name, {}, str(Path(tmp.name) / "jobs"), service_root=Path(tmp.name) / "test-app")
        self.git = self.eng._git
        self.git(["init", "-q", "-b", "source"], self.repo)
        self.git(["config", "user.name", "test"], self.repo)
        self.git(["config", "user.email", "test@example.invalid"], self.repo)
        self.git(["commit", "--allow-empty", "-qm", "base"], self.repo)
        self.members = ["a", "b", "c"]
        self.job = Job("collab", "test", self.members, [], {"paths": [str(self.repo)]})
        self.job.turns = 14
        self.job.board = [{"turn": self.job.turns, "agent": k, "iso": True, "state": "done"} for k in self.members]
        self.iso = self.eng._worktrees_setup(self.job, self.members)
        self.assertIsNotNone(self.iso, self.job.events)
        for k, d in self.iso["wt"].items():
            (Path(d) / k).write_text(k, encoding="utf-8")

    def merge(self, side_effect=None):
        with mock.patch.object(self.eng, "_git", side_effect=side_effect or self.git):
            return self.eng._worktrees_merge(self.job, self.iso, self.members)

    def final_without_host(self):
        state, message = self.eng._iso_deliver_without_host(self.job, self.iso, dict.fromkeys(self.members, "已回复"))
        self.assertEqual(state, "partial")
        return message

    def test_merge_timeout_after_verified_member_reports_three_separate_results(self):
        calls = []
        def timeout_on_second(args, cwd, **kwargs):
            if "--no-ff" in args:
                calls.append(args[-1])
                if len(calls) == 2:
                    raise subprocess.TimeoutExpired("git merge", 120)
            return self.git(args, cwd, **kwargs)
        self.merge(timeout_on_second)
        a, b, c = self.job.board
        self.assertEqual(len(calls), 2)
        self.assertEqual(a["merged_commit"], self.eng._read_round_ref(self.iso, "verified"))
        self.assertTrue(b["merge_unverified"] and c["merge_pending"])
        final = self.final_without_host()
        self.assertIn("a 已核实合入", final)
        self.assertIn(a["merged_commit"], final)
        self.assertIn("b 合并超时", final)
        self.assertIn("c 尚未尝试合并", final)

    def test_merge_worktree_creation_error_belongs_to_meeting(self):
        def cannot_create(args, cwd, **kwargs):
            if "worktree" in args and "add" in args:
                raise OSError("不能创建目录")
            return self.git(args, cwd, **kwargs)
        self.merge(cannot_create)
        self.assertFalse(self.iso.get("merge_stuck"))
        self.assertTrue(all(c.get("merge_pending") for c in self.job.board))
        self.assertTrue(all("不能创建目录" not in c.get("merge_conflict", "") for c in self.job.board))
        final = self.final_without_host()
        self.assertIn("汇总目录", final)
        self.assertIn("不能创建目录", final)
        self.assertIn(os.path.join(self.iso["root"], "merged"), final)

    def test_final_meeting_check_does_not_blame_first_verified_member(self):
        position = self.eng._merge_position
        def stop_final_check(*args, **kwargs):
            if all(c.get("merged") for c in self.job.board):
                raise RuntimeError("最终汇总核查未完成")
            return position(*args, **kwargs)
        with mock.patch.object(self.eng, "_merge_position", side_effect=stop_final_check):
            self.merge()
        self.assertFalse(self.iso.get("merge_stuck"))
        final = self.final_without_host()
        self.assertIn("最终汇总核查未完成", final)
        for c in self.job.board:
            self.assertIs(c["merged"], True)
            self.assertIn(f"{c['agent']} 已核实合入", final)
            self.assertIn(c["merged_commit"], final)

    def test_full_refs_created_once_and_checked_after_each_member(self):
        ref = f"refs/roundtable/{self.job.id}/t{self.job.turns}/verified"
        self.assertEqual(self.git(["rev-parse", "--verify", ref], self.repo), self.iso["base"])
        self.assertEqual(self.iso["verified_ref"], ref)
        self.assertEqual(self.iso["delivered_ref"], ref.rsplit("/", 1)[0] + "/delivered")
        self.assertIsNone(self.eng._worktrees_setup(self.job, []))  # 即使已有引用正好等于 base
        self.merge()
        last = self.iso["base"]
        for card in self.job.board:
            self.assertIs(card["merged"], True)
            commit = card["merged_commit"]
            self.assertEqual(self.git(["rev-list", "--parents", "-1", commit], self.repo).split(),
                             [commit, last, card["commit"]])
            last = commit
        self.assertEqual(self.eng._read_round_ref(self.iso, "verified"), last)
        self.assertTrue(self.iso["merged_ok"])
        self.assertIsNone(self.eng._worktrees_setup(self.job, []))
        self.assertEqual(self.git(["rev-parse", ref], self.repo), last)

    def test_lost_ref_receipt_reports_actual_ref_and_stops(self):
        target = []
        def lost(args, cwd, **kwargs):
            result = self.git(args, cwd, **kwargs)
            if "update-ref" in args:
                target.append(args[-2])
                raise RuntimeError("回执丢失")
            return result
        self.merge(lost)
        self.assertEqual(len(target), 1)
        self.assertEqual(self.eng._read_round_ref(self.iso, "verified"), target[0])
        self.assertIn(target[0], self.iso["merge_stop_reason"])
        self.assertEqual(self.iso["last_verified"], self.iso["base"])
        self.assertTrue(self.job.board[0]["merge_unverified"])
        self.assertIn("合并命令成功", self.job.board[0]["merge_conflict"])
        self.assertIn("后续核验失败", self.final_without_host())
        self.assertTrue(self.job.board[1]["merge_pending"])
        self.assertFalse(self.iso["merged_ok"])

    def test_merge_result_containing_member_with_wrong_parents_stops(self):
        def fast_forward(args, cwd, **kwargs):
            if "--no-ff" in args:
                return self.git(["reset", "--hard", args[-1]], cwd)
            return self.git(args, cwd, **kwargs)
        self.merge(fast_forward)
        self.assertTrue(self.job.board[0]["merge_unverified"])
        self.assertTrue(self.job.board[1]["merge_pending"])
        self.assertEqual(self.eng._read_round_ref(self.iso, "verified"), self.iso["base"])

    def test_timeout_never_aborts_or_starts_next_member(self):
        operations = []
        def timed_out(args, cwd, **kwargs):
            if "merge" in args:
                operations.append(list(args))
                raise subprocess.TimeoutExpired("merge", 120)
            return self.git(args, cwd, **kwargs)
        self.merge(timed_out)
        self.assertEqual(len(operations), 1)
        self.assertTrue(self.iso["merge_timed_out"])
        self.assertTrue(self.job.board[0]["merge_unverified"])
        self.assertTrue(self.job.board[1]["merge_pending"])
        self.assertEqual(self.eng._read_round_ref(self.iso, "verified"), self.iso["base"])

    def test_only_verified_own_conflict_can_abort_and_continue(self):
        for k in ("a", "b"):
            (Path(self.iso["wt"][k]) / "会议纪要.txt").write_text(k)
        self.merge()
        a, b, c = self.job.board
        self.assertEqual([card["merged"] for card in (a, b, c)], [True, False, True])
        self.assertIn("已确认冲突", b["merge_conflict"])
        self.assertIn("会议纪要.txt", b["merge_conflict"])
        self.assertIn("b 已确认冲突", self.eng._iso_pending_note(self.job))
        self.assertIn("会议纪要.txt", self.eng._iso_pending_note(self.job))
        self.assertEqual(self.eng._read_round_ref(self.iso, "verified"), c["merged_commit"])
        self.assertTrue(self.iso["merged_ok"])

    def test_foreign_merge_head_is_preserved_on_real_conflict(self):
        for k in ("a", "b"):
            (Path(self.iso["wt"][k]) / "conflict").write_text(k)
        def foreign_head(args, cwd, **kwargs):
            try:
                return self.git(args, cwd, **kwargs)
            except RuntimeError:
                if "--no-ff" in args:
                    path = self.git(["rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD"], cwd)
                    Path(path).write_text(self.iso["base"] + "\n", encoding="ascii")
                raise
        self.merge(foreign_head)
        a, b, c = self.job.board
        self.assertTrue(b["merge_unverified"])
        self.assertIn("合并命令报错", b["merge_conflict"])
        self.assertIn("恢复情况未知", self.final_without_host())
        self.assertTrue(c["merge_pending"])
        self.assertEqual(self.git(["rev-parse", "MERGE_HEAD"], self.iso["merged"]), self.iso["base"])
        self.assertIn("conflict", self.git(["diff", "--name-only", "--diff-filter=U"], self.iso["merged"]))
        self.assertEqual(self.eng._read_round_ref(self.iso, "verified"), a["merged_commit"])

    def test_unexpected_summary_head_before_member_marks_it_unattempted(self):
        def advance(args, cwd, **kwargs):
            result = self.git(args, cwd, **kwargs)
            if "update-ref" in args:
                self.git(["commit", "--allow-empty", "-qm", "other writer"], self.iso["merged"])
            return result
        self.merge(advance)
        a, b, c = self.job.board
        self.assertTrue(a["merged"])
        self.assertTrue(b["merge_pending"] and c["merge_pending"])
        self.assertFalse(b["merge_unverified"])
        self.assertEqual(self.eng._read_round_ref(self.iso, "verified"), a["merged_commit"])
        self.assertNotEqual(self.git(["rev-parse", "HEAD"], self.iso["merged"]), a["merged_commit"])

    def test_already_contained_member_uses_the_same_verified_version(self):
        a, b = (self.iso["wt"][k] for k in ("a", "b"))
        self.git(["add", "b"], b)
        self.git(["commit", "-qm", "member b"], b)
        self.git(["merge", "--ff-only", self.git(["rev-parse", "HEAD"], b)], a)
        self.merge()
        first, contained, last = self.job.board
        self.assertTrue(contained["merged"])
        self.assertEqual(first["merged_commit"], contained["merged_commit"])
        self.assertEqual(self.eng._read_round_ref(self.iso, "verified"), last["merged_commit"])

    def test_setup_lost_worktree_receipt_preserves_unconfirmed_and_changed_sites(self):
        self.job.turns += 1
        created = []
        def lose_second(args, cwd):
            result = self.git(args, cwd)
            if "worktree" in args and "add" in args:
                created.append(args[-2])
                if len(created) == 2:
                    self.git(["switch", "-c", "user-branch"], created[0])
                    raise RuntimeError("回执丢失")
            return result
        with mock.patch.object(self.eng, "_git", side_effect=lose_second):
            self.assertIsNone(self.eng._worktrees_setup(self.job, self.members))
        self.assertEqual({r["path"] for r in self.job.kept_dirs}, set(created))
        self.assertTrue(all(Path(d).is_dir() for d in created))


class P2Features(unittest.TestCase):
    """调研文档 P2：额度续跑、看板改派、角色和模板、共享记忆、流水线、git worktree、Codex 常驻服务。"""
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(); self.addCleanup(self._tmp.cleanup)
        before = set(threading.enumerate())
        self.addCleanup(lambda: [t.join(5) for t in set(threading.enumerate()) - before if t is not threading.current_thread()])
        self.ws = self._tmp.name

    def engine(self, behave, keys=("a", "b"), cfg=None):
        calls = []
        ags = {}
        for k in keys:
            m = mock.Mock(label=k.upper())
            m.default_model.return_value = "m"
            m.quota_reset.return_value = None
            def ask(prompt, ws, write, timeout, handle, _k=k, **kw):
                calls.append({"k": _k, "prompt": prompt, "write": write, "dirs": kw.get("extra_dirs")})
                return behave(_k, prompt, kw)
            m.ask.side_effect = ask
            ags[k] = m
        return Orchestrator(ags, self.ws, cfg or {}, os.path.join(self.ws, "jobs"),
                            service_root=os.path.join(self.ws, "test-app")), ags, calls

    def wait(self, job):
        for _ in range(500):
            if job.state != "running":
                return
            time.sleep(0.02)

    # 1. 额度用完：暂停，到点自动接着跑
    def test_quota_pause_and_resume(self):
        n = {"a": 0}
        def behave(k, p, kw):
            n[k] += 1
            if n[k] == 1:
                raise AgentError("You've hit your usage limit")
            return "好了"
        eng, ags, calls = self.engine(behave, keys=("a",), cfg={"quota_grace": 0})
        ags["a"].quota_reset.return_value = time.time() + 0.3
        job = eng.start("direct", "问", ["a"], [], {})
        time.sleep(0.15)
        self.assertEqual(job.summary()["agent_state"]["a"]["state"], "waiting")
        self.wait(job)
        self.assertEqual(job.state, "done"); self.assertEqual(n["a"], 2)
        self.assertTrue(any(e["kind"] == "notice" and "额度用完" in e["text"] for e in job.events))

    def test_quota_reset_parsing(self):
        a = agents.ClaudeAgent({})
        now = time.time()
        self.assertAlmostEqual(a.quota_reset("Rate limit reached, try again in 2 hours", now=now), now + 7200, delta=1)
        self.assertIsNone(a.quota_reset("模型说不行", now=now))
        self.assertIsNone(a.quota_reset("Insufficient balance for this request", now=now))      # 余额不足等不回来
        self.assertIsNone(a.quota_reset("usage limit, try again in 30 hours", now=now))        # 太久不等
        with mock.patch.object(agents.ClaudeAgent, "usage", return_value={"windows": [{"left": 0, "resets": now + 600}]}):
            self.assertEqual(a.quota_reset("Claude AI usage limit reached", now=now), now + 600)
        lt = time.localtime(now)
        morning = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 11, 0, 0, 0, 0, -1))   # 固定在上午 11 点算，不随测试时间变
        t = a.quota_reset("Your limit resets at 3pm", now=morning)
        self.assertTrue(t and 0 < t - morning <= 6 * 3600 and time.localtime(t).tm_hour == 15)

    # 2. 看板：失败的卡片改派，一张卡只能被领一次
    def test_board_and_atomic_reassign(self):
        plan = '```json\n{"tasks":[{"agent":"a","task":"前端","files":["web/"]},{"agent":"b","task":"后端","files":["api/"]}]}\n```'
        state = {"b_fail": True}
        def behave(k, p, kw):
            if "主持人" in p and "拆分" in p:
                return plan
            if k == "b" and "你的分工" in p and state["b_fail"]:
                raise AgentError("挂了")
            return "完成"
        eng, ags, calls = self.engine(behave)
        job = eng.start("collab", "做", ["a", "b"], [], {"lead": "a"})
        self.wait(job)
        board = job.summary()["board"]
        self.assertEqual([(c["agent"], c["state"]) for c in board], [("a", "done"), ("b", "failed")])
        self.assertNotIn("prompt", board[0])                                  # 给网页的看板不带整段指令
        with self.assertRaises(ValueError):
            eng.reassign(job.id, 0, "b")                                       # 完成的卡片不能改派
        state["b_fail"] = False
        gate = threading.Event()
        orig = ags["a"].ask.side_effect
        ags["a"].ask.side_effect = lambda *a, **kw: (gate.wait(3), orig(*a, **kw))[1]
        eng.reassign(job.id, 1, "a")
        with self.assertRaises(ValueError):
            eng.reassign(job.id, 1, "b")                                       # 已经被领走了
        gate.set(); self.wait(job)
        card = job.summary()["board"][1]
        self.assertEqual((card["owner"], card["state"]), ("a", "done"))
        self.assertEqual(job.state, "done")
        self.assertIn("后端", calls[-1]["prompt"])

    def test_last_reassignment_summarizes_all_new_results_once_and_retries_only_summary(self):
        phase = {"task": "initial"}
        summary_attempts = []
        gate = threading.Event()
        entered = threading.Event()

        def behave(k, prompt, opts):
            if prompt.endswith("现在只做规划，不要修改任何文件。"):
                return '{"tasks":[{"agent":"a","task":"界面"},{"agent":"b","task":"数据"},{"agent":"c","task":"文档"}]}'
            if "本次是普通分工补齐后的只读汇总。" in prompt:
                summary_attempts.append(prompt)
                if len(summary_attempts) == 1:
                    raise AgentTimeout("主持人超时")
                entered.set()
                gate.wait(4)
                return "新的完整交付"
            if prompt.endswith("最后给用户一份总结：完成了什么、还有什么问题。"):
                return "原汇总（缺数据与文档）"
            if phase["task"] == "initial":
                if k != "a":
                    raise AgentError("该卡失败")
                return "首轮成功卡的冗长报告不应重发"
            return phase["task"]

        eng, _, calls = self.engine(behave, keys=("a", "b", "c"))
        job = eng.start("collab", "原始长任务不应重发", ["a", "b", "c"], [], {"lead": "a", "write": True})
        self.wait(job)
        self.assertEqual(job.state, "partial")
        phase["task"] = "补齐数据报告"
        eng.reassign(job.id, 1, "b")
        self.wait(job)
        self.assertFalse(job.summary()["summary_pending"])
        self.assertFalse(summary_attempts)
        phase["task"] = "补齐文档报告"
        eng.reassign(job.id, 2, "b")  # 两张卡由同一人交回，结果仍须各自留在正确的卡下。
        self.wait(job)
        self.assertEqual(job.state, "partial")
        self.assertTrue(job.summary()["summary_pending"])
        self.assertEqual([c["state"] for c in job.board], ["done"] * 3)
        self.assertEqual((calls[-1]["k"], calls[-1]["write"]), ("a", False))
        self.assertEqual(len(summary_attempts), 1)
        prompt = summary_attempts[0]
        for text in ("原汇总（缺数据与文档）", "补齐数据报告", "补齐文档报告", "原分工：C；实际交付：B"):
            self.assertIn(text, prompt)
        self.assertNotIn("首轮成功卡的冗长报告不应重发", prompt)
        self.assertNotIn("原始长任务不应重发", prompt)
        eng, _, retry_calls = self.engine(behave, keys=("a", "b", "c"))
        job = eng.jobs[job.id]
        with self.assertRaises(ValueError):
            eng.retry_summary(job.id, job.turns + 1)
        eng.retry_summary(job.id, job.turns)
        self.assertTrue(entered.wait(3))
        try:
            with self.assertRaises(ValueError):
                eng.retry_summary(job.id, job.turns)
        finally:
            gate.set()
        self.wait(job)
        self.assertEqual([(c["k"], c["write"]) for c in retry_calls], [("a", False)])
        self.assertEqual(job.state, "done")
        self.assertFalse(job.summary()["summary_pending"])
        self.assertEqual(summary_attempts[1], prompt)
        self.assertEqual([e["text"] for e in job.events if e.get("card_summary")], ["新的完整交付"])
        with self.assertRaises(ValueError):
            eng.retry_summary(job.id, job.turns)

    def test_reassign_all_failed_then_cancel_summary_keeps_cards_and_original_task(self):
        phase = {"reply": None}
        entered, gate = threading.Event(), threading.Event()
        def behave(k, prompt, opts):
            if prompt.endswith("现在只做规划，不要修改任何文件。"):
                return '{"tasks":[{"agent":"a","task":"校对"},{"agent":"b","task":"复核"}]}'
            if "本次是普通分工补齐后的只读汇总。" in prompt:
                entered.set()
                gate.wait(4)
                return "汇总输出"
            if not phase["reply"]:
                raise AgentError("执行失败")
            return phase["reply"]

        eng, _, calls = self.engine(behave)
        job = eng.start("collab", "这轮原问题", ["a", "b"], [], {"lead": "b"})
        self.wait(job)
        self.assertEqual(job.state, "error")
        phase["reply"] = "校对结果"
        eng.reassign(job.id, 0, "a")
        self.wait(job)
        phase["reply"] = "复核结果"
        eng.reassign(job.id, 1, "a")
        self.assertTrue(entered.wait(3))
        try:
            self.assertEqual((calls[-1]["k"], calls[-1]["write"]), ("b", False))
            for text in ("这轮原问题", "校对结果", "复核结果"):
                self.assertIn(text, calls[-1]["prompt"])
            self.assertNotIn("上一次主持人汇总", calls[-1]["prompt"])
            recovered = Job.load(os.path.join(job.store_dir, job.id + ".json"), job.store_dir)
            self.assertTrue(recovered.summary()["summary_pending"])
            self.assertEqual([c["state"] for c in recovered.board], ["done", "done"])
            job.handle.cancel()
        finally:
            gate.set()
        self.wait(job)
        self.assertEqual(job.state, "cancelled")
        self.assertEqual([c["state"] for c in job.board], ["done", "done"])
        self.assertTrue(job.summary()["summary_pending"])
        eng.retry_summary(job.id, job.turns)
        self.wait(job)
        self.assertEqual(job.state, "done")
        self.assertEqual(len([e for e in job.events if e.get("card_summary")]), 1)

    def test_legacy_completed_reassignment_and_interrupted_delivery(self):
        eng, _, calls = self.engine(lambda *_: "补充结果")
        job = Job("collab", "旧任务", ["a", "b"], [], {"lead": "a"}, eng.store_dir)
        job.turns = 1
        job.emit("user", "user", job.prompt, "分工")
        job.board = [{"id": i, "turn": 1, "agent": k, "owner": "a", "state": "done", "task": k}
                     for i, k in enumerate(job.targets)]
        job.emit("a", "output", "成功卡历史正文", "执行分工 · m（1 秒）")
        job.emit("a", "output", "旧的部分汇总", "汇总整合 · m（1 秒）")
        job.emit("system", "info", "任务卡改派：B 的那份交给 A")
        job.emit("a", "output", "旧版补齐卡的记录", "改派执行 · m（1 秒）")
        job.finish("done", "info", "改派的任务完成了")
        path = Path(job.store_dir) / (job.id + ".json")
        old = json.loads(path.read_text(encoding="utf8"))
        del old["summary_pending"]
        path.write_text(json.dumps(old), encoding="utf8")
        eng.jobs[job.id] = Job.load(path, job.store_dir)
        repaired = eng.retry_summary(job.id, 1)
        self.wait(repaired)
        self.assertEqual(repaired.state, "done")
        self.assertIn("旧版补齐卡的记录", calls[-1]["prompt"])
        self.assertNotIn("成功卡历史正文", calls[-1]["prompt"])

        # 旧写盘顺序：改派发言落盘时，卡片可能仍是 doing。
        old.update(state="running", events=old["events"][:-1])
        old["board"][1]["state"] = "doing"
        path.write_text(json.dumps(old), encoding="utf8")
        recovered = Job.load(path, job.store_dir)
        self.assertTrue(recovered.summary_pending)
        self.assertEqual(recovered.board[1]["state"], "done")

        # 新写盘顺序：交付已记录、进程来不及写最后一条系统提示，也不会再次调用主持人。
        repaired.state = "running"
        self.assertEqual(repaired.events.pop()["agent"], "system")
        repaired.save()
        recovered = Job.load(path, job.store_dir)
        self.assertEqual(recovered.state, "done")
        self.assertFalse(recovered.summary_pending)

    # 3. 角色 + 模板
    def test_roles_in_prompt(self):
        eng, _, calls = self.engine(lambda k, p, kw: "好")
        job = eng.start("direct", "看看代码", ["a", "b"], [], {"roles": {"a": "安全审查"}})
        self.wait(job)
        pa = [c["prompt"] for c in calls if c["k"] == "a"][0]
        pb = [c["prompt"] for c in calls if c["k"] == "b"][0]
        self.assertTrue(pa.startswith("【你在这次协作里的角色：安全审查】")); self.assertNotIn("角色", pb)
        self.assertTrue(any("安全审查" in e["title"] for e in job.events if e["agent"] == "a" and e["kind"] == "output"))

    # 4. 共享记忆
    def test_shared_memory_goes_into_tasks(self):
        eng, _, calls = self.engine(lambda k, p, kw: "好", keys=("a",))
        with open(eng.memory_path(), "w", encoding="utf-8") as f:
            f.write("测试命令：python -B tests\\x.py")
        job = eng.start("direct", "跑测试", ["a"], [], {})
        self.wait(job)
        self.assertIn("【项目共享记忆】", calls[0]["prompt"]); self.assertIn("测试命令", calls[0]["prompt"])
        self.assertIn("【这次的任务】\n跑测试", calls[0]["prompt"])

    # 5. 流水线
    def test_pipeline_hands_over(self):
        def behave(k, p, kw):
            return f"{k} 的成果"
        eng, _, calls = self.engine(behave, keys=("a", "b", "c"))
        job = eng.start("pipeline", "写个工具", ["a", "b", "c"], [], {"lead": "b", "write": True})
        self.wait(job)
        self.assertEqual(job.state, "done")
        self.assertEqual([c["k"] for c in calls], ["b", "a", "c"])                # 第一步是“主持”
        self.assertIn("b 的成果", calls[1]["prompt"]); self.assertIn("a 的成果", calls[2]["prompt"])
        self.assertIn("最终总结", calls[2]["prompt"])
        def fail_mid(k, p, kw):
            if k == "a":
                raise AgentError("坏")
            return "x"
        eng, _, calls = self.engine(fail_mid, keys=("a", "b", "c"))
        job = eng.start("pipeline", "写", ["b", "a", "c"], [], {"lead": "b"})
        self.wait(job)
        self.assertEqual(job.state, "partial"); self.assertEqual([c["k"] for c in calls], ["b", "a"])

    # 6. git worktree 隔离
    def test_git_worktree_isolation_and_merge(self):
        if not shutil.which("git"):
            self.skipTest("没有 git")
        repo = os.path.join(self.ws, "repo")
        os.makedirs(repo)
        g = lambda *a: subprocess.run(["git", *a], cwd=repo, capture_output=True, check=True)
        g("init", "-q"); g("config", "user.email", "t@t"); g("config", "user.name", "t")
        with open(os.path.join(repo, "a.txt"), "w") as f:
            f.write("base\n")
        g("add", "-A"); g("commit", "-qm", "base")
        plan = '```json\n{"tasks":[{"agent":"a","task":"写 x","files":["x.txt"]},{"agent":"b","task":"写 y","files":["y.txt"]}]}\n```'
        def behave(k, p, kw):
            if "主持人" in p and "拆分" in p:
                return plan
            m = re.search(r"独立工作目录（git worktree）：(.+)", p)
            if m and "你的分工" in p:
                d = m.group(1).strip()
                self.assertEqual(kw.get("extra_dirs"), [d])                     # 只放行自己的 worktree
                with open(os.path.join(d, f"{k}.txt"), "w") as f:
                    f.write(k)
            return "完成"
        eng, _, calls = self.engine(behave)
        job = eng.start("collab", "做", ["a", "b"], [], {"lead": "a", "write": True, "isolate": True, "paths": [repo]})
        job._thread.join(90)
        self.assertEqual(job.state, "done", [e["text"] for e in job.events][-3:])
        self.assertTrue(job.events[-1]["text"].startswith("分工与整合已完成"), job.events[-1]["text"])
        branches = subprocess.run(["git", "branch", "--list", "roundtable/*"], cwd=repo, capture_output=True, text=True).stdout
        tag = f"roundtable/{job.id[:8]}/t1"
        self.assertIn(f"{tag}/merged", branches)
        files = subprocess.run(["git", "ls-tree", "--name-only", f"{tag}/merged"], cwd=repo, capture_output=True, text=True).stdout.split()
        merged_a = subprocess.run(["git", "show", f"{tag}/merged:a.txt"], cwd=repo, capture_output=True, text=True).stdout
        self.assertEqual(merged_a, "a")                                       # a 的改动也合进来了
        self.assertIn("b.txt", files); self.assertIn("a.txt", files)
        self.assertFalse(os.path.exists(os.path.join(repo, "b.txt")))          # 用户当前分支没被动
        self.assertEqual(subprocess.run(["git", "worktree", "list"], cwd=repo, capture_output=True, text=True).stdout.count("\n"), 1)
        summary = [c for c in calls if "汇总" in c["prompt"] or "各成员已完成工作" in c["prompt"]][0]
        self.assertIn("已合并到分支", summary["prompt"])

    def test_failed_member_keeps_index_and_reports_only_verified_inclusion(self):
        repo = Path(self.ws, "original")
        repo.mkdir()
        def git(folder, *args):
            return subprocess.check_output(["git", *args], cwd=folder).decode("utf-8").strip()
        git(repo, "init", "-q")
        git(repo, "config", "user.name", "test")
        git(repo, "config", "user.email", "test@example.test")
        git(repo, "commit", "--allow-empty", "-qm", "base")
        plan = json.dumps({"tasks": [{"agent": k, "task": k, "files": [k]} for k in ("a", "b")]})
        eng, _, _ = self.engine(lambda k, p, kw: plan if "拆分" in p else "汇总完成")
        evidence = {}
        def members(job, calls, *, dirs, **kw):
            a, b = Path(dirs["a"][0]), Path(dirs["b"][0])
            Path(a, "a").write_text("accepted", encoding="utf8")
            git(a, "add", "a")
            git(a, "commit", "-qm", "A")
            commit = git(a, "rev-parse", "HEAD")
            git(b, "merge", "--ff-only", commit)
            Path(b, "b").write_text("success", encoding="utf8")
            Path(a, "a").write_text("index only", encoding="utf8")
            git(a, "add", "a")
            Path(a, "a").write_text("working copy", encoding="utf8")
            evidence.update(path=a, commit=commit)
            return {"a": None, "b": "有独立成果"}
        with mock.patch.object(eng, "parallel", side_effect=members):
            job = eng.start("collab", "分工", ["a", "b"], [],
                            {"lead": "b", "write": True, "isolate": True, "paths": [str(repo)]})
            job._thread.join(60)
        self.assertEqual(job.state, "partial", job.events[-1])
        a = evidence["path"]
        self.assertTrue(a.is_dir())
        self.assertEqual(git(a, "show", ":a"), "index only")
        self.assertEqual((a / "a").read_text(encoding="utf8"), "working copy")
        self.assertEqual(git(a, "rev-parse", "HEAD"), evidence["commit"])
        card = next(c for c in job.board if c["agent"] == "a")
        self.assertEqual(card["saved_where"], str(a))
        self.assertEqual(card["observed_commit"], evidence["commit"])
        verified = git(repo, "rev-parse", f"refs/roundtable/{job.id}/t1/verified")
        self.assertEqual(card["included_in"], verified)
        self.assertIn("未安排单独合并", job.events[-1]["text"])
        self.assertIn(verified, job.events[-1]["text"])
        refs = git(repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/roundtable")
        eng.delete(job.id)
        self.assertEqual(git(repo, "for-each-ref", "--format=%(refname) %(objectname)", "refs/roundtable"), refs)
        self.assertTrue(a.is_dir())

    # 7. Codex 常驻服务
    def test_resident_codex_reuse_and_busy_fallback(self):
        made = []

        class FakeRpc:
            def __init__(self, cmd, cwd, handle):
                import queue
                self.p = mock.Mock(); self.p.poll.return_value = None
                self.q = queue.Queue(); self.pending = []; self.handle = handle; self.closed = False
                made.append(self)

            def request(self, method, params, timeout):
                return {}

            def notify(self, *a):
                pass

            def close(self, *, force=False):
                self.closed = True
        with mock.patch.object(agents, "_JsonRpc", FakeRpc), mock.patch.object(agents._ResidentCodex, "_all", {}):
            r1 = agents._ResidentCodex.acquire("codex.exe", self.ws, None)
            self.assertIsNotNone(r1)
            self.assertIsNone(agents._ResidentCodex.acquire("codex.exe", self.ws, None))   # 被占着：调用方临时起一个
            r1.rpc.q.put({"stale": 1})
            r1.release(None, keep=True)
            r2 = agents._ResidentCodex.acquire("codex.exe", self.ws, None)
            self.assertIs(r2.rpc, made[0]); self.assertTrue(r2.rpc.q.empty())             # 复用，残留通知清掉
            r2.release(None, keep=False)                                                   # 出错 / 取消：关掉
            self.assertTrue(made[0].closed)
            r3 = agents._ResidentCodex.acquire("codex.exe", self.ws, None)
            self.assertIsNot(r3.rpc, made[0]); r3.release(None)
        self.assertIn("persistent_app_server", agents.CodexAgent.SETTINGS)


class DshNext(unittest.TestCase):
    """DeepSeek 社区版 DSH NEXT 和官方版合在 DeepSeek 一栏：哪个装了用哪个，都装了用开着的那个。"""

    def make(self, root, exe, cli):
        d = root / exe.replace(".exe", "")
        (d / "resources").mkdir(parents=True)
        (d / exe).write_bytes(b"x"); (d / "resources" / "app.asar").write_bytes(b"x")
        return d

    def test_editions(self):
        root = Path(tempfile.mkdtemp(prefix="dsh-ed-"))
        try:
            off = self.make(root, "DeepSeek Harness.exe", None)
            nxt = self.make(root, "DSH NEXT.exe", None)
            A = agents.DeepSeekAgent
            with mock.patch.object(A, "APP_DIR", str(root / "nope")), mock.patch.object(A, "NEXT_DIR", str(nxt)),                  mock.patch.object(A, "_registry_dirs", staticmethod(lambda name: [])):
                a = A({})
                exe, cli = a._paths()                                   # 只装了 NEXT
                self.assertEqual(exe, str(nxt / "DSH NEXT.exe"))
                self.assertTrue(cli.endswith(os.path.join("app.asar", "lib", "desktop-cli.js")))
                self.assertIn("DSH NEXT", a.note(a.find()))
            with mock.patch.object(A, "APP_DIR", str(off)), mock.patch.object(A, "NEXT_DIR", str(nxt)),                  mock.patch.object(A, "_registry_dirs", staticmethod(lambda name: [])):
                a = A({})
                with mock.patch.object(agents, "window_process_paths", return_value=set()):
                    self.assertEqual(a.find(), str(off / "DeepSeek Harness.exe"))           # 都没开：默认官方版
                    self.assertEqual(A({"prefer_next": True}).find(), str(nxt / "DSH NEXT.exe"))
                nexe = os.path.normcase(str(nxt / "DSH NEXT.exe")).lower()
                with mock.patch.object(agents, "window_process_paths", return_value={nexe}):
                    self.assertEqual(a.find(), str(nxt / "DSH NEXT.exe"))                    # 开着 NEXT：用 NEXT
                    self.assertEqual(a.running([nexe], {nexe}), (True, ""))                  # 开着哪个都算在线
                ok, why = a.running([], set())
                self.assertFalse(ok); self.assertIn("DSH NEXT", why)
        finally:
            shutil.rmtree(root, ignore_errors=True)


class GeminiCli(unittest.TestCase):
    """官方 Gemini CLI 适配器。"""
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(); self.addCleanup(self._tmp.cleanup)
        self.ws = self._tmp.name
        p = mock.patch.object(agents.GeminiCliAgent, "logged_in", staticmethod(lambda: True))
        p.start(); self.addCleanup(p.stop)

    def agent(self):
        a = agents.GeminiCliAgent({"project_dir": os.path.join(self.ws, "proj")})
        a.find = mock.Mock(return_value="gemini.exe")
        return a

    def run_ask(self, store, outs, write=False, model="gemini-2.5-pro", prompt="问"):
        calls = []
        def fake(cmd, text, cwd, timeout, handle, env=None):
            calls.append({"cmd": cmd, "text": text, "cwd": cwd, "env": env})
            o = outs.pop(0)
            if isinstance(o, Exception):
                raise o
            return o, ""
        with mock.patch.object(agents, "_run", side_effect=fake):
            res = self.agent().ask(prompt, self.ws, write, 30, model=model, sessions=store, preamble="开场")
        return res, calls

    OK = '启动提示\n{\n  "session_id": "SID",\n  "response": "答案",\n  "stats": {"models": {"m": {"tokens": {"prompt": 100, "cached": 40}}}}\n}'

    def test_new_session_readonly_then_resume_write(self):
        store = sessions()
        res, calls = self.run_ask(store, [self.OK])
        self.assertEqual(res, "答案")
        c = calls[0]["cmd"]
        self.assertEqual(c[c.index("--approval-mode") + 1], "plan")                   # 只读
        self.assertIn("--session-id", c); self.assertNotIn("--resume", c)
        self.assertEqual(c[c.index("-m") + 1], "gemini-2.5-pro"); self.assertEqual(c[c.index("-o") + 1], "json")
        self.assertIn(self.ws, c[c.index("--include-directories") + 1])
        self.assertEqual(calls[0]["text"], "开场\n\n问")
        self.assertEqual(calls[0]["env"]["NO_BROWSER"], "true")
        self.assertEqual(store.snapshot()["gemini|gemini-2.5-pro"]["id"], "SID")
        res, calls = self.run_ask(store, [self.OK], write=True, prompt="接着")
        c = calls[0]["cmd"]
        self.assertEqual(c[c.index("--resume") + 1], "SID"); self.assertEqual(c[c.index("--approval-mode") + 1], "auto_edit")
        self.assertEqual(calls[0]["text"], "接着")

    def test_auto_model_has_no_flag_and_lost_session_restarts(self):
        store = sessions({"gemini|auto": {"id": "gone", "name": "n"}})
        lost = agents.AgentError("退出码 1" + agents.RAW_MARK + 'Invalid session identifier "gone".')
        res, calls = self.run_ask(store, [lost, self.OK], model="auto")
        self.assertNotIn("-m", calls[1]["cmd"]); self.assertIn("--session-id", calls[1]["cmd"])
        self.assertEqual(res, "答案")

    def test_errors(self):
        err = '{"session_id": "S", "error": {"type": "Error", "message": "quota exceeded"}}'
        with self.assertRaises(AgentError) as cm:
            self.run_ask(sessions(), [err])
        self.assertIn("quota exceeded", str(cm.exception))
        with mock.patch.object(agents.GeminiCliAgent, "logged_in", staticmethod(lambda: False)):
            a = self.agent()
            with self.assertRaises(AgentError) as cm:
                a.ask("问", self.ws, False, 30, sessions=sessions())
            self.assertTrue(str(cm.exception).startswith("Gemini CLI 还没登录"))
            self.assertIs(a.check_login(), False)
        self.assertEqual(agents.GeminiCliAgent({}).running([]), (True, ""))            # 不需要桌面应用


# 这两项要用 ServerFeatures 里启动的服务模块
ServerFeatures.test_use_window_rules = DesktopWindow.test_use_window_rules
ServerFeatures.test_settings_accept_window = DesktopWindow.test_settings_accept_window
del DesktopWindow.test_use_window_rules, DesktopWindow.test_settings_accept_window

@unittest.skipUnless(os.name == "nt", "Windows PowerShell and Windows locks")
class UpdateScript(unittest.TestCase):
    """在临时安装根运行正式更新器。包里的 install.ps1 只操作临时夹具。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="roundtable-update-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base / "圆桌 临时安装"
        self.root.mkdir()
        self.bundle = self.base / "new.zip"
        self.trace = self.base / "installer-entered"
        self.release = self.base / "release"
        self.command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-File", str(self.root / "update.ps1"), "-Zip", str(self.bundle), "-Yes", "-NoRestart"]
        self.env = dict(os.environ, ROUNDTABLE_TEST_INSTALL_TRACE=str(self.trace),
                        ROUNDTABLE_TEST_INSTALL_RELEASE=str(self.release))
        config = {"workspace": "自定义共享目录", "agents": {"claude": {"project_dir": str(self.root / "个人项目")}}}
        self.personal = {"config.json": json.dumps(config), "data/jobs/example.json": "{}", "workspace/note.txt": "user note",
                         "worktrees/kept/result.txt": "kept work", "三方会谈codex/local.txt": "old project",
                         "自定义共享目录/memo.txt": "saved workspace", "个人项目/memo.txt": "saved project",
                         "untracked.txt": "user file"}
        self.old = {"VERSION.json": '{"version":"2.0.0"}', "server.py": "# old server",
                    "agents.py": "# old agents", "static/app.js": "// old", "retired.txt": "restore me",
                    "host/RoundtableHost.cs": "// installed host source", "tools/open_app.cs": "// launcher",
                    "install.ps1": "exit 0"}
        self.new = {**self.old, "VERSION.json": '{"version":"2.0.1"}', "server.py": "# new server",
                    "agents.py": "# new agents", "static/app.js": "// new", "new.txt": "new file"}
        del self.new["retired.txt"]
        self.old_manifest = "\n".join([*self.old, "workspace/note.txt", "worktrees/kept/result.txt", "个人项目/memo.txt"])
        self.put("MANIFEST.txt", self.old_manifest)
        for rel, val in {**self.old, **self.personal}.items():
            self.put(rel, val)
        shutil.copyfile(ROOT / "update.ps1", self.root / "update.ps1")

    def put(self, rel, value):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(value, encoding="utf-8")

    def pack(self, installer="exit 0", *, entries=None, manifest=True):
        body = ("param([switch]$Yes, [string]$Agents, [switch]$NoShortcut, [switch]$SkipPoppler)\n"
                "$ErrorActionPreference = 'Stop'\n"
                "[IO.File]::WriteAllText($env:ROUNDTABLE_TEST_INSTALL_TRACE, 'entered')\n" + installer)
        self.new["install.ps1"] = "\ufeff" + body
        self.write_bundle(entries, manifest)

    def write_bundle(self, entries=None, manifest=True):
        with zipfile.ZipFile(self.bundle, "w") as z:
            for rel, value in self.new.items():
                z.writestr("package/" + rel, value)
            if manifest:
                z.writestr("package/MANIFEST.txt", "\n".join(self.new if entries is None else entries))

    def run_update(self):
        return subprocess.run(self.command, cwd=self.base, env=self.env, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW, timeout=45)

    def assert_contents(self, expected):
        for rel, val in expected.items():
            with self.subTest(file=rel):
                self.assertEqual((self.root / rel).read_text(encoding="utf-8"), val)

    def assert_refused_before_install(self, result):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertFalse(self.trace.exists())
        self.assertFalse(list(self.root.glob("backups/*.zip")))
        self.assert_contents({**self.old, **self.personal, "MANIFEST.txt": self.old_manifest})

    def test_remote_updates_refused_with_configured_repo(self):
        self.put("VERSION.json", '{"version":"2.0.0", "repo":"example/local-test"}')
        wrapper = self.base / "offline.ps1"
        wrapper.write_text("""
param($Script)
function Invoke-RestMethod { throw 'unexpected network request' }
function Invoke-WebRequest { throw 'unexpected download' }
& $Script -CheckOnly
exit $LASTEXITCODE
""", encoding="utf-8-sig")
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                 "-File", str(wrapper), str(self.root / "update.ps1")], env=self.env,
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("在线更新尚未启用", result.stdout)
        self.assertFalse(self.trace.exists())

    def test_missing_lock_installs_offline_zip_and_preserves_data(self):
        (self.root / ".git").mkdir()  # 运行目录也用于源码开发，替换前应保留工作区的实际版本。
        self.new["config.json"] = '{"from":"package"}'
        self.new["自定义共享目录/memo.txt"] = "package sample"
        self.pack()
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.trace.is_file())
        self.assert_contents({**self.personal, "server.py": "# new server", "static/app.js": "// new",
                              "VERSION.json": self.new["VERSION.json"], "new.txt": "new file"})
        self.assertFalse((self.root / "retired.txt").exists())
        backups = list(self.root.glob("backups/*.zip"))
        self.assertEqual(len(backups), 1)
        with zipfile.ZipFile(backups[0]) as z:
            names = {x.replace("\\", "/"): x for x in z.namelist()}
            self.assertEqual(z.read(names["data/jobs/example.json"]), b"{}")
            self.assertEqual(z.read(names["VERSION.json"]).decode(), self.old["VERSION.json"])
            self.assertEqual(z.read(names["program-before/server.py"]).decode(), self.old["server.py"])
            self.assertNotIn("data/jobs.lock", names)
            self.assertNotIn("worktrees/kept/result.txt", names)

    def test_existing_service_byte_lock_blocks_update(self):
        import msvcrt
        self.pack()
        with (self.root / "data/jobs.lock").open("w+b") as f:
            f.write(b"1")
            f.flush()
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            try:
                self.assert_refused_before_install(self.run_update())
            finally:
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)

    def test_unopenable_lock_blocks_update(self):
        import win32file
        self.pack()
        path = self.root / "data/jobs.lock"
        path.write_bytes(b"1")
        # FileShare.None 使打开文件本身失败，与已取得句柄后首字节被锁的路径不同。
        handle = win32file.CreateFile(str(path), win32file.GENERIC_READ, 0, None, win32file.OPEN_EXISTING, 0, None)
        try:
            self.assert_refused_before_install(self.run_update())
        finally:
            handle.Close()

    def test_missing_or_duplicate_file_in_manifest_is_rejected(self):
        for extra in ("manual.txt", "server.py"):
            with self.subTest(extra=extra):
                self.pack(entries=[*self.new, extra])
                self.assert_refused_before_install(self.run_update())

    def test_duplicate_in_installed_manifest_is_rejected(self):
        self.old_manifest += "\nretired.txt"
        self.put("MANIFEST.txt", self.old_manifest)
        self.pack()
        self.assert_refused_before_install(self.run_update())

    def test_new_package_path_cannot_take_ownership_of_existing_user_file(self):
        self.new["LICENSE"] = "new project license"
        self.pack()
        self.command.append("-Force")
        for user_text in ("my own license", self.new["LICENSE"]):
            with self.subTest(user_text=user_text):
                self.put("LICENSE", user_text)
                result = self.run_update()
                self.assert_refused_before_install(result)
                self.assertIn("LICENSE", result.stdout)
                self.assert_contents({"LICENSE": user_text})
        (self.root / "LICENSE").rename(self.root / "my-license.txt")
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_contents({"LICENSE": self.new["LICENSE"], "my-license.txt": user_text})

    def test_source_install_uses_its_own_public_file_list(self):
        (self.root / "MANIFEST.txt").unlink()
        self.put("PUBLIC_FILES.txt", "\n".join([*self.old, "PUBLIC_FILES.txt"]))
        self.new["PUBLIC_FILES.txt"] = "\n".join([*self.new, "PUBLIC_FILES.txt"])
        self.pack()
        self.put("new.txt", "source user file")
        result = self.run_update()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("new.txt", result.stdout)
        self.assertFalse(self.trace.exists())
        self.assert_contents({**self.old, **self.personal, "new.txt": "source user file"})
        (self.root / "new.txt").rename(self.root / "mine.txt")
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_contents({**self.new, **self.personal, "mine.txt": "source user file"})

    def test_legacy_host_upgrade_preserves_name_the_old_version_never_built(self):
        self.old_manifest = self.old_manifest.replace("host/RoundtableHost.cs", "host/SanfangHost.cs")
        self.put("MANIFEST.txt", self.old_manifest)
        (self.root / "host/RoundtableHost.cs").rename(self.root / "host/SanfangHost.cs")
        self.put("app/三方会谈.exe", "old generated host")
        self.put("app/圆桌.exe", "user program")
        self.pack("[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'app/圆桌.exe'), 'new host')")
        result = self.run_update()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("app/圆桌.exe", result.stdout)
        self.assertFalse(self.trace.exists())
        self.assert_contents({"VERSION.json": self.old["VERSION.json"], "app/圆桌.exe": "user program"})
        (self.root / "app/圆桌.exe").rename(self.root / "app/mine.exe")
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_contents({"app/圆桌.exe": "new host", "app/mine.exe": "user program"})
        self.assertFalse((self.root / "app/三方会谈.exe").exists())

    def test_legacy_package_without_manifest_generates_one(self):
        self.pack(manifest=False)
        result = self.run_update()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        manifest = (self.root / "MANIFEST.txt").read_text(encoding="utf-8-sig").replace("\\", "/").splitlines()
        for rel in self.new:
            self.assertIn(rel, manifest)
        self.assert_contents(self.personal)

    def test_installer_failure_restores_program_and_generated_host(self):
        self.put("app/圆桌.exe", "old host")
        self.put("tools/open_app.exe", "old launcher")
        self.pack("""[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'app/圆桌.exe'), 'new host')
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'app/WebView2Loader.dll'), 'new loader')
[IO.File]::WriteAllText((Join-Path $PSScriptRoot 'tools/open_app.exe'), 'new launcher')
exit 7""")
        result = self.run_update()
        self.assertTrue(self.trace.exists(), result.stdout + result.stderr)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assert_contents({**self.old, **self.personal, "MANIFEST.txt": self.old_manifest,
                              "app/圆桌.exe": "old host", "tools/open_app.exe": "old launcher"})
        self.assertFalse((self.root / "new.txt").exists())
        self.assertFalse((self.root / "app/WebView2Loader.dll").exists())

    def test_requested_restart_failure_keeps_committed_version(self):
        self.put("app/圆桌.exe", "fixture only")
        self.pack()
        # 仅在本次 PowerShell 进程内模拟启动请求失败，不运行 Explorer 或任何宿主。
        wrapper = self.base / "restart-test.ps1"
        wrapper.write_text("""param($Script, $Package)
function Start-Process { throw 'fixture-launch-failed' }
& $Script -Zip $Package -Yes
exit $LASTEXITCODE
""", encoding="utf-8-sig")
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                 "-File", str(wrapper), str(self.root / "update.ps1"), str(self.bundle)],
                                env=self.env, cwd=self.base, capture_output=True, text=True, encoding="utf-8",
                                errors="replace", creationflags=subprocess.CREATE_NO_WINDOW, timeout=45)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("fixture-launch-failed", result.stdout)
        self.assert_contents({"VERSION.json": self.new["VERSION.json"], "server.py": self.new["server.py"]})

    def test_real_installer_host_build_fallback_only_for_fresh_install(self):
        windows = Path(os.environ["WINDIR"])
        csc = windows / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
        if not csc.is_file():
            self.skipTest("没有 .NET Framework 编译器")
        # Python 仅应答版本探测与依赖安装步骤。PATH 中无 winget、npm 或真实 Python。
        bin_dir = self.base / "bin"
        bin_dir.mkdir()
        stub = self.base / "PythonStub.cs"
        stub.write_text("""class PythonStub {
    static int Main(string[] args) {
        if (args.Length == 2 && args[0] == "-c" && args[1].Contains("sys.version_info")) {
            System.Console.WriteLine("314");
            return 0;
        }
        if (args.Length > 2 && args[0] == "-m" && args[1] == "pip" && args[2] == "install") return 0;
        return 9;
    }
}""", encoding="ascii")
        subprocess.run([str(csc), "/nologo", "/out:" + str(bin_dir / "python.exe"), str(stub)], check=True,
                       capture_output=True, timeout=30)
        psdir = windows / "System32/WindowsPowerShell/v1.0"
        profile = self.base / "fixture-user"
        profile.mkdir()
        self.env.update(PATH=os.pathsep.join(map(str, (bin_dir, psdir, windows / "System32"))),
                        USERPROFILE=str(profile), LOCALAPPDATA=str(profile), APPDATA=str(profile),
                        PIP_NO_INDEX="1")
        self.new["install.ps1"] = (ROOT / "install.ps1").read_bytes()
        self.new["tools/install_paths.ps1"] = (ROOT / "tools/install_paths.ps1").read_bytes()
        self.new["host/build.ps1"] = ("param([string]$Python)\n"
                                      "[IO.File]::WriteAllText($env:ROUNDTABLE_TEST_INSTALL_TRACE, 'build')\n"
                                      "throw 'fixture-build-failed'\n")
        self.new["requirements.txt"] = ""
        self.write_bundle()
        fresh = self.base / "first install"
        with zipfile.ZipFile(self.bundle) as z:
            z.extractall(fresh)
        script = fresh / "package/install.ps1"
        result = subprocess.run([str(psdir / "powershell.exe"), "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
                                 "Bypass", "-File", str(script), "-Agents", "none", "-Yes", "-NoShortcut",
                                 "-SkipPoppler"], cwd=script.parent, env=self.env, text=True, encoding="utf-8",
                                errors="replace", capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
                                timeout=45)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.trace.read_text(), "build")
        self.assertIn("fixture-build-failed", result.stdout + result.stderr)
        self.trace.unlink()
        self.put("app/圆桌.exe", "previous native host")
        result = self.run_update()
        self.assertEqual(self.trace.read_text(), "build", result.stdout + result.stderr)
        self.assertIn("fixture-build-failed", result.stdout + result.stderr)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assert_contents({**self.old, "MANIFEST.txt": self.old_manifest, "app/圆桌.exe": "previous native host"})
        self.assertFalse((self.root / "host/build.ps1").exists())

    def test_updater_holds_same_service_lock_through_install(self):
        import msvcrt
        self.pack("""$limit = (Get-Date).AddSeconds(25)
while (!(Test-Path -LiteralPath $env:ROUNDTABLE_TEST_INSTALL_RELEASE)) {
    if ((Get-Date) -ge $limit) { exit 8 }
    Start-Sleep -Milliseconds 75
}
exit 0""")
        process = subprocess.Popen(self.command, cwd=self.base, env=self.env, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                   creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            deadline = time.monotonic() + 15
            while not self.trace.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertTrue(self.trace.exists(), "更新器未进入临时安装脚本")
            with (self.root / "data/jobs.lock").open("r+b") as f:
                with self.assertRaises(OSError):
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            other = subprocess.run(self.command, cwd=self.base, env=self.env, capture_output=True,
                                   text=True, encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW, timeout=10)
            self.assertNotEqual(other.returncode, 0, other.stdout)
        finally:
            self.release.touch()
            stdout, stderr = process.communicate(timeout=30)
        self.assertEqual(process.returncode, 0, stdout + stderr)
        self.assertEqual(len(list(self.root.glob("backups/*.zip"))), 1)


@unittest.skipUnless(os.name == "nt", "Windows only")
class SetupGui(unittest.TestCase):
    """图形安装界面：后台跑安装脚本（不弹命令行），读进度行、登录待办；脚本问问题也不会卡住；缺的智能体直接跳过。"""

    def test_uninstall_only_owned_files_and_selected_app_data(self):
        for wipe in (False, True):
            with self.subTest(wipe=wipe), tempfile.TemporaryDirectory(prefix="roundtable-uninstall-") as temp:
                base = Path(temp)
                install = base / "install"
                (install / "tools").mkdir(parents=True)
                shutil.copy(ROOT / "uninstall.ps1", install)
                shutil.copy(ROOT / "tools/install_paths.ps1", install / "tools")
                known = ["server.py", "agents.py", "host/RoundtableHost.cs", "tools/install_paths.ps1", "PUBLIC_FILES.txt", "uninstall.ps1"]
                for name in ["server.py", "agents.py", "host/RoundtableHost.cs", "config.json", "tools/mine.txt", "app/圆桌.exe",
                             "workspace/__pycache__/project.pyc", "data/jobs/" + "1" * 32 + ".json"]:
                    file = install / name
                    file.parent.mkdir(parents=True, exist_ok=True)
                    file.write_text("{}", encoding="utf-8")
                (install / "PUBLIC_FILES.txt").write_text("\n".join(known), encoding="utf-8")
                # 一种安装来自源码，另一种带包内清单。无关文件即使被旧清单列到也保留。
                if wipe:
                    (install / "MANIFEST.txt").write_text("\n".join(known + ["tools/mine.txt"]), encoding="utf-8")
                wrapper = base / "run.ps1"
                wrapper.write_text("""
param($Script,[switch]$Wipe)
$ErrorActionPreference = 'Stop'
. $Script -Quiet -DeleteData:$Wipe
function Remove-InstallIntegration {}
$foreign = [pscustomobject]@{ TargetPath = (Join-Path ($Root + '-other') 'app/圆桌.exe') }
if ((Test-InstallShortcut $foreign $Root) -or (Test-InstallShortcut ([pscustomobject]@{TargetPath=''}) $Root)) { exit 2 }
$mine = [pscustomobject]@{ TargetPath = (Join-Path $Root 'app/圆桌.exe') }
if (-not (Test-InstallShortcut $mine $Root)) { exit 3 }
Invoke-Uninstall
""", encoding="utf-8-sig")
                command = ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
                           str(wrapper), str(install / "uninstall.ps1")]
                result = subprocess.run(command + (["-Wipe"] if wipe else []), capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertFalse((install / "server.py").exists())
                self.assertFalse((install / "app/圆桌.exe").exists())
                self.assertTrue((install / "tools/mine.txt").is_file())
                self.assertTrue((install / "workspace/__pycache__/project.pyc").is_file())
                self.assertEqual((install / "config.json").exists(), not wipe)
                self.assertEqual((install / "data/jobs" / ("1" * 32 + ".json")).exists(), not wipe)

    def run_gui(self, mode, script_name, body, extra=()):
        d = Path(tempfile.mkdtemp(prefix="roundtable-gui-"))
        try:
            shutil.copy(ROOT / "setup_gui.ps1", d / "setup_gui.ps1")
            (d / script_name).write_text(body, encoding="utf-8-sig")
            res = d / "result.json"
            child = subprocess.run(["powershell", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-File", str(d / "setup_gui.ps1"),
                                    "-Mode", mode, "-Auto", "-CloseWhenDone", "-Lang", "zh", "-ResultFile", str(res), *extra],
                                   timeout=120, check=False, creationflags=0x08000000)
            result = json.loads(res.read_text(encoding="utf-8"))
            if "-InstallRoot" in extra:
                self.assertEqual(child.returncode, result["exit"])
            return result
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_install_progress_and_todos(self):
        body = (
            "param([string]$Agents='none',[switch]$Yes,[switch]$NoShortcut)\n"
            "[Console]::OutputEncoding=[Text.Encoding]::UTF8\n"
            "if (-not $Yes) { Write-Host 'no -Yes'; exit 3 }\n"
            "if ($Agents -ne 'none') { Write-Host 'agents should be none'; exit 4 }\n"
            "Write-Host '##NOTE|系统|正常|Windows 10.0'\n"
            "cmd /c 'echo 警告写到 stderr 1>&2'\n"
            "$x = Read-Host '要装吗'\n"
            "Write-Host '##NOTE|Claude Code|已装|需要你登录'\n"
            "Write-Host '##TODO|claude|Claude Code|在终端运行 claude 登录'\n"
            "Write-Host '##NOTE|DeepSeek（DeepSeek Harness）|跳过|没装'\n"
            "Write-Host '[装] 中文日志行'\n"
            "exit 0\n")
        r = self.run_gui("install", "install.ps1", body)
        self.assertEqual(r["exit"], 0, r["log"])
        self.assertEqual([n["key"] for n in r["notes"]], ["系统", "Claude Code", "DeepSeek（DeepSeek Harness）"])
        self.assertEqual(r["notes"][2]["state"], "跳过")
        self.assertEqual(r["todos"], ["claude"])
        self.assertIn("在终端运行 claude 登录", r["todo_text"])
        self.assertIn("中文日志行", r["log"])
        self.assertIn("警告写到 stderr", r["log"])

    def test_update_failure_shown(self):
        body = ("param([string]$Zip='',[switch]$Yes)\n[Console]::OutputEncoding=[Text.Encoding]::UTF8\n"
                "Write-Host '[当前] 版本 1.0.0'\nWrite-Host ('[X] 找不到安装包：' + $Zip)\nexit 1\n")
        zipf = Path(tempfile.mkdtemp()) / "新版.zip"
        zipf.write_bytes(b"PK")
        r = self.run_gui("update", "update.ps1", body, ["-Zip", str(zipf)])
        self.assertEqual(r["exit"], 1)
        self.assertEqual(r["notes"][0]["state"], "失败")
        self.assertIn("新版.zip", r["notes"][0]["detail"])

    def test_staged_update_runs_bundled_script_and_returns_its_status(self):
        with tempfile.TemporaryDirectory(prefix="已安装 圆桌 ") as temp:
            target = Path(temp)
            (target / "update.ps1").write_text("exit 12", encoding="utf-8-sig")
            zip_path = target / "测试.zip"
            zip_path.touch()
            body = ("param([string]$Zip,[switch]$Yes,[string]$InstallRoot)\n"
                    "if (!$Yes -or !(Test-Path -LiteralPath $Zip)) {exit 13}\n"
                    "if ((Get-Item -LiteralPath $InstallRoot).FullName -ne (Get-Location).Path) {exit 14}\n"
                    "exit 7\n")
            result = self.run_gui("update", "update.ps1", body, ["-InstallRoot", str(target), "-Zip", str(zip_path)])
            self.assertEqual(result["exit"], 7)
            self.assertEqual((target / "update.ps1").read_text(encoding="utf-8-sig"), "exit 12")

    def test_setup_exe_builds(self):
        """单个 .exe 安装程序：把安装包嵌进去编译得出来。"""
        csc = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Microsoft.NET" / "Framework64" / "v4.0.30319" / "csc.exe"
        if not csc.exists():
            self.skipTest("没有 .NET Framework 编译器")
        d = Path(tempfile.mkdtemp(prefix="roundtable-setup-"))
        try:
            import zipfile
            with zipfile.ZipFile(d / "p.zip", "w") as z:
                z.writestr("圆桌/VERSION.json", '{"version": "9.9.9"}')
            r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(ROOT / "tools" / "build_setup.ps1"),
                                "-Zip", str(d / "p.zip"), "-Out", str(d / "s.exe")], capture_output=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stdout.decode("gbk", "replace") + r.stderr.decode("gbk", "replace"))
            self.assertGreater((d / "s.exe").stat().st_size, 10000)
            checker = d / "check.ps1"
            checker.write_text("""
$ErrorActionPreference = 'Stop'
$type = [Reflection.Assembly]::LoadFile($args[0]).GetType('RoundtableSetup')
$check = $type.GetMethod('CheckNewDirectory', [Reflection.BindingFlags]'NonPublic,Static')
$check.Invoke($null, @($args[1]))
try { $check.Invoke($null, @($args[2])) } catch { exit 0 }
exit 1
""", encoding="utf-8-sig")
            empty = d / "empty"
            empty.mkdir()
            check = subprocess.run(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                                    str(checker), str(d / "s.exe"), str(empty), str(d)], capture_output=True, timeout=30)
            self.assertEqual(check.returncode, 0, check.stderr)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_no_smart_quotes_in_expandable_strings(self):
        """PowerShell 把中文引号“”当成双引号：写在 "..." 里会把字符串提前截断（卸载提示曾被截成“选”）。"""
        files = [str(p) for p in list(ROOT.glob("*.ps1")) + list((ROOT / "tools").glob("*.ps1")) + list((ROOT / "host").glob("*.ps1"))]
        script = ("$bad = @(); foreach ($f in $args) { $tok = $null; $e = $null; "
                  "[void][System.Management.Automation.Language.Parser]::ParseFile($f, [ref]$tok, [ref]$e); "
                  "foreach ($t in $tok) { if ($t.Kind -eq 'StringExpandable' -and $t.Text.Length -gt 2 -and "
                  "$t.Text -match '[\u201C\u201D]') { $bad += ($f + ':' + $t.Extent.StartLineNumber) } } }; $bad")
        d = Path(tempfile.mkdtemp(prefix="roundtable-q-"))
        try:
            (d / "scan.ps1").write_text(script, encoding="utf-8-sig")
            r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(d / "scan.ps1"), *files],
                               capture_output=True, timeout=120)
        finally:
            shutil.rmtree(d, ignore_errors=True)
        self.assertEqual(r.returncode, 0, r.stderr.decode("gbk", "replace"))
        self.assertEqual(r.stdout.decode("gbk", "replace").strip(), "")

    def test_install_only_agents(self):
        s = (ROOT / "install.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("[switch]$OnlyAgents", s)
        self.assertIn("if ($OnlyAgents -and -not ($want -contains $a.Key)) { continue }", s)
        u = (ROOT / "uninstall.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("Roundtable", u); self.assertIn("server.py", u)
        self.assertIn("SanfangHuitan", u); self.assertIn("app/三方会谈.exe", u.replace("\\", "/"))
        up = (ROOT / "update.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("'三方会谈codex/'", up); self.assertIn("app\\三方会谈.exe", up)  # 旧文件夹受保护、旧窗口会被关掉
        ins = (ROOT / "install.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("Migrate-OldName", ins); self.assertIn("SanfangHuitan", ins)

    def test_installer_skips_missing_agents_by_default(self):
        s = (ROOT / "install.ps1").read_text(encoding="utf-8-sig")
        self.assertIn("[string]$Agents = 'none'", s)
        self.assertIn("($Agents -eq 'ask' -or $want -contains $a.Key)", s)
        bat = (ROOT / "安装.bat").read_text(encoding="utf-8")
        self.assertIn("setup_gui.ps1", bat)


class PostCommitRecovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "source"
        self.repo.mkdir()
        self.eng = Orchestrator({k: mock.Mock(label=k) for k in ("a", "b")}, tmp.name, {}, str(Path(tmp.name) / "jobs"),
                                service_root=Path(tmp.name) / "test-app")
        self.git = self.eng._git
        self.git(["init", "-q", "-b", "source"], self.repo)
        self.git(["config", "user.name", "test"], self.repo)
        self.git(["config", "user.email", "test@example.invalid"], self.repo)
        self.git(["commit", "--allow-empty", "-qm", "base"], self.repo)
        self.job = Job("collab", "test", ["a", "b"], [], {"paths": [str(self.repo)]})
        self.job.turns = 15
        self.job.board = [{"turn": 15, "agent": k, "iso": True} for k in ("a", "b")]
        self.iso = self.eng._worktrees_setup(self.job, ["a", "b"])
        self.base = self.iso["base"]

    def member(self, key):
        path = Path(self.iso["wt"][key])
        (path / key).write_text("work", encoding="utf-8")
        return path

    def host(self):
        work = str(Path(self.iso["root"]) / "merged")
        self.git(["worktree", "add", "-qb", self.iso["tag"] + "/merged", work, self.base], self.repo)
        self.iso.update(merged=work, merged_ok=True)
        self.eng._worktrees_host(self.job, self.iso, "")
        self.iso["host_started"] = True
        (Path(work) / "report").write_text("work", encoding="utf-8")
        return work

    def test_member_captured_hash_and_actual_recovery_branch_survive_drift(self):
        work = self.member("a")
        expected = "refs/heads/" + self.iso["tag"] + "/a"
        def drift(args, cwd):
            if "rev-parse" in args and args[-1] == expected:
                candidate = self.git(["rev-parse", expected], self.repo)
                self.git(["branch", "rescue", candidate], self.repo)
                self.git(["update-ref", expected, self.base, candidate], self.repo)
            return self.git(args, cwd)
        with mock.patch.object(self.eng, "_git", side_effect=drift):
            kind, note = self.eng._save_worktree(self.job, self.iso, "a", "member")
        self.assertEqual(kind, "dir")
        candidate = self.git(["rev-parse", "rescue"], self.repo)
        card = self.job.board[0]
        self.assertTrue(card["commit_succeeded"])
        self.assertEqual(card["commit"], candidate)
        self.assertEqual(card["branch"], "rescue")
        self.assertEqual(card["saved_where"], str(work))
        self.assertNotIn("a", self.iso["wt"])
        for token in (candidate, "rescue", "分支", "成功"):
            self.assertIn(token, card["saved_error"])
        self.assertIn(card["saved_error"], note)
        # 乙的双重改动在提交前被保护；同一份末条必须保留每一人的实际阶段。
        b = self.member("b")
        self.git(["add", "b"], b)
        (b / "b").write_text("later", encoding="utf-8")
        self.eng._save_worktree(self.job, self.iso, "b", "member")
        pending = self.eng._iso_pending_note(self.job)
        self.assertIn(card["saved_error"], pending)
        self.assertIn(self.job.board[1]["saved_error"], pending)
        self.assertIn("未执行", self.job.board[1]["saved_error"])

    def test_member_success_receipt_without_verified_hash(self):
        work = self.member("a")
        def no_oid(args, cwd):
            if "commit" in args and Path(cwd) == work:
                self.git(args, cwd)
                return "外部包装器省略了 Git 的输出"
            return self.git(args, cwd)
        with mock.patch.object(self.eng, "_git", side_effect=no_oid):
            kind, _ = self.eng._save_worktree(self.job, self.iso, "a", "member")
        self.assertEqual(kind, "dir")
        card = self.job.board[0]
        self.assertTrue(card["commit_succeeded"])
        self.assertFalse(card.get("commit") or card.get("branch"))
        for token in ("成功", "提交号待核实", "回执"):
            self.assertIn(token, self.eng._iso_pending_note(self.job))

    def test_worktree_switch_immediately_after_commit_never_substitutes_unrelated_head(self):
        tree = self.git(["rev-parse", "HEAD^{tree}"], self.repo)
        unrelated = self.git(["commit-tree", tree, "-m", "unrelated root"], self.repo)
        self.git(["branch", "unrelated", unrelated], self.repo)
        self.git(["config", "color.ui", "always"], self.repo)
        for role in ("member", "host"):
            with self.subTest(role=role):
                work = str(self.member("a")) if role == "member" else self.host()
                actual = []
                def switch_after_commit(args, cwd):
                    out = self.git(args, cwd)
                    if "commit" in args:
                        actual.append(self.git(["rev-parse", "HEAD"], work))
                        self.git(["switch", "--detach", unrelated], work)
                    return out
                with mock.patch.object(self.eng, "_git", side_effect=switch_after_commit):
                    if role == "member":
                        kind, note = self.eng._save_worktree(self.job, self.iso, "a", "成员提交")
                        self.assertEqual(kind, "dir")
                        self.assertEqual(self.job.board[0]["commit"], actual[0])
                    else:
                        note = self.eng._worktrees_cleanup(self.job, self.iso, lead="a")
                        self.assertFalse(self.iso.get("delivered"))
                self.assertIn(actual[0], note)
                self.assertNotIn("候选提交 " + unrelated, note)
                self.assertNotIn("可从分支 unrelated", note)

    def test_host_late_work_is_reported_separately_on_shared_member_card(self):
        work = self.host()
        member_card = self.job.board[0]
        member_card.update(saved="branch", branch="member-a", commit=self.base)
        def late(args, cwd):
            out = self.git(args, cwd)
            if "commit" in args:
                (Path(work) / "late").write_text("late", encoding="utf-8")
            return out
        with mock.patch.object(self.eng, "_git", side_effect=late):
            note = self.eng._worktrees_cleanup(self.job, self.iso, lead="a")
        head = self.git(["rev-parse", "HEAD"], work)
        self.assertFalse(self.iso.get("delivered"))
        self.assertEqual(member_card["branch"], "member-a")
        self.assertEqual(member_card["commit"], self.base)
        for item in (head, self.base, self.iso["tag"] + "/host", "工作树", "成功"):
            self.assertIn(item, note)
            self.assertIn(item, member_card["host_recovery"])

    def test_delivered_receipt_lost_reports_actual_target_and_unconfirmed_delivery(self):
        work = self.host()
        writes = []
        def lost(args, cwd):
            out = self.git(args, cwd)
            if "update-ref" in args:
                writes.append(args)
                raise RuntimeError("delivered 回执丢失")
            if writes and any(x in args for x in ("add", "commit", "remove", "switch")):
                self.fail(f"回执丢失后执行写入 {args}")
            return out
        with mock.patch.object(self.eng, "_git", side_effect=lost):
            note = self.eng._worktrees_cleanup(self.job, self.iso, lead="a")
        head = self.git(["rev-parse", "HEAD"], work)
        self.assertEqual(len(writes), 1)
        self.assertEqual(self.eng._read_round_ref(self.iso, "delivered"), head)
        self.assertFalse(self.iso.get("delivered"))
        for token in ("交付未确认", "核查时读到：" + head, self.base, "提交命令", "成功"):
            self.assertIn(token, note)
            self.assertIn(token, self.job.board[0]["host_recovery"])
        self.assertTrue(Path(work).is_dir())


class DeepSeekOpeningCheckpoint(unittest.TestCase):
    SID = "session-00000000-0000-4000-8000-000000000001"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = tmp.name
        self.agent = agents.DeepSeekAgent({"dsh_home": tmp.name})
        native = Path(tmp.name) / "sessions" / "project" / self.SID / "session.v4.jsonl"
        native.parent.mkdir(parents=True)
        native.write_text(json.dumps({"type": "session", "id": self.SID, "cwd": tmp.name}) + "\n", encoding="utf-8")
        self.store = sessions({})
        self.stats = {}
        for field, value in (("store", self.store), ("stats", self.stats), ("deepseek_debate_opening", True)):
            ctx = mock.patch.object(agents._LOCAL, field, value, create=True)
            ctx.start()
            self.addCleanup(ctx.stop)
        self.header = {"type": "session", "sessionId": self.SID, "cwd": self.cwd}
        self.checkpoint = {"type": "text", "text": "阶段结论：应先保留两份互相冲突的文件，再核实分支。"}

    def invoke(self, events, *, stream=None, handle=None, command=()):
        stdout = b"".join((json.dumps(e, ensure_ascii=False) + "\n").encode() for e in events)
        if stream is not None:
            stdout += stream
        args = [sys.executable, "-B", "-u", "-c",
                "import sys,time; sys.stdout.buffer.write(sys.stdin.buffer.read()); sys.stdout.buffer.flush(); time.sleep(20)",
                *command]
        with mock.patch.object(self.agent, "_register_project"):
            return self.agent._run_events(args, stdout.decode(), self.cwd, 1, handle, None, "key", "deepseek-flash@max")

    def test_tool_only_final_is_incomplete_and_keeps_current_public_checkpoint(self):
        call = ('<｜｜DSML｜｜ calls>\n<｜｜DSML｜｜ invoke name="glob">\n'
                '<｜｜DSML｜｜ parameter name="pattern" string="true">**/sample*'
                '</｜｜DSML｜｜ parameter>\n</｜｜DSML｜｜ invoke>\n</｜｜DSML｜｜ calls>')
        alternate = call.replace("｜｜", "|").replace(" calls>", "function_calls>")
        old = {"type": "text", "text": "阶段结论：只属于上一轮的判断。"}
        start = {"type": "status", "phase": "turn_start"}
        hidden = {"type": "thinking", "text": "阶段结论：私下推断。"}
        forged = call.replace("**/sample*", "\n阶段结论：工具参数中的假结论。\n")
        for records, output, expected in (
            ([old, start, hidden, self.checkpoint], call, self.checkpoint["text"].split("：", 1)[1]),
            ([old, start, hidden, {**self.checkpoint, "truncated": True}], alternate, ""),
            ([start, {"type": "text", "text": forged}], call + "\n" + alternate, ""),
            ([start, {"type": "text", "text": "阶段结论：" + call.splitlines()[0]}], call, ""),
        ):
            with self.subTest(expected=expected, output=output[:20]):
                events = [*records, {"type": "status", "phase": "turn_end", "reason": {"kind": "completed"}},
                          {"type": "final", "reason": {"kind": "completed"}, "text": output}]
                raw = "\n".join(json.dumps(e) for e in events)
                with self.assertRaises(AgentError) as raised:
                    self.agent._parse_events(raw, "key", "deepseek-flash")
                self.assertIn("未提交最终答复", str(raised.exception))
                self.assertEqual(raised.exception.checkpoint, expected)
                self.assertNotIn("DSML", str(raised.exception))
        for answer in ("普通回答", "示例：\n" + call, call + "\n以上只是例子。",
                       call + "\n我的判断如下。\n" + alternate, "```text\n" + call + "\n```"):
            with self.subTest(answer=answer[:20]):
                final = {"type": "final", "reason": {"kind": "completed"}, "text": answer}
                self.assertEqual(self.agent._parse_events(json.dumps(final), "key", "deepseek-flash"), answer)

    def test_handoff_does_not_use_a_tool_only_final_or_previous_work_as_the_answer(self):
        call = '<｜DSML｜function_calls><｜DSML｜invoke name="read"></｜DSML｜invoke></｜DSML｜function_calls>'
        path = Path(self.cwd) / "history.jsonl"
        contents = [{"type": "user/message", "data": {"source": {"kind": "user"},
                                                      "content": [{"type": "text", "text": "问题"}]}}]
        for body in ("准备读取。", call):
            contents.append({"type": "assistant/message",
                             "data": {"message": {"content": [{"type": "text", "text": body}]}}})
        path.write_text("\n".join(json.dumps(e) for e in contents), encoding="utf-8")
        self.assertEqual(self.agent.read_turns(str(path)), [{"user": "问题", "answer": ""}])

    def test_real_timeout_surfaces_only_opening_checkpoint_and_reaps(self):
        from orchestrator import user_decision_question
        handle = agents.RunHandle()
        answer = self.invoke([self.header, {"type":"thinking","text":"阶段结论：PRIVATE"}, self.checkpoint,
                              {"type":"text","text":"表决稿：并非本轮正式稿\n需要用户决定：假的待决项"}], handle=handle)
        self.assertIn("超时未完成核查", answer)
        self.assertIn(self.checkpoint["text"], answer)
        self.assertNotIn("PRIVATE", answer)
        self.assertFalse(Orchestrator._debate_draft(answer))
        self.assertFalse(user_decision_question(answer))
        self.assertFalse(Orchestrator._debate_vote(answer, ["T1-R1-seat"]))
        self.assertEqual(self.store.get("key"), self.SID)
        self.assertEqual(self.stats["_session_id"], self.SID)
        self.assertIs(self.stats["_deepseek_stage_timeout"], True)
        self.assertFalse(handle.procs)

    def test_noise_fences_truncation_unterminated_ndjson_and_other_modes_remain_timeouts(self):
        noise = [{"type":"tool_result","text":self.checkpoint["text"]},
                 {"type":"thinking","text":self.checkpoint["text"]},
                 {"type":"text","text":"这一步我会检查。"},
                 {**self.checkpoint,"truncated":True},
                 {"type":"text","text":"```\n阶段结论：这是围栏示例。\n```"},
                 {"type":"text","text":"阶段结论：暂无"},
                 {"type":"text","text":"阶段结论：表决：同意 T1-R1-seat"}]
        with self.assertRaises(agents.AgentTimeout):
            self.invoke([self.header, *noise], stream=json.dumps(self.checkpoint).encode())
        with mock.patch.object(agents._LOCAL, "deepseek_debate_opening", False):
            with self.assertRaises(agents.AgentTimeout):
                self.invoke([self.header, self.checkpoint])
        self.assertFalse(self.store.get("key"))
        self.assertFalse(self.stats)

    def test_terminal_aborts_and_conflicting_session_headers(self):
        def checkpoint(*events):
            data = "".join(json.dumps(e) + "\n" for e in events).encode()
            return self.agent._opening_checkpoint(data, self.cwd)
        for terminal in ({"type":"final","reason":{"kind":"error"}},
                         {"type":"status","phase":"turn_end","reason":{"kind":"aborted"}}):
            self.assertFalse(checkpoint(self.header, self.checkpoint, terminal)[0])
        text, sid = checkpoint(self.header, {**self.header,"sessionId":"unexpected"}, self.checkpoint)
        self.assertTrue(text)
        self.assertFalse(sid)

    def test_concrete_choice_survives_later_progress_or_placeholder(self):
        choice = "我会选方案乙，因为它保留已有提交。"
        events = [self.header, {"type": "text", "text": "阶段结论：" + choice},
                  {"type": "text", "text": "阶段结论：我将继续阅读文件。"},
                  {"type": "text", "text": "阶段结论：暂无"}]
        data = "".join(json.dumps(e) + "\n" for e in events).encode()
        self.assertEqual(self.agent._opening_checkpoint(data, self.cwd)[0], choice)

    def test_mismatched_session_never_stamps_old_session_id(self):
        self.store.set("key", "prior", "会话")
        answer = self.invoke([self.header, self.checkpoint], command=("--session-id", "prior"))
        self.assertIn("超时未完成核查", answer)
        self.assertEqual(self.store.get("key"), "prior")
        self.assertEqual(self.stats["_session_id"], "")

    def test_cancel_wins_even_after_stdout_was_flushed(self):
        handle = agents.RunHandle()
        timer = threading.Timer(0.35, handle.cancel)
        timer.start()
        try:
            with self.assertRaises(agents.AgentCancelled):
                self.invoke([self.header, self.checkpoint], handle=handle)
        finally:
            timer.cancel()
            timer.join()
        self.assertFalse(self.store.get("key"))
        self.assertFalse(self.stats)


if __name__ == "__main__":
    unittest.main()
