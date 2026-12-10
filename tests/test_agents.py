"""agents.py 的回归测试（不调用任何真实智能体）。

运行：python -B workspace\\tests\\test_agents.py
默认测试 workspace\\patches\\agents.py（候选版）；设环境变量 ROUNDTABLE_AGENTS_DIR=<圆桌安装目录> 可改测正式版。
"""
import json
import os
import queue
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
TARGET = os.environ.get("ROUNDTABLE_AGENTS_DIR") or os.path.dirname(HERE)  # 默认测项目根目录的 agents.py
sys.path.append(os.path.dirname(HERE))  # 本检出根目录（sandbox_tmp 在这里）
import sandbox_tmp  # noqa: E402,F401  （Windows 沙箱下让 tempfile 建的临时目录可写）
sys.path.insert(0, TARGET)

import agents  # noqa: E402
from agents import AgentCancelled, AgentError, AgentTimeout, RunHandle  # noqa: E402

SLEEP = [sys.executable, "-c", "import time; time.sleep(60)"]


def alive(p):
    return p.poll() is None


class CancelWindow(unittest.TestCase):
    """场景 1：取消发生在“进程已启动、尚未登记”之间，进程也必须被结束。"""

    def test_mock_process_killed(self):
        h = RunHandle()
        fake = mock.Mock(pid=999999)
        fake.poll.return_value = None
        fake.communicate.return_value = (b"", b"")

        def popen(*a, **k):
            h.cancel()  # 取消恰好落在 Popen 之后、add 之前
            return fake

        with mock.patch.object(agents.subprocess, "Popen", side_effect=popen), \
                mock.patch.object(agents, "_kill_tree") as kill:
            with self.assertRaises(AgentCancelled):
                agents._run(["x"], "", None, 5, h)
        kill.assert_called_once_with(fake)
        self.assertEqual(h.procs, [])

    def test_real_process_killed(self):
        h = RunHandle()
        real_popen = subprocess.Popen
        started = []

        def popen(*a, **k):
            p = real_popen(*a, **k)
            started.append(p)
            h.cancel()
            return p

        with mock.patch.object(agents.subprocess, "Popen", side_effect=popen):
            with self.assertRaises(AgentCancelled):
                agents._run(SLEEP, "", None, 30, h)
        p = started[0]
        for _ in range(50):
            if not alive(p):
                break
            time.sleep(0.1)
        self.assertFalse(alive(p), "取消窗口内启动的进程没有被结束")

    def test_jsonrpc_window(self):
        h = RunHandle()
        fake = mock.Mock(pid=999998)
        fake.poll.return_value = None
        fake.communicate.return_value = (b"", b"")

        def popen(*a, **k):
            h.cancel()
            return fake

        with mock.patch.object(agents.subprocess, "Popen", side_effect=popen), \
                mock.patch.object(agents, "_kill_tree") as kill:
            with self.assertRaises(AgentCancelled):
                agents._JsonRpc(["x"], None, h)
        kill.assert_called_once_with(fake)


class JsonRpcCloseOrder(unittest.TestCase):
    def fixture(self):
        rpc = agents._JsonRpc.__new__(agents._JsonRpc)
        rpc.handle = RunHandle()
        rpc.p = mock.Mock()
        rpc.handle.add(rpc.p)
        late_writes = []
        rpc.p.poll.return_value = None
        def eof():
            if rpc.p.poll() is None:
                late_writes.append("收到 EOF 后仍在写文件")
        rpc.p.stdin.close.side_effect = eof
        def kill(process):
            process.poll.return_value = 1
        return rpc, late_writes, kill

    def test_member_timeout_terminates_before_eof(self):
        rpc, late_writes, kill = self.fixture()
        rpc.request = mock.Mock(side_effect=AgentTimeout("成员超时"))
        agent = agents.CodexAgent({"register_project": False})
        with mock.patch.object(agent, "find", return_value="fake-codex"), \
                mock.patch.object(agents, "_JsonRpc", return_value=rpc), \
                mock.patch.object(agents, "_kill_tree", side_effect=kill), self.assertRaises(AgentTimeout):
            agent._ask_app_server("test", ".", True, 1, rpc.handle, "test", "codex")
        self.assertEqual(late_writes, [])
        rpc.p.stdin.close.assert_called_once()
        self.assertEqual(rpc.handle.procs, [])

    def test_cancelled_resident_terminates_before_eof(self):
        rpc, late_writes, kill = self.fixture()
        handle = rpc.handle
        resident = agents._ResidentCodex("fake-codex", ".")
        resident.rpc = rpc
        resident.lock.acquire()
        with mock.patch.object(agents, "_kill_tree", side_effect=kill):
            resident.release(handle, keep=False)
        self.assertEqual(late_writes, [])
        rpc.p.stdin.close.assert_called_once()
        self.assertEqual(handle.procs, [])
        self.assertIsNone(resident.rpc)

    def test_normal_close_allows_graceful_eof(self):
        rpc, writes, _ = self.fixture()
        with mock.patch.object(agents, "_kill_tree") as kill:
            rpc.close()
        kill.assert_not_called()
        self.assertTrue(writes)
        self.assertEqual(rpc.handle.procs, [])


class MemberTimeout(unittest.TestCase):
    """场景 2：单个成员超时只结束自己的进程，不把整场任务标成取消，也不误杀别人。"""

    def test_timeout_isolated(self):
        h = RunHandle()
        other = subprocess.Popen(SLEEP, creationflags=agents.CREATE_NO_WINDOW)
        h.add(other)  # 另一位成员正在工作
        try:
            t0 = time.time()
            with self.assertRaises(AgentTimeout):
                agents._run(SLEEP, "", None, 1, h)
            self.assertLess(time.time() - t0, 25)
            self.assertFalse(h.cancelled, "单成员超时不应取消整场任务")
            self.assertTrue(alive(other), "其他成员的进程被误杀")
            self.assertEqual(h.procs, [other], "超时的进程没有从登记表移除")
        finally:
            agents._kill_tree(other)
            agents._reap(other)

    def test_cancel_releases_lock_before_kill(self):
        """cancel 在锁外 taskkill：kill 进行时 add/remove 不被阻塞。"""
        h = RunHandle()
        p = mock.Mock()
        h.add(p)
        seen = []

        def kill(proc, timeout=10):
            got = h.lock.acquire(timeout=1)
            seen.append(got)
            if got:
                h.lock.release()

        with mock.patch.object(agents, "_kill_tree", side_effect=kill):
            h.cancel()
        self.assertEqual(seen, [True])

    def test_codex_can_finish_after_long_silence_or_be_stopped(self):
        for timeout, stop, expected_error in [(None, False, None), (900, False, AgentTimeout),
                                              (None, True, AgentCancelled)]:
            with self.subTest(timeout=timeout, stop=stop):
                handle = RunHandle()
                reader = agents._JsonRpc.__new__(agents._JsonRpc)
                reader.handle, reader.q = handle, mock.Mock()
                clock = [1000]
                messages = iter([{"method": "item/completed", "params": {"threadId": "T", "turnId": "turn-1",
                                 "item": {"type": "agentMessage", "text": "finished"}}},
                                 {"method": "turn/completed", "params": {"threadId": "T",
                                  "turn": {"id": "turn-1", "status": "completed"}}}])
                def read(timeout):
                    if clock[0] == 1000:
                        clock[0] += 2000
                        if stop:
                            handle.cancel()
                        raise queue.Empty
                    return next(messages)
                reader.q.get.side_effect = read
                rpc = FakeRpc({"thread/resume": {"sandbox": {"type": "readOnly", "networkAccess": False}}})
                rpc.next_notification = reader._get
                agent = agents.CodexAgent({"register_project": False})
                with mock.patch.object(agent, "find", return_value="codex.exe"), \
                        mock.patch.object(agents, "_JsonRpc", rpc), mock.patch.object(agents, "_store") as store, \
                        mock.patch.object(agents.time, "time", side_effect=lambda: clock[0]):
                    store.return_value.get.return_value = "T"
                    if expected_error:
                        with self.assertRaises(expected_error):
                            agent._ask_app_server("question", ".", False, timeout, handle, "m@high", "key")
                    else:
                        self.assertEqual(agent._ask_app_server("question", ".", False, timeout, handle, "m@high", "key"),
                                         "finished")
                self.assertEqual(rpc.calls.count("turn/start"), 1)

    def test_cli_and_claude_collect_unlimited_answers(self):
        cmd = [sys.executable, "-c", "import sys; print(sys.stdin.read())"]
        for run in (agents._run, agents._run_stream):
            with self.subTest(run=run.__name__):
                self.assertEqual(run(cmd, "finished", None, None, RunHandle())[0], "finished")


