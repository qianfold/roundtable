"""End-to-end meeting state tests using temporary homes and scripted local seats."""
from pathlib import Path
import json
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agents
from orchestrator import Orchestrator
from debate_choices import ChoiceAgenda, Issue


class Seat(agents.CodexAgent):
    def __init__(self, key, reply):
        super().__init__({"model": "fixture"})
        self.key = self.label = key
        self.reply = reply
        self.calls = []

    def ask(self, prompt, workspace, write, timeout, handle, **kwargs):
        self.calls.append((prompt, write, kwargs))
        return self.reply(prompt, kwargs) if callable(self.reply) else self.reply


class MeetingCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.ws = self.base / "workspace"
        self.ws.mkdir()

    def restart(self):
        self.engine = Orchestrator(self.seats, str(self.ws), {"timeout": 60, "auto_resume_quota": False},
                                   str(self.base / "jobs"), service_root=str(self.base / "app"))

    def launch(self, mode, replies, **opts):
        self.seats = {k: Seat(k, v) for k, v in replies.items()}
        self.restart()
        job = self.engine.start(mode, "核对文件内容", list(replies), [], opts)
        self.wait(job)
        return job

    def wait(self, job):
        job._thread.join(60)
        self.assertFalse(job._thread.is_alive())


def timed_out(prompt, options):
    options["stats"]["_partial_timeout"] = True
    return "半成品\n结论：通过"


class TestDelivery(MeetingCase):
    def test_partial_is_preserved_but_does_not_count_as_delivery(self):
        for seats in ({"claude": timed_out}, {"claude": timed_out, "codex": "已检查"}):
            with self.subTest(keys=list(seats)):
                job = self.launch("direct", seats)
                self.assertEqual(job.state, "partial")
                self.assertEqual(job.agent_state["claude"]["state"], "timeout")
                self.assertTrue(any("半成品" in e["text"] and e["kind"] != "output" for e in job.events))
                self.assertNotIn("全部完成", job.events[-1]["text"])

    def test_timeout_cannot_approve_review_even_after_reload(self):
        job = self.launch("review", {"author": "原稿", "claude": timed_out})
        self.assertEqual(job.state, "partial")
        self.restart()
        self.assertEqual(self.engine.jobs[job.id].summary()["retryable_reviews"][0]["agent"], "claude")

    def test_timeout_never_merges_half_written_files(self):
        repo = self.base / "repo"
        repo.mkdir()
        def git(*args):
            return Orchestrator._git(list(args), str(repo))
        git("init", "-q")
        git("-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
            "commit", "--allow-empty", "-qm", "base")
        initial = git("rev-parse", "HEAD")

        def lead(prompt, opts):
            if "请把任务拆分给成员" in prompt:
                return json.dumps({"tasks": [{"agent": k, "task": "edit", "files": [k + ".txt"]}
                                              for k in ("lead", "claude")]})
            if "各成员已完成工作" not in prompt:
                (Path(opts["isolated_worktree"]) / "lead.txt").write_text("ready")
            return "完成"

        def member(prompt, opts):
            (Path(opts["isolated_worktree"]) / "claude.txt").write_text("unfinished")
            return timed_out(prompt, opts)

        job = self.launch("collab", {"lead": lead, "claude": member}, lead="lead", write=True,
                          isolate=True, paths=[str(repo)])
        self.assertEqual(job.state, "partial", job.events[-1]["text"])
        self.assertEqual(git("rev-parse", "HEAD"), initial)
        self.assertEqual(git("ls-tree", "-r", "--name-only", f"refs/roundtable/{job.id}/t1/delivered"), "lead.txt")
        card = next(c for c in job.board if c["agent"] == "claude")
        self.assertEqual(card["state"], "failed")
        self.assertEqual((Path(card["dirs"][0]) / "claude.txt").read_text(), "unfinished")

    def test_numeric_separators_are_part_of_the_identity(self):
        agenda = ChoiceAgenda()
        agenda.add([Issue("图 " + number + " 的图注语言", ("中文", "英文"))
                    for number in ("1, 2", "12", "1，2", "1、2", "1:2")])
        self.assertEqual(len(agenda.items), 3)
        agenda.vote({"a": "逐项表决 Q1：Q1/1", "b": "逐项表决 Q1：Q1/1"}, ["a", "b"])
        self.assertFalse(agenda.complete)

    def test_review_resume_action_survives_reopening(self):
        def missing(prompt, opts):
            raise agents.AgentTimeout("fixture")
        job = self.launch("review", {"author": "原稿", "claude": missing}, rounds=2)
        card, = job.summary()["retryable_reviews"]
        self.seats["claude"].reply = "修正单位\n结论：需要修改"
        self.engine.retry_review(job.id, "claude", card["turn"], card["event"])
        self.wait(job)
        self.restart()
        job = self.engine.jobs[job.id]
        action = job.summary().get("resume_review")
        self.assertTrue(action)
        self.assertFalse(action["write"])
        self.seats["claude"].reply = "结论：通过"
        self.engine.resume_review(job.id, action["turn"], action["round"], action["draft_event"])
        self.wait(job)
        self.assertEqual((job.turns, job.state), (1, "done"))
        self.assertIn("修正单位", self.seats["author"].calls[-1][0])
        self.assertFalse(job.summary().get("resume_review"))


