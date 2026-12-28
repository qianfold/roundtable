"""Persisted ballot labels, independent readings and role-neutral proposals."""
import hashlib
import json
import random
import re


class Independent(str):
    """Read in a fresh session without prior messages, aliases or original role hints."""


def labels(job, name, seats):
    with job.lock:
        maps = job.progress.setdefault("labels", {})
        if name not in maps or set(maps[name]) != set(seats):
            numbers = list(range(1, len(seats) + 1))
            random.SystemRandom().shuffle(numbers)
            maps[name] = {key: f"S{n}" for key, n in zip(seats, numbers)}
        return dict(maps[name])


def ballot_context(job, name, aliases, replies):
    """Votes may only be reused against the same speakers, labels and texts."""
    data = json.dumps([aliases, replies], sort_keys=True, ensure_ascii=True)
    digest = hashlib.sha256(data.encode()).hexdigest()
    with job.lock:
        contexts = job.progress.setdefault("ballots", {})
        if contexts.get(name, {}).get("digest") != digest:
            contexts[name] = dict(digest=digest, start=len(job.events))
            if "ratings" in job.progress:
                job.progress["ratings"] = [row for row in job.progress["ratings"] if row["round"] != name]


def shuffle(values):
    result = list(values)
    random.SystemRandom().shuffle(result)
    return result


def rate(job, round_name, authors, replies, names, lines):
    scores = {ref: {} for ref in authors}
    for voter, reply in replies.items():
        seen = set()
        for line in lines(reply or ""):
            m = re.fullmatch(r"独立评分\s+(\S+?)\s*[：:]\s*(10|[0-9])", line)
            if not m or m[1] not in scores:
                continue
            if m[1] in seen:
                scores[m[1]].pop(voter, None)
            else:
                scores[m[1]][voter] = int(m[2])
            seen.add(m[1])
    result = dict(round=round_name, authors=authors, scores=scores)
    with job.lock:
        ratings = job.progress.setdefault("ratings", [])
        ratings[:] = [row for row in ratings if row["round"] != round_name] + [result]
    rows = []
    for ref, author in authors.items():
        ratings = scores[ref]
        details = "、".join(f"{names(key)} {n}/10" for key, n in ratings.items()) or "未收到有效评分"
        rows.append(f"{ref} · {names(author)} — {details}")
    job.emit("system", "info", "已揭晓作者。评分仅供比较，选稿按正式表决。\n" + "\n".join(rows), "独立评分")
