"""辩论稿获认可后，逐席确认其中的执行选择，按稳定的选项编号投票。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re


CHECK_INSTRUCTIONS = (
    "在首选理由和原有选票之前，连续另写每份认可稿的定稿确认行。"
    "只有整份稿已经给定一个实际做法，或不同条件已明示唯一对应的做法时，写“定稿确认 <稿号>：可直接定稿”。"
    "如果同一条件下还允许会改变成品的互斥选择，每项独立写“定稿确认 <稿号>：待选｜问题｜做法甲｜做法乙”，"
    "有更多做法可继续用｜分隔。问题用原稿同一条款及其最短可辨认的原文标题，多个席位沿用相同原文，做法写清楚。"
    "仅用于解释的举例、已具备确定执行规则的条件分支不列为待选。"
)


def protocol_lines(text):
    """跳过空行，代码及围栏占位，防止示例或正文前的声明成为结尾表态。"""
    lines = []
    fence = None
    for line in text.splitlines():
        if not line.strip():
            continue
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if marker:
            if fence is None:
                fence = marker[1]
            elif marker[1].startswith(fence) and not marker[2].strip():
                fence = None
        code = fence or marker or line.startswith(("    ", "\t"))
        lines.append("" if code else line.strip())
    return lines


@dataclass(frozen=True)
class Issue:
    question: str
    options: tuple[str, ...]


def _footer(lines, markers):
    start = len(lines)
    while start and lines[start - 1].startswith(markers):
        start -= 1
    if any(line.startswith(markers) for line in lines[:start]):
        # 同席的正式表态须在同一票尾；不得悄悄选取相互矛盾的最后一段。
        return []
    return lines[start:]


def confirmation(reply, ref):
    """确认只属于指定稿。None 表示缺失或格式冲突；空元组表示该席明确同意定稿。"""
    lines = protocol_lines(reply or "")
    draft_end = max((i for i, line in enumerate(lines) if line == "表决稿结束"), default=-1)
    lines = lines[draft_end + 1:]
    if lines and lines[-1].startswith("立场："):
        for marker in ("立场：", "首选：", "表决：", ("首选理由：", "首选理由:")):
            if lines and lines[-1].startswith(marker):
                lines.pop()
    found = []
    for line in _footer(lines, "定稿确认"):
        match = re.fullmatch(r"定稿确认\s+([^：:\s]+)\s*[：:]\s*(.+)", line)
        if not match:
            return None
        if match[1] != ref:
            continue
        if match[2] == "可直接定稿":
            found.append(None)
            continue
        fields = [s.strip() for s in match[2].split("｜")]
        if (len(fields) < 4 or fields[0] != "待选" or not all(fields[1:])
                or len(set(fields[2:])) != len(fields[2:])):
            return None
        found.append(Issue(fields[1], tuple(fields[2:])))
    if found == [None]:
        return ()
    if not found or None in found:
        return None
    return tuple(found)


@dataclass
class _Item:
    question: str
    options: list[str]
    selected: str = ""
    votes: list[str] = field(default_factory=list)
    user_selected: bool = False


def _question_key(text):
    # 标点、空白和问法可不同，执行对象须一致。同一节可能有不同的公式、图和表。
    # Keep numeric boundaries: figures 1, 2 are not figure 12, a scale 1:2 is neither.
    text = re.sub(r"(?<=\d)\s*[,，、]\s*(?=\d)", "、", text)
    text = re.sub(r"(?<=\d)\s*[:：]\s*(?=\d)", "∶", text)
    text = re.sub(r"(?<=\d)\s+(?=\d)", "·", text)
    key = re.sub(r"[\s：:，,？?。]+", "", text)
    return re.sub(r"(?:的)?(?:写法|如何呈现|呈现方式)$", "写法", key)


class ChoiceAgenda:
    def __init__(self, saved=None):
        self.items = {ref: _Item(**row) for ref, row in (saved or {}).items()}

    def snapshot(self):
        return {ref: asdict(item) for ref, item in self.items.items()}

    def choose(self, selections):
        remaining = {key for key, item in self.items.items() if not item.selected}
        if not isinstance(selections, dict) or not remaining or set(selections) != remaining:
            raise ValueError("请逐项选择全部未决问题")
        for key in remaining:
            item = self.items[key]
            options = {f"{key}/{i}": value for i, value in enumerate(item.options, 1)}
            value = selections[key]
            if not isinstance(value, str) or value not in options:
                raise ValueError("选项已变更，请重新选择")
            item.selected = options[value]
            item.user_selected = True

    def __bool__(self):
        return bool(self.items)

    @property
    def complete(self):
        return bool(self.items) and all(item.selected for item in self.items.values())

    def add(self, issues):
        for issue in issues:
            item = next((item for item in self.items.values()
                         if _question_key(item.question) == _question_key(issue.question)), None)
            if item is None:
                self.items[f"Q{len(self.items) + 1}"] = _Item(issue.question, list(issue.options))
            else:
                item.options.extend(option for option in issue.options if option not in item.options)

    def summary(self):
        lines = []
        for ref, item in self.items.items():
            if item.selected:
                index = item.options.index(item.selected) + 1
                who = "用户" if item.user_selected else "全体"
                lines.append(f"{ref} {item.question} — {who}选定 {ref}/{index}：{item.selected}")
            else:
                lines.append(f"{ref} {item.question} — 尚未选定")
                lines.extend(f"  {ref}/{i}：{option}" for i, option in enumerate(item.options, 1))
        return "\n".join(lines)

    def prompt(self):
        parts = [self.summary()]
        for ref, item in self.items.items():
            if not item.selected and item.votes:
                parts.append(f"上轮 {ref}：" + "；".join(item.votes))
        parts.append(
            "只讨论上面尚未选定的执行选择；已选定的条目继续生效。检查不同条款不会要求互相矛盾的操作。"
            "每个未定项只选一种能实际采用的做法。若能提出更合适的具体选项，可先提出，下一轮才可表决。"
            "结尾每项独立一行“逐项表决 Q1：Q1/1｜简短理由”，编号替换为该问题的真实编号。"
            "新增做法写“新增选项 Q1：完整做法”，同一项本轮只新增或只投票。"
        )
        return "\n".join(parts)

    def vote(self, replies, seats):
        """只计本轮全体原席位的票。新提案在计票后加入，旧编号不变。"""
        seats = list(seats)
        if len(seats) < 2 or len(set(seats)) != len(seats):
            raise ValueError("逐项表决至少需要两个不同席位")
        receipts = {seat: _footer(protocol_lines(replies.get(seat) or ""), ("逐项表决", "新增选项"))
                    for seat in seats}
        for ref, item in self.items.items():
            if item.selected:
                continue
            values = {f"{ref}/{i}": value for i, value in enumerate(item.options, 1)}
            marks = re.compile(rf"(逐项表决|新增选项)\s+{ref}(?![0-9])\s*[：:]\s*(.+)")
            prefix = re.compile(rf"(?:逐项表决|新增选项)\s+{ref}(?![0-9])")
            votes, added = [], []
            item.votes = []
            for seat in seats:
                stated = [line for line in receipts[seat] if prefix.match(line)]
                mark = marks.fullmatch(stated[0]) if len(stated) == 1 else None
                if mark and mark[1] == "新增选项":
                    option = mark[2].strip()
                    added.append(option)
                    item.votes.append(f"{seat} 提出 {option}")
                    continue
                if mark:
                    choice, _, reason = mark[2].partition("｜")
                    choice = choice.strip()
                    if choice in values:
                        votes.append(choice)
                        item.votes.append(f"{seat} 选 {choice}" + (f"（{reason.strip()}）" if reason.strip() else ""))
                        continue
                item.votes.append(f"{seat} 未有效选择")
            item.options.extend(option for option in added if option not in item.options)
            if len(votes) == len(seats) and len(set(votes)) == 1:
                item.selected = values[votes[0]]