class TestResume(MeetingCase):
    def reopen(self, job):
        self.restart()
        job = self.engine.jobs[job.id]
        progress = job.snapshot()[0].get("continuation")
        self.assertTrue(progress, job.events[-1])
        return job, progress

    def test_relay_resume_preserves_first_step_and_rejects_stale_click(self):
        def fail(p, kw):
            raise agents.AgentTimeout("interrupted")
        job = self.launch("pipeline", {"a": "已完成第一步", "b": fail, "c": "已完成第三步"})
        job, progress = self.reopen(job)
        self.seats["b"].reply = "已完成第二步"
        self.engine.continue_step(job.id, 1, progress["stamp"])
        self.wait(job)
        self.assertEqual(job.state, "done")
        self.assertEqual([len(s.calls) for s in self.seats.values()], [1, 2, 1])
        self.assertIn("已完成第一步", self.seats["b"].calls[-1][0])
        with self.assertRaises(ValueError):
            self.engine.continue_step(job.id, 1, progress["stamp"])

    @staticmethod
    def debate(prompt, kwargs):
        if "只讨论仍待选择的做法" in prompt:
            return "逐项表决 Q1：Q1/2｜便于编辑"
        if "这是一场多方辩论的第 1 轮" in prompt:
            return "表决稿：交付 PDF 或 Word。\n表决稿结束\n核心结论：交付报告"
        return ("定稿确认 T1-R1-a：待选｜格式｜PDF｜Word\n首选理由：内容完整\n"
                "表决：同意 T1-R1-a\n首选：T1-R1-a\n立场：不变")

    def test_frozen_draft_resumes_without_rerunning_opening(self):
        job = self.launch("debate", {"a": self.debate, "b": self.debate}, rounds=1)
        job, progress = self.reopen(job)
        self.assertEqual(progress["kind"], "choices")
        self.assertEqual(progress["options"]["Q1"]["options"], ["PDF", "Word"])
        self.engine.continue_step(job.id, 1, progress["stamp"])
        self.wait(job)
        self.assertEqual((job.turns, job.state), (1, "done"))
        self.assertIn("全体选定 Q1/2：Word", job.events[-1]["text"])
        self.assertEqual([len(s.calls) for s in self.seats.values()], [3, 3])
        self.assertFalse(job.snapshot()[0].get("continuation"))

    def test_explicit_choice_is_not_reported_as_a_vote(self):
        job = self.launch("debate", {"a": self.debate, "b": self.debate}, rounds=1)
        job, p = self.reopen(job)
        with self.assertRaises(ValueError):
            self.engine.continue_step(job.id, 1, p["stamp"], selections={"Q1": "Q1/9"})
        self.engine.continue_step(job.id, 1, p["stamp"], selections={"Q1": "Q1/1"})
        self.wait(job)
        self.assertEqual(job.state, "done")
        self.assertIn("用户选定 Q1/1：PDF", job.events[-1]["text"])
        self.assertEqual([len(s.calls) for s in self.seats.values()], [2, 2])

    def test_last_unreviewed_revision_can_be_checked_without_new_draft(self):
        job = self.launch("review", {"a": "检查原稿", "b": "结论：需要修改"}, rounds=1)
        job, p = self.reopen(job)
        self.seats["b"].reply = "结论：通过"
        self.engine.continue_step(job.id, job.turns, p["stamp"])
        self.wait(job)
        self.assertEqual((job.state, job.turns), ("done", 1))
        self.assertEqual([len(s.calls) for s in self.seats.values()], [2, 2])

    def test_interrupted_vote_reuses_only_completed_current_ballots(self):
        def missing(p, kw):
            if "只讨论仍待选择的做法" in p:
                raise agents.AgentTimeout("missing vote")
            return self.debate(p, kw)
        job = self.launch("debate", {"a": self.debate, "b": missing}, rounds=2)
        job, p = self.reopen(job)
        self.seats["b"].reply = self.debate
        self.engine.continue_step(job.id, 1, p["stamp"])
        self.wait(job)
        self.assertEqual(job.state, "done", job.events[-1]["text"])
        self.assertEqual([len(s.calls) for s in self.seats.values()], [3, 4])
        self.assertIn("第 3 轮", job.events[-1]["text"])


