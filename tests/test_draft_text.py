"""表决稿号应绑定正文，并将这份原文交给投票人、主席和最终记录。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_orchestrator import Job, Orchestrator, make_engine
from debate_tie_flow import _vote_reasons


class TestDebateDraftText(unittest.TestCase):
    def test_unanimously_approved_alternatives_do_not_claim_consensus_at_limit(self):
        ref = "T1-R1-a"
        early = "添加副标题；也可使用短标题。"
        def answer(_job, key, prompt, title, write=None):
            if title.startswith("第 1 轮"):
                return f"表决稿：{early}\n表决稿结束"
            if title.startswith("主席综合"):
                return "两种写法尚待选择。"
            return (f"定稿确认 {ref}：待选｜§2.4｜添加副标题｜使用短标题\n"
                    f"表决：同意 {ref}\n首选：{ref}\n立场：不变")
        with tempfile.TemporaryDirectory() as tmp:
            engine, job = make_engine("debate", ["a", "b"], tmp, {"rounds": 1})
            job.turns = 1
            with patch.object(engine, "ask", side_effect=answer):
                _, result = engine._debate(job)
        self.assertNotIn("全体明确同意的稿件", result)
        self.assertIn("§2.4", result)

    def test_legacy_numbered_rules_stop_before_the_vote_explanation(self):
        rules = "\n".join(f"{i}. 第 {i} 项的执行条件。  \n   根据第 {i} 项的证据验收。" for i in range(1, 8))
        draft = "满足条件时按以下规则选稿：\n" + rules
        reply = ("### 我的分析\n分析。\n\n表决稿：" + draft +
                 "\n\n---\n\n### 五、本轮表决说明\n认可上一轮稿。\n\n"
                 "表决：同意 T1-R7-a\n首选：T1-R7-a\n立场：改变——已经澄清")
        self.assertEqual(Orchestrator._debate_draft(reply), draft)

    def test_delimited_markdown_preserves_bytes_and_skips_fenced_markers(self):
        draft = ("### 部署\r\n保留两个行末空格。  \r\n\r\n---\r\n\r\n"
                 "~~~text\r\n表决稿：示例\r\n表决稿结束\r\n表决：示例\r\n~~~\r\n"
                 "    缩进属于原稿")
        reply = ("\r\n表决稿：\r\n" + draft +
                 "\r\n表决稿结束\r\n这段是说明。\r\n表决：仍有分歧\r\n立场：不变")
        self.assertEqual(Orchestrator._debate_draft(reply), draft)

    def test_unfenced_protocol_examples_are_literal_inside_explicit_draft(self):
        a, b = "T1-R1-a", "T1-R1-b"
        sample = f"首选理由：在此填写理由。\r\n表决：同意 {b}\r\n首选：{b}\r\n立场：不变"
        draft = f"界面应展示以下填写样例。\r\n核心结论：用于解释选票。\r\n{sample}\r\n显示完毕。"
        block = f"表决稿：\r\n{draft}\r\n表决稿结束"
        real = f"表决：同意 {a}\r\n首选：{a}\r\n立场：不变"
        self.assertEqual(Orchestrator._debate_draft(block), draft)
        self.assertEqual(Orchestrator._debate_vote(block + "\r\n" + real, [a, b]), ((a,), a, None))
        for outside in ("", "\r\n立场：不变", "\r\n" + real + "\r\n另附一段说明",
                        "\r\n" + real + "\r\n" + real):
            self.assertIsNone(Orchestrator._debate_vote(block + outside, [a, b]))
        self.assertIsNone(Orchestrator._debate_vote(real + "\r\n" + block, [a, b]))
        for explanation, expected in [("首选理由：可以直接验收。\n", "可以直接验收。"),
                                      ("", "未单列首选理由")]:
            reply = block + "\n```\n首选理由：代码块示例。\n```\n" + explanation + real
            recorded = _vote_reasons(Orchestrator, {"seat": reply}, [a, b])["seat"]
            self.assertIn(expected, recorded)
            self.assertNotIn("在此填写", recorded)
        example_in_discussion = "示例\n首选理由：示例项目允许停机。\n本轮未单列理由。\n" + real
        self.assertIn("未单列首选理由", _vote_reasons(Orchestrator, {"seat": example_in_discussion}, [a, b])["seat"])

    def test_single_line_and_rejected_drafts(self):
        for footer in ("核心结论：先试点", "首选理由：可先验收\n表决：同意 T1-R1-a\n立场：不变",
                       "表决：仍有分歧\n立场：不变", "需要用户决定：哪天开始？"):
            self.assertEqual(Orchestrator._debate_draft("表决稿：照原案试点。\n" + footer), "照原案试点。")
        for invalid in ("表决稿：无\n核心结论：观察", "表决稿：\n表决稿结束", "表决稿：A\n表决稿：B",
                        "表决稿：A\n表决稿结束\n表决稿：B\n表决稿结束"):
            self.assertEqual(Orchestrator._debate_draft(invalid), "")

    def test_full_draft_survives_excerpt_voting_chair_and_reloaded_job(self):
        # 让关键条款正好落入上一轮发言节选省略的中间；投票席仍须看到整份原稿。
        draft = "执行以下两步。\n1. " + "按附件逐笔对照。" * 1000 + "\n2. 不符时保留原件。"
        ref = "T1-R1-a"
        def answer(_job, key, prompt, title, write=None):
            if title.startswith("主席综合"):
                self.assertIn(draft, prompt)
                return "已综合"
            if title.startswith("第 1 轮"):
                return ("前言\n表决稿：" + draft + "\n表决稿结束\n核心结论：先核对" if key == "a"
                        else "表决稿：安排复核。\n核心结论：复核")
            self.assertIn(ref + " = ", prompt)
            self.assertIn(draft, prompt)
            return f"定稿确认 {ref}：可直接定稿\n表决：同意 {ref}\n首选：{ref}\n立场：不变"

        with tempfile.TemporaryDirectory() as tmp:
            engine, job = make_engine("debate", ["a", "b"], tmp, store_dir=tmp)
            job.turns = 1
            with patch.object(engine, "ask", side_effect=answer):
                engine._run(job)
            self.assertEqual(job.state, "done", job.events[-1]["text"])
            persisted = Job.load(str(Path(tmp) / (job.id + ".json")), tmp)
            result = persisted.events[-1]["text"]
            self.assertIn(f"{ref}（首选 2 票）：{draft}\n本次选中", result)
            self.assertNotIn("表决稿结束", result)
            self.assertNotIn("核心结论：", result)


class TestChoiceProtocol(unittest.TestCase):
    def test_confirmation_belongs_to_the_frozen_draft_and_real_ballot(self):
        from debate_choices import Issue, confirmation
        ref = "T1-R2-a"
        ready = f"定稿确认 {ref}：可直接定稿"
        topic = f"定稿确认 {ref}：待选｜§2.4 的写法｜添加副标题｜使用短标题"
        vote = f"\n首选理由：可选原稿。\n表决：同意 {ref}\n首选：{ref}\n立场：不变"
        self.assertEqual(confirmation(ready + vote, ref), ())
        self.assertEqual(confirmation(topic + vote, ref), (Issue("§2.4 的写法", ("添加副标题", "使用短标题")),))
        self.assertEqual(confirmation(f"表决稿：\n{topic}\n表决稿结束\n{ready}" + vote, ref), ())
        for bad in (ready + "\n" + topic, topic + "\n" + ready, ready.replace(ref, ref+"z"),
                    topic + "\n以上是我的看法。\n" + ready,
                    f"定稿确认 {ref}：待选｜§2.4｜甲｜甲", f"定稿确认 {ref}：待选｜§2.4",
                    f"~~~\n{ready}\n~~~", "    " + ready, "> " + ready,
                    ready + "\n仅为范例", f"表决稿：\n{ready}\n表决稿结束"):
            with self.subTest(bad=bad):
                self.assertIsNone(confirmation(bad + vote, ref))
        self.assertIsNone(confirmation(ready + "\n" + f"定稿确认 {ref}：未清楚", ref))
        self.assertEqual(confirmation(topic, ref)[0].question, "§2.4 的写法")

    def test_distinct_choices_in_the_same_section_remain_separate(self):
        from debate_choices import ChoiceAgenda, Issue
        agenda = ChoiceAgenda()
        agenda.add([Issue("§2.1 的 100 ms 样本", ("保留", "删去")),
                    Issue("§2.1 的 250 ms 样本", ("保留", "删去"))])
        self.assertIn("Q2/1", agenda.prompt())
        agenda.add([Issue("§2.1 图名的文体", ("写日文全称", "写英文全称")),
                    Issue("§2.1 表名的文体", ("写日文全称", "写英文全称"))])
        self.assertIn("Q4/1", agenda.prompt())

    def test_focus_locks_only_unanimous_items_and_preserves_option_numbers(self):
        from debate_choices import ChoiceAgenda, Issue
        agenda = ChoiceAgenda()
        seats = ["a", "b"]
        agenda.add([Issue("§2.4 写法", ("添加副标题", "使用短标题")), Issue("示例字段", ("保留", "删去"))])
        agenda.add([Issue("§ 2.4 如何呈现", ("使用短标题", "添加副标题"))])
        self.assertNotIn("Q3", agenda.prompt())
        a = "逐项表决 Q1：Q1/1\n逐项表决 Q2：Q2/1"
        b = "逐项表决 Q1：Q1/1\n新增选项 Q2：保留并标明出处"
        agenda.vote({"a": a, "b": b}, seats)
        self.assertFalse(agenda.complete)
        self.assertIn("Q2/3", agenda.prompt())
        self.assertIn("Q1/1", agenda.summary())
        agenda.vote({"a": "逐项表决 Q2：Q2/3", "b": "逐项表决 Q2：Q2/3"}, seats)
        self.assertTrue(agenda.complete)
        self.assertIn("保留并标明出处", agenda.summary())

    def test_incomplete_ambiguous_and_invented_votes_do_not_resolve_an_item(self):
        from debate_choices import ChoiceAgenda, Issue
        vote = "逐项表决 Q1：Q1/1"
        for bad in (None, "", "\n" + vote + "\n逐项表决 Q1：Q1/2", vote + "\n逐项表决 Q1：？",
                    "逐项表决 Q1：Q1/2\n以上是我的看法。\n" + vote,
                    vote + "\n新增选项 Q1：新方案", "逐项表决 Q1：Q1/3", "逐项表决 Q2：Q1/1",
                    "# 讨论\n~~~\n" + vote + "\n~~~"):
            with self.subTest(bad=bad):
                agenda = ChoiceAgenda()
                agenda.add([Issue("§2.4", ("做法A", "做法B"))])
                replies = {"a": vote}
                if bad is not None:
                    replies["b"] = bad
                agenda.vote(replies, ["a", "b"])
                self.assertFalse(agenda.complete)


if __name__ == "__main__":
    unittest.main(verbosity=2)