class AntigravityNoResend(unittest.TestCase):
    """场景 3：消息已送达后等待失败，不能再 new-conversation 重发。"""

    def make(self):
        a = agents.AntigravityAgent({})
        a.find = mock.Mock(return_value="ls.exe")
        a._steps = mock.Mock(return_value=[])
        a._transcript = mock.Mock(return_value="t.jsonl")
        return a

    def run_ask(self, a, existing="existing", prompt="sample"):
        with mock.patch.object(agents, "_store") as store:
            store.return_value.get.return_value = existing
            store.return_value.label = ""
            store.return_value.name.return_value = "圆桌-mock"  # 会话名没变：不带 --title
            return a._ask(prompt, ".", False, 1, None, "mock", "k")

    def sent(self, a):
        return [c.args[0][0] for c in a._agentapi.call_args_list]

    def test_wait_failure_not_resent(self):
        for exc in (AgentError("run failed"), AgentTimeout("t"), AgentCancelled("c")):
            a = self.make()
            a._agentapi = mock.Mock(return_value={})
            a._wait_transcript = mock.Mock(side_effect=exc)
            with self.assertRaises(type(exc)):
                self.run_ask(a)
            self.assertEqual(self.sent(a), ["send-message"], f"{type(exc).__name__} 后出现了重发")

    def followup(self, rows, before=1, prompt="sample"):
        agent = self.make()
        final = {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "content": "上一轮"}
        history = [final] * before
        agent._steps.return_value = history
        agent._read_steps = mock.Mock(return_value=history)
        agent.stable_seconds = mock.Mock(return_value=0)

        def send(args, timeout, handle):
            agent._read_steps.return_value = history + rows(args[-1])
            return {}

        agent._agentapi = mock.Mock(side_effect=send)
        now = [100]
        with mock.patch.object(agents.time, "time", side_effect=lambda: now[0]), \
                mock.patch.object(agents.time, "sleep", side_effect=lambda seconds: now.__setitem__(0, now[0] + seconds)):
            try:
                return self.run_ask(agent, prompt=prompt)
            finally:
                self.assertEqual(self.sent(agent), ["send-message"])

    @staticmethod
    def forwarded(body, sender="system", priority="HIGH"):
        content = ("The following is a <SYSTEM_MESSAGE> not actually sent by the user. "
                   "It is provided by the system as important information to pay attention to.\n\n"
                   "<SYSTEM_MESSAGE>\n[Message] timestamp=2025-01-01T01:02:03Z "
                   f"sender={sender} priority=MESSAGE_PRIORITY_{priority} content={body}\n</SYSTEM_MESSAGE>")
        return {"type": "SYSTEM_MESSAGE", "source": "SYSTEM", "status": "DONE", "content": content}

    @staticmethod
    def reply(body):
        return {"type": "PLANNER_RESPONSE", "source": "MODEL", "status": "DONE", "content": body}

    def test_followup_collects_only_the_forwarded_request(self):
        def steps(text):
            return [self.forwarded("旧任务"), self.reply("迟到的旧答复"),
                    self.forwarded(text), self.reply("本轮完整答复"),
                    self.forwarded("下一条"), self.reply("下一轮答复")]
        self.assertEqual(self.followup(steps), "本轮完整答复")

    def test_followup_accepts_explicit_request_with_native_metadata(self):
        def steps(text):
            explicit = f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nmeta\n</ADDITIONAL_METADATA>"
            return [{"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": explicit}, self.reply("本轮")]
        self.assertEqual(self.followup(steps), "本轮")

    def test_service_restart_notice_preserves_review_and_next_request_boundary(self):
        message = ("[Notice] All your subagents and background tasks have been stopped due to server restart. "
                   "If you want a subagent to continue working, it needs to be revived by sending it a new message. "
                   "If resuming work, please check on status and restart as needed.")
        notice = self.forwarded(message, priority="LOW")
        review = self.reply("结论：通过")
        for events in ([notice, review], [review, notice], [notice, review, notice]):
            self.assertEqual(self.followup(lambda sent: [self.forwarded(sent), *events,
                                                        self.forwarded("下一轮"), self.reply("下一轮答复")]),
                             "结论：通过")
        # User-authored or explicitly forwarded text can quote the same notice verbatim.
        for later in ({"source": "USER_EXPLICIT", "type": "USER_INPUT", "content": message},
                      self.forwarded(message), self.forwarded("另一条请求", priority="LOW")):
            with self.subTest(later=later), self.assertRaises(AgentTimeout):
                self.followup(lambda sent: [self.forwarded(sent), notice, later, self.reply("其他答复")])

    def clipped_forwarded(self, prefix, sender="system"):
        row = self.forwarded(prefix, sender)
        row["content"] = row["content"].removesuffix("\n</SYSTEM_MESSAGE>") + (
            "\n<truncated 5575 bytes>\n\nNOTE: The output was truncated because it was too long. "
            "Use a more targeted query or a smaller range to get the information you need.")
        return row

    def test_clipped_followup_collects_matching_dispatch_only(self):
        self.assertEqual(self.followup(lambda sent: [
            self.clipped_forwarded(sent[:-3]), self.reply("需要修改")]), "需要修改")
        submitted = []
        for _ in range(2):
            def other_dispatch(sent):
                marker, _, body = sent.partition("\n")
                self.assertRegex(marker, r"^\[Roundtable request [0-9a-f]{32}\]$")
                submitted.append(marker)
                other = "[Roundtable request " + "0" * 32 + "]\n" + body
                return [self.clipped_forwarded(other[:-3]), self.reply("另一份稿")]
            with self.assertRaises(AgentTimeout):
                self.followup(other_dispatch)
        self.assertNotEqual(*submitted)

    def test_clipped_request_closes_previous_turn_even_without_dispatch_id(self):
        with self.assertRaises(AgentTimeout):
            self.followup(lambda sent: [self.forwarded(sent), self.clipped_forwarded("另一次续问"),
                                        self.reply("下一轮回复")])

    def test_clipped_request_rejects_task_sender_and_changed_visible_text(self):
        for clipped in (lambda sent: self.clipped_forwarded(sent[:-3], sender="task-1"),
                        lambda sent: self.clipped_forwarded(sent[:-3] + "其他文本")):
            with self.subTest(clipped=clipped), self.assertRaises(AgentTimeout):
                self.followup(lambda sent: [clipped(sent), self.reply("无关")])

    def test_brief_log_keeps_the_marker_before_a_multibyte_cut(self):
        def steps(sent):
            text = self.forwarded(sent)["content"].removesuffix("\n</SYSTEM_MESSAGE>")
            clipped = text.encode("utf-8")[:-2].decode("utf-8", errors="ignore")
            row = self.forwarded(sent)
            row["content"] = clipped + "\n<truncated 120 bytes>\n尾部\n</SYSTEM_MESSAGE>"
            row["truncated_fields"] = ["content"]
            return [row, self.reply("本轮")]
        self.assertEqual(self.followup(steps, prompt="多字节输入あ"), "本轮")

    def test_legacy_request_requires_the_complete_text(self):
        scope = agents.AntigravityAgent._followup_steps
        prompt = "旧版输入，不含唯一标识"
        final = self.reply("正文")
        complete = [self.forwarded(prompt), final]
        self.assertEqual(scope(complete, prompt), complete)
        self.assertEqual(scope([self.clipped_forwarded(prompt[:-1]), final], prompt), [])

    def test_clipped_multibyte_character_must_match_native_byte_boundary(self):
        scope = agents.AntigravityAgent._followup_steps
        marker = "[Roundtable request " + "a" * 32 + "]\n"
        final = self.reply("需要修改")
        header = self.forwarded("")["content"].removesuffix("\n</SYSTEM_MESSAGE>")
        for limit in (2048, 49152):
            with self.subTest(limit=limit):
                padding = limit - len((header + marker).encode("utf-8")) - 1
                prefix = marker + "中" * (padding // 3) + "x" * (padding % 3)
                prompt = prefix + "漢字与正文"
                visible = (header + prompt).encode("utf-8")[:limit].decode("utf-8", errors="replace")
                self.assertEqual(visible, header + prefix + "\ufffd")
                row = self.clipped_forwarded(visible[len(header):])
                if limit == 2048:
                    row["truncated_fields"] = ["content"]
                self.assertEqual(scope([row, final], prompt), [row, final])
                self.assertEqual(scope([row, final], prefix + "ASCII 文字"), [])
                self.assertEqual(scope([row, final], prompt.replace("中", "无", 1)), [])
                self.assertEqual(scope([row, final], prefix + "\ufffd原文"), [row, final])
                earlier = self.clipped_forwarded(prefix[:-6] + "\ufffd")
                if limit == 2048:
                    earlier["truncated_fields"] = ["content"]
                self.assertEqual(scope([earlier, final], prompt), [])

    def test_followup_rejects_unrelated_or_incomplete_boundaries(self):
        def pending(text):
            return [self.forwarded(text), self.reply("") | {"tool_calls": [{"name": "read_file"}]},
                    self.forwarded("下一条"), self.reply("其他回复")]
        for make_rows in (
            lambda text: [self.forwarded("引用输入：" + text), self.reply("无关")],
            lambda text: [self.forwarded(text, sender="task-1"), self.reply("后台任务")],
            lambda text: [self.forwarded(text) | {"source": "MODEL"}, self.reply("工具记录")],
            lambda text: [{"type": "USER_INPUT", "source": "USER_EXPLICIT", "content": "其他问题"}, self.reply("无关")],
            pending,
        ):
            with self.subTest(rows=make_rows), self.assertRaises(AgentTimeout):
                self.followup(make_rows)
        with self.assertRaises(AgentTimeout):
            self.followup(lambda text: [self.reply("没有本轮请求")], before=0)

    def test_send_failure_opens_new(self):
        a = self.make()
        a._agentapi = mock.Mock(side_effect=[AgentError("conversation gone"),
                                             {"response": {"newConversation": {"conversationId": "n"}}}])
        a._wait_transcript = mock.Mock(return_value="ok")
        self.assertEqual(self.run_ask(a), "ok")
        self.assertEqual(self.sent(a), ["send-message", "new-conversation"])

    def test_missing_conversation_id_is_error(self):
        a = self.make()
        a._agentapi = mock.Mock(return_value={"response": {}})
        with self.assertRaises(AgentError):
            self.run_ask(a, existing=None)

    def test_long_prompt_goes_to_file(self):
        a = self.make()
        with tempfile.TemporaryDirectory() as ws:
            text, path, token = a._prepare_text("长" * 40000, ws, False)
            self.assertLess(len(text), 2000)
            self.assertIn(path, text)
            self.assertNotIn(token, text)            # 口令不在短提示里
            self.assertNotIn(token, os.path.basename(path))  # 也不在文件名里
            with open(path, encoding="utf-8") as f:
                body = f.read()
            self.assertGreater(len(body), 40000)
            self.assertTrue(body.rstrip().endswith(token))  # 只写在文件末尾
            self.assertEqual(a._check_receipt(f"已读取 {token}\n正文", token), "正文")
            with self.assertRaises(AgentError):      # 回执缺失
                a._check_receipt("正文", token)
            with self.assertRaises(AgentError):      # 口令不对
                a._check_receipt("已读取 deadbeef\n正文", token)

    def test_turn_finished_waits_for_tools(self):
        f = agents.AntigravityAgent._turn_finished
        done = {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE"}
        self.assertTrue(f([done]))
        self.assertFalse(f([{"type": "TOOL", "status": "RUNNING"}, done]))

    def test_hub_none_when_dead(self):
        a = agents.AntigravityAgent({})
        with mock.patch.object(agents.glob, "glob", return_value=["h.json"]), \
                mock.patch.object(agents.os.path, "getmtime", return_value=0), \
                mock.patch("builtins.open", mock.mock_open(read_data='{"pid": 1}')), \
                mock.patch.object(agents, "pid_alive", return_value=False):
            self.assertIsNone(a._hub())


class FakeRpc:
    """替身 _JsonRpc：按方法名返回预设结果。"""

    def __init__(self, script):
        self.script, self.calls, self.notes = script, [], []

    def __call__(self, *a, **k):
        return self

    def request(self, method, params, timeout):
        self.calls.append(method)
        self.params = getattr(self, "params", {})
        self.params[method] = params
        if method == "thread/name/set":
            self.named = params.get("name")
        default = {"turn": {"id": "turn-1"}} if method == "turn/start" else {}
        r = self.script.get(method, default)
        if isinstance(r, Exception):
            raise r
        return r

    def notify(self, *a):
        pass

    def next_notification(self, deadline):
        return self.notes.pop(0)

    def close(self, *, force=False):
        pass


class CodexResume(unittest.TestCase):
    """场景 4：resume 遇到非“线程不存在”的错误，不能悄悄新建线程。"""

    def run_codex(self, script, write=False, notes=None, sid="old"):
        rpc = FakeRpc(script)
        rpc.notes = notes or [{"method": "item/completed",
                               "params": {"threadId": "T", "turnId": "turn-1", "item": {"type": "agentMessage", "text": "hi"}}},
                              {"method": "turn/completed", "params": {"threadId": "T", "turn": {"id": "turn-1", "status": "completed"}}}]
        a = agents.CodexAgent({"register_project": False})
        a.find = mock.Mock(return_value="codex.exe")
        with mock.patch.object(agents, "_JsonRpc", rpc), mock.patch.object(agents, "_store") as store:
            store.return_value.get.return_value = sid
            store.return_value.label = ""
            try:
                return a._ask_app_server("p", ".", write, 5, None, "m@high", "k"), rpc
            except AgentError as e:
                e.rpc = rpc
                raise

    RO = {"sandbox": {"type": "readOnly", "networkAccess": False}}

    def test_other_error_no_new_thread(self):
        with self.assertRaises(AgentError) as cm:
            self.run_codex({"thread/resume": AgentError("thread/resume 失败：{\"message\": \"internal error\"}")})
        self.assertNotIn("thread/start", cm.exception.rpc.calls)

    def test_timeout_no_new_thread(self):
        with self.assertRaises(AgentTimeout) as cm:
            self.run_codex({"thread/resume": AgentTimeout("等待 Codex 超时")})
        self.assertNotIn("thread/start", cm.exception.rpc.calls)

    def test_missing_thread_starts_new(self):
        err = agents.RpcError("thread/resume 失败：{\"message\": \"thread not found: old\"}",
                              code=-32000, message="thread not found: old")
        script = {"thread/resume": err, "thread/start": dict(self.RO, thread={"id": "T"})}
        out, rpc = self.run_codex(script)
        self.assertEqual(out, "hi")
        self.assertIn("thread/start", rpc.calls)

    def test_model_not_found_no_new_thread(self):
        """复检第 2 条：方法名里的 thread + 正文里的 not found 不能拼起来误判。"""
        err = agents.RpcError("thread/resume 失败：{\"message\": \"model not found\"}",
                              code=-32000, message="model not found")
        with self.assertRaises(AgentError) as cm:
            self.run_codex({"thread/resume": err, "thread/start": dict(self.RO, thread={"id": "T"})})
        self.assertNotIn("thread/start", cm.exception.rpc.calls)
        self.assertIn("model not found", str(cm.exception))

    def test_sandbox_mismatch_stops(self):
        with self.assertRaises(AgentError) as cm:
            self.run_codex({"thread/resume": {"sandbox": {"type": "workspaceWrite"}}}, write=False)
        self.assertNotIn("turn/start", cm.exception.rpc.calls)
        with self.assertRaises(AgentError):
            self.run_codex({"thread/resume": {"sandbox": {"type": "dangerFullAccess"}}}, write=True)

    def test_writable_author_switches_to_fresh_readonly_review(self):
        script = {"thread/resume": {"sandbox": {"type": "workspaceWrite"}},
                  "thread/start": dict(self.RO, thread={"id": "T"})}
        full_review = "本轮要求\n作者原稿\n相关会议记录"
        context = agents._OPENING.set(("审查说明", full_review))
        try:
            out, rpc = self.run_codex(script)
        finally:
            agents._OPENING.reset(context)
        self.assertEqual(out, "hi")
        self.assertEqual(rpc.calls, ["initialize", "thread/resume", "thread/start", "thread/name/set", "turn/start"])
        self.assertEqual(rpc.params["thread/start"]["sandbox"], "read-only")
        self.assertEqual(rpc.params["thread/start"]["approvalPolicy"], "never")
        turn = rpc.params["turn/start"]
        self.assertEqual(turn["threadId"], "T")
        self.assertEqual(turn["sandboxPolicy"], {"type": "readOnly", "networkAccess": False})
        self.assertEqual(turn["input"][0]["text"], "审查说明\n\n" + full_review)

    def test_readonly_replacement_must_have_new_id_and_confirmed_permissions(self):
        writable = {"sandbox": {"type": "workspaceWrite"}}
        for replacement in (dict(self.RO, thread={"id": "old"}), dict(self.RO, thread={}),
                            dict(writable, thread={"id": "T"}), {"thread": {"id": "T"}},
                            {"sandbox": {"type": "readOnly", "networkAccess": True}, "thread": {"id": "T"}}):
            with self.subTest(replacement=replacement), self.assertRaises(AgentError) as cm:
                self.run_codex({"thread/resume": writable, "thread/start": replacement})
            self.assertEqual(cm.exception.rpc.calls, ["initialize", "thread/resume", "thread/start"])

    def test_unknown_or_unrestricted_resume_does_not_trigger_readonly_replacement(self):
        for policy in ({}, {"sandbox": {"type": "dangerFullAccess"}}):
            with self.subTest(policy=policy), self.assertRaises(AgentError) as cm:
                self.run_codex({"thread/resume": policy})
            self.assertEqual(cm.exception.rpc.calls, ["initialize", "thread/resume"])

    def test_write_turn_overrides_readonly_thread(self):
        """线程之前以只读加载过（常驻服务里 resume 沿用旧沙箱）：勾了允许改文件时，turn/start 要明确给可写权限。"""
        mk = lambda: [{"method": "item/completed", "params": {"threadId": "old", "turnId": "turn-1", "item": {"type": "agentMessage", "text": "ok"}}},
                      {"method": "turn/completed", "params": {"threadId": "old", "turn": {"id": "turn-1", "status": "completed"}}}]
        out, rpc = self.run_codex({"thread/resume": self.RO}, write=True, notes=mk())
        self.assertEqual(out, "ok")
        t = rpc.params["turn/start"]
        self.assertEqual(t["sandboxPolicy"]["type"], "workspaceWrite")
        self.assertEqual(t["approvalPolicy"], "never")
        out, rpc = self.run_codex({"thread/resume": self.RO}, write=False, notes=mk())
        self.assertEqual(rpc.params["turn/start"]["sandboxPolicy"], {"type": "readOnly", "networkAccess": False})

    def test_interrupted_turn_is_failure(self):
        notes = [{"method": "turn/completed", "params": {"threadId": "old", "turn": {"id": "turn-1", "status": "interrupted"}}}]
        with self.assertRaises(AgentError):
            self.run_codex({"thread/resume": self.RO}, notes=notes)

    def test_resume_ok(self):
        notes = [{"method": "item/completed", "params": {"threadId": "old", "turnId": "turn-1", "item": {"type": "agentMessage", "text": "ok"}}},
                 {"method": "turn/completed", "params": {"threadId": "old", "turn": {"id": "turn-1", "status": "completed"}}}]
        out, rpc = self.run_codex({"thread/resume": self.RO}, notes=notes)
        self.assertEqual(out, "ok")
        self.assertEqual(rpc.calls, ["initialize", "thread/resume", "turn/start"])

    LOCKED = agents.RpcError("thread/resume 失败：{\"message\": \"thread old already has an active writer\"}",
                             code=-32600, message="thread old already has an active writer")

    def test_locked_by_desktop_forks_with_history(self):
        """对话在 Codex 桌面版里开着（active writer）：分叉出新对话接着聊（带全部内容），以后用新对话。"""
        notes = [{"method": "item/completed", "params": {"threadId": "F", "turnId": "turn-1", "item": {"type": "agentMessage", "text": "接着答"}}},
                 {"method": "turn/completed", "params": {"threadId": "F", "turn": {"id": "turn-1", "status": "completed"}}}]
        agents._LOCAL.notices = []
        try:
            out, rpc = self.run_codex({"thread/resume": self.LOCKED, "thread/fork": dict(self.RO, thread={"id": "F"})}, notes=notes)
            notices = list(agents._LOCAL.notices)
        finally:
            agents._LOCAL.notices = None
        self.assertEqual(out, "接着答")                                   # 回答正文不再夹说明
        self.assertTrue(notices and notices[0].startswith("原来的 Codex 对话正在 Codex 桌面版里打开着"))
        self.assertIn("thread/fork", rpc.calls)
        self.assertNotIn("thread/start", rpc.calls)
        self.assertTrue(rpc.named.endswith("（续）"))

    def test_locked_and_fork_fails_gives_one_sentence(self):
        with self.assertRaises(AgentError) as cm:
            self.run_codex({"thread/resume": self.LOCKED, "thread/fork": AgentError("fork 不行")})
        self.assertTrue(str(cm.exception).startswith("这个对话正在 Codex 桌面版里打开着"))
        self.assertNotIn("thread/start", cm.exception.rpc.calls)


class DeepSeekMixedReply(unittest.TestCase):
    call = ('<｜｜DSML｜｜ calls><｜｜DSML｜｜ invoke name="read">'
            '<｜｜DSML｜｜ parameter name="file_path" string="true">report.txt'
            '</｜｜DSML｜｜ parameter></｜｜DSML｜｜ invoke></｜｜DSML｜｜ calls>')
    plan = ("本轮应核查三项：是否已恢复索引里遗漏的字段；"
            "字段一、字段二是否都记录了来源与单位；"
            "汇总行的日期是否符合约定。"
            "先读清单及其附录。")

    def parse(self, text):
        final = {"type": "final", "reason": {"kind": "completed"}, "text": text}
        return agents.DeepSeekAgent({})._parse_events(json.dumps(final), "key", "deepseek")

    def test_checks_without_findings_do_not_become_a_review(self):
        for plan in (self.plan, "先核对表 2，再查看图 3。", "I will check whether Table 2 has units."):
            with self.subTest(plan=plan):
                with self.assertRaises(agents.DeepSeekToolOnlyReply) as reply:
                    self.parse("阶段结论：" + plan + "\n\n" + self.call)
                self.assertEqual(reply.exception.checkpoint, plan)

    def test_review_body_survives_trailing_calls(self):
        for finding in ("先核对表 2，发现实测列漏了单位。", "第 3 页表 2 应补上 Hz 单位。\n结论：需要修改",
                        "阶段结论：表 2 只列出理论频率，缺少实测值。",
                        "第 2 页没有说明 50 Hz 是否为采样频率。", "核对结果显示表 2 缺少单位。",
                        "Table 2 does not say whether 50 Hz is the sampling rate.",
                        "Table 2 reports 22 Hz but the chart shows 23 Hz.",
                        "表2では測定値の単位が欠けている。"):
            with self.subTest(finding=finding):
                self.assertEqual(self.parse(finding + "\r\n\r\n" + self.call + "\n" + self.call), finding)

    def test_read_intentions_after_tentative_status_are_not_findings(self):
        plans = (
            "需要先核对目录里的字段与类型是否一致，重点看“时间列是否补齐”，"
            "以及导出的索引是否缺项。现在直接读数据字典和示例。",
            "这版应已包含全部条目，但我需要确认字段是否成对出现；"
            "列名是否一致；末项是否遗漏。现在直接读新版清单。",
        )
        for plan in plans:
            for suffix in ("", "\n\n" + self.call):
                with self.subTest(plan=plan, suffix=bool(suffix)):
                    self.assertEqual(agents.split_deepseek_reply("阶段结论：" + plan + suffix, review=True), ("", plan))
        for finding in ("已经核实 A，但还需检查 B。", "这版已恢复索引，但我需要确认记录数。",
                        "这版应已恢复索引，但第 3 行的列名重复。先核对附表。"):
            self.assertEqual(agents.split_deepseek_reply(finding + "\n" + self.call, review=True), (finding, None))

    def test_inspection_verbs_can_introduce_observations_and_corrections(self):
        findings = ("核对第5章可见两个公式都缺少编号。", "检查表2显示数值确有误。",
                    "核对表 2 建议将额定功率从 30 kW 改为 30 W。", "查看源表能看出该列单位为 Hz。",
                    "先核对图号。检查表 2 可以确认单位缺失。")
        for finding in findings:
            for suffix in ("", "\n" + self.call):
                with self.subTest(finding=finding, suffix=bool(suffix)):
                    self.assertEqual(agents.split_deepseek_reply(finding + suffix, review=True), (finding, None))
        plan = "先检查表2是否显示正确的单位，再核对附录是否缺少编号。"
        self.assertEqual(agents.split_deepseek_reply(plan, review=True), ("", plan))

    def test_literal_examples_and_unbalanced_markup_survive(self):
        for text in ("以下是示例：\n" + self.call, "> " + self.call,
                     "Example:\n" + self.call, "工具示例\n```xml\n" + self.call + "\n```",
                     "Unclosed code fence:\n```xml\n" + self.call,
                     "原文\n" + self.call.replace("</｜｜DSML｜｜ parameter>", "</｜｜DSML｜｜ invoke>")):
            with self.subTest(text=text[:30]):
                self.assertEqual(self.parse(text), text)

    def test_native_history_uses_same_accepted_text(self):
        find = "表 2 的实测列缺少单位。"
        records = []
        for answer in ("阶段结论：" + self.plan, find):
            records.extend([{"type": "user/message", "data": {"source": {"kind": "user"},
                             "content": [{"type": "text", "text": "审查"}]}},
                            {"type": "assistant/message", "data": {"message": {"content": [
                                {"type": "text", "text": answer + "\n\n" + self.call}]}}}])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.v4.jsonl"
            path.write_text("\n".join(json.dumps(e) for e in records), encoding="utf-8")
            turns = agents.DeepSeekAgent({}).read_turns(str(path))
        self.assertEqual([t["answer"] for t in turns], ["", find])

    def test_review_rejects_a_bare_checklist_but_an_ordinary_question_can_ask_for_a_plan(self):
        answer = "阶段结论：" + self.plan
        self.assertEqual(agents.split_deepseek_reply(answer), (answer, None))
        self.assertEqual(agents.split_deepseek_reply(answer, review=True), ("", self.plan))
        for finding in ("核实后发现两处数值有误。", "第 3 页应改为 20 Hz。",
                        "先核对表格。结论：需要修改", "示例：\n" + self.call):
            self.assertEqual(agents.split_deepseek_reply(finding, review=True), (finding, None))


class Misc(unittest.TestCase):
    def test_scoped_write_discards_unbounded_tools(self):
        agent = agents.ClaudeAgent({"allow_bash": True, "allow_mcp": ["mcp__sample"]})
        with mock.patch.object(agents._LOCAL, "scoped_files", True, create=True):
            cmd, _ = agent.build_cmd("claude", "fixture", True, ".")
        blocked = cmd[cmd.index("--disallowedTools") + 1:cmd.index("--strict-mcp-config")]
        for tool in ("Bash", "PowerShell", "Agent", "Task", "mcp__sample"):
            self.assertIn(tool, blocked)
        for backend in (agents.AntigravityAgent({}), agents.make_cli_agent({"key":"demo", "exe":["fixture"]})({})):
            with self.assertRaisesRegex(AgentError, "单文件"):
                backend.ask("fixture", ".", True, 1, scoped_files=True)

    def test_gemini_resolves_official_entry_and_plugin_skips_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "node_modules" / "@google" / "gemini-cli"
            pkg.mkdir(parents=True)
            (pkg / "package.json").write_text(json.dumps({"name":"@google/gemini-cli", "bin":{"gemini":"cli.js"}}))
            (pkg / "cli.js").touch()
            (root / "node.exe").touch()
            cmd = agents.GeminiCliAgent({}).build_cmd(str(root / "gemini.cmd"), "auto", False, str(root), "s1", True)
            self.assertEqual(cmd[:2], [str(root / "node.exe"), str(pkg / "cli.js")])
            plugin = agents.make_cli_agent({"key":"plain", "exe":["tool.cmd"], "dir_args":["--dir", "{dir}"]})({})
            with self.assertRaises(AgentError):
                plugin.build_cmd("tool.cmd", "fixture", "", False, str(root), None)

    def test_readonly_scope_and_network_are_explicit(self):
        from tools import docreader_mcp as reader
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            scoped = base / "allowed"
            scoped.mkdir()
            with mock.patch.dict(os.environ, {"ROUNDTABLE_DOC_ROOTS_JSON":json.dumps([str(scoped)])}):
                event = {"cwd":str(scoped), "tool_name":"Read", "tool_input":{"file_path":str(base / "other")}}
                self.assertFalse(reader.check_claude_tool(event))
                event["tool_input"]["file_path"] = str(scoped / "local")
                self.assertTrue(reader.check_claude_tool(event))
                self.assertIn("WebFetch", agents.ClaudeAgent({}).readonly_args())
                self.assertNotIn("WebFetch", agents.ClaudeAgent({"allow_readonly_web":True}).readonly_args())
                with mock.patch.dict(os.environ, {"GEMINI_API_KEY":"gemini-fixture", "DEEPSEEK_API_KEY":"dsh-fixture"}):
                    self.assertNotIn("DEEPSEEK_API_KEY", agents._readonly_env("gemini"))
                    self.assertIn("DEEPSEEK_API_KEY", agents._readonly_env("deepseek"))
                    self.assertNotIn("GEMINI_API_KEY", agents._readonly_git_env())

    def test_claude_readonly_blocks_mcp_and_agent(self):
        a = agents.ClaudeAgent({"allow_bash": True, "allow_mcp": ["mcp__solidworks"]})
        cmd, _ = a.build_cmd("claude", "claude-opus-5-5@high", False, ".")
        deny = cmd[cmd.index("--disallowedTools") + 1:cmd.index("--allowedTools")]
        for t in ("Edit", "Write", "Agent", "mcp__solidworks"):
            self.assertIn(t, deny)
        # 只读时命令工具不整个禁用：放行 git，由钩子逐条核对
        self.assertNotIn("Bash", deny)
        self.assertNotIn("PowerShell", deny)
        allowed = cmd[cmd.index("--allowedTools") + 1:]
        self.assertIn("Bash(git:*)", allowed)
        self.assertIn("PowerShell(git:*)", allowed)
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        self.assertEqual(settings["hooks"]["PreToolUse"][0]["matcher"], "Read|Grep|Glob|Bash|PowerShell")
        self.assertIn("--include-partial-messages", cmd)
        # 隔离分工时钩子只管写入，那里命令工具照旧整个禁掉
        agents._LOCAL.worktree = os.path.abspath(".")
        try:
            cmd, _ = a.build_cmd("claude", "claude-opus-5-5@high", False, ".")
        finally:
            agents._LOCAL.worktree = None
        deny = cmd[cmd.index("--disallowedTools") + 1:]
        self.assertIn("Bash", deny)
        self.assertNotIn("Bash(git:*)", cmd)
        cmd, _ = a.build_cmd("claude", "claude-opus-5-5@high", True, ".")
        self.assertNotIn("--disallowedTools", cmd)

    def test_claude_readonly_hook_allows_only_readonly_git(self):
        from tools import docreader_mcp as reader
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cwd = tmp.name
        os.mkdir(os.path.join(cwd, ".git"))
        ok = ["git log --oneline -5", "git status", "git -C . ls-files", "git --no-pager show --stat HEAD",
              'git log --format="%H %s"', "git diff -- README.md", "git show HEAD:README.md"]
        bad = ["git log | head", "git log > out.txt", "git status; rm -rf x", "git status && git push",
               "git log $(whoami)", "git log `whoami`", "git log --output=out.txt", "git diff --no-index a b",
               "git blame --contents other.txt f", "git grep -O foo", "git -c core.pager=x log", "git --git-dir=x log",
               "git branch -D x", "git push", "git commit -m x", "git checkout .", "git config --list",
               "python -c 1", "rm -rf x", "git", "git -C ~/.ssh status", "git status\nrm x", ""]
        for c in ok:
            with self.subTest(ok=c):
                self.assertTrue(reader.check_git_command(c, cwd))
                self.assertTrue(reader.check_claude_tool({"cwd": cwd, "tool_name": "Bash", "tool_input": {"command": c}}))
                self.assertTrue(reader.check_claude_tool({"cwd": cwd, "tool_name": "PowerShell", "tool_input": {"command": c}}))
        for c in bad:
            with self.subTest(bad=c):
                self.assertFalse(reader.check_claude_tool({"cwd": cwd, "tool_name": "Bash", "tool_input": {"command": c}}))
        self.assertFalse(reader.check_claude_tool({"cwd": cwd, "tool_name": "Bash", "tool_input": {}}))
        # 被拦时钩子退出码 2，并说明只能跑只读 git
        event = {"cwd": cwd, "tool_name": "Bash", "tool_input": {"command": "git push"}}
        hook = subprocess.run([sys.executable, reader.__file__, "--claude-hook"], capture_output=True,
                              input=json.dumps(event).encode("utf8"), timeout=10)
        self.assertEqual(hook.returncode, 2)
        self.assertIn("git", hook.stderr.decode("utf8"))

    def test_readonly_git_env(self):
        env = agents._readonly_git_env()
        self.assertEqual(env["GIT_OPTIONAL_LOCKS"], "0")
        pairs = {env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"] for i in range(int(env["GIT_CONFIG_COUNT"]))}
        self.assertEqual(pairs["core.fsmonitor"], "false")

    def _fake(self, body):
        return [sys.executable, "-c", body]

    def test_run_stream_keeps_going_while_output_flows(self):
        # 总时长超过单次超时（2 秒），但一直有输出，不算超时
        body = "import sys,time\nfor i in range(6):\n print(i, flush=True); time.sleep(0.5)\n"
        out, _ = agents._run_stream(self._fake(body), "", None, 2, None, max_factor=3)
        self.assertEqual(out.split(), [str(i) for i in range(6)])

    def test_run_stream_idle_timeout_keeps_partial(self):
        body = "import time\nprint('first', flush=True)\ntime.sleep(30)\n"
        t0 = time.time()
        with self.assertRaises(agents.AgentTimeout) as cm:
            agents._run_stream(self._fake(body), "", None, 1, None, max_factor=10)
        self.assertLess(time.time() - t0, 20)
        self.assertEqual(cm.exception.partial_stdout, "first")
        self.assertIn("没有新输出", str(cm.exception))

    def test_run_stream_hard_cap(self):
        body = "import time\nwhile True:\n print('x', flush=True); time.sleep(0.2)\n"
        with self.assertRaises(agents.AgentTimeout) as cm:
            agents._run_stream(self._fake(body), "", None, 1, None, max_factor=2)
        self.assertIn("倍", str(cm.exception))
        self.assertTrue(cm.exception.partial_stdout.startswith("x"))

    def test_run_stream_feeds_prompt_and_reports_exit_code(self):
        body = "import sys\nsys.stdout.buffer.write(sys.stdin.buffer.read())"
        out, _ = agents._run_stream(self._fake(body), "你好", None, 10, None)
        self.assertEqual(out, "你好")
        with self.assertRaises(AgentError):
            agents._run_stream(self._fake("import sys; sys.exit(3)"), "", None, 10, None)

    def test_claude_partial_text_and_timeout_result(self):
        lines = [
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "正在查 git 历史"}]}},
            {"type": "stream_event", "event": {"type": "message_start"}},
            {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "想"}}},
            {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "表决稿：\n1. "}}},
            {"type": "stream_event", "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "先清理历史"}}},
        ]
        raw = "\n".join(json.dumps(x, ensure_ascii=False) for x in lines)
        self.assertEqual(agents.ClaudeAgent._partial_text(raw), "正在查 git 历史\n\n表决稿：\n1. 先清理历史")
        self.assertEqual(agents.ClaudeAgent._partial_text(""), "")

        a = agents.ClaudeAgent({})
        err = agents.AgentTimeout("超时")
        err.partial_stdout, err.reason = raw, "连续 15 分钟没有新输出"
        stats, notes = {}, []
        agents._LOCAL.stats, agents._LOCAL.notices = stats, notes
        try:
            with mock.patch.object(agents, "_run_stream", side_effect=err):
                self.assertTrue(a._call(["claude"], "", None, 1, None, None).endswith("先清理历史"))
            empty = agents.AgentTimeout("超时")
            empty.partial_stdout = ""
            with mock.patch.object(agents, "_run_stream", side_effect=empty):
                with self.assertRaises(agents.AgentTimeout):
                    a._call(["claude"], "", None, 1, None, None)
        finally:
            agents._LOCAL.stats = agents._LOCAL.notices = None
        self.assertTrue(stats.get("_partial_timeout"))
        self.assertTrue(notes and "可能不完整" in notes[0])

    def test_claude_credential_scope_uses_only_fixture_home(self):
        import json
        from pathlib import Path
        from tools import docreader_mcp as reader
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp, "test home").resolve()
            docs = home / "documents"
            docs.mkdir(parents=True)
            (docs / "report.txt").write_text("fixture", encoding="utf8")
            env = {"HOME": str(home), "USERPROFILE": str(home), "ROUNDTABLE_DOC_ROOTS": str(home)}
            with mock.patch.dict(os.environ, env):
                agent = agents.ClaudeAgent({"files_reader": False, "project_dir": str(docs)})
                cmd, _ = agent.build_cmd("claude", "fixture", False, str(home))
                settings = json.loads(cmd[cmd.index("--settings") + 1])
                self.assertEqual(settings["hooks"]["PreToolUse"][0]["matcher"], "Read|Grep|Glob|Bash|PowerShell")
                for name in (".claude.json", ".claude/.credentials.json", ".codex/auth.json",
                             ".ssh/id_fixture", ".gemini/oauth_creds.json", ".dsh/.credentials.yaml",
                             ".dsh/session/token-example", ".dsh/auth-fixture"):
                    f = home / name
                    f.parent.mkdir(parents=True, exist_ok=True)
                    f.write_text("fixture", encoding="utf8")
                    for tool, args in [("Read", {"file_path": str(f)}), ("Glob", {"path": str(f.parent), "pattern": f.name}),
                                       ("Grep", {"path": str(f.parent)})]:
                        with self.subTest(name=name, tool=tool):
                            self.assertFalse(reader.check_claude_tool({"cwd": str(docs), "tool_name": tool, "tool_input": args}))
                    with self.assertRaises(reader.ReadError):
                        reader.read_any(str(f))
                for tool, args in [("Read", {"file_path":"report.txt"}), ("Grep", {"path":"."}),
                                   ("Glob", {"pattern":"*.txt"})]:
                    self.assertTrue(reader.check_claude_tool({"cwd":str(docs), "tool_name":tool, "tool_input":args}))
                self.assertIn("fixture", reader.read_any(str(docs / "report.txt"))[0]["text"])
                # Claude 的钩子通过 UTF-8 JSON 管道传递本机路径，Windows 的默认控制台编码可能不同。
                event = {"cwd": str(docs), "tool_name": "Read", "tool_input": {"file_path": "报告.txt"}}
                hook = subprocess.run([sys.executable, reader.__file__, "--claude-hook"], capture_output=True,
                                      env={**os.environ, "PYTHONIOENCODING": "ascii"},
                                      input=json.dumps(event, ensure_ascii=False).encode("utf8"), timeout=5)
                self.assertEqual(hook.returncode, 0, hook.stderr)

                for tool in ("Read", "Glob", "Grep"):
                    self.assertTrue(any(arg.startswith(tool + "(//") and arg.endswith("/.dsh/.credentials.yaml)") and
                                        "test home" in arg for arg in cmd))

    def test_check_model(self):
        agents.check_model("gpt-6.2-astra@high")
        agents.check_model("")
        for bad in ('gpt" , sandbox_mode="danger-full-access', "a@b@c", "a b", "x@"):
            with self.assertRaises(AgentError):
                agents.check_model(bad)

    def test_usage_store_atomic(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "_usage_tmp.json")
            s = agents.UsageStore(path)
            s.set("k", {"v": 1})
            self.assertEqual(agents.UsageStore(path).get("k")["v"], 1)
            self.assertEqual([f for f in os.listdir(folder) if f.startswith("_usage_tmp.json.")], [])


