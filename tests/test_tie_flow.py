"""冻结、核验、澄清及显式用户操作的离线全流程回归。"""
import hashlib
import json
import tempfile
import unittest
from unittest.mock import patch

from test_orchestrator import make_engine
from debate_ties import DIMENSIONS


A, B = "T1-R1-a", "T1-R1-b"
PREFERENCE = "本次优先避免一次停机"
ORIGINALS = {A: "切换时停机一次，随后自动维护。", B: "切换时人工复核，随后每周人工维护。"}
QUOTES = {A: "停机一次", B: "人工复核"}


def reply_json(data):
    return json.dumps(data, ensure_ascii=False)


def confirmed_ballot(approved, preferred):
    rows = [f"定稿确认 {ref}：可直接定稿" for ref in approved]
    return "\n".join([*rows, "表决：同意 " + "、".join(approved), f"首选：{preferred}", "立场：不变"])


def receipt(split=True, criterion=None):
    return {"groups": [[A], [B]] if split else [[A, B]],
            "differences": [{"dimension": DIMENSIONS[2], "quotes": QUOTES}] if split else [],
            "gaps": [], "criterion": criterion}


def conflict_reply(seat, title, revised=False):
    split = seat in "ab"
    result = receipt(split)
    a, b = (A + "-C1", B + "-C1") if revised else (A, B)
    if revised:
        result["groups"] = [[a], [b]] if split else [[a, b]]
        if split:
            result["differences"] = [{"dimension": DIMENSIONS[2], "quotes": {a: "停机 10 分钟", b: "全程在线人工复核"}}]
    if "原文核实" in title:
        fact = {"field": "是否停机", "source": b + " 原文“人工复核”", "finding": "需要停机" if split else "可以在线复核"}
        result.update(stance="维持拆组" if split else "确认核验", checks=[fact],
                      conflicts=[dict(fact, refs=[a, b])])
    return reply_json(result)