class TestStrategy(MeetingCase):
    @staticmethod
    def reply(p, kw):
        if "你是这场辩论的主席" in p:
            return "综合结束"
        if "这是一场多方辩论的第 1 轮" in p:
            return "表决稿：输出 PDF。\n表决稿结束\n核心结论：输出 PDF"
        import re
        ref = re.search(r"(T1-R1-[\w-]+) = ", p)[1]
        return (f"独立评分 {ref}：8\n定稿确认 {ref}：可直接定稿\n首选理由：便于打印\n"
                f"表决：同意 {ref}\n首选：{ref}\n立场：不变")

    def test_blind_ballots_do_not_send_authors_or_prior_session(self):
        def vote(p, kw):
            # Pick the same proposal in spite of the shuffled presentation.
            import re
            if "本轮候选稿" not in p:
                return self.reply(p, kw)
            refs = sorted(re.findall(r"(T1-R1-[\w-]+) = ", p))
            return self.reply(refs[0] + " = \n" + p, kw)
        job = self.launch("debate", {"alice": vote, "robert": vote}, blind=True)
        self.assertEqual(job.state, "done", job.events[-1]["text"])
        for seat in self.seats.values():
            p, write, kw = seat.calls[1]
            self.assertFalse(write)
            self.assertNotIn("alice", p + kw["fresh_prompt"])
            self.assertNotIn("robert", p + kw["fresh_prompt"])
            self.assertIsNot(seat.calls[0][2]["sessions"], kw["sessions"])
            self.assertIn("独立评分", p)
        self.assertEqual(len(job.snapshot()[0]["ratings"][0]["authors"]), 2)

    def test_quick_uses_two_voters_and_labels_the_result(self):
        job = self.launch("debate", {key: self.reply for key in ("a", "b", "c")}, strategy="quick")
        self.assertEqual(job.state, "done", job.events[-1]["text"])
        self.assertFalse(self.seats["c"].calls)
        self.assertIn("2/3", job.events[-1]["text"])

    def test_quick_escalates_on_disagreement(self):
        def dissent(p, kw):
            if "本轮候选稿" in p:
                return "表决：仍有分歧\n立场：不变"
            return self.reply(p, kw)
        job = self.launch("debate", {"a": self.reply, "b": dissent, "c": self.reply}, strategy="quick")
        self.assertTrue(self.seats["c"].calls)
        self.assertTrue(any("扩大" in e["text"] for e in job.events if e["agent"] == "system"))