class RecheckRound4(unittest.TestCase):
    """第四轮复检的几项。"""

    def test_receipt_whole_line_only(self):
        c, tok = agents.AntigravityAgent._check_receipt, "12345678"
        self.assertEqual(c(f"已读取 {tok}\n正文", tok), "正文")
        self.assertEqual(c(f"\n  **已读取 {tok}**  \n正文", tok), "正文")       # 允许空白和加粗
        for bad in (f"wrong receipt: {tok}-extra\n正文", f"已读取 {tok} 好的\n正文",
                    f"前言\n已读取 {tok}\n正文", f"正文里提到 {tok}"):
            with self.assertRaises(AgentError, msg=bad):
                c(bad, tok)

    def test_permission_error_is_not_missing_thread(self):
        self.assertFalse(agents._THREAD_MISSING.search("no thread access for this account"))
        self.assertFalse(agents._THREAD_MISSING.search("cannot resume thread old: model not found"))
        self.assertTrue(agents._THREAD_MISSING.search("thread not found: old"))
        self.assertTrue(agents._THREAD_MISSING.search("no rollout found for thread old"))
        # 第五轮：别的东西找不到 / ID 对不上，都不算线程不存在
        self.assertFalse(agents._thread_missing("thread metadata not found", "01a2"))
        self.assertFalse(agents._thread_missing("thread 01a21ecc-aaaa not found", "01a21ecc-bbbb"))
        self.assertTrue(agents._thread_missing("thread 01a21ecc-aaaa not found", "01a21ecc-aaaa"))
        # 第六轮：ID 写在冒号后面也要核对
        self.assertFalse(agents._thread_missing("thread not found: 01a21ecc-bbbb", "01a21ecc-aaaa"))
        self.assertTrue(agents._thread_missing("thread not found: 01a21ecc-aaaa", "01a21ecc-aaaa"))
        # 第七轮：“no rollout found for thread <别的 ID>” 也不算
        self.assertFalse(agents._thread_missing("no rollout found for thread 01a21ecc-bbbb", "01a21ecc-aaaa"))
        self.assertTrue(agents._thread_missing("no rollout found for thread 01a21ecc-aaaa", "01a21ecc-aaaa"))
        # 第八轮：只核对标明是线程的 ID；请求 ID 之类的不管
        self.assertFalse(agents._thread_missing("thread deadbeef not found", "01a21ecc-aaaa"))
        # 第九轮：thread_id=<值> / thread_id: <值> 也要核对
        self.assertFalse(agents._thread_missing("no rollout found (thread_id=01a21ecc-bbbb)", "01a21ecc-aaaa"))
        self.assertTrue(agents._thread_missing("no rollout found (thread_id=01a21ecc-aaaa)", "01a21ecc-aaaa"))
        self.assertFalse(agents._thread_missing("no rollout found (thread_id: 01a21ecc-bbbb)", "01a21ecc-aaaa"))
        self.assertTrue(agents._thread_missing("thread 01a21ecc-aaaa not found (request_id 9f8e7d6c-1111-2222)",
                                               "01a21ecc-aaaa"))

    def test_codex_ignores_notifications_without_turn_id(self):
        rpc = FakeRpc({"thread/resume": {"sandbox": {"type": "readOnly"}}})
        rpc.notes = [
            {"method": "item/completed", "params": {"threadId": "old", "item": {"type": "agentMessage", "text": "previous"}}},
            {"method": "turn/completed", "params": {"threadId": "old", "turn": {"status": "completed"}}},
            {"method": "error", "params": {"threadId": "old", "willRetry": False, "error": {"message": "stale"}}},
            {"method": "item/completed", "params": {"threadId": "old", "turnId": "turn-1",
                                                    "item": {"type": "agentMessage", "text": "current"}}},
            {"method": "turn/completed", "params": {"threadId": "old", "turn": {"id": "turn-1", "status": "completed"}}},
        ]
        a = agents.CodexAgent({"register_project": False})
        a.find = mock.Mock(return_value="codex.exe")
        with mock.patch.object(agents, "_JsonRpc", rpc), mock.patch.object(agents, "_store") as store:
            store.return_value.get.return_value = "old"
            store.return_value.label = ""
            self.assertEqual(a._ask_app_server("p", ".", False, 5, None, "m@high", "k"), "current")