class TestTieFlow(unittest.TestCase):
    def meeting(self, callback, drafts=None, opening_ballot=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.engine, self.job = make_engine("debate", list("abcd"), tmp.name, store_dir=tmp.name)
        self.job.turns = 1
        self.job.prompt = self.job.turn_prompt = f"比较切换方案。{PREFERENCE}。"
        self.job.emit("user", "user", self.job.prompt, "辩论")
        self.calls = []
        drafts = drafts or ORIGINALS

        def answer(job, seat, prompt, title, write=None):
            self.assertFalse(write)
            self.calls.append((seat, title))
            if "各自回答" in title:
                return "表决稿：" + drafts.get(f"T1-R1-{seat}", "无") + "\n表决稿结束"
            if "反驳与修正" in title:
                if opening_ballot:
                    return opening_ballot(seat)
                return confirmed_ballot([A, B], A if seat in "ab" else B)
            if title.startswith("主席综合"):
                return "按系统选中的原稿执行。"
            return callback(seat, prompt, title)

        # 从正常编排入口运行，所有模型调用都替换为本地函数。补充约束后仍使用同一替身。
        mock = patch.object(self.engine, "ask", side_effect=answer)
        mock.start()
        self.addCleanup(mock.stop)
        self.engine._run(self.job)
        return self.job

    def count(self, stage):
        return sum(stage in title for _, title in self.calls)

    def test_equivalent_group_auto_selects_one_frozen_original(self):
        job = self.meeting(lambda *_: reply_json(receipt(False)), {A: "每周核对一次。", B: "每周进行一次核对。"})
        self.assertEqual(job.state, "done")
        self.assertEqual(self.count("五维核验"), 4)
        self.assertEqual(self.count("原文核实") + self.count("作者澄清"), 0)
        decision = job.opts["tie_decision"]
        self.assertIn(decision["selected"], [A, B])
        self.assertEqual(set(decision["groups"][0]), {A, B})
        self.assertEqual(len(decision["representatives"]), 1)
        for row in decision["candidates"]:
            self.assertEqual(row["hash"], hashlib.sha256(row["text"].encode()).hexdigest())

    def test_equivalent_tied_drafts_cannot_finish_with_an_unvoted_execution_choice(self):
        def ballot(seat):
            return (f"定稿确认 {A}：待选｜交付格式｜PDF｜TXT\n"
                    f"定稿确认 {B}：待选｜交付格式｜PDF｜TXT\n"
                    f"表决：同意 {A}、{B}\n首选：{A if seat in 'ab' else B}\n立场：不变")

        job = self.meeting(lambda *_: reply_json(receipt(False)),
                           {A: "交付 PDF 或 TXT。", B: "交付 TXT 或 PDF。"}, ballot)
        self.assertEqual(job.state, "needs_input")
        self.assertEqual(job.opts["tie_decision"]["status"], "choices_pending")
        self.assertIn("交付格式", job.events[-1]["text"])

    def test_cost_tradeoff_is_an_explicit_choice(self):
        job = self.meeting(lambda *_: reply_json(receipt()))
        self.assertEqual(job.state, "needs_input")
        decision = job.opts["tie_decision"]
        self.assertFalse(decision.get("selected"))
        self.assertEqual(set(decision["representatives"]), {A, B})
        self.assertTrue(self.engine.resolve_debate_tie(job.id, "select", ref=B,
                                                      decision_id=decision["decision_id"])[0])
        self.assertEqual(job.state, "done")
        self.assertIn(ORIGINALS[B], job.events[-1]["text"])
        self.assertEqual(self.count("反驳与修正"), 4)

    def test_only_one_seat_initially_cites_user_preference_and_all_confirm_it(self):
        criterion = {"quote": PREFERENCE, "group": [B]}
        def answer(seat, _prompt, title):
            verified = "原文核实" in title
            data = receipt(criterion=criterion if verified or seat == "b" else None)
            if verified:
                data.update(stance="维持拆组", checks=[{"field": "既有准则",
                          "source": "用户本轮指令", "finding": PREFERENCE}], conflicts=[])
            return reply_json(data)

        job = self.meeting(answer)
        self.assertEqual(job.state, "done")
        self.assertEqual(job.opts["tie_decision"]["selected"], B)
        self.assertEqual(self.count("原文核实"), 4)
        self.assertEqual(self.count("反驳与修正"), 4)

    def conflict_meeting(self, reject=False, tied_again=False):
        def answer(seat, prompt, title):
            if "作者澄清" in title:
                ref = A if seat == "a" else B
                new = "停机 10 分钟" if ref == A else "全程在线人工复核"
                return reply_json({"dimension": DIMENSIONS[2], "old_quote": QUOTES[ref], "new_quote": new,
                                   "draft": ORIGINALS[ref].replace(QUOTES[ref], new)})
            if "澄清稿原样认可" in title:
                if reject and seat == "d":
                    return "表决：仍有分歧\n立场：不变"
                first = A if tied_again and seat in "ab" else B
                return confirmed_ballot([A + "-C1", B + "-C1"], first + "-C1")
            return conflict_reply(seat, title, revised=A + "-C1" in prompt)
        return self.meeting(answer)

    def test_one_referral_followed_by_four_approvals_selects_revised_text(self):
        job = self.conflict_meeting()
        self.assertEqual(job.state, "done", job.events[-1]["text"])
        self.assertEqual(self.count("原文核实"), 4)
        self.assertEqual(self.count("作者澄清"), 2)
        self.assertEqual(self.count("澄清稿原样认可"), 4)
        self.assertIn("全程在线人工复核", job.events[-1]["text"])
        self.assertEqual(self.count("反驳与修正"), 4)

    def test_unapproved_clarification_stops_without_a_second_referral(self):
        job = self.conflict_meeting(reject=True)
        self.assertEqual(job.state, "needs_input")
        self.assertEqual(self.count("作者澄清"), 2)
        self.assertEqual(self.count("澄清稿原样认可"), 4)
        self.assertFalse(job.opts["tie_decision"].get("selected"))
        self.assertIn("事实分歧未核清", str(job.opts["tie_decision"]) + job.events[-1]["text"])

    def test_reapproved_drafts_tie_again_with_factual_conflict_go_to_user(self):
        job = self.conflict_meeting(tied_again=True)
        self.assertEqual(job.state, "needs_input")
        self.assertEqual(self.count("作者澄清"), 2)
        self.assertEqual(self.count("澄清稿原样认可"), 4)
        self.assertEqual(self.count("五维核验"), 8)
        decision = job.opts["tie_decision"]
        self.assertEqual(decision["reason"], "fact_conflict")
        self.assertEqual({row["ref"] for row in decision["candidates"]}, {A + "-C1", B + "-C1"})

    def three_way_meeting(self, new_approved=True, new_body=True):
        c, d = "T1-R1-c", "T1-R1-d"
        drafts = {**ORIGINALS, c: "启用双机热备，按月巡检。", d: "全量改造后迁移。"}
        amends = {A: "停机 10 分钟", B: "全程在线人工复核"}

        def original_ballot(seat):
            # D 只获得一席认可。A、B、C 均获四席认可，各占一张首选票。
            approved = [A, B, c, d] if seat == "d" else [A, B, c]
            return confirmed_ballot(approved, f"T1-R1-{seat}")

        def answer(seat, _prompt, title):
            if "作者澄清" in title:
                ref = f"T1-R1-{seat}"
                new = amends[ref] if new_body else QUOTES[ref]
                return reply_json({"dimension": DIMENSIONS[2], "old_quote": QUOTES[ref],
                                   "new_quote": new, "draft": ORIGINALS[ref].replace(QUOTES[ref], new)})
            if "澄清稿原样认可" in title:
                approved = [A + "-C1", B + "-C1", c] if new_approved or seat != "d" else [c]
                return confirmed_ballot(approved, c)
            data = json.loads(conflict_reply(seat, title))
            data["groups"].append([c])
            data["differences"] = [{"dimension": DIMENSIONS[2], "quotes": {**QUOTES, c: "启用双机热备"}}]
            return reply_json(data)

        job = self.meeting(answer, drafts, original_ballot)
        self.assertCountEqual([seat for seat, title in self.calls if "作者澄清" in title], ["a", "b"])
        self.assertEqual(self.count("反驳与修正"), 4)
        return job, c, drafts[c]

    def test_unaffected_third_draft_remains_eligible_when_revisions_win_unanimous_approval(self):
        job, c, original = self.three_way_meeting()
        self.assertEqual(job.state, "done", job.events[-1]["text"])
        self.assertEqual(self.count("澄清稿原样认可"), 4)
        decision = job.opts["tie_decision"]
        self.assertEqual(decision["selected"], c)
        by_ref = {row["ref"]: row for row in decision["candidates"]}
        self.assertEqual(set(by_ref), {A + "-C1", B + "-C1", c})
        self.assertEqual(by_ref[c]["text"], original)
        self.assertEqual(by_ref[c]["hash"], hashlib.sha256(original.encode()).hexdigest())
        self.assertEqual(by_ref[c]["preferred"], 4)
        self.assertEqual({row["approvals"] for row in by_ref.values()}, {4})

    def test_unaffected_third_draft_cannot_win_by_default_if_no_new_draft_is_approved(self):
        job, c, _ = self.three_way_meeting(new_approved=False)
        self.assertEqual(job.state, "needs_input")
        self.assertEqual(self.count("澄清稿原样认可"), 4)
        decision = job.opts["tie_decision"]
        self.assertFalse(decision.get("selected"))
        self.assertEqual(decision["reason"], "fact_conflict")
        self.assertIn(c, decision["representatives"])

    def test_no_new_hash_does_not_trigger_a_ballot_for_the_unaffected_third_draft(self):
        job, c, _ = self.three_way_meeting(new_body=False)
        self.assertEqual(job.state, "needs_input")
        self.assertEqual(self.count("澄清稿原样认可"), 0)
        self.assertFalse(job.opts["tie_decision"].get("selected"))
        self.assertIn(c, job.opts["tie_decision"]["representatives"])

    def test_user_requested_revision_requires_new_material_before_another_ballot(self):
        def answer(seat, _prompt, title):
            if "五维核验" in title:
                return reply_json(receipt())
            # 作者仅调整标点；任务事实、执行代价和验收均未改变。
            ref = A if seat == "a" else B
            draft = ORIGINALS[ref].replace("。", "！")
            return reply_json({"dimension": DIMENSIONS[2], "old_quote": ORIGINALS[ref],
                               "new_quote": draft, "draft": draft})

        job = self.meeting(answer)
        self.assertEqual(job.state, "needs_input")
        ok, message = self.engine.resolve_debate_tie(job.id, "revise", constraints="请明确可接受的中断时长",
                                                     decision_id=job.opts["tie_decision"]["decision_id"])
        self.assertTrue(ok, message)
        job._thread.join(3)
        self.assertFalse(job._thread.is_alive())
        self.assertEqual(job.state, "needs_input")
        self.assertEqual(self.count("澄清稿原样认可"), 0)
        self.assertEqual(self.count("反驳与修正"), 4)
        self.assertFalse(job.opts["tie_decision"].get("selected"))


    def test_deleting_a_deliverable_is_submitted_to_all_four_original_voters(self):
        original = "每周复核。\n每月另交纸质报告。"
        def answer(seat, _prompt, title):
            if "五维核验" in title:
                data = receipt()
                data["differences"][0]["quotes"] = {**QUOTES, A: "每月另交纸质报告"}
                return reply_json(data)
            if "作者澄清" in title:
                if seat != "a":
                    return ""
                return reply_json({"dimension": DIMENSIONS[0], "old_quote": original,
                                   "new_quote": "每周复核。", "draft": "每周复核。"})
            if "澄清稿原样认可" in title:
                return confirmed_ballot([A + "-C1"], A + "-C1")
            self.fail(title)

        job = self.meeting(answer, {**ORIGINALS, A: original})
        self.assertEqual(job.state, "needs_input")
        self.assertTrue(self.engine.resolve_debate_tie(job.id, "revise", constraints="去掉月报",
                        decision_id=job.opts["tie_decision"]["decision_id"])[0])
        job._thread.join(3)
        self.assertEqual(self.count("澄清稿原样认可"), 4)
        self.assertEqual(job.opts["tie_decision"]["selected"], A + "-C1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