class TestEvidence(MeetingCase):
    def test_failed_audit_retries_only_audit_and_keeps_source(self):
        def fail(p, kw):
            if "独立验收" in p:
                raise agents.AgentTimeout("review timeout")
            return "原始答案"
        job = self.launch("direct", {"a": "成果", "b": fail}, verify=True)
        self.assertEqual(job.state, "partial")
        self.restart()
        job = self.engine.jobs[job.id]
        point = job.snapshot()[0].get("continuation")
        self.assertTrue(point)
        self.assertEqual(point["kind"], "verify")
        self.assertFalse(point["write"])
        self.seats["b"].reply = '{"checks":[{"claim":"核对","basis":"对照","verdict":"support","quote":"原始答案"}]}'
        self.engine.continue_step(job.id, 1, point["stamp"])
        self.wait(job)
        self.assertEqual(job.state, "done")
        self.assertEqual(len(self.seats["a"].calls), 1)
        self.assertIn("独立验收", self.seats["b"].calls[-1][0])

    def test_timeout_during_direct_retry_cannot_skip_check(self):
        def missing(p, kw):
            raise agents.AgentTimeout("direct timeout")
        job = self.launch("direct", {"a": "甲", "b": missing}, verify=True)
        self.seats["b"].reply = "乙"
        job.handle = agents.RunHandle()
        job.state = "running"
        self.engine._run_retry(job, "b")
        self.assertEqual(job.state, "partial")
        self.assertTrue(job.snapshot()[0]["evidence"])

    def test_invalid_expressions_are_not_evaluated(self):
        from evidence import arithmetic
        self.assertEqual(arithmetic("0.1+0.2=0.3"), "match")
        for line in ("3**5=243", "x=7", "1/0=0", "abs(-9)=9", "3.14=3.1", "1"*200 + "=0"):
            self.assertNotEqual(arithmetic(line), "match")

    def test_recovered_review_with_verification_must_verify(self):
        def first_fail(p, kw):
            raise agents.AgentTimeout("review missed")
        job = self.launch("review", {"author":"正文", "review":first_fail}, verify=True)
        card, = job.summary()["retryable_reviews"]
        self.seats["review"].reply = "结论：通过"
        self.engine.retry_review(job.id, "review", 1, card["event"])
        self.wait(job)
        self.assertEqual(job.state, "partial")
        self.assertTrue(job.snapshot()[0]["evidence"][0]["missing"])

    def test_recompute_and_distinguish_reported_from_local_checks(self):
        def participant(p, kw):
            if "独立验收" in p:
                return json.dumps({"checks": [
                    {"claim": "总数", "verdict": "support", "basis": "合计", "quote": "总计 6", "equation": "2*3=6"},
                    {"claim": "均值", "verdict": "support", "basis": "复核", "equation": "(1+2)/2=2"},
                    {"claim": "来源", "verdict": "support", "basis": "目测", "quote": "不存在的原文"}]})
            return "总计 6"
        job = self.launch("direct", {"a": participant, "b": participant}, verify=True)
        self.assertEqual(job.state, "partial", job.events[-1]["text"])
        rows = job.snapshot()[0]["evidence"]
        self.assertEqual(rows[0]["math"], "match")
        self.assertEqual(rows[0]["excerpt"], "found")
        self.assertEqual(rows[1]["math"], "mismatch")
        self.assertEqual(rows[2]["excerpt"], "missing")
        self.assertFalse(self.seats["b"].calls[-1][1])
        self.restart()
        self.assertEqual(self.engine.jobs[job.id].snapshot()[0]["evidence"], rows)

    def test_unreadable_audit_cannot_claim_success(self):
        job = self.launch("direct", {"a": "成果", "b": "缺少依据"}, verify=True)
        self.assertEqual(job.state, "partial")
        self.assertIn("核验", job.events[-1]["text"])


