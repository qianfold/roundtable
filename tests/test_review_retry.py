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

    def legacy(self, state="running"):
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
            job.emit(k, "output", "本轮其他席意见\n结论：需要修改", "第 1 轮审查 · selected@highest（2 秒）")
        job.set_agent_state("gemini", "running")
        job.state = state
        job.save()
        self.engine = Orchestrator(self.seats, self.ws, {"timeout": 0}, self.store)
        return self.engine.jobs[job.id]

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
