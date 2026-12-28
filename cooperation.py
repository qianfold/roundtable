"""Resumable proposal, selection, assignment, delivery and acceptance workflow."""
from __future__ import annotations

from collections import Counter
import json

import evidence
import panel
from agents import AgentCancelled


def _mark(job, **update):
    with job.lock:
        job.progress.setdefault("flow", {}).update(update)
    job.save()


def _pause(job, message, *, gate="retry", **fields):
    _mark(job, gate=gate, **fields)
    return ("needs_input" if gate in ("approve", "choose") else "partial"), message


def _select(engine, job, task, voters, flow, stage):
    mapping = panel.labels(job, stage, voters)
    plans = engine.parallel(job, [(key, panel.Independent(
        f"独立提案。只读，不署名。请根据用户任务提出一份可执行的具体方案，说明验收依据和风险。"
        f"限 600 字。不要开始执行。\n用户任务：\n{task}"), stage + "提案") for key in voters], write=False)
    if not all((plans.get(key) or "").strip() for key in voters):
        return None, _pause(job, "提案未收齐，可只补缺席成员。")
    authors = {mapping[k]: k for k in voters}
    proposals = {mapping[k]: plans[k] for k in voters}
    _mark(job, phase="vote")
    calls = []
    for key in voters:
        texts = "\n\n".join(
            f"{ref}" + ("" if job.opts.get("blind") else f" · {engine.name(authors[ref])}")
            + "\n" + proposals[ref] for ref in panel.shuffle(proposals))
        p = ("方案评选。只读。独立核对不同提案是否满足原任务，考虑证据、成本、风险与反例。"
             "用 0–10 的整数为每份提案评分。选择能执行的最佳提案，没有可用方案则 choice 填 none。"
             '只输出 JSON，例 {"choice":"S1","scores":{"S1":8,"S2":7},"reason":"选择依据"}。\n'
             f"用户任务：\n{task}\n\n候选提案：\n{texts}")
        calls.append((key, panel.Independent(p), stage + "评选"))
    votes = engine.parallel(job, calls, write=False)
    scores = {ref: {} for ref in proposals}
    decisions = []
    for key in voters:
        vote = evidence.read_object(votes.get(key))
        choice = vote.get("choice")
        if not isinstance(choice, str) or choice not in proposals:
            continue
        decisions.append(choice)
        for ref in scores:
            n = vote.get("scores", {}).get(ref) if isinstance(vote.get("scores"), dict) else None
            if type(n) is int and 0 <= n <= 10:
                scores[ref][key] = n
    with job.lock:
        records = job.progress.setdefault("ratings", [])
        records[:] = [r for r in records if r["round"] != stage]
        records.append(dict(round=stage, authors=authors, scores=scores))
    counts = Counter(decisions)
    totals = "、".join(f"{ref}（{engine.name(authors[ref])}）{counts[ref]}/{len(voters)}" for ref in proposals)
    job.emit("system", "info", f"正式选票 · {totals}", stage)
    needed = len(voters) if job.opts.get("strategy") == "rigorous" else len(voters) // 2 + 1
    if len(decisions) == len(voters) and counts.most_common(1)[0][1] >= needed:
        winner = counts.most_common(1)[0][0]
        return (winner, proposals[winner]), None
    if len(voters) < len(job.targets):
        job.emit("system", "info", "两席未选出一致方案，扩大评选范围。")
        return _select(engine, job, task, job.targets, flow, "全员")
    return None, _pause(job, "待你决定\n评选未得到足够有效票，请选择采用的提案或保留现状。",
                        gate="choose", candidates=proposals)


def _plan(engine, job, task, chosen, seats, lead):
    roster = "\n".join(f"- {key}：{engine.name(key)}" for key in seats)
    prompt = ("制定分工。只读。按已经选定的方案拆分任务，所有所选成员各承担一项。"
              "每项列出负责的文件或目录，范围互不重叠。仅输出 JSON，例如"
              '{"tasks":[{"agent":"a","task":"修改说明","files":["docs/"]}]}。\n'
              f"成员：\n{roster}\n任务：\n{task}\n已选方案：\n{chosen}")
    response = engine.ask(job, lead, panel.Independent(prompt), "制定分工", write=False)
    tasks, unknown, blank = engine._parse_plan_items(response, seats)
    scopes = engine._parse_scopes(response, seats)
    if unknown or blank or set(tasks) != set(seats):
        return None
    if job.opts.get("write") and (any(not scopes.get(k) for k in seats) or engine.scope_overlaps(scopes)):
        return None
    return [{"agent": k, "task": tasks[k], "files": scopes.get(k, [])} for k in seats]