class TestWorkflow(MeetingCase):
    @staticmethod
    def response(p, kw):
        if "独立提案" in p:
            return "先逐行检查，再交付报告。"
        if "方案评选" in p:
            return '{"choice":"S1","scores":{"S1":9,"S2":8},"reason":"可验收"}'
        if "制定分工" in p:
            return '{"tasks":[{"agent":"a","task":"正文","files":["a.txt"]},{"agent":"b","task":"图表","files":["b.txt"]}]}'
        if "独立验收" in p:
            return '{"checks":[{"claim":"图表","verdict":"support","basis":"核对报告","quote":"两张图"}]}'
        if "分工执行" in p:
            return "两张图"
        if "整合成果" in p or "逐项修订" in p:
            return "两张图已完成。"
        raise AssertionError(p[:120])

    def test_workflow_revises_once_and_audits_the_revision(self):
        reviews = []
        def reviewer(p, kw):
            if "独立验收" in p:
                reviews.append(p)
                if len(reviews) == 1:
                    return '{"checks":[{"claim":"图表","verdict":"challenge","basis":"单位缺失"}]}'
            return self.response(p, kw)
        job = self.launch("workflow", {"a": self.response, "b": reviewer}, write=True, rounds=1, blind=True)
        self.assertEqual(job.state, "done", job.events[-1]["text"])
        self.assertEqual(len(reviews), 2)
        self.assertTrue(any("逐项修订" in p and "单位缺失" in p for p, _, _ in self.seats["a"].calls))
        self.assertTrue(all(not wr for p, wr, _ in self.seats["b"].calls if "独立验收" in p))
        self.assertEqual(job.snapshot()[0]["flow"]["revision"], 1)

    def test_approval_is_persisted_before_any_work_is_dispatched(self):
        job = self.launch("workflow", {"a": self.response, "b": self.response}, approve_plan=True, write=True)
        self.assertEqual(job.state, "needs_input", job.events[-1]["text"])
        self.assertFalse(any(w for s in self.seats.values() for p, w, _ in s.calls))
        self.restart()
        job = self.engine.jobs[job.id]
        p = job.snapshot()[0]["continuation"]
        self.assertEqual(p["kind"], "approve")
        self.engine.continue_step(job.id, 1, p["stamp"])
        self.wait(job)
        self.assertEqual(job.state, "done", job.events[-1]["text"])
        self.assertEqual(sum("独立提案" in p for s in self.seats.values() for p, _, _ in s.calls), 2)

    def test_bad_plan_is_not_a_write_permit(self):
        def broken(p, kw):
            return self.response(p, kw).replace("b.txt", "a.txt")
        job = self.launch("workflow", {"a": broken, "b": broken}, write=True)
        self.assertEqual(job.state, "partial")
        self.assertFalse(any(w for s in self.seats.values() for p, w, _ in s.calls))

    def test_reassignment_reuses_completed_writes_and_requires_new_owner(self):
        def missing(p, kw):
            if "分工执行" in p:
                raise agents.AgentTimeout("no report")
            return self.response(p, kw)
        job = self.launch("workflow", {"a":self.response,"b":missing}, write=True)
        self.assertEqual(job.state, "partial")
        self.restart()
        job = self.engine.jobs[job.id]
        point = job.snapshot()[0]["continuation"]
        with self.assertRaises(ValueError):
            self.engine.continue_step(job.id, 1, point["stamp"], substitute="b")
        self.engine.continue_step(job.id, 1, point["stamp"], substitute="a")
        self.wait(job)
        self.assertEqual(job.state, "done", job.events[-1]["text"])
        self.assertEqual(sum("分工执行" in p for p, _, _ in self.seats["a"].calls), 2)
        self.assertEqual(sum("分工执行" in p for p, _, _ in self.seats["b"].calls), 1)

    def test_recover_audit_after_restart_without_reexecuting_assignments(self):
        def malformed(p, kw):
            if "独立验收" in p:
                return "checking"
            return self.response(p, kw)
        job = self.launch("workflow", {"a":self.response,"b":malformed})
        self.assertEqual(job.state, "partial")
        self.restart()
        job = self.engine.jobs[job.id]
        self.seats["b"].reply = self.response
        point = job.snapshot()[0]["continuation"]
        self.engine.continue_step(job.id, 1, point["stamp"])
        self.wait(job)
        self.assertEqual(job.state, "done", job.events[-1]["text"])
        self.assertEqual(sum("分工执行" in p for s in self.seats.values() for p, _, _ in s.calls), 2)

    def test_scoring_never_selects_a_tied_proposal_on_behalf_of_user(self):
        def other(p, kw):
            if "方案评选" in p:
                return '{"choice":"S2","scores":{"S1":2,"S2":10},"reason":"不同意"}'
            return self.response(p, kw)
        job = self.launch("workflow", {"a":self.response, "b":other}, write=True)
        self.assertEqual(job.state, "needs_input")
        point = job.snapshot()[0]["continuation"]
        self.assertEqual(point["kind"], "choose")
        self.assertFalse(any(w for seat in self.seats.values() for _, w, _ in seat.calls))
        self.engine.continue_step(job.id, 1, point["stamp"], proposal="S2")
        self.wait(job)
        self.assertEqual(job.state, "done", job.events[-1]["text"])
        self.assertEqual(job.snapshot()[0]["flow"]["selected"], "S2")

    def test_confirmation_skips_write_only_when_explicitly_disabled(self):
        job = self.launch("workflow", {"a":self.response,"b":self.response}, write=True, approve_plan=True)
        self.assertEqual(job.snapshot()[0]["continuation"]["kind"], "approve")
        self.assertEqual(job.progress["flow"]["gate"], "approve")
        self.assertTrue(job.progress["flow"]["plan"])

    def test_invalid_plan_can_be_retried_without_new_election(self):
        def bad(p, kw):
            if "制定分工" in p:
                return "not a plan"
            return self.response(p, kw)
        job = self.launch("workflow", {"a":bad,"b":self.response})
        self.assertEqual(job.state, "partial")
        p = job.snapshot()[0]["continuation"]
        self.seats["a"].reply = self.response
        self.engine.continue_step(job.id, 1, p["stamp"])
        self.wait(job)
        self.assertEqual(job.state, "done", job.events[-1]["text"])
        self.assertEqual(sum("独立提案" in p for s in self.seats.values() for p, _, _ in s.calls), 2)

    def test_review_limit_cannot_silently_ship(self):
        def dissent(p, kw):
            if "独立验收" in p:
                return '{"checks":[{"claim":"图表","verdict":"challenge","basis":"无法核实"}]}'
            return self.response(p, kw)
        job = self.launch("workflow", {"a": self.response, "b": dissent}, rounds=1)
        self.assertEqual(job.state, "partial", job.events[-1]["text"])
        self.assertTrue(all(not w for s in self.seats.values() for _, w, _ in s.calls))
        self.assertEqual(sum("逐项修订" in p for p, _, _ in self.seats["a"].calls), 1)


