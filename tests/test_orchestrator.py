"""orchestrator.py 单元测试（纯内存/临时目录，不调用真实智能体）。"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

PROJECT_ROOT = os.environ.get("ROUNDTABLE_AGENTS_DIR") or os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))  # 本检出根目录
import sandbox_tmp  # noqa: E402,F401  （Windows 沙箱下让 tempfile 建的临时目录可写）

from agents import AgentCancelled, AgentError, AgentTimeout, ClaudeAgent, CodexAgent  # noqa: E402
import orchestrator  # noqa: E402
from orchestrator import Job, Orchestrator, ROOT, clip, parse_verdict  # noqa: E402


def make_engine(mode: str, members: list[str], workspace: str, opts: dict | None = None, store_dir=None):
    engine = object.__new__(Orchestrator)
    engine._lock = threading.Lock()
    engine.agents = {}
    for k in members:
        m = Mock()
        m.label = k
        m.default_model.return_value = "mock-model"
        engine.agents[k] = m
    engine.workspace = workspace
    engine.service_root = os.path.join(workspace, "test-app")
    engine.cfg = {"timeout": 30}
    engine.store_dir = store_dir
    job = Job(mode, "sample", members, [], dict({"rounds": 1}, **(opts or {})), store_dir=store_dir)
    engine.jobs = {job.id: job}
    return engine, job


class SelectedFileScope(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.workspace = base / "shared"
        self.workspace.mkdir()
        self.selected = base / "doc.txt"
        self.sibling = base / "other.txt"
        self.selected.write_text("old")
        self.sibling.write_text("private")
        self.engine, self.job = make_engine("direct", ["a"], str(self.workspace),
                                            opts={"paths": [str(self.selected)], "write": True})
        self.job.record_attachment_paths([str(self.selected)])

    def change(self, prompt, workspace, write, timeout, handle, **kwargs):
        folders = list(map(Path, kwargs["extra_dirs"]))
        self.assertNotIn(self.selected.parent, folders)
        self.assertEqual(len(folders), 1)
        self.copy = folders[0] / self.selected.name
        self.assertEqual(list(folders[0].iterdir()), [self.copy])
        self.assertIn(str(self.copy), prompt)
        self.assertNotIn(str(self.selected), prompt)
        self.copy.write_text("new")
        (self.copy.parent / self.sibling.name).write_text("unselected")
        return str(self.copy)

    def ask(self, side_effect):
        self.engine.agents["a"].ask.side_effect = side_effect
        return self.engine.ask(self.job, "a", self.engine._task_text(self.job), "测试")

    def test_readonly_debate_supplies_literal_attachment_paths_to_the_seat(self):
        reference = self.workspace.parent / "带空格的 参考目录"
        reference.mkdir()
        upload = self.workspace / "uploads" / "sample 添付.pdf"
        upload.parent.mkdir()
        upload.touch()
        self.job.mode = "debate"
        self.job.opts.update(write=False, paths=[str(reference)])
        self.job.files = ["uploads/" + upload.name]

        self.engine.agents["a"].ask.return_value = "完成"
        self.assertEqual(self.ask(None), "完成")
        args, kwargs = self.engine.agents["a"].ask.call_args
        self.assertFalse(args[2])  # write
        self.assertEqual(kwargs["extra_dirs"], [str(reference)])
        for body in (args[0], kwargs["fresh_prompt"]):
            self.assertIn("- 文件夹：" + str(reference), body.splitlines())
            self.assertIn("- 文件：" + str(upload), body.splitlines())

    def test_only_changed_selection_is_copied_back(self):
        self.assertEqual(self.ask(self.change), str(self.selected))
        self.assertEqual(self.selected.read_text(), "new")
        self.assertEqual(self.sibling.read_text(), "private")
        self.assertFalse(self.copy.exists())

    def test_failed_or_readonly_runs_discard_copy(self):
        def failed(*args, **kwargs):
            self.change(*args, **kwargs)
            raise AgentError("测试失败")
        self.assertIsNone(self.ask(failed))
        self.assertEqual(self.selected.read_text(), "old")
        self.job.opts["write"] = False
        self.assertEqual(self.ask(self.change), str(self.selected))
        self.assertEqual(self.selected.read_text(), "old")

    def test_user_edit_wins_over_changed_copy(self):
        def concurrent(*args, **kwargs):
            out = self.change(*args, **kwargs)
            self.selected.write_text("user change")
            return out
        self.assertIsNone(self.ask(concurrent))
        self.assertEqual(self.selected.read_text(), "user change")
        self.assertEqual(self.sibling.read_text(), "private")

    def test_second_file_failure_rolls_back_first(self):
        from tools import attachment_scope
        replace = attachment_scope._replacement
        def fail_second(source, temp):
            if source == self.sibling:
                raise PermissionError("测试文件被占用")
            replace(source, temp)
        with attachment_scope.SelectedFiles([self.selected, self.sibling]) as files:
            for copy, _, _ in files.copies.values():
                copy.write_text("new content")
            with patch.object(attachment_scope, "_replacement", side_effect=fail_second), self.assertRaises(ValueError):
                files.publish()
        self.assertEqual(self.selected.read_text(), "old")
        self.assertEqual(self.sibling.read_text(), "private")

    def test_isolated_write_receives_readable_copy_without_writeback(self):
        tree = self.workspace / "member"
        tree.mkdir()
        self.job.mode = "collab"
        self.job.opts["isolate"] = True
        self.job.turn_prompt = "Describe your change in German."
        def member(prompt, workspace, write, timeout, handle, **kwargs):
            self.assertNotIn("请用中文回答", kwargs["preamble"])
            self.assertIn(orchestrator.REPLY_LANGUAGE, prompt)
            self.assertIn(self.job.turn_prompt, prompt)
            self.assertEqual(kwargs["extra_dirs"], [str(tree)])
            copy = Path(kwargs["read_paths"][0])
            self.assertNotEqual(copy, self.selected)
            self.assertIn(str(copy), prompt)
            self.assertEqual(copy.read_text(), "old")
            copy.write_text("discarded")
            return "完成"
        self.engine.agents["a"].ask.side_effect = member
        self.assertEqual(self.engine.ask(self.job, "a", self.engine._task_text(self.job), "测试", dirs=[str(tree)]), "完成")
        self.assertEqual(self.selected.read_text(), "old")


class TestFourSeatTie(unittest.TestCase):
    refs = ["T1-R1-a", "T1-R1-b"]

    def run_tie(self, verify):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.engine, job = make_engine("debate", list("abcd"), tmp.name, store_dir=tmp.name)
        self.job = job
        job.turns = 1
        job.emit("user", "user", "选一个可原样执行的稿件")
        def answer(_job, calls, write):
            self.assertFalse(write)
            answers = {}
            for k, prompt, title in calls:
                if "各自回答" in title:
                    answers[k] = {"a": "表决稿：停机一次", "b": "表决稿：持续维护"}.get(k, "表决稿：无")
                elif "反驳与修正" in title:
                    ref = self.refs[int(k in "cd")]
                    answers[k] = f"首选理由：便于实施\n表决：同意 {'、'.join(self.refs)}\n首选：{ref}\n立场：不变"
                else:
                    answers[k] = verify(k, prompt, title)
            return answers
        with patch.object(self.engine, "parallel", side_effect=answer):
            self.engine._run(job)
        return job

    def test_unconfirmed_receipts_keep_full_ballots_for_explicit_choice_after_reload(self):
        job = self.run_tie(lambda *_: None)
        self.assertEqual(job.state, "needs_input")
        decision = job.opts.get("tie_decision", {})
        self.assertEqual(decision.get("reason"), "unconfirmed")
        self.assertEqual([row["preferred"] for row in decision["candidates"]], [2, 2])
        self.assertEqual({row["text"] for row in decision["candidates"]}, {"停机一次", "持续维护"})
        self.engine.jobs[job.id] = job = Job.load(os.path.join(job.store_dir, job.id + ".json"), job.store_dir)
        self.assertFalse(self.engine.resolve_debate_tie(job.id, "select", self.refs[0], decision_id="stale")[0])
        self.assertTrue(self.engine.resolve_debate_tie(job.id, "pause", decision_id=decision["decision_id"])[0])
        self.assertEqual(job.opts["tie_decision"]["status"], "paused")
        self.assertTrue(self.engine.resolve_debate_tie(job.id, "select", self.refs[1], decision_id=decision["decision_id"])[0])
        self.assertTrue(self.engine.resolve_debate_tie(job.id, "select", self.refs[1], decision_id=decision["decision_id"])[0])
        self.assertEqual(job.state, "done")
        self.assertEqual(job.opts["tie_decision"]["selected"], self.refs[1])
        self.assertIn("持续维护", job.events[-1]["text"])

    def test_interrupted_verification_restores_choices_and_clears_running_seat(self):
        job = self.run_tie(lambda *_: None)
        old = job.opts["tie_decision"]["decision_id"]
        job.opts["tie_decision"].update(status="checking")
        job.state = "running"
        job.set_agent_state("a", "running")
        job.save()
        restored = Job.load(os.path.join(job.store_dir, job.id + ".json"), job.store_dir)
        self.assertEqual(restored.state, "needs_input")
        self.assertEqual(restored.opts["tie_decision"]["reason"], "unconfirmed")
        self.assertNotEqual(restored.opts["tie_decision"]["decision_id"], old)
        self.assertEqual(restored.agent_state["a"]["state"], "interrupted")

    def test_only_explicit_preferences_are_available_in_the_selected_scope(self):
        note = "只有需要轮值人员到场时，优先选在线方案"
        for scope in ("task", "conversation", "workspace"):
            with self.subTest(scope=scope):
                source = self.run_tie(lambda *_: None)
                engine = self.engine
                key = source.opts["tie_decision"]["decision_id"]
                success, message = engine.resolve_debate_tie(source.id, "select", self.refs[0], note, key, scope)
                self.assertTrue(success, message)
                restored = Job.load(os.path.join(source.store_dir, source.id + ".json"), source.store_dir)
                engine.jobs[source.id] = restored
                restored.opts = {}  # 下一次提问会替换本轮选项
                other = Job("debate", "另一次发布", list("abcd"), [], {})
                engine.jobs[other.id] = other
                self.assertEqual(note in engine._tie_user_texts(restored), scope != "task")
                self.assertEqual(note in engine._tie_user_texts(other), scope == "workspace")
                engine.workspace = os.path.join(engine.workspace, "另一工作区")
                self.assertNotIn(note, engine._tie_user_texts(other))


class TestIsolatedDeliverySummary(unittest.TestCase):
    def test_directory_check_only_changes_status_if_delivery_otherwise_succeeded(self):
        for uncertain, member_failed, expected in ((True, False, "partial"), (False, False, "done"), (True, True, "partial")):
            with self.subTest(uncertain=uncertain, failed=member_failed), tempfile.TemporaryDirectory() as ws:
                engine, job = make_engine("collab", ["a", "b"], ws, {"write": True, "isolate": True})
                iso = {"host": ws, "merged": ws, "repo": ws, "wt": {"a": ws, "b": ws}, "tag": "test",
                       "merged_ok": True, "delivered": "H", "cleanup_unverified": uncertain,
                       "cleanup_note": "主持人的路径暂时无法访问" if uncertain else "成员 a 的额外报告留在工作目录"}
                plan = json.dumps({"tasks": [{"agent": k, "task": k, "files": [k]} for k in job.targets]})
                with patch.object(engine, "ask", side_effect=[plan, "总结"]), \
                        patch.object(engine, "parallel", return_value={"a": "ok", "b": None if member_failed else "ok"}), \
                        patch.object(engine, "_worktrees_setup", return_value=iso), \
                        patch.object(engine, "_retain_failed_worktrees"), patch.object(engine, "_worktrees_merge", return_value=""), \
                        patch.object(engine, "_worktrees_host", return_value=""), patch.object(engine, "_worktrees_cleanup", return_value="已交付 H"):
                    engine._run(job)
                self.assertEqual(job.state, expected)
                self.assertIn(iso["cleanup_note"], job.events[-1]["text"])
                self.assertEqual(job.summary().get("pending_directory_check", False), uncertain and not member_failed)


class RecordingSeat(CodexAgent):
    """模拟可续接的席位；沿用 Codex 区分模型、复用不同推理强度的会话规则。"""

    def __init__(self, key):
        super().__init__({"model": "test-model@high"})
        self.key = self.label = key
        self.prompts = []
        self.fail_calls = set()
        self.replies = {}

    def ask(self, prompt, workspace, write, timeout, handle, *, model, sessions, **kwargs):
        self.prompts.append(prompt)
        number = len(self.prompts)
        if number in self.fail_calls:
            raise AgentError("模拟未完成的调用")
        key = self.session_key(model)
        if not sessions.get(key):
            sessions.set(key, f"session-{key}", self.label)
        return self.replies.get(number, f"【{self.key}发言{number}】")


class TestDebateCatchUp(unittest.TestCase):
    old_tool_reply = ('<｜｜DSML｜｜ calls><｜｜DSML｜｜ invoke name="glob">'
                      '</｜｜DSML｜｜ invoke></｜｜DSML｜｜ calls>')

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.seats = {name: RecordingSeat(name) for name in ("codex", "peer", "newcomer")}
        self.engine = Orchestrator(self.seats, tmp.name, {"auto_resume_quota": False},
                                   os.path.join(tmp.name, "jobs"))

    def turn(self, mode, prompt, members, opts=None, job=None):
        job = self.engine.start(mode, prompt, members, [], opts or {}, conv_id=job.id if job else None)
        job._thread.join(5)
        self.assertFalse(job._thread.is_alive())
        return job

    def test_language_follows_current_user_across_sessions_and_interface_languages(self):
        seat = self.seats["codex"]
        with patch.object(seat, "ask", wraps=seat.ask) as asked:
            self.engine.cfg["language"] = "zh"
            english = "Why did the build fail?"
            job = self.turn("direct", english, ["codex"])
            self.engine.cfg["language"] = "en"
            override = "用法语解释这个错误，只保留代码里的英文。"
            self.turn("review", override, ["codex", "peer"], {"lead": "codex", "rounds": 1}, job)
        self.assertGreater(len(asked.call_args_list), 1)
        for i, call in enumerate(asked.call_args_list):
            for body in (call.args[0], call.kwargs["fresh_prompt"]):
                self.assertIn(orchestrator.REPLY_LANGUAGE, body)
                self.assertIn(override if i else english, body)
            self.assertNotIn("请用中文回答", call.kwargs["preamble"])
        review = self.seats["peer"].prompts[0]
        self.assertIn("结论：通过", review)
        self.assertIn(orchestrator.REPLY_LANGUAGE, review)

    def test_followup_skips_old_deepseek_tool_card_and_keeps_other_history(self):
        job = self.turn("direct", "先核对资料", ["peer"])
        job.emit("deepseek", "output", self.old_tool_reply, "回复")
        old_index = job.events[-1]["i"]
        job.emit("deepseek", "output", "资料不全。", "回复")
        self.turn("direct", "请接着核对", ["newcomer"], job=job)
        prompt = self.seats["newcomer"].prompts[0]
        self.assertNotIn(self.old_tool_reply, prompt)
        self.assertIn("资料不全。", prompt)
        self.assertIn("【peer发言1】", prompt)
        self.assertEqual(job.events[old_index]["text"], self.old_tool_reply)
        self.assertEqual(job.events[old_index]["kind"], "output")

    def test_cancelled_debate_agenda_skips_old_tool_card_and_keeps_event_references(self):
        self.seats["codex"].replies[3] = "共识：保留导出\n分歧：是否支持批量导出"
        job = self.turn("debate", "导出怎么做", ["codex", "peer"], {"lead": "codex"})
        job.emit("user", "user", "继续讨论分歧", "辩论")
        stage = "第 1 轮 · 各自回答"
        for key, answer in (("deepseek", self.old_tool_reply), ("peer", "支持分批导出。")):
            job.emit(key, "start", "", stage)
            job.emit(key, "output", answer, stage)
        peer_index = job.events[-1]["i"]
        job.emit("system", "info", "已取消")
        self.turn("debate", "继续讨论分歧", ["codex", "newcomer"], {"lead": "codex"}, job)
        prompt = self.seats["newcomer"].prompts[0]
        self.assertIn("deepseek 没有交回发言", prompt)
        self.assertNotIn(self.old_tool_reply, prompt)
        self.assertIn(f"peer 第 1 轮（事件 {peer_index}）", prompt)
        self.assertIn("支持分批导出。", prompt)

    def test_reopened_incremental_summary_includes_original_language_request(self):
        seat = self.seats["codex"]
        request = "Summarize the risks in Japanese."
        job = self.turn("direct", request, ["codex"])
        with patch.object(seat, "ask", wraps=seat.ask) as asked:
            self.engine.ask(job, "codex", "既有汇总和新增材料", "补充汇总", card_summary=True)
        resumed, fresh = asked.call_args.args[0], asked.call_args.kwargs["fresh_prompt"]
        self.assertNotIn(request, resumed)
        self.assertIn(orchestrator.REPLY_LANGUAGE, resumed)
        self.assertIn(request, fresh)
        self.assertIn(orchestrator.REPLY_LANGUAGE, fresh)

    def test_tie_revision_uses_new_user_constraints_for_language(self):
        seat = self.seats["codex"]
        job = self.turn("direct", "请汇总风险", ["codex"])
        request = "Please revise the response in Spanish."
        job.emit("user", "user", request, "本次平票修订要求")
        with patch.object(seat, "ask", wraps=seat.ask) as asked:
            stage = orchestrator.debate_tie_flow.VerificationPrompt("请核对原稿，按协议提交 JSON。")
            self.engine.ask(job, "codex", stage, "平票 · 原文核实")
        for body in (asked.call_args.args[0], asked.call_args.kwargs["fresh_prompt"]):
            self.assertIn(request, body)
            self.assertIn(orchestrator.REPLY_LANGUAGE, body)

    def test_debate_rebuttals_and_chair_only_receive_unseen_speeches(self):
        job = self.turn("debate", "谁能接受这个方案", list(self.seats), {"lead": "codex", "rounds": 2})
        self.assertEqual(job.state, "done")
        for key, seat in self.seats.items():
            self.assertIn("谁能接受这个方案", seat.prompts[0])
            for previous_round in (1, 2):
                rebuttal = seat.prompts[previous_round]
                self.assertNotIn(f"【{key}发言{previous_round}】", rebuttal)
                for other in self.seats.keys() - {key}:
                    self.assertEqual(rebuttal.count(f"【{other}发言{previous_round}】"), 1)
        chair = self.seats["codex"].prompts[-1]
        self.assertIn("主席", chair)
        for key in self.seats:
            for number in (1, 2):
                self.assertNotIn(f"【{key}发言{number}】", chair)
        self.assertNotIn("【codex发言3】", chair)
        for other in ("peer", "newcomer"):
            self.assertRegex(chair, rf"第\s*3\s*轮[^\n]*{other}[^\n]*\n+【{other}发言3】")

    def test_only_deepseek_opening_enables_native_lookup_budget(self):
        deepseek = RecordingSeat("deepseek")
        self.engine.agents["deepseek"] = deepseek
        with patch.object(deepseek, "ask", wraps=deepseek.ask) as asked:
            self.turn("debate", "查询 GitHub，评估项目的新进展", ["deepseek", "peer"],
                      {"lead": "deepseek", "rounds": 1, "models": {"deepseek": "test-model@max"}})
        calls = asked.call_args_list
        self.assertEqual([bool(c.kwargs.get("deepseek_debate_opening")) for c in calls], [True, False, False])
        self.assertEqual([bool(c.kwargs.get("deepseek_web_first")) for c in calls], [True, False, False])
        self.assertTrue(all(c.kwargs["model"] == "test-model@max" for c in calls))

    def test_timeout_checkpoint_is_archived_as_provisional_and_cannot_supply_a_ballot(self):
        deepseek = RecordingSeat("deepseek")
        self.engine.agents["deepseek"] = deepseek
        seat_ask = deepseek.ask
        def answer(prompt, *args, **options):
            if options.get("deepseek_debate_opening"):
                options["stats"].update(_deepseek_stage_timeout=True, _session_id="")
                options["sessions"].set(deepseek.session_key(options["model"]), "older-session", "旧会话")
                return "阶段结论：支持先核对现有覆盖范围。"
            return seat_ask(prompt, *args, **options)
        with patch.object(deepseek, "ask", side_effect=answer):
            job = self.turn("debate", "核对覆盖范围", ["deepseek", "peer"], {"lead": "deepseek", "rounds": 1})
        entry = next(e for e in job.events if e["agent"] == "deepseek" and e["kind"] == "output")
        self.assertIn("超时，已保留阶段结论", entry["title"])
        self.assertEqual(entry["session_id"], "")
        self.assertIn("上一轮没有明确列出可表决的具体方案", deepseek.prompts[0])

    def test_dispute_followup_has_standalone_agenda_without_replaying_the_previous_debate(self):
        codex = self.seats["codex"]
        codex.replies[1] = "【已经议定的整篇旧发言】" + "旧论证" * 400
        codex.replies[3] = ("## 共识：各方都同意的点\n保留导出。\n"
                            "## 分歧：还没谈拢的点\n是否允许批量操作？\n"
                            "## 建议结论\n【不应把整篇主席结论也补发一次】")
        job = self.turn("debate", "设计导出界面", ["codex", "peer"], {"lead": "codex"})
        with patch.object(self.seats["newcomer"], "ask", wraps=self.seats["newcomer"].ask) as newcomer, \
                patch.object(codex, "ask", wraps=codex.ask) as chair:
            self.turn("debate", "保留共识，继续讨论分歧", ["codex", "newcomer"],
                      {"lead": "codex", "models": {"codex": "test-model@max"}}, job)
        for call in [*newcomer.call_args_list, *chair.call_args_list]:
            # 各家若原生续接失效，重开时的完整提示也不需读两遍旧辩论。
            prompt = call.kwargs["fresh_prompt"]
            for required in ("保留导出", "是否允许批量操作", "设计导出界面"):
                self.assertIn(required, prompt)
            for redundant in ("【已经议定的整篇旧发言】", "【不应把整篇主席结论也补发一次】"):
                self.assertNotIn(redundant, prompt)
                self.assertNotIn(redundant, call.args[0])
        self.assertTrue(all(c.kwargs["model"] == "test-model@max" for c in chair.call_args_list))

    def test_missing_native_session_reopens_with_full_rebuttal(self):
        claude = ClaudeAgent({"model": "test-model@high"})
        self.engine.agents["claude"] = claude
        calls = []
        replies = iter(("【Claude初稿】", "【Claude修订】", "【Claude综合】"))

        def mock_cli(cmd, prompt, *args):
            flag = "--resume" if "--resume" in cmd else "--session-id"
            calls.append((flag, cmd[cmd.index(flag) + 1], prompt))
            if len(calls) == 2:
                raise AgentError("No conversation found")
            return json.dumps({"type": "result", "result": next(replies)}), ""

        with patch.object(claude, "find", return_value="fake-claude"), \
                patch.object(claude, "build_cmd", return_value=(["fake-claude"], self.engine.workspace)), \
                patch("agents._run_stream", side_effect=mock_cli):
            job = self.turn("debate", "核对附件的结论", ["claude", "peer"], {"lead": "claude"})
        self.assertEqual(job.state, "done")
        first, failed_resume, fresh, resumed = calls
        self.assertEqual([call[0] for call in calls], ["--session-id", "--resume", "--session-id", "--resume"])
        self.assertEqual(first[1], failed_resume[1])
        self.assertNotEqual(first[1], fresh[1])
        self.assertEqual(fresh[1], resumed[1])
        self.assertIn(self.engine.workspace, first[2])
        self.assertNotIn("【Claude初稿】", failed_resume[2])
        self.assertIn("【peer发言1】", failed_resume[2])
        for needed in (self.engine.workspace, "核对附件的结论", "【Claude初稿】", "【peer发言1】"):
            self.assertIn(needed, fresh[2])
        self.assertIn("【peer发言2】", resumed[2])

    def test_same_model_different_effort_skips_history_seen_by_chair(self):
        job = self.turn("debate", "第一场议题", ["codex", "peer"], {"lead": "codex"})
        self.assertEqual(job.state, "done")
        self.assertIn("【peer发言2】", self.seats["codex"].prompts[-1])
        self.engine = Orchestrator(self.seats, self.engine.workspace, self.engine.cfg, self.engine.store_dir)
        self.turn("direct", "第二场议题", ["codex"], {"models": {"codex": "test-model@max"}}, job)
        prompt = self.seats["codex"].prompts[-1]
        self.assertIn("第二场议题", prompt)
        self.assertNotIn("【peer发言1】", prompt)
        self.assertNotIn("【peer发言2】", prompt)

    def test_failed_chair_keeps_unseen_parallel_reply_for_followup(self):
        self.seats["codex"].fail_calls.add(3)  # 主席综合未完成，只确认收到过第一轮的同席答复
        peer_finished = threading.Event()
        emit = Job.emit

        def finish_peer_before_chair(job, agent, kind, text, title="", **kwargs):
            if kind == "output" and text == "【codex发言2】":
                self.assertTrue(peer_finished.wait(2))
            result = emit(job, agent, kind, text, title, **kwargs)
            if kind == "output" and text == "【peer发言2】":
                peer_finished.set()
            return result

        # 同席先结束，但主席这一次请求已发出，自己的回复时间不能代表已见进度。
        with patch.object(Job, "emit", finish_peer_before_chair):
            job = self.turn("debate", "第一场议题", ["codex", "peer"], {"lead": "codex"})
        self.assertEqual(job.state, "partial")
        self.assertIn("【peer发言1】", self.seats["codex"].prompts[1])
        self.turn("direct", "接着讨论", ["codex", "newcomer"], job=job)
        prompt = self.seats["codex"].prompts[-1]
        self.assertEqual(prompt.count("【peer发言2】"), 1)
        self.assertNotIn("【peer发言1】", prompt)
        new_prompt = self.seats["newcomer"].prompts[-1]
        for text in ("第一场议题", "【peer发言1】", "【peer发言2】", "【codex发言2】"):
            self.assertIn(text, new_prompt)

    def test_chair_receives_only_missing_edges_of_long_replies(self):
        regions = {"peer": "甲乙丙丁戊", "newcomer": "天地玄黄宇"}
        for seat, (left, before, middle, after, right) in regions.items():
            self.seats[seat].replies[2] = left * 2500 + before * 500 + middle * 1800 + after * 500 + right * 2500
        job = self.turn("debate", "审查长文", list(self.seats), {"lead": "codex"})
        self.assertEqual(job.state, "done")
        chair_prompt = self.seats["codex"].prompts[-1]
        self.turn("direct", "补充意见", ["codex"], job=job)
        followup = self.seats["codex"].prompts[-1]
        for left, before, middle, after, right in regions.values():
            with self.subTest(reply=left):
                self.assertIn(left * 2500, chair_prompt)
                self.assertIn(right * 2500, chair_prompt)
                self.assertNotIn(before * 500, chair_prompt)
                self.assertNotIn(after * 500, chair_prompt)
                self.assertEqual(followup.count(before * 500), 1)
                self.assertEqual(followup.count(after * 500), 1)
                for previously_seen in (left, right):
                    self.assertEqual(followup.count(previously_seen * 8), 0)
                self.assertEqual(followup.count(middle * 8), 0)  # 中段超过单条补发上限

    def test_failed_attempt_does_not_consume_history_on_same_turn_retry(self):
        job = self.turn("direct", "先建立会话", ["codex"])
        self.turn("direct", "另一席接手", ["peer"], job=job)
        self.seats["codex"].fail_calls.add(2)
        with patch.object(self.engine, "_run"):
            self.turn("direct", "请复核", ["codex"], job=job)
        self.assertIsNone(self.engine.ask(job, "codex", "请复核", "复核"))
        self.assertIsNotNone(self.engine.ask(job, "codex", "再试一次", "重试"))
        failed, retried = self.seats["codex"].prompts[-2:]
        for prompt in (failed, retried):
            self.assertIn("另一席接手", prompt)
            self.assertIn("【peer发言1】", prompt)

    def test_new_model_catches_up_without_invalidating_original_session(self):
        job = self.turn("debate", "原始议题", ["codex", "peer"], {"lead": "codex"})
        self.turn("direct", "换模型继续", ["codex"], {"models": {"codex": "other-model@high"}}, job)
        fresh = self.seats["codex"].prompts[-1]
        self.assertIn("原始议题", fresh)
        self.assertIn("【peer发言1】", fresh)
        self.assertIn("【peer发言2】", fresh)
        self.turn("direct", "回到原模型", ["codex"], job=job)
        resumed = self.seats["codex"].prompts[-1]
        self.assertNotIn("【peer发言1】", resumed)
        self.assertNotIn("【peer发言2】", resumed)
        self.assertIn("换模型继续", resumed)


class TestOrchestratorFixes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = os.path.join(self._tmp.name, "workspace")
        self.store = os.path.join(self._tmp.name, "jobs")
        os.makedirs(self.ws, exist_ok=True)
        os.makedirs(self.store, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    # ---------- 审查汇总前三项验证（assert 版） ----------
    def test_01_single_member_failure_is_error(self):
        """对应审查汇总验证 1（第 13 项）：唯一成员抛 AgentError，终态必须是 error。"""
        engine, job = make_engine("direct", ["a"], self.ws)
        engine.agents["a"].ask.side_effect = AgentError("offline")
        engine._run(job)
        assert job.state == "error", f"expected error, got {job.state}"
        assert any(e["kind"] == "error" and "a" in e["text"] for e in job.events)

    def test_review_passes_the_selected_answer_timeout_to_author_and_reviewers(self):
        for cfg, expected in (({}, None), ({"timeout": 0}, None), ({"timeout": 900}, 900)):
            with self.subTest(config=cfg):
                engine, job = make_engine("review", ["codex", "reviewer"], self.ws)
                engine.cfg = cfg
                engine.agents["codex"].ask.return_value = "Initial draft"
                engine.agents["reviewer"].ask.return_value = "结论：通过"
                engine._run(job)
                self.assertEqual(job.state, "done")
                for seat in engine.agents.values():
                    self.assertEqual(seat.ask.call_args.args[3], expected)

    def test_02_review_mixed_verdict_triggers_revision(self):
        """对应审查汇总验证 2（第 12 项）：正文提到通过但末行要求修改，必须进入作者修订。"""
        engine, job = make_engine("review", ["a", "b"], self.ws)
        engine.ask = Mock(return_value="draft")
        verdict = "\u7ed3\u8bba\uff1a"
        engine.parallel = Mock(
            return_value={
                "b": "previous " + verdict + "\u901a\u8fc7\n" + verdict + "\u9700\u8981\u4fee\u6539"
            }
        )
        engine._run(job)
        assert engine.ask.call_count >= 2, f"expected >=2 author calls, got {engine.ask.call_count}"
        assert "最终修订待复审" in job.events[-1]["text"]

    def test_03_review_duplicate_roster_returns_error(self):
        """对应审查汇总验证 3（第 14 项）：重复成员导致无独立审查者，必须返回 error。"""
        engine, job = make_engine("review", ["a", "a"], self.ws)
        engine.ask, engine.parallel = Mock(return_value="draft"), Mock()
        engine._run(job)
        assert job.state == "error", f"expected error, got {job.state}"
        assert engine.parallel.call_count == 0
        assert engine.ask.call_count == 0

    # ---------- 第 12 项：末行结论解析 ----------
    def test_parse_verdict_rules(self):
        assert parse_verdict("正文\n结论：通过") == "通过"
        assert parse_verdict("正文\n**结论：通过**\n  ") == "通过"
        assert parse_verdict("结论：通过\n结论：需要修改") == "需要修改"
        assert parse_verdict("结论：通过，但还有两点建议") == "待确认"
        assert parse_verdict("没有写结论") == "待确认"
        assert parse_verdict("") == "待确认"
        assert parse_verdict("正文\n结论：通过。") == "待确认"  # 带句号不算标准格式

    def test_unconfirmed_verdict_not_counted_as_pass(self):
        engine, job = make_engine("review", ["a", "b"], self.ws)
        engine.ask = Mock(return_value="draft")
        engine.parallel = Mock(return_value={"b": "我觉得差不多了（未按格式写结论）"})
        engine._run(job)
        assert engine.ask.call_count == 2
        assert any("待确认" in e["text"] for e in job.events)

    # ---------- 第 13 / 26 / 45 项：部分失败、超时隔离、取消终态、parallel 异常隔离 ----------
    def test_direct_partial_failure_and_timeout_isolation(self):
        engine, job = make_engine("direct", ["a", "b"], self.ws)
        engine.agents["a"].ask.side_effect = AgentTimeout("超时（30 秒）")
        engine.agents["b"].ask.return_value = "ok"
        engine._run(job)
        assert job.state == "partial", f"expected partial, got {job.state}"
        assert not job.handle.cancelled
        assert "a" in job.events[-1]["text"]

    def test_parallel_isolates_unexpected_exception(self):
        engine, job = make_engine("direct", ["a", "b"], self.ws)
        orig_ask = engine.ask

        def flaky(j, k, p, t, write=None):
            if k == "a":
                raise RuntimeError("boom")
            return orig_ask(j, k, p, t, write=write)

        engine.ask = flaky
        engine.agents["b"].ask.return_value = "ok"
        engine._run(job)
        assert job.state == "partial"
        assert "a" in job.events[-1]["text"]

    def test_cancel_results_in_cancelled_not_error(self):
        engine, job = make_engine("direct", ["a", "b"], self.ws)
        job.handle.cancelled = True
        engine._run(job)
        assert job.state == "cancelled", f"expected cancelled, got {job.state}"

        engine2, job2 = make_engine("direct", ["a"], self.ws)
        engine2.agents["a"].ask.side_effect = AgentCancelled("已取消")
        engine2._run(job2)
        assert job2.state == "cancelled", f"expected cancelled, got {job2.state}"

    # ---------- 第 16 项：截断提示与全文另存 ----------
    def test_clip_note_and_round_doc_persistence(self):
        long_text = "x" * 200
        clipped = clip(long_text, 40)
        assert "已截断，原文共 200 字" in clipped

        engine, job = make_engine("review", ["a", "b"], self.ws)
        seen_prompts = []

        def fake_ask(j, k, prompt, title, write=None):
            seen_prompts.append((k, title, prompt))
            if k == "a":
                return "A" * 13000
            return "B" * 7000 + "\n结论：需要修改"

        engine.ask = fake_ask
        engine._run(job)

        turn_dir = os.path.join(self.ws, ".roundtable", job.id, f"t{job.turns}")
        r0_author = os.path.join(turn_dir, "r0_a.md")
        r1_reviewer = os.path.join(turn_dir, "r1_b.md")
        r1_author = os.path.join(turn_dir, "r1_a.md")
        assert os.path.isfile(r0_author)
        assert os.path.isfile(r1_reviewer)
        assert os.path.isfile(r1_author)
        with open(r0_author, encoding="utf-8") as f:
            assert len(f.read()) == 13000
        reviewer_prompt = [p for k, _, p in seen_prompts if k == "b"][0]
        assert r0_author in reviewer_prompt
        assert "已截断，原文共 13000 字" in reviewer_prompt
        revise_prompt = [p for k, t, p in seen_prompts if k == "a" and "修改" in t][0]
        assert r1_reviewer in revise_prompt
        assert "已截断，原文共" in revise_prompt

    # ---------- 第 28 / 29 项：计划解析校验与可写模式禁止盲目降级 ----------
    def test_parse_plan_validation_and_writable_collab_stops_on_bad_plan(self):
        engine, job = make_engine("collab", ["a", "b"], self.ws, opts={"write": True})
        assert engine._parse_plan('```json\n{"tasks": "bad"}\n```', ["a", "b"]) == {}
        assert engine._parse_plan('```json\n{"tasks": ["bad"]}\n```', ["a", "b"]) == {}
        assert engine._parse_plan('```json\n{"tasks": [{"agent": 1, "task": "x"}]}\n```', ["a", "b"]) == {}
        assert engine._parse_plan('```json\n{"tasks": [{"agent": "a", "task": 123}]}\n```', ["a", "b"]) == {}
        assert engine._parse_plan(
            '```json\n{"tasks": [{"agent": "a", "task": "part1"}]}\n```', ["a", "b"]
        ) == {"a": "part1"}

        engine.agents["a"].ask.return_value = "无法按格式输出"
        engine.agents["b"].ask.return_value = "should not run"
        engine._run(job)
        assert job.state == "error"
        assert engine.agents["b"].ask.call_count == 0

    # ---------- 第 30 / 31 项：审查者全失败停止修订；作者修订失败标 partial ----------
    def test_incomplete_plan_stops_before_dispatch(self):
        for write in (False, True):
            with self.subTest(write=write):
                engine, job = make_engine("collab", ["a", "b", "c"], self.ws, {"write": write})
                engine.ask = Mock(return_value='{"tasks":[{"agent":"a","task":"one"}]}')
                engine._run(job)
                self.assertEqual(job.state, "error")
                self.assertIn("b、c", job.events[-1]["text"])
                engine.ask.assert_called_once()

    def test_review_all_reviewers_failed_stops_revision(self):
        engine, job = make_engine("review", ["a", "b", "c"], self.ws, opts={"rounds": 2})
        engine.ask = Mock(return_value="draft")
        engine.parallel = Mock(return_value={"b": None, "c": None})
        engine._run(job)
        assert job.state == "partial"
        assert engine.ask.call_count == 1
        assert "b" in job.events[-1]["text"] and "c" in job.events[-1]["text"]

    def test_review_revision_failed_marks_partial(self):
        engine, job = make_engine("review", ["a", "b"], self.ws, opts={"rounds": 3})
        engine.ask = Mock(side_effect=["draft", None])
        engine.parallel = Mock(return_value={"b": "有问题\n结论：需要修改"})
        engine._run(job)
        assert job.state == "partial"
        assert engine.parallel.call_count == 1
        assert "a" in job.events[-1]["text"]

    def test_review_uses_requested_rounds_for_unconfirmed_and_actionable_feedback(self):
        engine, job = make_engine("review", ["a", "b"], self.ws, {"rounds": 7})
        engine.ask = Mock(return_value="我会先核实已有材料里的数字")
        comments = ["列名是从旧表来的吗？我会查原表。", "尚有一处需要补证。\n结论：需要修改"]
        engine.parallel = Mock(side_effect=[{"b": comments[i % 2]} for i in range(7)])
        engine._run(job)
        self.assertEqual(engine.parallel.call_count, 7)
        self.assertEqual(engine.ask.call_count, 8)
        self.assertEqual(job.state, "partial")
        self.assertIn("最终修订待复审", job.events[-1]["text"])

    def test_review_stops_for_user_decision_at_draft_reviews_or_revision(self):
        question_a = "交付给客户的是含报价版还是匿名版？"
        question_b = "这份成果允许对外公开吗？"
        question_c = "交付日期以合同还是以新排期为准？"
        decision = "需要用户决定："
        for stage in ("draft", "reviews", "revision"):
            with self.subTest(stage=stage):
                engine, job = make_engine("review", ["a", "b", "c"], self.ws, {"rounds": 3})
                author_replies = {"draft": [decision + question_a], "reviews": ["初稿"],
                                  "revision": ["初稿", "先前的核查已完成。\n" + decision + question_a]}
                feedback = ({"b": decision + question_b, "c": decision + question_c} if stage == "reviews"
                            else {"b": "有一处数据待修。\n结论：需要修改", "c": "结论：通过"})
                engine.ask = Mock(side_effect=author_replies[stage])
                engine.parallel = Mock(return_value=feedback)
                engine._run(job)
                self.assertEqual(engine.ask.call_count, 2 if stage == "revision" else 1)
                self.assertEqual(engine.parallel.call_count, 0 if stage == "draft" else 1)
                for question in ((question_b, question_c) if stage == "reviews" else (question_a,)):
                    self.assertIn(question, job.events[-1]["text"])
                for args in engine.ask.call_args_list:
                    self.assertIn(decision, args.args[2])
                if stage != "draft":
                    for _, prompt, _ in engine.parallel.call_args.args[1]:
                        self.assertIn(decision, prompt)
                expected_docs = (["r1_b.md", "r1_c.md"] if stage == "reviews" else
                                 ["r0_a.md" if stage == "draft" else "r1_a.md"])
                for name in expected_docs:
                    self.assertTrue(os.path.isfile(os.path.join(self.ws, ".roundtable", job.id,
                                                                f"t{job.turns}", name)))

    def test_review_early_unanimous_approval_keeps_prior_failed_reviewer_visible(self):
        engine, job = make_engine("review", ["a", "b", "c"], self.ws, {"rounds": 20})
        engine.ask = Mock(return_value="修改后的成果")
        engine.parallel = Mock(side_effect=[{"b": None, "c": "结论：通过"},
                                            {"b": "结论：通过", "c": "结论：通过"}])
        engine._run(job)
        self.assertEqual(engine.parallel.call_count, 2)
        self.assertEqual(engine.ask.call_count, 2)
        self.assertEqual(job.state, "partial")
        self.assertIn("此前存在失败成员：b", job.events[-1]["text"])

    # ---------- 换一家接手：补上它没看到的对话 ----------
    def test_catch_up_for_agent_taking_over(self):
        codex, gemini = RecordingSeat("codex"), RecordingSeat("gemini")
        codex.replies[1] = "方案：图5从近似直线引箭头到310K"
        gemini.replies[1] = "已写入"
        engine = Orchestrator({"codex": codex, "gemini": gemini}, self.ws, {}, self.store)

        def ask_member(key, prompt, job=None):
            job = engine.start("direct", prompt, [key], [], {}, conv_id=job.id if job else None)
            job._thread.join(5)
            self.assertEqual(job.state, "done")
            return job

        job = ask_member("codex", "画两张图，加箭头")
        ask_member("gemini", "Gemini 你来接手写入", job)
        takeover = gemini.prompts[-1]
        self.assertIn("画两张图，加箭头", takeover)
        self.assertIn(codex.replies[1], takeover)
        self.assertEqual(takeover.count("Gemini 你来接手写入"), 1)

        ask_member("codex", "Codex 检查一下", job)
        resumed = codex.prompts[-1]
        self.assertIn("Gemini 你来接手写入", resumed)
        self.assertIn("已写入", resumed)
        self.assertNotIn("画两张图，加箭头", resumed)
        self.assertNotIn("方案：图5", resumed)

    # ---------- 第 36 项：start() 原子锁防并发续问 ----------
    def test_start_atomic_lock_prevents_concurrent_followup(self):
        engine = Orchestrator({"a": Mock(label="a", default_model=Mock(return_value="m"))}, self.ws, {}, self.store)
        with patch.object(engine, "_run"):
            job = engine.start("direct", "first", ["a"], [], {})
            with job.lock:
                job.state = "done"

            results = []
            barrier = threading.Barrier(4)

            def worker():
                barrier.wait()
                try:
                    engine.start("direct", "next", ["a"], [], {}, conv_id=job.id)
                    results.append("ok")
                except ValueError:
                    results.append("busy")

            threads = [threading.Thread(target=worker) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            assert results.count("ok") == 1, f"expected 1 success, got {results}"
            assert results.count("busy") == 3
            assert job.turns == 2

    # ---------- 第 37 / 42 / 43 项：快照、删除不复活、保存失败保留 .tmp ----------
    def test_delete_blocks_late_save_and_save_failure_keeps_tmp(self):
        engine = Orchestrator({"a": Mock(label="a")}, self.ws, {}, self.store)
        job = Job("direct", "hello", ["a"], [], {}, store_dir=self.store)
        job.state = "done"
        engine.jobs[job.id] = job
        job.save()
        json_path = os.path.join(self.store, f"{job.id}.json")
        assert os.path.isfile(json_path)

        # 第 43 项：重试耗尽保留 .tmp 并设 save_failed=True
        with patch("orchestrator.os.replace", side_effect=PermissionError("locked")), patch("orchestrator.time.sleep"):
            job.save()
        assert job.save_failed is True
        assert job.summary()["save_failed"] is True
        tmp_path = f"{json_path}.{threading.get_ident()}.tmp"
        assert os.path.isfile(tmp_path)

        # 第 42 项：删除后 save() 直接返回，不再写回磁盘
        assert engine.delete(job.id) is True
        assert job.deleted is True
        assert not os.path.exists(json_path)
        job.save()
        assert not os.path.exists(json_path)

    # ---------- 第 03 项纵深防御：extra_dirs 剔除与服务根目录重叠目录 ----------
    def test_extra_dirs_blocks_service_root_overlap_on_write(self):
        ws_under_root = os.path.join(ROOT, "workspace")
        ws_sub = os.path.join(ws_under_root, "demo")
        if not os.path.isdir(ws_sub):          # 刚装好的目录里还没有这个子文件夹：临时建一个，测完删掉
            os.makedirs(ws_sub)
            self.addCleanup(lambda: os.path.isdir(ws_sub) and not os.listdir(ws_sub) and os.rmdir(ws_sub))
        parent_of_root = os.path.dirname(ROOT)
        root_sub = os.path.join(ROOT, "static")
        external_dir = self._tmp.name

        engine, job = make_engine(
            "direct",
            ["a"],
            ws_under_root,
            opts={"paths": [ROOT, parent_of_root, root_sub, ws_under_root, ws_sub, external_dir]},
        )

        # 只读模式下不剔除
        ro_dirs = engine.extra_dirs(job, write=False)
        assert ROOT in ro_dirs and root_sub in ro_dirs and ws_under_root in ro_dirs

        # 可写模式下剔除 ROOT、包含 ROOT 的上级目录、ROOT 内非 workspace 目录；保留 workspace 及其子目录与外部目录
        rw_dirs = engine.extra_dirs(job, write=True)
        assert ROOT not in rw_dirs
        assert parent_of_root not in rw_dirs
        assert root_sub not in rw_dirs
        assert ws_under_root in rw_dirs
        assert ws_sub in rw_dirs
        assert external_dir in rw_dirs


class TestRecheckFixes(unittest.TestCase):
    """第二轮复检（17 条）里修掉的几项。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = os.path.join(self._tmp.name, "workspace")
        self.store = os.path.join(self._tmp.name, "jobs")
        os.makedirs(self.ws, exist_ok=True)
        os.makedirs(self.store, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def test_finish_is_atomic_with_end_event(self):
        """第 1 条：终态响应里一定带着结束事件。"""
        engine, job = make_engine("direct", ["a"], self.ws, store_dir=self.store)
        job.finish("partial", "info", "最终修订待复审")
        summary, events = job.snapshot(0)
        self.assertEqual(summary["state"], "partial")
        self.assertEqual(events[-1]["text"], "最终修订待复审")

    def test_max_rounds_is_partial(self):
        """第 4 条：跑满轮数、最后修订没人复审，不能显示完成。"""
        engine, job = make_engine("review", ["a", "b"], self.ws, {"rounds": 1})
        engine.ask = Mock(return_value="draft")
        engine.parallel = Mock(return_value={"b": "有问题\n结论：需要修改"})
        engine._run(job)
        self.assertEqual(job.state, "partial")
        self.assertIn("最终修订待复审", job.events[-1]["text"])

    def test_cancel_keeps_adapter_message(self):
        """第 6 条：取消时保留适配器给的提示（如 Gemini 后台可能仍在运行）。"""
        engine, job = make_engine("direct", ["a"], self.ws)
        msg = "已停止等待；Gemini 可能仍在后台运行，请到 Antigravity 确认"
        engine.agents["a"].ask.side_effect = AgentCancelled(msg)
        engine._run(job)
        self.assertEqual(job.state, "cancelled")
        self.assertTrue(any(e["kind"] == "error" and e["text"] == msg for e in job.events))

    def test_round_docs_separate_per_turn(self):
        """第 7 条：同一对话再跑一次互审，不覆盖上一次的全文。"""
        engine, job = make_engine("review", ["a", "b"], self.ws)
        job.turns = 1
        p1 = engine._save_round_doc(job, 0, "a", "第一次初稿")
        job.turns = 2
        p2 = engine._save_round_doc(job, 0, "a", "第二次初稿")
        self.assertNotEqual(p1, p2)
        with open(p1, encoding="utf-8") as f:
            self.assertEqual(f.read(), "第一次初稿")

    def test_delete_blocks_late_archive_and_save(self):
        """第 12 条：删除后，排队中的归档 / 保存不会把文件写回来。"""
        engine, job = make_engine("review", ["a", "b"], self.ws, store_dir=self.store)
        job.turns = 1
        engine._save_round_doc(job, 0, "a", "x")
        job.save()
        self.assertTrue(engine.delete(job.id))
        self.assertIsNone(engine._save_round_doc(job, 1, "b", "late"))
        job.save()
        self.assertFalse(os.path.exists(os.path.join(self.ws, ".roundtable", job.id)))
        self.assertFalse(os.path.exists(os.path.join(self.store, f"{job.id}.json")))


class TestPlanAndRecovery(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = os.path.join(self._tmp.name, "workspace")
        self.store = os.path.join(self._tmp.name, "jobs")
        os.makedirs(self.ws, exist_ok=True)
        os.makedirs(self.store, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def test_plan_with_unknown_or_blank_member_is_rejected(self):
        engine, job = make_engine("collab", ["a", "b"], self.ws)
        ok = '```json\n{"tasks":[{"agent":"a","task":"x"},{"agent":"b","task":"y"}]}\n```'
        self.assertEqual(engine._parse_plan(ok, ["a", "b"]), {"a": "x", "b": "y"})
        unknown = '```json\n{"tasks":[{"agent":"a","task":"x"},{"agent":"zzz","task":"y"}]}\n```'
        blank = '```json\n{"tasks":[{"agent":"a","task":"x"},{"agent":"b","task":"  "}]}\n```'
        self.assertEqual(engine._parse_plan(unknown, ["a", "b"]), {})
        self.assertEqual(engine._parse_plan(blank, ["a", "b"]), {})

    def test_collab_unknown_or_blank_member_errors_in_both_modes(self):
        """未知成员 / 空任务：只读和可写都直接报错，不退回“每人做整个任务”，也不派发。"""
        cases = (
            ('```json\n{"tasks":[{"agent":"a","task":"x"},{"agent":"zzz","task":"y"}]}\n```', "zzz"),
            ('```json\n{"tasks":[{"agent":"a","task":"x"},{"agent":"b","task":"  "}]}\n```', "分工为空：b"),
        )
        for plan, needle in cases:
            for write in (False, True):
                with self.subTest(needle=needle, write=write):
                    engine, job = make_engine("collab", ["a", "b"], self.ws, {"write": write})
                    with patch.object(engine, "ask", return_value=plan) as ask, \
                            patch.object(engine, "parallel") as parallel:
                        state, msg = engine._collab(job)
                    self.assertEqual(state, "error")
                    self.assertIn(needle, msg)
                    ask.assert_called_once()
                    parallel.assert_not_called()

    def test_only_newly_interrupted_records_are_rewritten(self):
        def write(jid, state):
            p = os.path.join(self.store, f"{jid}.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"id": jid, "mode": "direct", "prompt": "x", "targets": ["a"], "files": [], "opts": {},
                           "events": [{"i": 0, "agent": "user", "kind": "user", "title": "", "text": "x", "ts": 1}],
                           "state": state, "created": 1.0, "archive_ws": None, "archive_legacy": False}, f)
            return p
        running = write("1" * 32, "running")
        old = write("2" * 32, "interrupted")
        before = open(old, "rb").read()
        engine = Orchestrator({}, self.ws, {}, self.store)
        self.assertEqual(engine.jobs["1" * 32].state, "interrupted")
        with open(running, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["state"], "interrupted")
        self.assertEqual(open(old, "rb").read(), before)   # 早就中断的记录没被重写

    def test_startup_stops_stale_seat_clocks_and_preserves_finished_seats(self):
        active = ("queued", "starting", "running", "waiting")
        finished = ("done", "failed", "cancelled", "timeout", "abandoned")
        seats = {key: {"state": key, "turn": 2, "started": 1, "since": 3, "note": key}
                 for key in active + finished}
        for previous in ("running", "interrupted"):
            with self.subTest(previous=previous):
                original = Job("direct", "example", list(seats), [], {}, self.store)
                original.turns, original.state, original.agent_state = 2, previous, seats
                original.save()
                restored = Orchestrator({}, self.ws, {}, self.store).jobs[original.id]
                self.assertEqual(restored.state, "interrupted")
                for key in active:
                    self.assertEqual(restored.agent_state[key]["state"], "interrupted")
                    self.assertEqual(restored.agent_state[key]["started"], 1)
                    self.assertEqual(restored.agent_state[key]["turn"], 2)
                for key in finished:
                    self.assertEqual(restored.agent_state[key], seats[key])
                self.assertEqual(sum(e["kind"] == "error" for e in restored.events), int(previous == "running"))
                again = Orchestrator({}, self.ws, {}, self.store).jobs[original.id]
                self.assertFalse(again.recovered)
                self.assertEqual(again.agent_state, restored.agent_state)
                self.assertEqual(again.events, restored.events)


class TestDeleteCleanup(unittest.TestCase):
    """删除：一次做完；删不掉的残留列出来交给用户手动删（不再有后台重试）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = os.path.join(self._tmp.name, "workspace")
        self.store = os.path.join(self._tmp.name, "jobs")
        os.makedirs(self.ws, exist_ok=True)
        os.makedirs(self.store, exist_ok=True)

    def tearDown(self):
        self._tmp.cleanup()

    def review_job(self):
        engine, job = make_engine("review", ["a", "b"], self.ws, store_dir=self.store)
        job.turns = 1
        doc = engine._save_round_doc(job, 0, "a", "x")
        job.save()
        return engine, job, doc

    def test_new_ids_are_long_and_old_ids_still_valid(self):
        engine, job = make_engine("direct", ["a"], self.ws)
        self.assertEqual(len(job.id), 32)
        self.assertTrue(orchestrator.JOB_ID_RE.fullmatch(job.id))
        self.assertTrue(orchestrator.JOB_ID_RE.fullmatch("a" * 8))   # 旧的 8 位 ID
        self.assertFalse(orchestrator.JOB_ID_RE.fullmatch("../evil"))

    def test_delete_removes_record_archive_and_snapshots(self):
        engine, job, doc = self.review_job()
        snap = os.path.join(self.store, f"{job.id}.json.1.tmp")
        open(snap, "w").close()
        self.assertEqual(tuple(engine.delete_with_result(job.id)), (True, []))
        for p in (doc, snap, os.path.join(self.store, f"{job.id}.json")):
            self.assertFalse(os.path.exists(p), p)
        self.assertIs(engine.delete(job.id), False)

    def test_delete_also_cleans_pre_rename_archive(self):
        """改名前（三方会谈时期）写在 .sanfang 里的归档：删对话时同样核验并删掉；删不掉列出来。"""
        engine, job, doc = self.review_job()
        old = os.path.join(self.ws, ".sanfang", job.id, "t1", "r1_a.md")
        os.makedirs(os.path.dirname(old))
        open(old, "w").close()
        self.assertEqual(tuple(engine.delete_with_result(job.id)), (True, []))
        self.assertFalse(os.path.exists(os.path.join(self.ws, ".sanfang", job.id)))
        self.assertFalse(os.path.exists(doc))
        engine, job, doc = self.review_job()
        os.makedirs(os.path.join(self.ws, ".sanfang", job.id))
        with patch("orchestrator.shutil.rmtree", lambda *a, **k: None):
            result = engine.delete_with_result(job.id)
        self.assertIn(os.path.join(self.ws, ".sanfang", job.id), result.leftovers)

    def test_pre_rename_archive_junction_is_refused(self):
        engine, job, doc = self.review_job()
        os.makedirs(os.path.join(self.ws, ".sanfang"))
        with patch("orchestrator.os.path.islink", lambda p: p.endswith(".sanfang")):
            with self.assertRaises(orchestrator.DeleteFailed):
                engine.delete_with_result(job.id)
        self.assertIn(job.id, engine.jobs)

    def test_locked_archive_is_listed_for_manual_delete(self):
        engine, job, doc = self.review_job()
        with patch("orchestrator.shutil.rmtree", lambda *a, **k: None):   # 模拟被占用删不掉
            result = engine.delete_with_result(job.id)
        self.assertTrue(result.deleted)
        self.assertEqual(result.leftovers, [os.path.join(self.ws, ".roundtable", job.id)])
        self.assertNotIn(job.id, engine.jobs)
        self.assertFalse(os.path.exists(os.path.join(self.store, f"{job.id}.json")))

    def test_locked_snapshot_is_listed(self):
        engine, job = make_engine("direct", ["a"], self.ws, store_dir=self.store)
        job.save()
        snap = os.path.join(self.store, f"{job.id}.json.2.tmp")
        open(snap, "w").close()
        real_remove = os.remove

        def busy(p, *a, **k):
            if p.endswith(".tmp"):
                raise PermissionError(13, "busy")
            return real_remove(p, *a, **k)

        with patch("orchestrator.os.remove", side_effect=busy):
            self.assertEqual(engine.delete_with_result(job.id).leftovers, [snap])

    def test_unlistable_store_is_reported(self):
        engine, job = make_engine("direct", ["a"], self.ws, store_dir=self.store)
        job.save()
        with patch("orchestrator.os.scandir", side_effect=PermissionError(13, "denied")):
            result = engine.delete_with_result(job.id)
        self.assertTrue(result.deleted)
        self.assertEqual(len(result.leftovers), 1)
        self.assertIn(f"{job.id}.json.", result.leftovers[0])

    def test_record_delete_failure_keeps_everything(self):
        engine, job, doc = self.review_job()
        with patch("orchestrator.os.remove", side_effect=PermissionError(13, "busy")):
            with self.assertRaises(orchestrator.DeleteFailed):
                engine.delete(job.id)
        self.assertTrue(os.path.exists(doc))
        self.assertIn(job.id, engine.jobs)
        self.assertFalse(job.deleted)

    def test_extra_dirs_resolves_real_path(self):
        """路径保护用 realpath（和 server.py 一致），交给智能体的也是解析后的目录。"""
        self.assertEqual(orchestrator._norm_path("."), os.path.normcase(os.path.realpath(".")))
        engine, job = make_engine("direct", ["a"], self.ws)
        f = os.path.join(self.ws, "x.txt")
        open(f, "w").close()
        job.opts["paths"] = [os.path.join(self.ws, "sub", "..", "x.txt")]
        self.assertEqual(engine.extra_dirs(job), [])  # 单个文件不授权父目录
        job.opts["paths"] = [os.path.join(self.ws, ".")]
        self.assertEqual(engine.extra_dirs(job), [os.path.realpath(self.ws)])

    def test_old_task_finish_keeps_new_same_id_record(self):
        """旧任务收尾时不按 ID 删记录，不会误删复用同 ID 的新对话。"""
        engine, job = make_engine("direct", ["a"], self.ws, store_dir=self.store)
        engine.agents["a"].ask.return_value = "ok"
        job.save()
        self.assertTrue(engine.delete(job.id))
        new = Job("direct", "新对话", ["a"], [], {}, self.store)
        new.id = job.id
        new.turns = 1
        new.save()
        engine.jobs[new.id] = new
        engine._run(job)
        self.assertEqual(Orchestrator({}, self.ws, {}, self.store).jobs[job.id].prompt, "新对话")

    def test_job_id_collision_regenerates(self):
        engine = Orchestrator({}, self.ws, {"timeout": 5}, self.store)
        engine._run = lambda job: None
        ids = iter(["a" * 32, "a" * 32, "b" * 32])
        with patch("orchestrator.uuid.uuid4", side_effect=lambda: Mock(hex=next(ids))):
            j1 = engine.start("direct", "第一个", ["a"], [], {})
            j2 = engine.start("direct", "第二个", ["a"], [], {})
        self.assertNotEqual(j1.id, j2.id)
        self.assertEqual(engine.jobs[j1.id].prompt, "第一个")

    def test_delete_uses_archive_workspace_after_switch(self):
        """换了工作区后删除：删的是归档真正所在工作区 A 的目录，B 里同 ID 的目录不动。"""
        ws_b = os.path.join(self._tmp.name, "workspace_b")
        os.makedirs(ws_b)
        engine, job, doc_a = self.review_job()          # 归档写在 A
        reopened = Orchestrator({}, ws_b, {}, self.store)  # 换到 B 重启
        b_doc = os.path.join(ws_b, ".roundtable", job.id, "x.md")
        os.makedirs(os.path.dirname(b_doc))
        open(b_doc, "w").close()
        self.assertEqual(tuple(reopened.delete_with_result(job.id)), (True, []))
        self.assertFalse(os.path.exists(doc_a))
        self.assertTrue(os.path.exists(b_doc))

    def test_repeat_delete_returns_leftovers_again(self):
        """上次删除有残留、但响应没送到：再删一次仍能拿到残留路径。"""
        engine, job, doc = self.review_job()
        with patch("orchestrator.shutil.rmtree", lambda *a, **k: None):
            first = engine.delete_with_result(job.id)
        self.assertTrue(first.leftovers)
        self.assertEqual(tuple(engine.delete_with_result(job.id)), (True, first.leftovers))

    def test_legacy_record_archive_is_not_auto_deleted(self):
        """升级前的旧记录（8 位 ID、没有 archive_ws）：当前工作区同 ID 目录不自动删，列出来让用户核对。"""
        jid = "b" * 8
        with open(os.path.join(self.store, f"{jid}.json"), "w", encoding="utf-8") as f:
            json.dump({"id": jid, "mode": "direct", "prompt": "旧对话", "targets": ["a"], "files": [],
                       "opts": {}, "events": [], "state": "done", "created": 1.0}, f)
        b_doc = os.path.join(self.ws, ".roundtable", jid, "x.md")
        os.makedirs(os.path.dirname(b_doc))
        open(b_doc, "w").close()
        engine = Orchestrator({}, self.ws, {}, self.store)
        result = engine.delete_with_result(jid)
        self.assertTrue(result.deleted)
        self.assertEqual(result.leftovers, [os.path.join(self.ws, ".roundtable", jid)])
        self.assertTrue(os.path.exists(b_doc))

    def test_intermediate_version_record_is_legacy(self):
        """0166941~42a4004 之间存的记录：有 archive_ws=null、没有 archive_legacy → 也按旧记录处理。"""
        jid = "c" * 32
        with open(os.path.join(self.store, f"{jid}.json"), "w", encoding="utf-8") as f:
            json.dump({"id": jid, "mode": "direct", "prompt": "x", "targets": ["a"], "files": [], "opts": {},
                       "events": [], "state": "done", "created": 1.0, "archive_ws": None}, f)
        d = os.path.join(self.ws, ".roundtable", jid)
        os.makedirs(d)
        engine = Orchestrator({}, self.ws, {}, self.store)
        self.assertTrue(engine.jobs[jid].archive_legacy)
        self.assertEqual(engine.delete_with_result(jid).leftovers, [d])
        self.assertTrue(os.path.exists(d))
        # 新记录保存后带 archive_legacy=False，重新加载不会被当成旧记录
        e2, job = make_engine("direct", ["a"], self.ws, store_dir=self.store)
        job.save()
        self.assertFalse(Orchestrator({}, self.ws, {}, self.store).jobs[job.id].archive_legacy)

    def test_legacy_record_continue_then_delete_keeps_unrelated_files(self):
        """旧记录（含 32 位 ID）续问写了新稿再删：仍不自动删，原有的无关文件保持完整。"""
        jid = "f" * 32
        with open(os.path.join(self.store, f"{jid}.json"), "w", encoding="utf-8") as f:
            json.dump({"id": jid, "mode": "review", "prompt": "旧对话", "targets": ["a", "b"], "files": [],
                       "opts": {}, "events": [], "state": "done", "created": 1.0, "turns": 1}, f)
        unrelated = os.path.join(self.ws, ".roundtable", jid, "unrelated.md")
        os.makedirs(os.path.dirname(unrelated))
        with open(unrelated, "w", encoding="utf-8") as f:
            f.write("别处的正文")
        engine = Orchestrator({}, self.ws, {}, self.store)
        job = engine.jobs[jid]
        self.assertTrue(job.archive_legacy)
        job.turns = 2
        engine._save_round_doc(job, 0, "a", "续问写的新稿")   # 续问后写稿
        self.assertIsNone(job.archive_ws)                     # 旧记录不登记位置
        result = engine.delete_with_result(jid)
        self.assertEqual(result.leftovers, [os.path.join(self.ws, ".roundtable", jid)])
        with open(unrelated, encoding="utf-8") as f:
            self.assertEqual(f.read(), "别处的正文")

    def test_concurrent_delete_gets_same_leftovers(self):
        """第一次删除还在清理时，第二次删除排队等它，拿到同一份残留路径（不是 404）。"""
        engine, job, doc = self.review_job()
        inside, release = threading.Event(), threading.Event()

        def slow_rmtree(*a, **k):
            inside.set()
            release.wait(5)

        results = {}
        with patch("orchestrator.shutil.rmtree", slow_rmtree):
            t = threading.Thread(target=lambda: results.setdefault("first", engine.delete_with_result(job.id)))
            t.start()
            self.assertTrue(inside.wait(5))
            t2 = threading.Thread(target=lambda: results.setdefault("second", engine.delete_with_result(job.id)))
            t2.start()
            release.set()
            t.join(5)
            t2.join(5)
        self.assertTrue(results["first"].leftovers)
        self.assertEqual(tuple(results["second"]), (True, results["first"].leftovers))

    @unittest.skipUnless(os.name == "nt", "目录联接只在 Windows 上测")
    def test_junction_archive_is_refused(self):
        """归档目录是目录联接时：删除失败、什么都不删，联接指向的目录不受影响。"""
        import subprocess
        engine, job = make_engine("review", ["a", "b"], self.ws, store_dir=self.store)
        outside = os.path.join(self._tmp.name, "outside")
        os.makedirs(outside)
        keep = os.path.join(outside, "keep.txt")
        open(keep, "w").close()
        os.makedirs(os.path.join(self.ws, ".roundtable"), exist_ok=True)
        link = os.path.join(self.ws, ".roundtable", job.id)
        r = subprocess.run(["cmd", "/c", "mklink", "/J", link, outside], capture_output=True)
        if r.returncode != 0:
            self.skipTest("无法创建目录联接")
        job.archive_ws = os.path.realpath(self.ws)  # 这个对话的归档登记在这个工作区
        job.save()
        with self.assertRaises(orchestrator.DeleteFailed):
            engine.delete(job.id)
        self.assertTrue(os.path.exists(keep))
        self.assertTrue(os.path.exists(os.path.join(self.store, f"{job.id}.json")))
        os.rmdir(link)


@unittest.skipUnless(shutil.which("git"), "需要 git")
class TestIsolatedHostDelivery(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.eng, self.job = make_engine("collab", ["host", "member"], self.tmp.name)
        self.job.turns = 3
        self.repo = os.path.join(self.tmp.name, "source")
        os.mkdir(self.repo)
        self.git = self.eng._git
        self.git(["init", "-q"], self.repo)
        self.git(["config", "user.email", "test@localhost"], self.repo)
        self.git(["config", "user.name", "Roundtable Test"], self.repo)
        self.git(["commit", "-qm", "base", "--allow-empty"], self.repo)
        self.base = self.git(["rev-parse", "HEAD"], self.repo)
        self.tag = "roundtable/host-test/t3"
        self.work = os.path.join(self.tmp.name, "merged")
        self.member = os.path.join(self.tmp.name, "member")
        for key, path in (("merged", self.work), ("member", self.member)):
            self.git(["worktree", "add", "-qb", f"{self.tag}/{key}", path, self.base], self.repo)
        prefix = f"refs/roundtable/{self.job.id}/t3"
        self.iso = {"repo": self.repo, "common_dir": os.path.normcase(os.path.realpath(os.path.join(self.repo, ".git"))),
                    "tag": self.tag, "wt": {"member": self.member}, "merged": self.work, "merged_ok": True,
                    "base": self.base, "last_verified": self.base, "verified_ref": prefix + "/verified",
                    "delivered_ref": prefix + "/delivered"}
        self.git(["update-ref", self.iso["verified_ref"], self.base], self.repo)

    def hand_off(self):
        self.eng._worktrees_host(self.job, self.iso, "")
        self.assertEqual(self.iso.get("host"), self.work)
        self.iso["host_started"] = True

    def test_clean_interrupted_host_keeps_all_worktrees_and_reports_own_commit(self):
        self.hand_off()
        self.git(["commit", "-qm", "already committed by host", "--allow-empty"], self.work)
        own = self.git(["rev-parse", "HEAD"], self.work)
        self.eng._worktrees_cleanup(self.job, self.iso, host_ok=False, lead="host")
        self.assertTrue(os.path.isdir(self.work))
        self.assertTrue(os.path.isdir(self.member))
        self.assertEqual({r["path"] for r in self.job.kept_dirs}, {self.work, self.member})
        for evidence in (self.work, self.member, self.base, own):
            self.assertIn(evidence, self.iso["host_note"])
        self.assertFalse(self.git(["for-each-ref", self.iso["delivered_ref"]], self.repo))

    def test_interrupted_host_preserves_staged_version_and_working_copy(self):
        self.hand_off()
        path = os.path.join(self.work, "host.txt")
        with open(path, "w") as out:
            out.write("staged")
        self.git(["add", "host.txt"], self.work)
        with open(path, "w") as out:
            out.write("unstaged")
        self.eng._worktrees_cleanup(self.job, self.iso, host_ok=False)
        self.assertEqual(self.git(["show", ":host.txt"], self.work), "staged")
        with open(path) as src:
            self.assertEqual(src.read(), "unstaged")
        self.assertTrue(os.path.isdir(self.member))

    def test_interrupted_git_operation_still_lists_known_commit_from_host_branch(self):
        self.hand_off()
        self.git(["commit", "-qm", "host checkpoint", "--allow-empty"], self.work)
        own = self.git(["rev-parse", "HEAD"], self.work)
        git_dir = self.git(["rev-parse", "--absolute-git-dir"], self.work)
        marker = os.path.join(git_dir, "MERGE_HEAD")
        with open(marker, "w") as out:
            out.write(self.base + "\n")
        note = self.eng._worktrees_cleanup(self.job, self.iso, host_ok=False)
        self.assertIn(own, note)
        self.assertIn(self.base, note)
        self.assertTrue(os.path.isfile(marker))

    def test_normal_host_publishes_verified_descendant_and_cleans_directories(self):
        self.hand_off()
        with open(os.path.join(self.work, "final.txt"), "w") as out:
            out.write("integrated")
        note = self.eng._worktrees_cleanup(self.job, self.iso, lead="host")
        head = self.git(["rev-parse", self.iso["delivered_ref"]], self.repo)
        self.assertEqual(self.iso["delivered"], head)
        self.assertIn(self.iso["delivered_ref"], note)
        self.assertIn("git merge " + head, note)
        self.assertEqual(self.git(["show", f"{head}:final.txt"], self.repo), "integrated")
        self.assertEqual(self.git(["rev-parse", self.iso["verified_ref"]], self.repo), self.base)
        self.assertFalse(os.path.exists(self.member))
        self.assertFalse(os.path.exists(self.work))

    def test_host_cannot_take_over_moved_merge_branch(self):
        self.git(["commit", "-qm", "unverified", "--allow-empty"], self.work)
        self.eng._worktrees_host(self.job, self.iso, "")
        self.assertFalse(self.iso.get("host"))
        self.assertEqual(self.git(["branch", "--show-current"], self.work), self.tag + "/merged")

    def test_cancel_after_host_takeover_preserves_evidence_in_final_job_event(self):
        self.eng.agents["codex"] = self.eng.agents.pop("host")
        self.eng.agents["codex"].label = "Codex"
        observed = {}
        def respond(prompt, workspace, write, timeout, handle, **options):
            if "请把任务拆分给成员" in prompt:
                return json.dumps({"tasks": [{"agent": key, "task": "修改自己的文件", "files": [key + ".txt"]}
                                              for key in ("codex", "member")]}, ensure_ascii=False)
            work = options["extra_dirs"][0]
            if "各成员已完成工作" in prompt:
                observed["path"] = work
                observed["merged"] = self.git(["rev-parse", "HEAD"], work)
                self.git(["commit", "-qm", "host checkpoint", "--allow-empty"], work)
                observed["own"] = self.git(["rev-parse", "HEAD"], work)
                handle.cancel()
                raise AgentCancelled("主持人中断")
            with open(os.path.join(work, os.path.basename(work) + ".txt"), "w") as out:
                out.write("work complete")
            return "完成"

        for seat in self.eng.agents.values():
            seat.ask.side_effect = respond
        job = self.eng.start("collab", "分工协作", ["codex", "member"], [],
                             {"lead": "codex", "write": True, "isolate": True, "paths": [self.repo]})
        job._thread.join(60)
        self.assertEqual(job.state, "cancelled", job.events[-1]["text"])
        self.assertEqual(job.events[-1]["agent"], "system")
        for evidence in observed["path"], observed["merged"], observed["own"]:
            self.assertIn(evidence, job.events[-1]["text"])
        self.assertTrue(all(os.path.isdir(d) for card in job.board for d in card["dirs"]))
        self.assertTrue(os.path.isdir(observed["path"]))
        prefix = f"refs/roundtable/{job.id}/t1"
        self.assertEqual(self.git(["rev-parse", prefix + "/verified"], self.repo), observed["merged"])
        self.assertFalse(self.git(["for-each-ref", prefix + "/delivered"], self.repo))

    def test_existing_delivery_ref_is_not_overwritten_or_reported_as_success(self):
        self.hand_off()
        self.git(["update-ref", self.iso["delivered_ref"], self.base], self.repo)
        self.git(["commit", "-qm", "new host result", "--allow-empty"], self.work)
        note = self.eng._worktrees_cleanup(self.job, self.iso)
        self.assertFalse(self.iso.get("delivered"))
        self.assertTrue(os.path.isdir(self.work))
        self.assertEqual(self.git(["rev-parse", self.iso["delivered_ref"]], self.repo), self.base)
        self.assertIn(self.base, note)
        self.assertIn(self.work, note)

    def test_replacement_commit_does_not_prove_host_descends_from_verified_version(self):
        self.hand_off()
        tree = self.git(["rev-parse", "HEAD^{tree}"], self.work)
        independent = self.git(["commit-tree", tree, "-m", "separate history"], self.repo)
        replacement = self.git(["commit-tree", tree, "-p", self.base, "-m", "replacement history"], self.repo)
        self.git(["update-ref", f"refs/heads/{self.tag}/host", independent], self.repo)
        self.git(["replace", independent, replacement], self.repo)
        self.eng._worktrees_cleanup(self.job, self.iso)
        self.assertFalse(self.git(["for-each-ref", self.iso["delivered_ref"]], self.repo))
        self.assertTrue(os.path.isdir(self.work))

    def test_cleanup_checks_all_durable_namespaces_before_removing_each_worktree(self):
        original = self.git
        queries = []
        def simulate_no_reachable_ref(args, cwd, *extra, **kwargs):
            if "for-each-ref" in args and any(arg.startswith("--contains") for arg in args):
                queries.append(args)
                return ""  # HEAD is readable, but no durable ref contains it.
            return original(args, cwd, *extra, **kwargs)
        with patch.object(self.eng, "_git", side_effect=simulate_no_reachable_ref):
            self.eng._worktrees_cleanup(self.job, self.iso, skip_host=True)
        self.assertTrue(os.path.isdir(self.work))
        self.assertTrue(os.path.isdir(self.member))
        self.assertEqual(len(queries), 2)
        for args in queries:
            self.assertIn("--no-replace-objects", args)
            for namespace in ("refs/heads", "refs/tags", "refs/roundtable"):
                self.assertIn(namespace, [s.rstrip("/") for s in args])


    def test_cleanup_lists_known_reports_for_both_host_and_member(self):
        self.hand_off()
        with open(os.path.join(self.repo, ".git", "info", "exclude"), "a") as out:
            out.write("\n*.report\n")
        for d in (self.work, self.member):
            with open(os.path.join(d, "checks.report"), "w") as out:
                out.write("checks")
        self.eng._worktrees_cleanup(self.job, self.iso)
        self.assertTrue(self.iso.get("delivered"))
        self.assertFalse(self.iso["cleanup_unverified"])
        for text in ("主持人", "member", self.work, self.member, "checks.report"):
            self.assertIn(text, self.iso["cleanup_note"])

    def test_cleanup_error_observes_path_after_git_status_or_removal_failed(self):
        self.iso["merged"] = None
        self.job.board = [{"agent": "member", "turn": self.job.turns, "iso": True}]
        original_stat = os.stat
        git_bytes = self.eng._git_bytes
        for stage in ("status", "remove"):
            for state, phrase in (("exists", "路径存在"), ("inaccessible", "无法访问"), ("missing", "未找到")):
                with self.subTest(stage=stage, state=state):
                    failed = False
                    def fail_git(args, cwd, *a, **kw):
                        nonlocal failed
                        if (stage == "status" and "status" in args) or (
                                stage == "remove" and "worktree" in args and "remove" in args):
                            failed = True
                            raise RuntimeError("模拟回收时的 Git 错误")
                        return git_bytes(args, cwd, *a, **kw)
                    def observe(path, *a, **kw):
                        if path == self.member and failed:
                            if state == "inaccessible":
                                raise PermissionError("模拟卷无法访问")
                            if state == "missing":
                                raise FileNotFoundError(path)
                        return original_stat(path, *a, **kw)
                    self.job.kept_dirs.clear()
                    with patch.object(type(self.eng), "_git_bytes", side_effect=fail_git), patch("os.stat", side_effect=observe):
                        self.eng._worktrees_cleanup(self.job, self.iso, skip_host=True)
                    self.assertIn(self.member, self.iso["cleanup_note"])
                    self.assertIn(phrase, self.iso["cleanup_note"])
                    self.assertIn("模拟回收时的 Git 错误", self.iso["cleanup_note"])
                    self.assertIn(self.job.board[0]["cleanup_detail"], self.iso["cleanup_note"])
                    uncertain = stage == "status" or state == "inaccessible"
                    self.assertEqual(self.iso["cleanup_unverified"], uncertain)
                    self.assertEqual(self.job.board[0].get("extra_unverified"), uncertain)
                    self.assertEqual(self.job.board[0]["cleanup_path_state"], state)
                    self.assertEqual(bool(self.job.kept_dirs), state != "missing")

    def test_host_cleanup_identity_unverified_preserves_delivered_commit_and_path(self):
        self.hand_off()
        original_check = self.eng._check_worktree
        def check(iso, directory, branch):
            if iso.get("delivered") and directory == self.work:
                raise ValueError("收尾时主持人目录切到了其他分支")
            return original_check(iso, directory, branch)
        with patch.object(self.eng, "_check_worktree", side_effect=check):
            self.eng._worktrees_cleanup(self.job, self.iso)
        self.assertTrue(self.iso.get("delivered"))
        self.assertTrue(self.iso["cleanup_unverified"])
        for item in (self.work, "主持人", "路径存在", "其他分支"):
            self.assertIn(item, self.iso["cleanup_note"])
        self.assertTrue(os.path.isdir(self.work))
        self.assertFalse(os.path.exists(self.member))


@unittest.skipUnless(shutil.which("git"), "需要 git")
class TestIsolatedLiveDirectories(unittest.TestCase):
    def setUp(self):
        import subprocess
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        workspace = self.tmp.name
        repo = os.path.join(workspace, "repo")
        os.mkdir(repo)
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                        "commit", "--allow-empty", "-qm", "base"], cwd=repo, check=True)
        self.eng, self.job = make_engine("collab", ["a", "b"], workspace,
                                         {"write": True, "isolate": True, "paths": [repo]}, workspace)
        self.job.turns = 1
        self.eng.ask = Mock(return_value=json.dumps({"tasks": [
            {"agent": k, "task": "审查", "files": [k + ".md"]} for k in self.job.targets]}))
        self.dirs = {os.path.join(self.eng.service_root, "worktrees", self.job.id, "t1", k)
                     for k in self.job.targets}

    def test_exception_before_board_is_saved_retains_original_turn(self):
        original = self.job.emit
        reported = []
        def stop_after_setup(agent, kind, message, *args, **kwargs):
            original(agent, kind, message, *args, **kwargs)
            if "已给每家开独立" in message:
                reported.extend(self.eng.kept_dirs(self.job)["running"])
                raise RuntimeError("派发意外中断")
        with patch.object(self.job, "emit", side_effect=stop_after_setup):
            self.eng._run(self.job)
        self.assertEqual(self.job.state, "error")
        self.assertEqual({r["path"] for r in reported}, self.dirs)
        self.assertEqual({r["path"] for r in self.job.kept_dirs}, self.dirs)
        with patch.object(self.eng, "_run"):
            self.eng.start("direct", "下一轮", ["a"], [], {}, self.job.id)._thread.join(2)
        self.job.finish("done", "info", "下一轮完成")
        restored = Job.load(os.path.join(self.tmp.name, self.job.id + ".json"), self.tmp.name)
        self.assertEqual({(r["turn"], r["path"]) for r in restored.kept_dirs}, {(1, d) for d in self.dirs})

    def test_shutdown_before_task_cards_persists_live_worktrees(self):
        self.eng._worktrees_setup(self.job, self.job.targets)
        with patch("agents._ResidentCodex.shutdown_all"):
            self.eng.shutdown(timeout=0)
        self.assertEqual(self.job.state, "cancelled")
        restored = Job.load(os.path.join(self.tmp.name, self.job.id + ".json"), self.tmp.name)
        self.assertEqual({r["path"] for r in restored.kept_dirs}, self.dirs)

    def test_all_failed_only_registers_directories(self):
        self.eng.parallel = Mock(return_value={"a": None, "b": None})
        with patch.object(self.eng, "_check_worktree", side_effect=AssertionError("全员失败不查提交")) as inspect:
            self.eng._run(self.job)
        inspect.assert_not_called()
        self.assertIn("所有成员执行分工失败", self.job.events[-1]["text"])
        self.assertEqual({r["path"] for r in self.job.kept_dirs}, self.dirs)
        self.assertTrue(all(os.path.isdir(d) for d in self.dirs))


class TestLegacyDirectoryNotices(unittest.TestCase):
    def test_legacy_notices_recover_existing_owned_dirs_for_preview_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine, job = make_engine("direct", ["a"], tmp, store_dir=tmp)
            job.turns = 2
            job.state = "done"
            def tree(owner, member):
                return os.path.join(tmp, "旧（工作区）", ".roundtable", "worktrees", owner, "t1", member)
            a, host, other, text_only, missing = (tree(job.id[:8], k) for k in ("a", "merged", "other", "text", "gone"))
            wrong = tree("abcdef00" if job.id[:8] != "abcdef00" else "abcdef01", "a")
            for directory in (a, host, other, text_only, wrong):
                os.makedirs(directory)
            prefix = "这些工作目录里有分支里没有的文件（没跟踪或被忽略的），所以目录留着没删：\n"
            job.emit("system", "notice", prefix + "\n".join("- " + d + "（报告.md）" for d in (a, wrong, missing, a)))
            job.emit("system", "notice", f"第 1 轮主持人整合没有正常完成：整合前的版本在分支 roundtable/{job.id[:8]}/t1/merged；没提交的修补留在目录 {host}（不会被删除）。")
            linked = tree(job.id[:8], "replaced")
            try:
                os.symlink(other, linked, target_is_directory=True)
            except OSError:
                pass  # Windows 未授予创建符号链接时仍验证下面的普通目录。
            else:
                job.emit("system", "notice", prefix + f"- {linked}（原目录已换成链接）")
            job.emit("a", "output", prefix + f"- {other}（报告.md）")
            job.emit("system", "notice", f"用户提到了目录 {text_only}")
            # 模拟旧清单和看板均被续跑覆盖，随后升级、重启。
            saved = os.path.join(tmp, job.id + ".json")
            loaded = Job.load(saved, tmp)
            preview = engine.kept_dirs(loaded)
            self.assertEqual(sorted((r["turn"], r["path"]) for r in preview["kept"]), [(1, a), (1, host)])
            self.assertEqual(preview["unknown"], [])
            self.assertEqual(preview["running"], [])
            self.assertEqual(loaded.kept_dirs, [])  # 通知不能生成文件访问登记。
            os.rmdir(a)
            self.assertEqual(engine.kept_dirs(loaded)["kept"], [{"turn": 1, "path": host}])


class TestDeepSeekDebateOpening(unittest.TestCase):
    def debate(self, agenda=None, request="比较延长开放时间与增加馆藏，预算固定。"):
        with tempfile.TemporaryDirectory() as ws:
            opts = {"lead": "deepseek", "rounds": 1, "models": {"deepseek": "deepseek-flash@max"}}
            engine, job = make_engine("debate", ["deepseek", "peer"], ws, opts)
            job.turns = 1
            job.turn_prompt = request
            if agenda:
                job.opts["decision_context"] = "用户已确认按周末到馆人数衡量。"
            calls = {}
            def answer(_job, key, prompt, title, write=None, **kwargs):
                calls[key, title] = prompt
                return "表决稿：先试行两周。\n核心结论：观察到馆人数。"
            with patch.object(engine, "_prior_debate_agenda", return_value=agenda), \
                    patch.object(engine, "ask", side_effect=answer):
                engine._debate(job)
            return calls

    def test_web_first_uses_the_current_user_request_only(self):
        agenda = Mock(full="上场议程：联网查询 GitHub 仓库", chair_brief="上网核查", chair_index=4)
        for request, expected in (
            ("已上传 GitHub 开源，查询github上同类型项目。", True),
            ("请在 GitHub 上查找同类项目，再比对选中的目录。", True),
            ("Search GitHub for comparable projects and verify their READMEs.", True),
            ("请联网", True), ("请查网", True), ("这题请上网，查完再总结", True),
            ("Search the web for similar apps.", True), ("Search online.", True),
            ("Please do a web search.", True),
            ("不要修改文件，请上网查证。", True),
            ("请勿联网，仅核对本地已有的 GitHub 源码。", False),
            ("不用上网，检查之前的查询 GitHub 结果。", False),
            ("Do not search the web; review the attached GitHub source.", False),
            ("Don't do a web search. Check local files only.", False),
            ("No web search, just inspect the code.", False),
            ("不要在 GitHub 上查询，请只分析源码。", False),
            ("请用本地源码介绍 GitHub 的搜索功能和网页搜索模块。", False),
            ("Explain the web search feature in the attached file.", False),
            ("给本地项目写一个 GitHub Actions 工作流。", False),
            ("继续讨论这项分歧", False),
        ):
            with self.subTest(request=request):
                calls = self.debate(agenda, request)
                opening = calls.pop(("deepseek", "第 1 轮 · 各自回答"))
                self.assertEqual(getattr(opening, "deepseek_web_first", False), expected)
                self.assertEqual("第一批工具" in opening, expected)
                self.assertTrue(all(not getattr(p, "deepseek_web_first", False) for p in calls.values()))

    def test_fresh_question_bounds_only_deepseek_opening(self):
        calls = self.debate()
        first = calls.pop(("deepseek", "第 1 轮 · 各自回答"))
        for part in ("预算固定", "初步结论", "三步", "同一范围", "未核实", "表决稿：", "核心结论："):
            self.assertIn(part, first)
        for part in ("第一次请求工具之前", "普通回答文字", "单独一行", "阶段结论：", "投票"):
            self.assertIn(part, first)
        self.assertTrue(getattr(first, "deepseek_debate_opening", False))
        self.assertEqual(len(calls), 4)  # 另一席首轮，两席反驳，DeepSeek 主席综合
        for prompt in calls.values():
            self.assertFalse(getattr(prompt, "deepseek_debate_opening", False))
            self.assertNotIn("三步", prompt)

    def test_followup_reuses_agenda_on_new_and_resumed_deepseek_sessions(self):
        agenda = Mock(full="议程全文：尚缺到馆人数的对照样本。",
                      chair_brief="主席简表：补查人数基线。", chair_index=4)
        first = self.debate(agenda)["deepseek", "第 1 轮 · 各自回答"]
        self.assertTrue(getattr(first, "deepseek_debate_opening", False))
        resumed = first.for_resume([{"i": 5, "kind": "user", "title": "辩论"}], [{"i": 4}])
        self.assertIn(agenda.full, first)
        self.assertIn(agenda.chair_brief, resumed)
        self.assertNotIn(agenda.full, resumed)
        for prompt in (first, resumed):
            for part in ("用户已确认按周末到馆人数衡量", "第一次请求工具之前", "阶段结论：", "三步", "同一范围", "未核实"):
                self.assertIn(part, prompt)


class TestDebateExecutionChoices(unittest.TestCase):
    ref = "T1-R1-a"
    draft = "保留已选字段。摘要布局可选 A 或 B；示例列可保留或删去。"
    issues = ("待选｜摘要布局｜做法 A｜做法 B", "待选｜示例列｜保留示例列｜删去示例列")

    def run_choices(self, budget, reply):
        with tempfile.TemporaryDirectory() as ws:
            engine, job = make_engine("debate", ["a", "b"], ws, {"rounds": budget})
            job.turns = 1
            calls = []

            def ask(job, key, prompt, title, write=False, **kw):
                self.assertFalse(write)
                calls.append((key, str(prompt), title))
                if "各自回答" in title:
                    return "表决稿：\n" + self.draft + "\n表决稿结束"
                if "主席综合" in title:
                    return "按四席实际选项综合。"
                return reply(key, str(prompt), title)

            with patch.object(engine, "ask", side_effect=ask):
                state, summary = engine._debate(job)
            return state, summary, calls

    def ballot(self, declarations):
        checks = [f"定稿确认 {self.ref}：{value}" for value in declarations]
        return "\n".join([*checks, "表决：同意 " + self.ref, "首选：" + self.ref, "立场：不变"])

    def test_approved_draft_settles_only_its_open_items(self):
        def reply(seat, prompt, title):
            if "反驳与修正" in title:
                return self.ballot(self.issues)
            if title.startswith("第 3 轮 · 逐项表决"):
                return "逐项表决 Q1：Q1/2\n逐项表决 Q2：Q2/" + ("1" if seat == "a" else "2")
            if title.startswith("第 4 轮 · 逐项表决"):
                return "逐项表决 Q2：Q2/1"
            self.fail("发生了不必要的全案重审或核对：" + title)

        state, result, calls = self.run_choices(20, reply)
        self.assertEqual(state, "done")
        self.assertIn("做法 B", result)
        self.assertIn("保留示例列", result)
        focus = [p for _, p, t in calls if "逐项表决" in t]
        self.assertEqual(len(focus), 4)
        for p in focus:
            self.assertNotIn("给出你修正后的完整答案", p)
        chair = next(p for _, p, t in calls if "主席综合" in t)
        self.assertIn(result, chair)

    def test_missing_declaration_is_checked_on_only_that_seat(self):
        def reply(seat, prompt, title):
            if "反驳与修正" in title:
                return self.ballot(["可直接定稿"] if seat == "a" else [])
            self.assertIn("定稿核对", title)
            self.assertEqual(seat, "b")
            self.assertIn(self.draft, prompt)
            return f"定稿确认 {self.ref}：可直接定稿"

        state, _, calls = self.run_choices(2, reply)
        self.assertEqual(state, "done")
        self.assertEqual(len([t for _, _, t in calls if "定稿核对" in t]), 1)

    def test_budget_ends_without_deciding_an_unvoted_choice(self):
        state, result, calls = self.run_choices(1, lambda *_: self.ballot(self.issues))
        self.assertEqual(state, "needs_input")
        for part in (self.ref, "上限", "摘要布局", "示例列"):
            self.assertIn(part, result)
        self.assertFalse(any("逐项表决" in t or "主席综合" in t for _, _, t in calls))

    def test_legacy_open_draft_does_not_absorb_closing_checks(self):
        body = "表决稿：可以按甲稿执行。\n" + self.ballot(["可直接定稿"])
        self.assertEqual(Orchestrator._debate_draft(body), "可以按甲稿执行。")


class TestDebateWithMissingVotes(unittest.TestCase):

    def test_tool_only_deepseek_reply_preserves_checkpoint_without_joining_next_round(self):
        from agents import DeepSeekAgent

        marker = '<｜｜DSML｜｜ calls><｜｜DSML｜｜ invoke name="glob"></｜｜DSML｜｜ invoke></｜｜DSML｜｜ calls>'
        preliminary = "阶段结论：已有数据支持方案甲，还需核实一项约束。"
        for stage in (preliminary, ""):
            with self.subTest(has_stage=bool(stage)), tempfile.TemporaryDirectory() as ws:
                members = ["codex", "peer", "deepseek"]
                eng, job = make_engine("debate", members, ws, {"rounds": 1})
                rows = [{"type": "text", "text": stage}, {"type": "final", "reason": {"kind": "completed"}, "text": marker}]
                stdout = "\n".join(json.dumps(row) for row in rows) + "\n"

                def replay(prompt, workspace, write, timeout, handle, **kw):
                    with patch("agents._run", return_value=(stdout, "")), patch("agents._LOCAL.deepseek_debate_opening", True, create=True):
                        return DeepSeekAgent({})._run_events([], prompt, workspace, timeout, handle, None, "test", "deepseek-flash")

                eng.agents["deepseek"].ask.side_effect = replay
                for peer in members[:2]:
                    eng.agents[peer].ask.return_value = "表决稿：先做校验。\n表决稿结束"
                eng._run(job)
                self.assertEqual(job.agent_state["deepseek"]["state"], "failed")
                events = [e for e in job.events if e["agent"] == "deepseek"]
                self.assertEqual([e["kind"] for e in events], ["start", "notice", "error"] if stage else ["start", "error"])
                if stage:
                    self.assertIn(stage, events[1]["text"])
                self.assertNotIn("DSML", "".join(e["text"] for e in events))
                self.assertEqual(eng.agents["deepseek"].ask.call_count, 1)
                for peer in members[:2]:
                    calls = eng.agents[peer].ask.call_args_list
                    self.assertGreaterEqual(len(calls), 2)
                    for call in calls[1:]:
                        for prompt in (call.args[0], call.kwargs["fresh_prompt"]):
                            self.assertNotIn("DSML", prompt)
                            self.assertNotIn(preliminary, prompt)

    def test_unchanged_stance_with_reason_still_requires_one_exact_ballot(self):
        ref = "T13-R2-gemini"
        vote = f"表决：同意 {ref}"
        stance = "立场：不变——已经核对修改后的条件。"
        self.assertTrue(Orchestrator._debate_vote(vote + "\n" + stance, [ref]))
        for body in (vote + "\n立场：不变——", vote + "X\n" + stance,
                     vote + "\n" + vote + "\n" + stance, "```\n" + vote + "\n" + stance + "\n```"):
            with self.subTest(body=body):
                self.assertFalse(Orchestrator._debate_vote(body, [ref]))

    def test_surviving_seats_agree_and_return_the_actual_draft_to_user(self):
        draft = "先核对成员交回的提交，再公布汇总结果。"
        for budget in (1, 20):
            with self.subTest(budget=budget), tempfile.TemporaryDirectory() as ws:
                members = ["codex", "gemini", "deepseek"]
                engine, job = make_engine("debate", members, ws, {"lead":"codex", "rounds":budget})
                job.turns = 13
                engine.agents["codex"].ask.side_effect = AgentTimeout("等待席位超时")

                def respond(prompt, *args, **kwargs):
                    if "本轮候选稿" in prompt:
                        ref = "T13-R1-gemini"
                        return f"表决：同意 {ref}\n立场：不变——条件已经核对。"
                    return "表决稿：" + draft

                for key in members[1:]:
                    engine.agents[key].ask.side_effect = respond
                engine._run(job)
                self.assertEqual(job.state, "needs_input")
                question = job.events[-1]["text"]
                self.assertTrue(question.startswith("待你决定\n• 圆桌："))
                for fact in ("gemini", "deepseek", "T13-R1-gemini", draft, "尚缺 codex 的投票",
                             "单独回复“采纳现有表决稿”", "复议"):
                    self.assertIn(fact, question)
                self.assertEqual(job.opts["pending_ballot"], {
                    "ref": "T13-R1-gemini", "draft": draft,
                    "agreed": ["gemini", "deepseek"], "missing": ["codex"],
                })
                self.assertEqual([engine.agents[k].ask.call_count for k in members], [1, 2, 2])


if __name__ == "__main__":
    unittest.main(verbosity=2)