class GeminiTurnFinished(unittest.TestCase):
    """复检第 3 条：Antigravity 回合是否结束。"""
    A = agents.AntigravityAgent

    def done(self, i, **kw):
        return dict({"step_index": i, "source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE",
                     "content": "回复"}, **kw)

    def test_stale_running_line_is_superseded(self):
        steps = [{"step_index": 1, "type": "TOOL", "status": "RUNNING"},
                 {"step_index": 1, "type": "TOOL", "status": "DONE"},
                 self.done(2)]
        self.assertTrue(self.A._turn_finished(steps))

    def test_tool_still_running_not_finished(self):
        steps = [{"step_index": 1, "type": "TOOL", "status": "RUNNING"}, self.done(2)]
        self.assertFalse(self.A._turn_finished(steps))

    def test_last_step_with_tool_calls_not_finished(self):
        steps = [self.done(1, tool_calls=[{"name": "run_command"}])]
        self.assertFalse(self.A._turn_finished(steps))
        self.assertFalse(self.A._final_reply(steps[-1]))


class IsolatedDispatch(unittest.TestCase):
    def setUp(self):
        from pathlib import Path
        from orchestrator import Job, Orchestrator
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.shared, self.member, self.host = (root / k for k in ("shared", "member", "host"))
        for path in (self.shared, self.member, self.host):
            path.mkdir()
        self.attachment = self.shared / "attachment.txt"
        self.attachment.write_text("shared input", encoding="utf-8")
        self.codex = agents.CodexAgent({"register_project": False})
        self.claude = agents.ClaudeAgent({"allow_bash": False})
        self.engine = Orchestrator({"codex": self.codex, "claude": self.claude}, str(self.shared), {}, str(root / "jobs"))
        self.job = Job("collab", "example", ["codex", "claude"], [], {"write": True, "isolate": True})

    def test_member_and_host_start_separate_codex_threads_with_only_their_tree_writable(self):
        self.job.agent_sessions.set(self.codex.session_key(self.codex.default_model()), "old-wide-thread", "old")
        for tree in (self.member, self.host):
            with self.subTest(tree=tree.name):
                rpc = FakeRpc({"thread/start": {"sandbox": {"type": "workspaceWrite", "writableRoots": [str(tree)]},
                                                "thread": {"id": "T"}}})
                rpc.notes = [{"method": "item/completed", "params": {"threadId": "T", "turnId": "turn-1",
                              "item": {"type": "agentMessage", "text": "ok"}}},
                             {"method": "turn/completed", "params": {"threadId": "T",
                              "turn": {"id": "turn-1", "status": "completed"}}}]
                with mock.patch.object(self.codex, "find", return_value="local-stub"), \
                        mock.patch.object(agents, "_JsonRpc", return_value=rpc) as new_rpc:
                    self.assertEqual(self.engine.ask(self.job, "codex", "task", tree.name, dirs=[str(tree)]), "ok")
                self.assertEqual(new_rpc.call_args.args[1], str(tree))
                self.assertNotIn("thread/resume", rpc.calls)
                start, turn = rpc.params["thread/start"], rpc.params["turn/start"]
                self.assertEqual(start["cwd"], str(tree))
                self.assertEqual(start["config"]["sandbox_workspace_write"]["writable_roots"], [str(tree)])
                self.assertEqual(turn["sandboxPolicy"], {"type": "workspaceWrite", "writableRoots": [str(tree)],
                                 "networkAccess": False, "excludeTmpdirEnvVar": True, "excludeSlashTmp": True})
                self.assertIn(str(self.shared), turn["input"][0]["text"])

    def test_codex_refuses_to_dispatch_if_native_grants_the_peer_directory(self):
        sandbox = {"type": "workspaceWrite", "writableRoots": [str(self.member), str(self.host)]}
        rpc = FakeRpc({"thread/start": {"sandbox": sandbox, "thread": {"id": "unexpected"}}})
        with mock.patch.object(self.codex, "find", return_value="local-stub"), \
                mock.patch.object(agents, "_JsonRpc", return_value=rpc):
            self.assertIsNone(self.engine.ask(self.job, "codex", "task", "member", dirs=[str(self.member)]))
        self.assertNotIn("turn/start", rpc.calls)
        self.assertTrue(any("工作树以外" in e["text"] for e in self.job.events))

    def test_claude_dispatched_hook_rejects_peer_and_shared_edits_and_reader_opens_attachment(self):
        import json
        import shlex
        with mock.patch.object(self.claude, "find", return_value="local-stub"), \
                mock.patch.object(agents, "_run_stream", return_value=('{"type":"result","result":"ok"}', "")) as run:
            self.assertEqual(self.engine.ask(self.job, "claude", "task", "member", dirs=[str(self.member)]), "ok")
        cmd, _, cwd = run.call_args.args[:3]
        self.assertEqual(cwd, str(self.member))
        self.assertNotIn("--add-dir", cmd)
        hook = json.loads(cmd[cmd.index("--settings") + 1])["hooks"]["PreToolUse"][0]
        for path, expected in ((self.member / "out.txt", 0), (self.host / "out.txt", 2), (self.attachment, 2)):
            event = {"tool_name": "Write", "cwd": cwd, "tool_input": {"file_path": str(path)}}
            r = subprocess.run(shlex.split(hook["hooks"][0]["command"]), input=json.dumps(event).encode(), cwd=cwd,
                               capture_output=True, timeout=6)
            self.assertEqual(r.returncode, expected)
        reader = next(iter(json.loads(cmd[cmd.index("--mcp-config") + 1])["mcpServers"].values()))
        request = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "read_any_file", "arguments": {"path": str(self.attachment)}}})
        answer = subprocess.run([reader["command"], *reader["args"]], input=(request+"\n").encode("utf-8"),
                                cwd=cwd, env=dict(os.environ, **reader["env"]), capture_output=True, timeout=6)
        self.assertIn("shared input", answer.stdout.decode("utf-8"))

    def test_deepseek_worktree_dispatch_does_not_grant_additional_directories(self):
        agent = agents.DeepSeekAgent({})
        self.engine.agents[agent.key] = agent
        with mock.patch.object(agent, "_paths", return_value=("local-stub", "headless.js")), \
                mock.patch.object(agent, "find", return_value="local-stub"), \
                mock.patch.object(agent, "_run_events", return_value="ok") as run:
            self.assertEqual(self.engine.ask(self.job, agent.key, "task", "member", dirs=[str(self.member)]), "ok")
        cmd, prompt, cwd = run.call_args.args[:3]
        self.assertEqual(cwd, str(self.member))
        self.assertIn(str(self.shared), prompt)
        self.assertNotIn("--add-dir", cmd)
        self.assertEqual(cmd[cmd.index("--permission-mode")+1], "workspace-write")
        self.assertEqual(cmd[cmd.index("--approval-policy")+1], "never")

    def test_gemini_cli_does_not_grant_shared_folder_write_access_via_include(self):
        agent = agents.GeminiCliAgent({})
        self.engine.agents[agent.key] = agent
        with mock.patch.object(agent, "precheck", return_value=None), \
                mock.patch.object(agent, "find", return_value="local-stub"), \
                mock.patch.object(agent, "_run_once", return_value="ok") as run:
            self.assertEqual(self.engine.ask(self.job, agent.key, "task", "member", dirs=[str(self.member)]), "ok")
        cmd, prompt, cwd = run.call_args.args[:3]
        self.assertEqual(cwd, str(self.member))
        self.assertIn(str(self.shared), prompt)
        self.assertNotIn("--include-directories", cmd)

    def test_antigravity_receives_tree_scope_without_another_projects_identity(self):
        agent = agents.AntigravityAgent({})
        self.engine.agents[agent.key] = agent
        with mock.patch.object(agent, "precheck", return_value=None), \
                mock.patch.object(agent, "find", return_value="local-stub"), \
                mock.patch.object(agent, "_ls", return_value="local-stub"), \
                mock.patch.object(agent, "_hub", return_value={"httpPort": 1, "csrfToken": "test"}), \
                mock.patch.object(agent, "_wait_transcript", return_value="ok"), \
                mock.patch.dict(os.environ, {"ANTIGRAVITY_PROJECT_ID": "other"}), \
                mock.patch.object(agents, "_run", return_value=('{"response":{"newConversation":{"conversationId":"stub"}}}', "")) as run:
            self.assertEqual(self.engine.ask(self.job, agent.key, "task", "host", dirs=[str(self.host)]), "ok")
        cmd, _, cwd = run.call_args.args[:3]
        self.assertEqual(cwd, str(self.host))
        self.assertIn(str(self.shared), cmd[-1])
        self.assertIn(str(self.host), cmd[-1])
        self.assertNotIn("ANTIGRAVITY_PROJECT_ID", run.call_args.kwargs["env"])