class TestResumeBoundaries(MeetingCase):
    def test_missing_check_rejects_a_second_writable_direct_run(self):
        def miss(p, kw):
            if "独立验收" in p:
                raise agents.AgentTimeout("audit failed")
            return "写入已完成"
        job = self.launch("direct", {"a": "正文", "b": miss}, verify=True, write=True)
        self.assertEqual(job.snapshot()[0]["continuation"]["kind"], "verify")
        with self.assertRaises(ValueError):
            self.engine.retry(job.id, "b")
        self.assertEqual(sum(w for _, w, _ in self.seats["b"].calls), 1)

    def test_pipeline_cannot_replay_a_rejected_audit_as_missing_work(self):
        def dissent(p, kw):
            if "独立验收" in p:
                return '{"checks":[{"claim":"结果","basis":"不相符","verdict":"challenge"}]}'
            return "交付"
        job = self.launch("pipeline", {"a": "正文", "b": dissent}, verify=True, write=True)
        self.assertEqual(job.state, "partial")
        self.assertFalse(job.snapshot()[0]["continuation"])

    def test_blind_resume_rechecks_ballots_when_a_missing_author_returns(self):
        self.check_blind_resume(returning=True)

    def test_blind_resume_preserves_votes_when_the_candidates_are_unchanged(self):
        self.check_blind_resume(returning=False)

    def check_blind_resume(self, returning):
        import re
        def vote(p, kw):
            if "本轮候选稿" in p:
                refs = sorted(re.findall(r"(T1-R1-[\w-]+) = ", p))
                return TestStrategy.reply(refs[0] + " = \n" + p, kw)
            return TestStrategy.reply(p, kw)
        def skip(p, kw):
            raise agents.AgentTimeout("absent")
        def cancel(p, kw):
            if "本轮候选稿" in p:
                raise agents.AgentCancelled("stop")
            return vote(p, kw)
        replies = {"a": vote, "b": cancel}
        if returning:
            replies["c"] = skip
        job = self.launch("debate", replies, blind=True, rounds=1)
        self.assertEqual(job.state, "cancelled")
        self.restart()
        job = self.engine.jobs[job.id]
        for seat in self.seats.values():
            seat.reply = vote
        point = job.snapshot()[0]["continuation"]
        self.engine.continue_step(job.id, 1, point["stamp"])
        self.wait(job)
        self.assertEqual(job.state, "done", job.events[-1]["text"])
        votes = [p for p, _, _ in self.seats["a"].calls if "本轮候选稿" in p]
        self.assertEqual(len(votes), 2 if returning else 1)
        self.assertEqual(len(job.snapshot()[0]["ratings"][0]["authors"]), len(replies))


if __name__ == "__main__":
    unittest.main(verbosity=2)