def run(engine, job):
    from orchestrator import clip, configured_rounds
    seats = list(job.targets)
    if len(seats) < 2:
        return "error", "工作流至少需要两个成员"
    lead = job.opts.get("lead") if job.opts.get("lead") in seats else seats[0]
    others = [k for k in seats if k != lead]
    quick = job.opts.get("strategy") == "quick"
    reviewers = others[:1] if quick else others
    original = job.progress.get("flow") or {}
    task = original.get("task") or engine._task_text(job)
    _mark(job, task=task, gate="", revision=original.get("revision", 0))
    flow = job.progress["flow"]
    if not flow.get("chosen"):
        _mark(job, phase="propose")
        selected, paused = _select(engine, job, task, [lead, others[0]] if quick else seats, flow,
                                   "初选")
        if paused:
            return paused
        _mark(job, selected=selected[0], chosen=selected[1])
    chosen = flow["chosen"]
    if not flow.get("plan"):
        _mark(job, phase="plan")
        plan = _plan(engine, job, task, chosen, seats, lead)
        if not plan:
            return _pause(job, "分工无效、遗漏成员或写入范围重叠，未派发执行。可重新制定分工。", retry_plan=True)
        _mark(job, plan=plan, retry_plan=False)
    if job.opts.get("approve_plan") and not flow.get("approved"):
        return _pause(job, "待你决定\n方案及分工已就绪，请确认后开始执行。", gate="approve")
    if not flow.get("report"):
        _mark(job, phase="execute")
        assignments = flow.get("assigned", {})
        calls = []
        for row in flow["plan"]:
            key = row["agent"]
            scope = "、".join(row["files"]) or "只读"
            prompt = (f"分工执行。任务：\n{task}\n已选方案：\n{chosen}\n你负责：{row['task']}\n"
                      f"范围：{scope}。不得改动他人负责的文件。完成后交回结果、依据和待解决问题。")
            calls.append((assignments.get(key, key), prompt, "分工执行 / " + key))
        # A reassigned seat may own two pieces. Never dispatch duplicate keys concurrently.
        if len({k for k, _, _ in calls}) == len(calls):
            answers = engine.parallel(job, calls, write=bool(job.opts.get("write")))
            outputs = {row["agent"]: answers.get(call[0]) for row, call in zip(flow["plan"], calls)}
        else:
            outputs = {row["agent"]: engine.ask(job, *call, write=bool(job.opts.get("write")))
                       for row, call in zip(flow["plan"], calls)}
        missing = [k for k, answer in outputs.items() if not (answer or "").strip()]
        if missing:
            return _pause(job, "分工未全部完成，已保留成功步骤。缺少：" + "、".join(missing), missing=missing)
        _mark(job, phase="integrate", missing=[])
        payload = "\n\n".join(f"{key}\n{clip(value, 8000)}" for key, value in outputs.items())
        report = engine.ask(job, lead, f"整合成果，核对实际文件，返回完整交付结果及验收依据。"
                            f"\n任务：\n{task}\n已选方案：\n{chosen}\n分工结果：\n{payload}", "整合成果")
        if not (report or "").strip():
            return _pause(job, "整合未完成，可从汇总步骤继续。")
        _mark(job, report=report)
    while True:
        if job.handle.cancelled:
            raise AgentCancelled("已取消")
        revision = flow["revision"]
        _mark(job, phase="audit")
        rows = evidence.assess(engine, job, flow["report"], revision, reviewers)
        issues = [r for r in rows if r["unresolved"]]
        if not issues:
            _mark(job, phase="done")
            return "done", f"工作流已完成，修订 {revision} 次。核验依据见证据表。\n\n{flow['report']}"
        if any(r.get("missing") for r in issues):
            failed = [r["seat"] for r in issues if r.get("missing")]
            return _pause(job, "核验未收齐，可补做缺失的验收。", missing_checks=failed)
        if revision >= configured_rounds(job.opts):
            _mark(job, phase="pending", gate="limit")
            return "partial", f"已用完 {revision} 次返工，仍有 {len(issues)} 个未决项。本次未通过验收。"
        _mark(job, phase="repair", missing_checks=[])
        changed = engine.ask(job, lead, "逐项修订。保留已确认内容，核查剩余问题，返回修订后的完整交付结果。"
                             f"\n任务：\n{task}\n上次成果：\n{flow['report']}\n待处理：\n"
                             + json.dumps(issues, ensure_ascii=False), f"工作流修订 {revision + 1}")
        if not (changed or "").strip():
            return _pause(job, "修订未完成，已保留原稿和验收意见。")
        _mark(job, revision=revision + 1, report=changed)