class PluginAgents(unittest.TestCase):
    """plugins 文件夹：JSON 命令行插件和 Python 插件的加载、校验，以及 CliAgent 的调用和续接。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        before = list(agents.ADAPTERS)
        report = dict(agents.PLUGIN_REPORT)

        def restore():
            agents.ADAPTERS[:] = before
            agents.PLUGIN_REPORT.clear()
            agents.PLUGIN_REPORT.update(report)
        self.addCleanup(restore)
        # 假的命令行 AI：记下参数，回一个 JSON（带会话 ID）
        bin_dir = os.path.join(self.dir, "bin")      # 不放在插件文件夹本身，免得被当成插件加载
        os.makedirs(bin_dir)
        self.log = os.path.join(bin_dir, "argv.log")
        self.script = os.path.join(bin_dir, "fake_cli.py")
        with open(self.script, "w", encoding="utf-8") as f:
            f.write("import sys, json\n"
                    "t = sys.stdin.buffer.read().decode('utf-8')\n"
                    f"with open({self.log!r}, 'a', encoding='utf-8') as f: f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                    "print(json.dumps({'result': {'text': 'echo:' + t}, 'session_id': 's123'}))\n")

    def write(self, name, data):
        with open(os.path.join(self.dir, name), "w", encoding="utf-8") as f:
            f.write(data if isinstance(data, str) else __import__("json").dumps(data))

    def spec(self, **kw):
        d = {"key": "fakecli", "label": "Fake CLI", "short": "Fake", "color": "#123456",
             "exe": [sys.executable], "args": ["-X", "utf8", self.script],
             "read_args": ["--ro"], "write_args": ["--rw"], "models": ["default", "m1"],
             "model_args": ["-m", "{model}"], "output": "json", "text_field": "result.text",
             "session_field": "session_id", "resume_args": ["--resume", "{session}"]}
        d.update(kw)
        return d

    def test_loads_json_and_python_plugins_and_reports_errors(self):
        self.write("a.json", self.spec())
        self.write("b.json", "{not json")
        self.write("c.json", self.spec(key="claude"))                 # 和内置的重名
        self.write("d.json", self.spec(key="Bad Key"))
        self.write("_off.json", self.spec(key="off"))                 # 以 _ 开头：不加载
        self.write("e.py", "from agents import CliAgent\n"
                           "class PyAgent(CliAgent):\n"
                           "    key, label, color = 'pyagent', 'Py Agent', '#abcdef'\n"
                           "    SPEC = {'exe': ['definitely-not-installed-xyz']}\n")
        self.write("f.py", "raise RuntimeError('boom')\n")
        r = agents.load_plugins(self.dir)
        self.assertEqual({x["key"] for x in r["loaded"]}, {"fakecli", "pyagent"})
        self.assertEqual({x["file"] for x in r["errors"]}, {"b.json", "c.json", "d.json", "f.py"})
        self.assertIn("已经有人用了", next(x["error"] for x in r["errors"] if x["file"] == "c.json"))
        built = agents.build_agents({"agents": {}, "gemini_backend": "cli"})
        self.assertIn("fakecli", built)
        self.assertIn("pyagent", built)
        st = built["fakecli"].status([])
        self.assertTrue(st["available"])
        self.assertEqual((st["plugin"], st["short"], st["color"]), ("a.json", "Fake", "#123456"))
        missing = built["pyagent"].status([])
        self.assertFalse(missing["available"])                       # 没装：右上角不显示
        self.assertFalse(built["pyagent"].INSTALLABLE)
        self.assertTrue(agents.ClaudeAgent.INSTALLABLE)

    def test_cli_agent_asks_resumes_and_reads_nested_json(self):
        cls = agents.make_cli_agent(self.spec(), "a.json")
        a = cls({})
        sessions = agents.ConversationSessions({}, lambda: None)
        out = a.ask("你好 & | ^", self.dir, False, 30, sessions=sessions)
        self.assertEqual(out, "echo:你好 & | ^")
        out2 = a.ask("第二句", self.dir, True, 30, sessions=sessions)
        self.assertEqual(out2, "echo:第二句")
        a.ask("换模型", self.dir, False, 30, model="m1", sessions=sessions)   # 会话按模型分开：新会话
        with open(self.log, encoding="utf-8") as f:
            calls = [__import__("json").loads(x) for x in f]
        self.assertIn("--ro", calls[0])
        self.assertNotIn("--resume", calls[0])
        self.assertNotIn("-m", calls[0])                             # default 模型不加 model_args
        self.assertIn("--rw", calls[1])
        self.assertEqual(calls[1][-2:], ["--resume", "s123"])
        self.assertEqual(calls[2][-2:], ["-m", "m1"])
        self.assertEqual(sessions.get(a.session_key("default")), "s123")

    def test_cli_agent_text_output_and_prompt_arg_rules(self):
        cls = agents.make_cli_agent({"key": "plain", "exe": ["x"], "output": "text"})
        text, sid = cls({}).parse_output("\x1b[32mhello\x1b[0m\n")
        self.assertEqual((text, sid), ("hello\n", None))
        with self.assertRaises(ValueError):
            agents.make_cli_agent({"key": "argy", "exe": ["x"], "prompt_via": "arg", "args": ["-p"]})
        arg = agents.make_cli_agent({"key": "argy", "exe": ["x"], "prompt_via": "arg", "args": ["-p", "{prompt}"]})({})
        cmd, stdin = arg.build_cmd(r"C:\x\tool.exe", "hi there", "", False, self.dir, None)
        self.assertEqual((cmd, stdin), ([r"C:\x\tool.exe", "-p", "hi there"], ""))
        with self.assertRaises(AgentError):
            arg.build_cmd(r"C:\x\tool.cmd", "hi & calc", "", False, self.dir, None)   # .cmd 会经过 cmd 改写
        for bad in ({"key": "k1", "exe": ["x"], "output": "xml"}, {"key": "k1", "exe": ["x"], "models": ["a b"]},
                    {"key": "k1"}, {"key": "k1", "exe": [1]}, {"key": "K", "exe": ["x"]}):
            with self.assertRaises(ValueError):
                agents.make_cli_agent(bad)

    def test_shipped_examples_are_valid(self):
        ex = os.path.join(TARGET, "docs", "plugin-examples")
        r = agents.load_plugins(ex)
        self.assertEqual(r["errors"], [])
        self.assertEqual({x["key"] for x in r["loaded"]}, {"echo-test", "mycli", "mytool"})


if __name__ == "__main__":
    print("测试对象：", os.path.abspath(agents.__file__))
    unittest.main(verbosity=2)
