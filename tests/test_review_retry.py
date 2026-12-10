"""Review retries use the original seat, phase, model, and author draft."""
import os
import sys
import tempfile
import threading
import unittest
from copy import deepcopy
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agents
from orchestrator import Job, Orchestrator


class Seat(agents.CodexAgent):
    def __init__(self, name, reply):
        super().__init__({"model": "default@high"})
        self.key = self.label = name
        self.reply = reply
        self.calls = []

    def ask(self, prompt, workspace, write, timeout, handle, *, model, **kwargs):
        self.calls.append((prompt, write, model, timeout))
        return self.reply()


class ReviewRetryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.ws = temp.name
        self.store = os.path.join(self.ws, "jobs")
        self.seats = {k: Seat(k, lambda: "审查意见\n结论：需要修改") for k in ("claude", "gemini", "codex", "deepseek")}
        self.seats["claude"].reply = lambda: "本轮作者稿"
        self.engine = Orchestrator(self.seats, self.ws, {"timeout": 0}, self.store)

    def legacy(self, state="running", deepseek_review=None):
        job = Job("review", "旧任务", list(self.seats), [], {"write": True}, self.store)
        job.turns = 2
        job.turn_prompt = "本轮要求"
        job.emit("user", "user", "旧任务", "互相审查")
        job.emit("gemini", "output", "上一轮已交稿", "第 1 轮审查 · old（12 秒）")
        job.emit("user", "user", "本轮要求", "互相审查")
        job.emit("claude", "output", "本轮作者稿", "初稿 · claude（12 秒）")
        for k in ("gemini", "codex", "deepseek"):
            job.emit(k, "start", "", "第 1 轮审查 · selected@highest")
        for k in ("codex", "deepseek"):
            review = deepseek_review if k == "deepseek" and deepseek_review is not None else "本轮其他席意见\n结论：需要修改"
            job.emit(k, "output", review, "第 1 轮审查 · selected@highest（2 秒）")
        job.set_agent_state("gemini", "running")
        job.state = state
        job.save()
        self.engine = Orchestrator(self.seats, self.ws, {"timeout": 0}, self.store)
        return self.engine.jobs[job.id]

    dsml = '<｜DSML｜tool_calls><｜DSML｜invoke name="read"></｜DSML｜invoke></｜DSML｜tool_calls>'

    def test_saved_plan_is_missing_on_card_retry_and_in_followup(self):
        plan = "阶段结论：这版应重点核对三件事：是否补齐图注、单位是否一致、来源是否明确。先读正文。"
        raw = plan + "\n\n" + self.dsml
        job = self.legacy("partial", deepseek_review=raw)
        job.emit("gemini", "output", "同意。\n结论：通过", "第 1 轮审查 · selected@highest（1 秒）")
        summary, events = job.snapshot()
        card, = summary["retryable_reviews"]
        self.assertEqual(card, dict(agent="deepseek", turn=2, round=1, event=6))
        self.assertEqual(events[8]["kind"], "error")
        self.assertNotIn("DSML", events[8]["text"])
        with self.assertRaisesRegex(ValueError, "尚未收齐"):
            self.engine.resume_review(job.id, 2, 1, 3)
        self.assertFalse(any(seat.calls for seat in self.seats.values()))
        self.seats["deepseek"].reply = lambda: "图 2 缺少单位，建议补充。\n结论：需要修改"
        self.engine.retry_review(job.id, card["agent"], card["turn"], card["event"])
        job._thread.join(5)
        self.assertEqual([len(seat.calls) for seat in self.seats.values()], [0, 0, 0, 1])
        self.assertFalse(job.summary()["retryable_reviews"])
        self.assertEqual(job.events[8]["text"], raw)
        self.engine.start("direct", "继续处理这些审查意见", ["claude"], [], {}, conv_id=job.id)
        job._thread.join(5)
        prompt = self.seats["claude"].calls[0][0]
        self.assertIn("图 2 缺少单位", prompt)
        self.assertNotIn("是否补齐图注", prompt)
        self.assertNotIn("DSML", prompt)

    def test_saved_mixed_finding_reaches_author_and_archive_without_tool_calls(self):
        finding = "表 1 的第二行缺少单位，请补上。\n结论：需要修改"
        job = self.legacy("partial", deepseek_review=finding + "\n\n" + self.dsml)
        job.emit("gemini", "output", "同意。\n结论：通过", "第 1 轮审查 · selected@highest（1 秒）")
        self.assertEqual(job.snapshot()[1][8]["text"], finding)
        self.engine.resume_review(job.id, 2, 1, 3)
        job._thread.join(5)
        self.assertEqual([len(seat.calls) for seat in self.seats.values()], [1, 0, 0, 0])
        prompt = self.seats["claude"].calls[0][0]
        self.assertIn(finding, prompt)
        self.assertNotIn("DSML", prompt)
        archived = Path(self.ws) / ".roundtable" / job.id / "t2" / "r1_deepseek.md"
        self.assertEqual(archived.read_text(encoding="utf-8"), finding)

    def test_plain_plan_pauses_review_before_author_and_accepts_single_seat_retry(self):
        plan = "先核对图表编号，再查阅附录。"
        self.seats["deepseek"].reply = lambda: plan
        for key in ("codex", "gemini"):
            self.seats[key].reply = lambda: "已核实表 1 的单位。\n结论：通过"
        job = self.engine.start("review", "检查报告", list(self.seats), [], {})
        job._thread.join(5)
        self.assertEqual([len(seat.calls) for seat in self.seats.values()], [1, 1, 1, 1])
        self.assertEqual(job.state, "partial")
        events = [e for e in job.events if e["agent"] == "deepseek"]
        self.assertEqual([e["kind"] for e in events], ["start", "notice", "error"])
        self.assertIn("未提交最终答复", events[-1]["text"])
        self.assertFalse((Path(self.ws) / ".roundtable" / job.id / "t1/r1_deepseek.md").exists())
        card, = job.summary()["retryable_reviews"]
        finding = "核对后发现图注与正文一致。\n结论：通过"
        self.seats["deepseek"].reply = lambda: finding
        self.engine.retry_review(job.id, "deepseek", card["turn"], card["event"])
        job._thread.join(5)
        self.assertEqual(job.state, "done")
        self.assertEqual([len(seat.calls) for seat in self.seats.values()], [1, 1, 1, 2])
        self.assertEqual(job.events[-2]["text"], finding)

    def test_plain_plan_filter_is_limited_to_actual_reviews(self):
        plan = "先核对图表编号，再查阅附录。"
        job = self.legacy("partial", deepseek_review=plan)
        job.emit("deepseek", "output", plan, "回复 · selected@highest（1 秒）")
        _, events = job.snapshot()
        self.assertEqual(events[8]["kind"], "error")
        self.assertEqual(events[-1]["kind"], "output")
        self.assertEqual(events[-1]["text"], plan)

    def test_interrupted_legacy_retry_preserves_card_and_siblings_and_ignores_old_turn(self):
        job = self.legacy()
        self.assertEqual(job.state, "interrupted")
        entries = job.summary().get("retryable_reviews")
        self.assertEqual(entries, [dict(agent="gemini", turn=2, round=1, event=4)])
        before = deepcopy(job.events)
        for agent, turn, event in [("codex", 2, 5), ("gemini", 1, 4), ("gemini", 2, 1)]:
            with self.assertRaises(ValueError):
                self.engine.retry_review(job.id, agent, turn, event)
        entered, released = threading.Event(), threading.Event()
        def reply():
            entered.set()
            released.wait(3)
            return "本轮单席补审\n结论：需要修改"
        self.seats["gemini"].reply = reply
        self.engine.retry_review(job.id, "gemini", 2, 4)
        self.assertTrue(entered.wait(3))
        try:
            with self.assertRaises(ValueError):
                self.engine.retry_review(job.id, "gemini", 2, 4)
        finally:
            released.set()
        job._thread.join(3)
        self.assertFalse(job._thread.is_alive())
        self.assertEqual([len(s.calls) for s in self.seats.values()], [0, 1, 0, 0])
        prompt, write, model, timeout = self.seats["gemini"].calls[0]
        self.assertFalse(write)
        self.assertEqual(model, "selected@highest")
        self.assertIsNone(timeout)
        for item in ("本轮要求", "本轮作者稿"):
            self.assertIn(item, prompt)
        self.assertNotIn("本轮其他席意见", prompt)
        self.assertEqual(job.events[:len(before)], before)
        returned = [e for e in job.events[len(before):] if e["agent"] == "gemini"]
        self.assertEqual([e["kind"] for e in returned], ["start", "output"])
        self.assertTrue(all(e.get("review_card") == 4 for e in returned))
        self.assertEqual(job.state, "needs_input")
        reloaded = Job.load(Path(self.store) / (job.id + ".json"), self.store)
        self.assertEqual(reloaded.summary()["retryable_reviews"], [])
        self.assertEqual((Path(self.ws) / ".roundtable" / job.id / "t2/r1_gemini.md").read_text(encoding="utf-8"),
                         returned[-1]["text"])

    def test_cancelled_legacy_has_retry_until_later_author_revision(self):
        job = self.legacy("cancelled")
        self.assertEqual(job.summary().get("retryable_reviews"), [dict(agent="gemini", turn=2, round=1, event=4)])
        job.emit("claude", "start", "", "第 1 轮修改 · claude")
        self.assertEqual(job.summary()["retryable_reviews"], [])

    def test_resume_complete_review_starts_at_author_revision_and_next_review(self):
        job = self.legacy("cancelled")
        job.opts.update(rounds=20, models={"claude": "original-author"})
        job.emit("gemini", "output", "真实补回的原稿\n结论：通过", "第 1 轮审查 · selected@highest（163 秒）")
        before = deepcopy(job.events)
        entered, release = threading.Event(), threading.Event()
        def revise():
            entered.set()
            release.wait(3)
            return "只在新稿出现的修订"
        self.seats["claude"].reply = revise
        for key in ("gemini", "codex", "deepseek"):
            self.seats[key].reply = lambda: "新版已通过\n结论：通过"
        self.assertIs(self.engine.resume_review(job.id, 2, 1, 3), job)
        self.assertTrue(entered.wait(3))
        try:
            self.assertIs(self.engine.resume_review(job.id, 2, 1, 3), job)
        finally:
            release.set()
        job._thread.join(5)
        self.assertEqual(job.state, "done")
        self.assertEqual(job.turns, 2)
        self.assertEqual(job.events[:len(before)], before)
        self.assertEqual([len(s.calls) for s in self.seats.values()], [1, 1, 1, 1])
        prompt, write, model, timeout = self.seats["claude"].calls[0]
        self.assertTrue(write)
        self.assertEqual(model, "original-author")
        self.assertIsNone(timeout)
        for item in ("本轮要求", "本轮作者稿", "真实补回的原稿", "本轮其他席意见"):
            self.assertIn(item, prompt)
        self.assertEqual([(e["agent"], e["title"].split(" · ")[0]) for e in job.events[len(before):] if e["kind"] == "start"][0],
                         ("claude", "第 1 轮修改"))
        for key in ("gemini", "codex", "deepseek"):
            self.assertFalse(self.seats[key].calls[0][1])
            self.assertIn("只在新稿出现的修订", self.seats[key].calls[0][0])
        engine = Orchestrator(self.seats, self.ws, {"timeout": 0}, self.store)
        self.assertEqual(engine.resume_review(job.id, 2, 1, 3).state, "done")
        self.assertEqual([len(s.calls) for s in self.seats.values()], [1, 1, 1, 1])

    def test_resume_blocks_incomplete_stale_unanimous_or_pending_decisions(self):
        job = self.legacy("cancelled")
        def rejected(turn=2, round_no=1, draft=3):
            with self.assertRaises(ValueError):
                self.engine.resume_review(job.id, turn, round_no, draft)
            self.assertEqual([len(s.calls) for s in self.seats.values()], [0, 0, 0, 0])
        rejected()
        job.emit("gemini", "output", "需要用户决定：使用哪项数据？", "第 1 轮审查 · high")
        rejected()
        job.events[-1]["text"] = "没有结论"
        rejected()
        job.events[-1]["text"] = "结论：通过"
        rejected(turn=1)
        rejected(round_no=2)
        rejected(draft=0)
        for e in job.events:
            if e["agent"] in ("codex", "deepseek") and e["kind"] == "output":
                e["text"] = "结论：通过"
        rejected()
        job.events[-1]["text"] = "结论：需要修改"
        job.state = "running"
        rejected()
        job.state = "interrupted"
        job.emit("claude", "start", "", "第 1 轮修改 · claude")
        rejected()

    def test_shutdown_after_retry_output_was_saved_restores_its_outcome(self):
        job = self.legacy("cancelled")
        for result, expected in (("需要用户决定：是否保留附录？", "needs_input"),
                                 ("已核实\n结论：通过", "done")):
            with self.subTest(expected=expected):
                for event in job.events:
                    if event["agent"] in ("codex", "deepseek") and event["kind"] == "output":
                        event["text"] = "结论：通过"
                job.state = "running"
                job._review_retry = {"agent": "gemini", "event": 4}
                job.emit("gemini", "output", result, "第 1 轮审查 · selected@highest（2 秒）")
                restored = Job.load(Path(self.store) / (job.id + ".json"), self.store)
                self.assertEqual(restored.state, expected)
                self.assertFalse(restored.summary()["retryable_reviews"])

    def test_quota_pauses_before_revision_keeps_reset_and_original_prompt_for_retry(self):
        reset = 1796552481.0
        def quota():
            raise agents.GeminiQuotaExhausted(reset)
        self.seats["gemini"].reply = quota
        memory = Path(self.ws) / "共享记忆.md"
        memory.write_text("原始版本", encoding="utf-8")
        job = self.engine.start("review", "当前任务", list(self.seats), [], {"rounds": 4, "write": True})
        job._thread.join(5)
        self.assertFalse(job._thread.is_alive())
        self.assertEqual([len(s.calls) for s in self.seats.values()], [1, 1, 1, 1])
        self.assertEqual(job.state, "partial")
        archived = Path(self.ws) / ".roundtable" / job.id / "t1"
        self.assertTrue((archived / "r1_codex.md").is_file())
        self.assertTrue((archived / "r1_deepseek.md").is_file())
        self.assertEqual(job.agent_state["gemini"]["quota_reset_at"], reset)
        self.assertEqual(next(e for e in job.events if e["agent"] == "gemini" and e["kind"] == "error")["quota_reset_at"], reset)
        card, = job.summary()["retryable_reviews"]
        memory.write_text("已变更", encoding="utf-8")
        self.seats["gemini"].reply = lambda: "补回\n结论：通过"
        self.engine.retry_review(job.id, "gemini", job.turns, card["event"])
        job._thread.join(5)
        self.assertEqual(self.seats["gemini"].calls[0], self.seats["gemini"].calls[1])
        self.assertEqual([len(s.calls) for s in self.seats.values()], [1, 2, 1, 1])
        self.assertEqual(job.state, "needs_input")


if __name__ == "__main__":
    unittest.main()
