"""四席平票后的只读核验、原样定稿及有界的作者澄清。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid

from agents import AgentCancelled
from debate_choices import CHECK_INSTRUCTIONS
import debate_ties as rules


class VerificationPrompt(str):
    # 每个阶段均提供独立所需的冻结原稿、来源和指令，新会话也无需重放完整辩论。
    includes_prior_agenda = True


def _ask_seats(engine, job, calls):
    return engine.parallel(job, [(k, VerificationPrompt(prompt), title) for k, prompt, title in calls], write=False)


def _json(value):
    return json.dumps(value, ensure_ascii=False)


def _store(job, decision, message):
    """以替换方式发布同一阶段的数据；读者可以安全持有上一份快照。"""
    with job.lock:
        if job.deleted or job.handle.cancelled or job.state != "running":
            raise AgentCancelled("已取消")
        job.opts["tie_decision"] = decision
        job._append_event_locked("system", "info", message, "平票处理")
    job.save()


def _choices(drafts, votes, replies, authors, frozen):
    return [{"ref": ref, "author": authors[ref], "text": body, "hash": frozen["hashes"][ref],
             "approvals": len(replies), "preferred": votes[ref]} for ref, body in drafts.items()]


def _vote_reasons(engine, replies, candidates):
    reasons = {}
    for seat, body in replies.items():
        vote = engine._debate_vote(body or "", candidates)
        if not vote or not vote.preferred:
            continue
        lines = engine._debate_ballot_lines(body)
        # 有首选的有效选票结尾固定为三行。只接收紧邻它的理由，缺失时不从讨论或示例推断。
        note = re.fullmatch(r"首选理由[：:][ \t]*(\S.*)", lines[-4]) if len(lines) >= 4 else None
        reasons[seat] = f"{vote.preferred} · " + (note[1] if note else "未单列首选理由，详见该席本轮投票发言。")
    return reasons


def _receipt_summary(receipts):
    return "\n".join(f"{seat}：" + " / ".join("、".join(group) for group in row["groups"])
                     for seat, row in receipts.items())


def adjudicate(engine, job, round_id, drafts, votes, replies, authors, candidates, previous=None):
    """调用方已经验证草案获得原四席全票，且入围首选数并列。"""
    frozen = rules.freeze(job.id, round_id, drafts, votes)
    before = previous or {}
    decision = {
        "decision_id": uuid.uuid4().hex, "status": "checking", "selected": "", "reason": "",
        "workspace": os.path.normcase(os.path.realpath(engine.workspace)),
        "reason_label": "等待四席核验", "seats": list(job.targets), "frozen": frozen,
        "candidates": _choices(drafts, votes, replies, authors, frozen),
        "groups": [[ref] for ref in drafts], "representatives": list(drafts),
        "preferred_reasons": _vote_reasons(engine, replies, candidates),
        "clarification_used": bool(before.get("clarification_used")),
        "revision_count": before.get("revision_count", 0), "prior_hashes": before.get("prior_hashes", []),
        "revision_log": before.get("revision_log", []), "evidence": "", "comparison": {},
        "sorting": (f"UTF-8，SHA-256。会话 {job.id}，轮次 {round_id}。种子为会话号、轮次号和按字典序排列的全部"
                    f"原文哈希用 | 连接后的 SHA-256：{frozen['seed']}。按 SHA-256(种子 + ':' + 原文哈希)"
                    " 的十六进制值升序选组内代表。原文字节相同时取最小稿号。"),
    }
    decision["sorting"] += "\n" + "\n".join(f"{ref} · {score}" for ref, score in frozen["scores"].items())
    _store(job, decision, "全票且首选并列，已冻结原稿及首选票。\n" +
           "\n".join(f"{c['ref']} · {c['approvals']}/4 · 首选 {c['preferred']} · SHA-256 {c['hash']}\n{c['text']}"
                     for c in decision["candidates"]))
    user_texts = engine._tie_user_texts(job)
    context = "仅依据以下冻结的稿号和全文，分别核对，不修改文件。\n" + _json(drafts) + "\n"
    protocol = context + rules.receipt_prompt(frozen, user_texts)
    seats = decision["seats"]
    answers = _ask_seats(engine, job, [(k, protocol, "平票 · 五维核验") for k in seats])
    receipts, invalid, corrections = {}, {}, []
    for seat in seats:
        raw = answers.get(seat)
        if not raw or not raw.strip():
            continue
        try:
            receipts[seat] = rules.parse_receipt(raw, frozen, user_texts)
        except ValueError as exc:
            invalid[seat] = raw
            corrections.append((seat, protocol + f"\n只补正一次。上一份回执：{raw}\n校验意见：{exc}", "平票 · 回执补正"))
    if corrections:
        for seat, raw in _ask_seats(engine, job, corrections).items():
            if raw and raw.strip():
                try:
                    receipts[seat] = rules.parse_receipt(raw, frozen, user_texts)
                    del invalid[seat]
                except ValueError:
                    invalid[seat] += "\n补正回执：\n" + raw
    result = rules.evaluate(frozen, seats, receipts, invalid, clarification_used=decision["clarification_used"])
    review_errors, reviews = {}, {}
    if result["action"] == "review":
        topics = rules.review_topics(frozen, receipts)
        prompt = (context + rules.receipt_prompt(frozen, user_texts, review=True, topics=topics) +
                  "\n各席核验与待检视原文：\n" + _json({"有效回执": receipts, "补正仍无效": invalid}) +
                  "\n任务及可用资料：\n" + engine._task_text(job))
        for seat, raw in _ask_seats(engine, job, [(k, prompt, "平票 · 原文核实") for k in seats]).items():
            try:
                reviews[seat] = rules.parse_receipt(raw, frozen, user_texts, review=True, topics=topics)
            except ValueError as exc:
                review_errors[seat] = str(exc) if raw else "逾期或未提交"
        result = rules.evaluate(frozen, seats, receipts, invalid, reviews, decision["clarification_used"])
    groups = result.get("groups") or [[ref] for ref in drafts]
    reps = result.get("representatives") or [min(g, key=lambda ref: (frozen["scores"][ref], ref)) for g in groups]
    comparison = {axis: {ref: "\n".join(f"{x['seat']}：{x['quote']}" for x in entries) or "各席未报告该维度差异"
                          for ref, entries in row.items()} for axis, row in result.get("comparison", {}).items()}
    detail = [result["reason"], *result.get("notes", [])]
    if receipts:
        detail.append("各席分组（斜线分隔不同组）\n" + _receipt_summary(receipts))
    if reviews:
        detail.append("核实后的分组\n" + _receipt_summary(reviews))
    for criterion in result.get("criteria", []):
        detail.append(f"用户既有准则「{criterion['quote']}」 · 指向 " + "、".join(criterion["group"]))
    if result.get("criterion"):
        detail.append("四席确认适用的准则：" + result["criterion"])
    if result.get("missing"):
        detail.append("未确认席位：" + "、".join(result["missing"]))
    for field, label in (("checks", "核实"), ("conflicts", "争议")):
        for seat, entries in result.get(field, {}).items():
            for entry in entries:
                refs = "、".join(entry.get("refs", []))
                topic = ""
                if "issue_id" in entry:
                    topic = " [" + " · ".join(filter(None, (entry["issue_id"], entry["issue_field"],
                                                            entry.get("position")))) + "]"
                detail.append(f"{label} · {seat} · {refs} {entry['field']}{topic}：{entry['finding']}（来源：{entry['source']}）")
    if invalid:
        detail.append("补正仍无效的原话：" + _json(invalid))
    if review_errors:
        detail.extend(f"核实回执未确认 · {k}：{v}" for k, v in review_errors.items())
    if decision["revision_log"]:
        detail.extend(decision["revision_log"])
    reason = result.get("reason_code", "unconfirmed")
    decision = dict(decision, groups=groups, representatives=reps, comparison=comparison,
                    reason=reason, reason_label=result["reason"], evidence="\n".join(detail),
                    disputed_refs=result.get("disputed_refs", []))
    if result["action"] == "clarify":
        decision = dict(decision, clarification_used=True, status="revising")
        _store(job, decision, "未定稿 · 退回成员澄清（限一次）。\n" + decision["evidence"])
        return revise(engine, job, decision, decision["evidence"], automatic=True)
    if result["action"] == "selected":
        return _selected(engine, job, decision, result["selected"], replies)
    return _waiting(job, decision)


def _waiting(job, decision):
    decision = dict(decision, status="waiting", decision_id=uuid.uuid4().hex)
    _store(job, decision, decision["evidence"])
    return "needs_input", "待你决定 · " + decision["reason_label"] + "。请选择一份代表稿、暂不执行，或填写约束后退回修订。"


def interrupted(job, explanation):
    if job.handle.cancelled:
        return "cancelled", "已取消"
    decision = job.opts["tie_decision"]
    label = "事实分歧未核清" if decision["status"] == "revising" else "核验未确认"
    return _waiting(job, dict(decision, reason="fact_conflict" if label == "事实分歧未核清" else "unconfirmed",
                              reason_label=label, evidence=decision["evidence"] + "\n" + explanation))


def selected_text(decision, ref):
    row = next(c for c in decision["candidates"] if c["ref"] == ref)
    message = f"本任务选中 {ref}（认可 {row['approvals']}/4，首选 {row['preferred']} 票）。\n{row['text']}"
    choices = decision.get("execution_choices", "")
    return message + "\n\n" + choices if choices else message


def _selected(engine, job, decision, ref, replies):
    # 平票核验解决了选哪份稿。稿内尚存的取舍仍沿用原辩论预算。
    row = next(c for c in decision["candidates"] if c["ref"] == ref)
    round_no = int(re.fullmatch(r"T\d+-R(\d+)(?:-C\d+)*", decision["frozen"]["round_id"])[1])
    decision = dict(decision, status="choices_pending", selected=ref)
    _store(job, decision, decision["reason_label"] + "\n" + decision["evidence"])
    state, choices = engine._finalize_debate_choices(job, ref, row["text"], replies, round_no, None)
    if state != "done":
        return state, choices
    decision = dict(decision, status="resolved", execution_choices=choices)
    _store(job, decision, choices)
    return "done", selected_text(decision, ref)


def _amended_draft(raw, original, seen):
    """实质性由原四席核定；先剔除无实引、沿用旧稿和纯间距调整。"""
    if not raw:
        raise ValueError("未交回澄清稿")
    text = raw.strip()
    if text.startswith(("```json\n", "```\n")) and text.endswith("\n```"):
        text = text.split("\n", 1)[1].rsplit("\n", 1)[0]
    data = json.loads(text)
    if not isinstance(data, dict) or data.get("dimension") not in (*rules.DIMENSIONS, "争议表述"):
        raise ValueError("缺少变更维度或争议表述")
    draft, old, new = (data.get(k) for k in ("draft", "old_quote", "new_quote"))
    if not all(isinstance(v, str) and v.strip() for v in (draft, old, new)):
        raise ValueError("须交付完整新稿并逐字摘录修改前后表述")
    if old not in original or new not in draft or old == new:
        raise ValueError("修改前后引文未对应实际变更")
    # 精简后的表述可以原本就存在；此时旧引文须含实际删去的条款或上下文。
    if new in original and old in draft and original.replace(old, new, 1) != draft:
        raise ValueError("修改前后引文未对应实际变更")
    digest = hashlib.sha256(draft.encode("utf-8")).hexdigest()
    def layout_only(value):
        return re.sub(r"\s+", "", value).rstrip("。！？!?")
    if digest in seen or layout_only(original) == layout_only(draft):
        raise ValueError("已冻结或已表决的旧稿不能换号重投")
    return draft, digest, f"{data['dimension']}：{old} → {new}"


def revise(engine, job, decision, request, automatic=False):
    seats = decision["seats"]
    number = decision["revision_count"] + 1
    old_rows = decision["candidates"]
    relevant = set(decision.get("disputed_refs") or []) if automatic else set()
    affected = [c for c in old_rows if not relevant or c["ref"] in relevant]
    procedures = ("只修订指定原稿。须在五项决策维度或争议表述上实质变更，仅换措辞无效。仅交 JSON，"
                  "draft 为完整新稿；old_quote、new_quote 逐字记录对应变更（含足够上下文）。"
                  "删除要求时引用删前的完整条款和删后保留的相邻表述。dimension 从以下项中选一："
                  + _json([*rules.DIMENSIONS, "争议表述"]) + "。\n需要解决：" + request)
    calls = [(c["author"], procedures + "\n原稿：" + c["ref"] + "\n" + c["text"], "平票 · 作者澄清")
             for c in affected]
    returns = _ask_seats(engine, job, calls)
    seen = set(decision.get("prior_hashes", [])) | {c["hash"] for c in old_rows}
    changes, authors, drafts, new_hashes = {}, {}, {}, {}
    log = list(decision["revision_log"]) + [f"第 {number} 次修订要求：{request}"]
    for row in affected:
        try:
            body, digest, change = _amended_draft(returns.get(row["author"]), row["text"], seen)
        except (ValueError, RecursionError) as exc:
            log.append(f"{row['ref']} 未形成有效澄清稿：{exc}")
            continue
        ref = f"{row['ref']}-C{number}"
        drafts[ref], authors[ref], new_hashes[ref] = body, row["author"], digest
        changes[ref] = change
        log.append(f"{ref} · SHA-256 {digest} · {change}")
    decision = dict(decision, revision_count=number, revision_log=log, prior_hashes=sorted(seen | set(new_hashes.values())))
    if drafts:
        amended = set(drafts)
        # 新集合含实质修订稿才复评。未涉及争议的入围稿保留资格及其冻结原文。
        for row in old_rows:
            if relevant and row["ref"] not in relevant:
                ref = row["ref"]
                drafts[ref], authors[ref], new_hashes[ref] = row["text"], row["author"], row["hash"]
        _store(job, decision, "\n".join(log) + "\n修订后候选集合全文：\n" + _json(drafts))
        prompt = ("评定这批有新原文的候选稿。未涉及争议的旧稿保留资格。对于修订稿，逐稿判断是否实质改变了指定维度或澄清了争议、可原样执行。"
                  "只要争议仍未解决、只换了措辞、未满足用户条件或需再修改，一律不得同意该稿。"
                  + CHECK_INSTRUCTIONS +
                  "紧挨表决上一行写“首选理由：”并说明原因，再以 表决：同意 <所有认可新稿号，用顿号分隔>、首选：<一个稿号>、立场：不变 "
                  "三行作结；均未通过只写 表决：仍有分歧 和 立场：不变。\n修订要求：" + request +
                  "\n全部旧稿：" + _json({c["ref"]: c["text"] for c in old_rows}) +
                  "\n变更对照：" + _json(changes) + "\n本轮新稿全文：" + _json(drafts))
        replies = _ask_seats(engine, job, [(k, prompt, "平票 · 澄清稿原样认可") for k in seats])
        # 缺席和格式错误也计入四席门槛，不能让在场票冒充全票。
        valid = {k: engine._debate_vote(replies.get(k) or "", drafts) for k in seats}
        common = [ref for ref in drafts if all(v and ref in v.approved for v in valid.values())]
        if amended.intersection(common):
            firsts = {ref: sum(v.preferred == ref for v in valid.values()) for ref in common}
            leaders = [ref for ref in common if firsts[ref] == max(firsts.values())]
            if len(leaders) > 1:
                return adjudicate(engine, job, f"{decision['frozen']['round_id']}-C{number}",
                                  {r: drafts[r] for r in leaders}, {r: firsts[r] for r in leaders},
                                  replies, authors, drafts, previous=decision)
            ref = leaders[0]
            rows = [{"ref": r, "author": authors[r], "text": drafts[r], "hash": new_hashes[r],
                     "approvals": 4, "preferred": firsts[r]} for r in common]
            decision = dict(decision, candidates=rows, groups=[[r] for r in common], representatives=common,
                            comparison={}, sorting="", reason="amended", reason_label="四席已认可修订后的可执行稿，首选票选定本稿",
                            preferred_reasons=_vote_reasons(engine, replies, drafts), evidence="\n".join(log))
            return _selected(engine, job, decision, ref, replies)
        log.append("未形成经四席原样认可的澄清稿。")
    label = "事实分歧未核清" if automatic else decision["reason_label"]
    return _waiting(job, dict(decision, reason_label=label.split(" · 修订未形成")[0] + " · 修订未形成全票新稿",
                              evidence=decision["evidence"] + "\n" + "\n".join(log)))
