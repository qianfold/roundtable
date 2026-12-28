"""Read-only acceptance reports. Keep reviewer judgements separate from local checks."""
from __future__ import annotations

import ast
import json
import re
from fractions import Fraction

from panel import Independent


def read_object(text):
    raw = (text or "").strip()
    if raw.startswith("~~~") or raw.startswith(chr(96) * 3):
        lines = raw.splitlines()
        if len(lines) >= 3 and lines[-1].strip() == raw[:3]:
            raw = "\n".join(lines[1:-1])
    try:
        result = json.loads(raw)
        return result if isinstance(result, dict) else {}
    except (ValueError, RecursionError):
        return {}


def _number(expr):
    if not re.fullmatch(r"[0-9+\-*/. ()]+", expr) or len(expr) > 160:
        raise ValueError

    def value(node):
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return Fraction(ast.get_source_segment(expr, node))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            factor = -1 if isinstance(node.op, ast.USub) else 1
            return factor * value(node.operand)
        if isinstance(node, ast.BinOp):
            a, b = value(node.left), value(node.right)
            if isinstance(node.op, ast.Add):
                return a + b
            if isinstance(node.op, ast.Sub):
                return a - b
            if isinstance(node.op, ast.Mult):
                return a * b
            if isinstance(node.op, ast.Div):
                return a / b
        raise ValueError

    return value(ast.parse(expr, mode="eval").body)


def arithmetic(equation):
    if not equation:
        return ""
    try:
        left, right = equation.replace("×", "*").replace("÷", "/").split("=")
        return "match" if _number(left.strip()) == _number(right.strip()) else "mismatch"
    except (ValueError, SyntaxError, ArithmeticError, RecursionError):
        return "unsupported"


def findings(text, source, seat):
    checks = read_object(text).get("checks")
    if not isinstance(checks, list) or not 1 <= len(checks) <= 12:
        return []
    results = []
    for row in checks:
        if not isinstance(row, dict) or any(not isinstance(row.get(key, ""), str)
                                            for key in ("claim", "basis", "quote", "equation", "verdict")):
            return []
        claim = row.get("claim", "").strip()
        verdict = row.get("verdict")
        basis = row.get("basis", "").strip()
        if not claim or not basis or verdict not in ("support", "challenge", "uncertain"):
            return []
        quote = row.get("quote", "").strip()
        equation = row.get("equation", "").strip()
        math = arithmetic(equation)
        excerpt = ("found" if quote in source else "missing") if quote else ""
        unresolved = verdict != "support" or excerpt == "missing" or math in ("mismatch", "unsupported")
        results.append(dict(seat=seat, claim=claim[:300], verdict=verdict, basis=basis[:1200],
                            quote=quote[:400], equation=equation[:330], math=math, excerpt=excerpt,
                            unresolved=unresolved))
    return results


def audit_prompt(task, report):
    return Independent(
        "独立验收。你只负责核验，禁止改文件。对照用户要求和交付物逐条检查事实、文件、算式和可复验结果。"
        "不要把他人的一致意见当作证明。无法核实写 uncertain。请使用用户语言填写内容，"
        "只输出含 1 至 12 项的 JSON，不得遗漏阻碍交付的问题。\n"
        '{"checks":[{"claim":"待核对的具体说法","verdict":"support","basis":"依据、出处或复现步骤",'
        '"quote":"从交付正文逐字摘录，可省略","equation":"2*3=6"}]}\n'
        "verdict 取 support、challenge 或 uncertain。equation 仅填写与说法有关、可精确复算的十进制四则等式，无则省略。"
        "识别可改变结论的反例。不要照抄示例。\n用户要求：\n" + task + "\n交付正文：\n" + report)


def assess(engine, job, report, revision=0, reviewers=None):
    lead = job.opts.get("lead") or job.targets[0]
    seats = reviewers or [k for k in job.targets if k != lead] or [lead]
    if job.opts.get("strategy") == "quick":
        seats = seats[:1]
    prompt = audit_prompt(engine._task_text(job), report)
    phase = f"独立验收 {revision + 1}"
    replies = engine.parallel(job, [(k, prompt, phase) for k in seats], write=False)
    rows = []
    for k in seats:
        found = findings(replies.get(k), report, k)
        if not found:
            found = [dict(seat=k, claim="核验报告", verdict="uncertain", basis="未收到格式有效的核验报告",
                          quote="", equation="", math="", excerpt="", unresolved=True, missing=True)]
        rows.extend(found)
    with job.lock:
        job.progress["evidence"] = rows
    failures = sum(row["unresolved"] for row in rows)
    job.emit("system", "info", f"核验 {len(rows)} 项，待处理 {failures} 项。仅标注复算和原文匹配的项目经过本地检查。", phase)
    return rows


def check_result(engine, job, result):
    with job.lock:
        start = next((e["i"] for e in reversed(job.events) if e["kind"] == "user"), 0)
        records = [e for e in job.events[start:] if e["kind"] == "output"
                   and not e["title"].startswith("独立验收 ")]
    if not records:
        return "partial", result[1] + "\n未找到可供核验的成果。"
    if job.mode == "direct":
        report = "\n\n".join(e["text"] for e in records)
    elif job.mode == "review":
        lead = job.opts.get("lead") or job.targets[0]
        report = next((e["text"] for e in reversed(records) if e["agent"] == lead), "")
    elif job.mode == "debate":
        report = result[1] + "\n" + records[-1]["text"]
    else:
        report = records[-1]["text"]
    with job.lock:
        job.progress["verify_result"] = list(result)
    job.save()
    rows = assess(engine, job, report)
    if not any(r.get("missing") for r in rows):
        with job.lock:
            job.progress.pop("verify_result", None)
    if any(r["unresolved"] for r in rows):
        return "partial", "核验尚有未决项，请查看证据表。\n" + result[1]
    return "done", result[1] + "\n核验已完成，请查看各项依据。"
