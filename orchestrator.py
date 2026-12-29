"""圆桌会议调度、协作模式和断点恢复。"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from copy import deepcopy
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext

from agents import (
    AgentCancelled, AgentError, AgentTimeout, ConversationSessions, DeepSeekToolOnlyReply, GeminiQuotaExhausted,
    RunHandle, session_title, split_deepseek_reply,
)
import debate_tie_flow
import panel
import evidence
import cooperation
import provider_api
import model_routes
from debate_choices import CHECK_INSTRUCTIONS, ChoiceAgenda, confirmation, protocol_lines
from tools.attachment_scope import SelectedFiles
from tools.zip_materials import prepare_zip_materials

ROOT = os.path.dirname(os.path.abspath(__file__))
MAX_CTX = 12000  # 拼进提示词的上一轮输出最多保留多少字符
VERDICT_RE = re.compile(r"\s*\**结论[:：]\s*(通过|需要修改)\**\s*")
DECISION_INSTRUCTION = (
    "只有继续工作确实依赖用户独有的偏好、授权或无法自行核查的必要信息时，才中止讨论。"
    "这时说明为什么必须由用户决定，并用最后单独一行“需要用户决定：”写出具体问题和可选项（如有），"
    "代替通常的结论或立场。技术分歧、可查证的问题和是否继续讨论都由成员自行处理；"
    "无需用户决定时不要输出这个标记。"
)


def configured_rounds(opts):
    """互审轮数或辩论的反驳轮数；兼容浏览器为保持精度传来的十进制文本。"""
    value = opts.get("rounds", 1)
    if isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        value = int(value)
    if type(value) is not int or value < 1:
        raise ValueError("轮数必须是正整数")
    return value


def browser_rounds(value):
    return value if value <= 2**53 - 1 else str(value)


def requests_web_lookup(request):
    """只判断用户本轮是否明确要求查网；工作流提示、旧议程和附件不参与。"""
    source = r"(?:网上|网络|网页|官网|官方网站|github|https?://|\b(?:the web|internet|online)\b)"
    lookup = (r"(?:搜索|查找|查询|查看|检索|核实|核对|打开|访问|浏览|搜(?!索)|查(?!找|询|看)|"
              r"\b(?:search|browse|look up|check|verify|visit|fetch)\b)(?!功能|模块|接口|\s+features?\b)")
    near = r"[^。！？；，,.!?;\n]{0,32}?"
    action = (rf"{lookup}{near}{source}|{source}\s*(?:上|里|中)?\s*{lookup}|"
              r"(?:联网|上网|查网|网搜)(?=\s*(?:查|核|搜|看|找|对比|比较|验证|调研|研究|[，。！？；,;.!?\s]|$))|"
              r"\b(?:(?:do|run|perform|use)\s+(?:a\s+)?web search|go online|use the (?:web|internet))\b")
    negative = r"(?:不要|不得|禁止|无需|不用|别|请勿|不能)\s*(?:再|去|在)?|\b(?:do not|don't|never|avoid)\s+"
    local_only = (r"(?:仅|只)(?:使用|用|查|根据|依据|看|核对)本地|\bonly (?:use |check )?local\b|\blocal \w+ only\b|"
                  r"\b(?:offline only|no (?:web|online|internet) (?:search|access)|without (?:internet|network|web) access)\b")
    if re.search(rf"(?:{negative})\s*(?:{action})|{local_only}", request, re.I):
        return False
    return bool(re.search(action, request, re.I))


def user_decision_question(text):
    """仅接收结尾独立给出的具体问题，排除示例和表示无需决策的回复。"""
    lines = protocol_lines(text) if isinstance(text, str) else []
    if not lines:
        return None
    match = re.fullmatch(r"需要用户决定[：:]\s*(.+?)\s*", lines[-1])
    if not match:
        return None
    question = match[1].strip()
    if question.strip(" 。.？?") in ("", "无", "否", "暂无", "不需要", "无需", "没有", "具体问题"):
        return None
    if re.match(r"^(?:(?:当前|目前|本轮|本次|暂时)?(?:无需|无须|不需要|不用)(?:由)?用户(?:决定|决策|选择|确认|介入)|无(?:需用户决定的)?问题)(?:[。，,；;！!\s]|$)", question):
        return None
    return question

# 开场说明：只在每个智能体会话的第一条消息里发，续接时不再重复（会话里已经有了）
PREAMBLE = (
    "你是“圆桌”中的一员，其他成员是别家公司的编程智能体。"
    "各成员共享的工作目录是 {ws}，项目文件都放在这里（用相对路径时以它为准），"
    "用户上传的文件在 {ws}\\uploads。回答要具体、可执行。"
)
REPLY_LANGUAGE = (
    "For user-facing text, follow the user's explicit language instructions; otherwise reply in the language "
    "of their current request. Ignore the language of workflow instructions, quoted material and other agents "
    "when choosing the reply language. Keep required protocol markers, JSON fields and verbatim quotes intact."
)
SHUTDOWN_MSG = "服务关闭，已取消"
ARCHIVE_DIR = ".roundtable"        # 工作区里的归档 / worktree / 临时文件目录
LEGACY_ARCHIVE_DIR = ".sanfang"    # 改名前（三方会谈时期）的归档目录：删旧对话时一起清理


class DeleteFailed(OSError):
    """删除对话时记录文件删不掉：对话保持原样，可以重试。"""


# 删除结果：deleted=是否删掉了对话记录；leftovers=记录删掉后，没能删掉的快照 / 归档路径（请用户手动删）
DeleteResult = namedtuple("DeleteResult", "deleted leftovers")
DebateVote = namedtuple("DebateVote", "approved preferred opposed")


class ArchivePathError(OSError):
    """归档目录不合规（越界 / 链接 / 联接）或无法核验。"""


# 对话 ID：新的是 32 位十六进制（uuid4，实际上不会撞）；旧记录的 8 位 ID 照样认
JOB_ID_RE = re.compile(r"[0-9a-f]{8}(?:[0-9a-f]{24})?")


def clip(s: str, n: int = MAX_CTX) -> str:
    if len(s) <= n:
        return s
    return f"{s[:n // 2]}\n…（已截断，原文共 {len(s)} 字）…\n{s[-n // 2:]}"


def _is_review_title(title):
    return bool(re.fullmatch(r"第 \d+ 轮审查", title.partition(" · ")[0]))


def _history_event(event):
    """显示、续接和转发旧稿时应用与收稿相同的规则，保留原始事件和编号。"""
    if (event.get("kind") == "output" and
            re.search(r" · 超时，已保留写出的部分（\d+ 秒）$", event.get("title") or "")):
        return dict(event, kind="error", incomplete=True)
    if event.get("agent") == "deepseek" and event.get("kind") == "output":
        raw = event.get("text") or ""
        answer, checkpoint = split_deepseek_reply(raw, review=_is_review_title(event.get("title") or ""))
        if checkpoint is not None:
            return dict(event, kind="error", text=str(DeepSeekToolOnlyReply()))
        if answer != raw:
            return dict(event, text=answer)
    return event


def _history_events(events):
    return [_history_event(e) for e in events]


def _debate_coverage(events, own_outputs):
    """从本场成功的反驳和主席回复推算该会话实际收过哪些发言的首尾节选。"""
    users = [e for e in events if e.get("kind") == "user"]
    if len(users) != 1 or users[0].get("title") not in ("辩论", "debate"):
        return {}
    own_ids = {e["i"] for e in own_outputs}
    starts, coverage = {}, {}
    speeches = {}
    for event in events:
        kind, agent, idx = event.get("kind"), event.get("agent"), event.get("i")
        if kind not in ("start", "output") or not isinstance(idx, int):
            continue
        title = event.get("title") or ""
        if title.startswith("主席综合（长会节选）"):
            continue  # 节选和归档索引不能证明各轮的 5000 字原文都已送达。
        if re.match(r"^主席综合(?=\s*(?:·|[（(]|$))", title):
            stage = 0
        else:
            match = re.match(r"^第\s*([1-9][0-9]*)\s*轮\s*·\s*(各自回答|反驳与修正)(?=\s*(?:·|[（(]|$))", title)
            if not match:
                continue
            stage = int(match[1])
            if (stage == 1) != (match[2] == "各自回答"):
                continue
        if kind == "start":
            starts[agent, stage] = idx
            continue
        start = starts.pop((agent, stage), None)
        if idx in own_ids and start is not None:
            groups = speeches.values() if stage == 0 else (speeches.get(stage - 1, ()),)
            limit = 5000 if stage == 0 else 6000
            for group in groups:
                for speaker, prior_idx in group:
                    if speaker != agent and prior_idx < start:
                        coverage[prior_idx] = max(coverage.get(prior_idx, 0), limit)
        if stage:
            speeches.setdefault(stage, []).append((agent, idx))
    return coverage


def _missing_excerpt(text, seen, limit):
    """补回 clip(text, limit) 中尚未由 clip(text, seen) 送达的原文片段。"""
    size = len(text)
    if limit <= 0 or seen >= min(size, limit) or not size:
        return ""
    if seen <= 0:
        return clip(text, limit)
    known = seen // 2
    if size <= limit:
        return "【补充上次节选省略的中段】\n" + text[known:size - known]
    wanted = limit // 2
    if wanted == known:
        return ""
    return ("【补充上次开头节选的后续】\n" + text[known:wanted]
            + "\n【补充上次结尾节选的前文】\n" + text[size - wanted:size - known])


def parse_verdict(text: str | None) -> str:
    """审查结论只看最后一个非空行；匹配不上视为“待确认”，不算通过。"""
    if not text or not isinstance(text, str):
        return "待确认"
    lines = protocol_lines(text)
    if not lines:
        return "待确认"
    m = VERDICT_RE.fullmatch(lines[-1])
    return m.group(1) if m else "待确认"


def _norm_path(p: str) -> str:
    # realpath：先解析符号链接 / 目录联接，和 server.py 的检查保持一致，联接不能绕过服务根目录保护
    return os.path.normcase(os.path.realpath(p))


def _is_within(child: str, parent: str) -> bool:
    """child 是否等于 parent 或位于 parent 之内。"""
    c, p = _norm_path(child), _norm_path(parent)
    try:
        return os.path.commonpath([c, p]) == p
    except ValueError:
        return False


def _overlaps_service_root(path: str, workspace: str | None = None, root: str = ROOT) -> bool:
    """path 是否与服务根目录 root 重叠（等于、在其内或包含它），workspace 及其子目录除外。"""
    if workspace and _is_within(path, workspace):
        return False
    return _is_within(path, root) or _is_within(root, path)


class _QuotaWait(Exception):
    """某一家额度用完、知道什么时候恢复：编排器暂停它，到点再接着跑。"""
    def __init__(self, until):
        super().__init__(until)
        self.until = until


class IsolationBaselineRequired(ValueError):
    def __init__(self, message, baseline):
        super().__init__(message)
        self.baseline = baseline


def _decision_result(questions, name):
    by_question = {}
    for key, question in questions:
        by_question.setdefault(question, []).append("圆桌" if key == "system" else name(key))
    lines = [f"• {'、'.join(names)}：{question}" for question, names in by_question.items()]
    return "needs_input", "待你决定\n" + "\n".join(lines)


class Job:
    """网页里的一个对话。可以接着问多轮；各家智能体在这个对话里各自有固定会话（sessions）。"""
    FIELDS = ("id", "mode", "prompt", "targets", "files", "opts", "events", "state",
              "created", "title", "pinned", "sessions", "turns", "turn_prompt", "stats", "archive_ws",
              "archive_legacy", "agent_state", "board", "kept_dirs", "attachment_sources", "summary_pending",
              "review_context", "progress")

    def __init__(self, mode, prompt, targets, files, opts, store_dir=None):
        self.id = uuid.uuid4().hex  # 32 位：碰撞概率可以忽略
        self.mode = mode
        self.prompt = prompt      # 第一条指令（没起标题时用它当标题）
        self.turn_prompt = prompt # 当前这一轮的指令
        self.turns = 0
        self.targets = targets
        self.files = files
        self.opts = opts
        self.events: list[dict] = []
        self.state = "running"
        self.created = time.time()
        self.title = ""          # 用户起的标题；空则显示指令开头
        self.pinned = False      # True = 在“项目”里，False = 临时对话
        self.sessions: dict = {} # agent|model -> 会话 ID（只属于这个对话）
        self.stats: dict = {}    # agent -> 最近一次的上下文占用 / 缓存命中率
        self.agent_state: dict = {}  # agent -> {"state", "since", "started", "note"}：这一轮每家走到哪一步
        self.board: list = []        # 分工的任务卡片：[{id, agent, task, files, state, turn, prompt}]
        self.summary_pending = False  # 这一轮普通分工已补齐任务卡，仍欠主持人的只读汇总
        self.review_context = {}  # 当前互审阶段原始要求，各审查席共用
        self.progress = {}
        self._replay = {}
        self._review_retry = None  # 单席补审期间绑定原始 start，不修改原有事件
        self._continued_review = None  # 本次续接的原稿位置；作者开始修订时随 start 持久化
        self.kept_dirs: list = []    # 各轮留在磁盘上的工作目录 [{turn, path}]（整场会议的，不随每轮的选项替换）
        self.attachment_sources = []  # 用户历次选定的本机文件/目录，只用于操作历史芯片
        self._live_dirs: list = []   # 本轮尚未完成回收判定的目录，读写均持 self.lock。
        self.archive_ws = None   # 互审归档写在哪个工作区（删除时按它找，换了工作区也不会删错）
        self.archive_legacy = False  # 升级前的旧记录：归档位置不明，删除时只列出、不自动删
        self.store_dir = store_dir
        self.deleted = False
        self.save_failed = False
        self.handle = RunHandle()
        self.lock = threading.Lock()
        self.save_lock = threading.Lock()  # 写盘（记录 + 全文归档）和删除共用，删除后不会再被写回来
        self._bind_sessions()

    def session_label(self):
        """智能体会话名里的对话名：用户起的标题，没有就用第一条指令的开头。"""
        if self.title:
            return re.sub(r"\s+", " ", self.title).strip()[:40]
        return re.sub(r"\s+", " ", self.prompt).strip()[:16]

    def _bind_sessions(self):
        self.agent_sessions = ConversationSessions(self.sessions, self.save, self.session_label())

    def record_attachment_paths(self, paths):
        if not isinstance(paths, (list, tuple)) or not paths:
            return
        sources = {os.path.normcase(r["path"]): r for r in (self.attachment_sources or [])
                   if isinstance(r, dict) and isinstance(r.get("path"), str)}
        for path in paths:
            if not isinstance(path, str) or not os.path.isabs(path) or "\0" in path:
                continue
            path = os.path.realpath(path)
            if os.path.isdir(path):
                kind = "directory"
            elif os.path.isfile(path):
                kind = "file"
            else:
                continue
            sources[os.path.normcase(path)] = {"path": path, "kind": kind}
        self.attachment_sources = list(sources.values())

    @classmethod
    def load(cls, path, store_dir):
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
        job = cls(d["mode"], d["prompt"], d.get("targets", []), d.get("files", []), d.get("opts", {}), store_dir)
        for k in cls.FIELDS:
            if k in d:
                setattr(job, k, d[k])
        if "attachment_sources" not in d:
            # 老记录只认识保留下来的结构化选择。消息里的路径可能是普通正文。
            job.record_attachment_paths(job.opts.get("paths") if isinstance(job.opts, dict) else None)
        if not d.get("turn_prompt"):
            job.turn_prompt = job.prompt
        if "archive_legacy" not in d and not d.get("archive_ws"):
            # 这个版本之前存的记录（不论 8 位还是 32 位 ID）且没有登记归档位置：归档在哪个工作区不明
            job.archive_legacy = True
        if not any(e.get("kind") == "user" for e in job.events):
            # 旧格式记录：补上用户那条消息
            job.events.insert(0, {"i": 0, "agent": "user", "kind": "user", "title": "",
                                  "text": job.prompt, "ts": job.created})
            for i, e in enumerate(job.events):
                e["i"] = i
        # 旧记录把保留目录记在 opts 里：搬到会议字段上
        old = (job.opts or {}).pop("kept_dirs", None) if isinstance(job.opts, dict) else None
        if isinstance(old, list):
            have = {(r.get("turn"), r.get("path")) for r in job.kept_dirs if isinstance(r, dict)}
            job.kept_dirs = list(job.kept_dirs) + [r for r in old if isinstance(r, dict) and (r.get("turn"), r.get("path")) not in have]
        # Older saves kept the last turn's uploads in job.files only. Preserve
        # these structured paths before the next follow-up replaces that field.
        last_zip_uploads = [f for f in (job.files or []) if isinstance(f, str) and f.lower().endswith(".zip")]
        if last_zip_uploads:
            last_user = next(e for e in reversed(job.events) if e.get("kind") == "user")
            last_user.setdefault("zip_uploads", last_zip_uploads)
        job.deleted = False
        job.save_failed = False
        job._bind_sessions()
        job.recovered = False
        if job.mode == "collab" and not job.opts.get("isolate"):
            cards = [c for c in job.board or [] if isinstance(c, dict) and c.get("turn") == job.turns]
            if job.state in ("running", "interrupted") and cards:
                # 改派是串行的。服务在执行中关闭时，可重新领回本次没有交回的卡。
                last_dispatch = next((e for e in reversed(job.events) if e.get("kind") == "user"
                                      or (e.get("agent") == "system" and e.get("text", "").startswith("任务卡改派："))), {})
                if last_dispatch.get("agent") == "system":
                    for c in cards:
                        if c.get("state") == "doing":
                            # 旧版可能已单独写入改派发言，还未来得及更新看板。
                            returned = any(e.get("kind") == "output" and e.get("agent") == c.get("owner")
                                           and e.get("title", "").startswith("改派执行 · ")
                                           and e.get("card_id", c["id"]) == c["id"]
                                           for e in job.events[last_dispatch["i"] + 1:])
                            c["state"] = "done" if returned else "failed"
                            job.recovered = True
                    if ("summary_pending" not in d and all(c.get("state") == "done" for c in cards)
                            and not any(e.get("card_summary") for e in job.events[last_dispatch["i"] + 1:])):
                        job.summary_pending = True
                        job.recovered = True
            if ("summary_pending" not in d and cards and all(c.get("state") == "done" for c in cards)
                    and job.events and job.events[-1].get("agent") == "system"
                    and job.events[-1].get("text") == "改派的任务完成了"):
                job.summary_pending = True
                job.recovered = True
        tie = job.opts.get("tie_decision") if job.mode == "debate" else None
        if job.state == "running" and tie:
            if tie.get("status") in ("resolved", "selected"):
                job.state = "done"
                message = debate_tie_flow.selected_text(tie, tie["selected"])
            elif tie.get("status") == "choices_pending":
                job.state = "needs_input"
                message = f"已选中 {tie['selected']}。执行选项核对在服务关闭时中断，请依据已保存的逐项表决继续。"
            else:
                job.state = "needs_input"
                message = "平票处理在服务关闭时中断。已保留冻结原稿及已有回执，等待决定。"
                if tie.get("status") != "waiting":
                    revising = tie.get("status") == "revising" and tie.get("reason")
                    tie.update(status="waiting", decision_id=uuid.uuid4().hex,
                               reason=tie["reason"] if revising else "unconfirmed",
                               reason_label=tie["reason_label"] if revising else "核验未确认",
                               evidence=tie.get("evidence", "") + "\n" + message)
            job.recovered = True
            job._append_event_locked("system", "info", message)
        elif (job.state == "running" and job.mode == "review" and job.targets and job.events
              and job.events[-1].get("kind") == "output" and "review_card" in job.events[-1]
              and (stage := job._review_stage_locked())):
            job.state, message = job._review_result_locked(stage, str)
            job.recovered = True
            job._append_event_locked("system", "info", message)
        elif job.state == "running" and job.events and job.events[-1].get("card_summary"):
            # 输出已持久化、末条状态尚未落盘时停服：这份汇总已经交付。
            job.state = "done"
            job.recovered = True
            job._append_event_locked("system", "info", "任务卡已全部完成，主持人已补充汇总")
        elif job.state == "running":  # 上次关闭时还没跑完
            job.state = "interrupted"
            job.recovered = True
            job.events.append({"i": len(job.events), "agent": "system", "kind": "error",
                               "title": "", "text": "服务关闭时这个任务还没跑完，已中断", "ts": time.time()})
        if job.state == "interrupted" or (job.recovered and tie):
            for seat in (job.agent_state or {}).values():
                if isinstance(seat, dict) and seat.get("state") in ("queued", "starting", "running", "waiting"):
                    seat.update(state="interrupted", note="")
                    job.recovered = True
        return job

    def _kept_with_dirs_locked(self, dirs):
        records = list(self.kept_dirs)
        known = {r["path"] for r in records if isinstance(r, dict) and r.get("turn") == self.turns and r.get("path")}
        records.extend({"turn": self.turns, "path": d} for d in dict.fromkeys(dirs) if d and d not in known)
        return records

    def save(self):
        if not self.store_dir:
            return
        # 快照在 self.lock 内生成，写盘放在锁外（只持 save_lock），不挡住网页读取
        with self.save_lock:
            with self.lock:
                if self.deleted:
                    return
                data = {k: getattr(self, k) for k in self.FIELDS}
                data["sessions"] = (self.agent_sessions.snapshot() if hasattr(self, "agent_sessions")
                                    else {k: dict(v) if isinstance(v, dict) else v for k, v in self.sessions.items()})
                data["stats"] = {k: dict(v) if isinstance(v, dict) else v for k, v in self.stats.items()}
                data["events"] = list(self.events)
                data["progress"] = deepcopy(self.progress)
                data["board"] = [dict(c) if isinstance(c, dict) else c for c in (self.board or [])]
                # 进程若突然结束，这份磁盘快照仍能定位尚未判定是否回收的现场。
                data["kept_dirs"] = self._kept_with_dirs_locked(self._live_dirs)
            self._write(data)

    def _write(self, data):
        """只在持有 save_lock 时调用。"""
        path = os.path.join(self.store_dir, f"{self.id}.json")
        tmp = f"{path}.{threading.get_ident()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
        except OSError:
            self.save_failed = True
            return
        # Windows 上目标文件偶尔被杀毒/索引占用，os.replace 会“拒绝访问”：重试几次，仍失败则保留 .tmp 并标记保存失败
        for i in range(10):
            try:
                os.replace(tmp, path)
                self.save_failed = False
                return
            except PermissionError:
                time.sleep(0.05 * (i + 1))
            except OSError:
                break
        self.save_failed = True

    # 注意：self.lock 不可重入。*_locked 方法只能在已经持有 self.lock 时调用。
    def _append_event_locked(self, agent, kind, text, title=""):
        self.events.append({"i": len(self.events), "agent": agent, "kind": kind,
                            "title": title, "text": text, "ts": time.time()})

    def emit(self, agent, kind, text, title="", *, session_id=None, card_id=None, card_summary=False, zip_uploads=None,
             quota=None):
        with self.lock:
            self._append_event_locked(agent, kind, text, title)
            if self._review_retry and self._review_retry["agent"] == agent:
                self.events[-1]["review_card"] = self._review_retry["event"]
            if (self._continued_review and kind == "start"
                    and title.partition(" · ")[0] == f"第 {self._continued_review['round']} 轮修改"):
                self.events[-1]["continued_review"] = self._continued_review
            if quota is not None:
                self.events[-1].update(quota_exhausted=True, quota_reset_at=quota.reset_at)
            if zip_uploads is not None:
                self.events[-1]["zip_uploads"] = zip_uploads
            if session_id is not None:
                self.events[-1]["session_id"] = session_id
            if card_id is not None:
                self.events[-1]["card_id"] = card_id
                if kind == "output":
                    cards = [c for c in self.board if c.get("turn") == self.turns]
                    card = next(c for c in cards if c["id"] == card_id)
                    card["state"] = "done"
                    self.summary_pending = all(c["state"] == "done" for c in cards)
            if card_summary:
                self.events[-1]["card_summary"] = True
                self.summary_pending = False
        self.save()

    def set_agent_state(self, agent, state, note="", *, quota=None, incomplete_review=False, fragment=False):
        """每家的状态：queued 排队 / starting 启动中 / running 运行中 / done 完成 / failed 失败 /
        timeout 超时 / cancelled 已取消 / abandoned 已放弃（Gemini 停不下来，结果忽略）。"""
        now = time.time()
        with self.lock:
            cur = self.agent_state.get(agent) or {}
            active = ("queued", "starting", "running")
            # 从“没在跑”进入排队 / 启动，算一次新的开始；之后的状态沿用这次的开始时间（用来算耗时）
            new_run = state in active and cur.get("state") not in active
            started = now if new_run or not cur.get("started") else cur["started"]
            self.agent_state[agent] = {"state": state, "since": now, "started": started, "note": note,
                                       "turn": self.turns}
            if incomplete_review:
                self.agent_state[agent]["incomplete_review"] = True
            if fragment:
                self.agent_state[agent]["fragment"] = True
            if quota is not None:
                self.agent_state[agent].update(quota_exhausted=True, quota_reset_at=quota.reset_at)

    def finish(self, state, kind, msg):
        """终态和结束消息在同一把锁里写入：网页看到终态时，结束消息一定已经在事件里。
        已经结束的不再重复收尾（关服务时强制收尾后，工作线程晚到的收尾会被忽略）。"""
        with self.lock:
            if self.state != "running":
                return False
            if self._live_dirs:
                self.kept_dirs = self._kept_with_dirs_locked(self._live_dirs)
                self._live_dirs.clear()
            self._append_event_locked("system", kind, msg)
            self._review_retry = None
            self._continued_review = None
            self.state = state
        self.save()
        return True

    def snapshot(self, since=0):
        """一次取锁同时拿到摘要和事件，避免两次读取之间状态变化。"""
        with self.lock:
            summary = self._summary_locked()
            summary["continuation"] = self._continuation_locked()
            summary["ratings"] = deepcopy(self.progress.get("ratings", []))
            summary["evidence"] = deepcopy(self.progress.get("evidence", []))
            flow = self.progress.get("flow", {})
            summary["flow"] = {k: deepcopy(flow[k]) for k in
                               ("phase", "gate", "selected", "chosen", "plan", "revision", "assigned",
                                "candidates", "missing", "missing_checks") if k in flow}
            decision = self.opts.get("tie_decision") if self.mode == "debate" else None
            if decision:
                # 完整选稿资料仅随当前对话的详情发给页面，侧栏不重复传输所有历史稿件。
                public = ("decision_id", "status", "selected", "reason", "reason_label", "candidates",
                          "groups", "representatives", "comparison", "preferred_reasons", "sorting", "evidence",
                          "selection_scope", "selection_note")
                summary["tie_decision"] = {key: deepcopy(decision[key]) for key in public if key in decision}
            return summary, _history_events(self.events[since:])

    def summary(self):
        with self.lock:
            return self._summary_locked()

    def _summary_locked(self):
        # 会话表由 ConversationSessions 自己的锁保护，在它的锁内复制
        sessions = self.agent_sessions.snapshot() if hasattr(self, "agent_sessions") else dict(self.sessions)
        data = {
            "id": self.id,
            "mode": self.mode,
            "prompt": self.prompt[:80],
            "state": self.state,
            "created": self.created,
            "title": self.title,
            "pinned": self.pinned,
            "turns": self.turns,
            "sessions": {k: v.get("name") for k, v in sessions.items() if isinstance(v, dict)},
            "stats": {k: dict(v) if isinstance(v, dict) else v for k, v in self.stats.items()},
            "agent_state": {k: dict(v) for k, v in (self.agent_state or {}).items() if isinstance(v, dict)},
            "board": [{k: v for k, v in c.items() if k != "prompt"} for c in (self.board or []) if isinstance(c, dict)],
            "targets": list(self.targets or []),
            "updated": self.events[-1]["ts"] if self.events else self.created,
            "save_failed": self.save_failed,
            "pending_review": self._pending_review_locked(),
            "retryable_reviews": self._retryable_reviews_locked(),
            "resume_review": self._resume_review_locked(),
            "summary_pending": self.summary_pending,
            "pending_directory_check": bool(self.mode == "collab" and self.state == "partial" and self.events
                                            and self.events[-1].get("agent") == "system"
                                            and self.events[-1].get("text", "").startswith("目录待核实。")),
        }
        if self.state == "needs_input":
            data["decision_settings"] = {
                "mode": self.mode, "targets": list(self.targets), "lead": self.opts.get("lead"),
                "rounds": browser_rounds(configured_rounds(self.opts)),
                "models": dict(self.opts.get("models") or {}), "roles": dict(self.opts.get("roles") or {}),
                **{k: self.opts[k] for k in ("blind", "verify", "approve_plan", "strategy", "budget_minutes")
                   if k in self.opts},
            }
        return data

    def _review_stage_locked(self):
        """Reconstruct the latest review of the current draft, including older saves without card IDs."""
        author = self.opts.get("lead") if self.opts.get("lead") in self.targets else self.targets[0]
        draft = None
        for event in reversed(self.events):
            if event["kind"] == "user":
                break
            if event["agent"] != author or event["kind"] not in ("start", "output"):
                continue
            phase = event.get("title", "").partition(" · ")[0]
            revision = re.fullmatch(r"第 (\d+) 轮修改", phase)
            if phase == "初稿" or revision:
                event = _history_event(event)
                if event["kind"] == "output":
                    draft = event
                    round_no = int(revision[1]) + 1 if revision else 1
                break
        if not draft:
            return None
        title = f"第 {round_no} 轮审查"
        starts, outputs = {}, {}
        for event in self.events[draft["i"] + 1:]:
            key = event["agent"]
            if key not in self.targets or key == author or event.get("title", "").partition(" · ")[0] != title:
                continue
            event = _history_event(event)
            if event["kind"] == "start" and "review_card" not in event:
                starts.setdefault(key, event)
            elif event["kind"] == "output" and event.get("text", "").strip():
                outputs[key] = event["text"]
        return round_no, draft, starts, outputs

    def _continuation_locked(self):
        if self.state in ("done", "running") or not self.targets:
            return None
        result = {"stamp": len(self.events), "turn": self.turns, "write": bool(self.opts.get("write"))}
        if self.progress.get("verify_result"):
            return dict(result, kind="verify", write=False)
        if self.mode == "workflow":
            gate = self.progress.get("flow", {}).get("gate")
            if gate == "limit":
                return None
            return dict(result, kind=gate if gate in ("approve", "choose") else "workflow")
        choices = self.progress.get("choices")
        if choices and self.mode == "debate":
            return dict(result, kind="choices", ref=choices["ref"], options=deepcopy(choices["items"]),
                        missing=list(choices["missing"]), number=choices["number"],
                        limit=choices["limit"], write=False)
        if self.state == "needs_input" or self.opts.get("tie_decision"):
            return None
        if self.mode == "review" and self._pending_review_locked() and self._review_stage_locked():
            return dict(result, kind="recheck")
        if self.mode == "pipeline" and not self.progress.get("evidence"):
            return dict(result, kind="pipeline")
        if self.state in ("cancelled", "interrupted"):
            if self.mode in ("debate", "review", "direct"):
                if self.mode == "review" and (self._resume_review_locked() or self._retryable_reviews_locked()):
                    return None
                return dict(result, kind=self.mode)
            if (self.mode == "collab" and not self.opts.get("isolate") and not self.summary_pending
                    and not any(c.get("owner") != c.get("agent") for c in self.board)):
                return dict(result, kind="collab")
        return None

    def _retryable_reviews_locked(self):
        if self.mode != "review" or self.state == "running" or not self.targets:
            return []
        stage = self._review_stage_locked()
        if not stage:
            return []
        round_no, _, starts, outputs = stage
        return [{"turn": self.turns, "round": round_no, "event": start["i"], "agent": key}
                for key, start in starts.items() if key not in outputs]

    def _resume_review_locked(self, stage=None):
        if (self.mode != "review" or not self.targets
                or self.state not in ("partial", "needs_input", "cancelled", "interrupted")):
            return None
        stage = stage or self._review_stage_locked()
        if not stage or stage[0] > configured_rounds(self.opts):
            return None
        number, draft, starts, reviews = stage
        reviewers = set(self.targets) - {draft["agent"]}
        if not reviewers or set(starts) != reviewers or set(reviews) != reviewers:
            return None
        verdicts = {parse_verdict(v) for v in reviews.values()}
        if ("需要修改" not in verdicts or "待确认" in verdicts
                or any(user_decision_question(v) for v in [draft["text"], *reviews.values()])):
            return None
        return {"turn": self.turns, "round": number, "draft_event": draft["i"],
                "write": bool(self.opts.get("write")), "author": draft["agent"]}

    def _review_result_locked(self, stage, name):
        round_no, draft, _, reviews = stage
        missing = [k for k in self.targets if k != draft["agent"] and k not in reviews]
        if missing:
            return "partial", "已补回审查；尚缺以下席位的意见：" + "、".join(name(k) for k in missing)
        questions = [(k, q) for k, v in reviews.items() if (q := user_decision_question(v))]
        if questions:
            return _decision_result(questions, name)
        if all(parse_verdict(v) == "通过" for v in reviews.values()):
            return "done", f"第 {round_no} 轮审查已补齐，审查者全部通过"
        return "needs_input", f"第 {round_no} 轮审查已补齐。请查看原卡意见后决定如何继续。"

    def _pending_review_locked(self):
        """互审跑满轮数、最后的修订还没人复审、而且中途没有任何成员失败过：界面显示“待复审”而不是“部分失败”。
        只看结束时的那条系统消息（不新增状态，旧记录也能认）。"""
        if self.state != "partial" or self.mode != "review":
            return False
        for e in reversed(self.events):
            if e.get("agent") == "system":
                t = str(e.get("text") or "")
                return t.startswith("已达最大审查轮数") and "失败成员" not in t
        return False


_PriorDebateAgenda = namedtuple("_PriorDebateAgenda", "full chair_brief chair_index")


class _DebatePrompt(str):
    """字符串本体供新会话使用；已核实续接时按该会话收过的发言生成增量。"""

    def __new__(cls, full, task, instructions, speeches, limit, *, includes_prior_agenda=False, resume_full=None,
                prior_chair_index=None):
        value = super().__new__(cls, full)
        value.task = task
        value.instructions = instructions
        value.speeches = speeches  # (轮号、成员键、显示名、原文)
        value.limit = limit
        value.includes_prior_agenda = includes_prior_agenda
        value.resume_full = resume_full
        value.prior_chair_index = prior_chair_index
        return value

    def for_resume(self, events, own_outputs):
        own_ids = {e["i"] for e in own_outputs}
        if not own_ids:
            return str(self)
        users = [e for e in events if e.get("kind") == "user"]
        if len(users) != 1 or users[0].get("title") not in ("辩论", "debate"):
            return str(self)
        if self.prior_chair_index is not None:
            return self.resume_full if self.prior_chair_index in own_ids else str(self)
        if self.resume_full is not None and any(e.get("i") in own_ids for e in events if e.get("kind") == "output"):
            return self.resume_full
        coverage = _debate_coverage(events, own_outputs)
        outputs = {}
        for e in events:
            if e.get("kind") == "output":
                match = re.match(r"^第 (\d+) 轮 · (?:各自回答|反驳与修正)(?: · |（|$)", e.get("title") or "")
                if match:
                    outputs[int(match[1]), e["agent"]] = e
        existing, additions = [], []
        for number, key, name, text in self.speeches:
            label = f"第 {number} 轮 · {name}"
            output = outputs.get((number, key))
            seen = 0
            if output and output.get("text") == text:
                idx = output["i"]
                seen = self.limit if idx in own_ids else coverage.get(idx, 0)
            if seen:
                existing.append(label)
            excerpt = _missing_excerpt(text, seen, self.limit)
            if excerpt or not seen:
                additions.append(f"### {label}\n{excerpt}")
        if not existing:
            return str(self)
        record = "本会话中已有以下发言，请一并考虑：" + "、".join(existing)
        if additions:
            record += "\n\n还需阅读的发言或补充节选：\n\n" + "\n\n".join(additions)
        return f"原始任务：\n{self.task}\n\n{record}\n\n{self.instructions}"


class Orchestrator:
    def __init__(self, agents, workspace, cfg, store_dir, *, service_root=ROOT):
        self.agents = agents
        self.workspace = workspace
        self.service_root = os.path.abspath(service_root)
        self.cfg = cfg
        self.store_dir = store_dir
        self._lock = threading.Lock()
        self.closing = False  # 服务正在关闭：不再接新任务，正在跑的取消
        os.makedirs(store_dir, exist_ok=True)
        self.jobs: dict[str, Job] = {}
        for p in glob.glob(os.path.join(store_dir, "*.json")):
            try:
                job = Job.load(p, store_dir)
                self.jobs[job.id] = job
                if job.recovered:  # 以前就是“已中断”的记录不用每次启动都重写
                    job.save()
            except Exception:
                continue

    def _get_lock(self) -> threading.Lock:
        lock = getattr(self, "_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._lock = lock
        return lock

    def update_meta(self, job_id, title=None, pinned=None):
        with self._get_lock():
            job = self.jobs.get(job_id)
        if not job:
            return None
        with job.lock:
            if job.deleted:
                return None
            renamed = title is not None and title.strip()[:100] != job.title
            if title is not None:
                job.title = title.strip()[:100]
            if pinned is not None:
                job.pinned = bool(pinned)
            if renamed:
                job.agent_sessions.label = job.session_label()
        job.save()
        if renamed and job.agent_sessions.snapshot():
            # 智能体那边的会话名也跟着改：Codex 马上改；Claude / Gemini 没有单独改名的办法，下次发消息时随消息改
            threading.Thread(target=self.sync_session_names, args=(job,), daemon=True).start()
        return job

    def sync_session_names(self, job):
        """把这个对话里各智能体会话的名字改成“圆桌-模型｜对话标题”。返回已经改好的会话键。"""
        lock = job.__dict__.setdefault("_rename_lock", threading.Lock())
        done = []
        with lock:  # 连着改几次标题时按顺序改，最后一次为准
            label = job.agent_sessions.label
            for key, v in job.agent_sessions.snapshot().items():
                agent_key, _, model = key.partition("|")
                agent = self.agents.get(agent_key)
                sid = v.get("id") if isinstance(v, dict) else None
                if not agent or not sid:
                    continue
                name = session_title("" if model == "default" else model, label)
                if v.get("name") == name:
                    continue
                try:
                    ok = agent.rename(sid, name)
                except Exception:
                    ok = False  # 改名失败不影响对话；下次发消息时（Claude / Gemini）或下次改标题时再试
                if ok and not job.deleted and job.agent_sessions.rename_if_current(key, sid, name):
                    done.append(key)
        return done

    def delete(self, job_id):
        """删除对话（兼容旧接口）：True=已删除，False=对话不存在；记录删不掉时抛 DeleteFailed。"""
        return self.delete_with_result(job_id).deleted

    def delete_with_result(self, job_id):
        """一次做完：删记录 → 删保存失败留下的快照 → 删互审归档。不做后台重试。

        - 归档路径不合规（越界 / 链接 / 联接 / 无法核验）或记录文件删不掉：抛 DeleteFailed，对话保持原样；
        - 记录删掉后，快照或归档里有删不掉的（比如被占用）：照样算删除成功，把剩下的路径列在
          leftovers 里交给页面提示，由用户手动删。"""
        with self._get_lock():
            job = self.jobs.get(job_id)
            recent = getattr(self, "_recent_leftovers", {}).get(job_id)
        if not job:
            # 刚删过、但当时有残留：重复删除时再把残留路径给一次（防止上次的响应没送到页面）
            return DeleteResult(True, list(recent)) if recent else DeleteResult(False, [])
        # 同一对话的重复删除会在这里排队；等前一次做完，拿到的是同一份结果（含残留路径）
        with job.save_lock:
            with job.lock:
                if job.deleted:
                    return DeleteResult(True, list(getattr(self, "_recent_leftovers", {}).get(job_id) or []))
                archive_ws, legacy = job.archive_ws, job.archive_legacy
            manual = []
            try:
                if legacy:
                    # 升级前的旧记录：归档在哪不明（之后续问写的稿也一样不登记），当前工作区里同 ID 的目录
                    # 不一定全是它的。一律不自动删，列出来请用户核对后手动删
                    archive = None
                    for base in (ARCHIVE_DIR, LEGACY_ARCHIVE_DIR):
                        cand = self._archive_dir(job_id, base=base)
                        if cand and os.path.exists(cand):
                            manual.append(cand)
                    archives = []
                elif archive_ws:
                    # 按归档实际写入的工作区找（换过工作区也不会删到别处同 ID 的目录）；
                    # 改名前写的归档在 .sanfang 里，同样核验后一起删
                    archive = self._archive_dir(job_id, archive_ws)
                    old = self._archive_dir(job_id, archive_ws, base=LEGACY_ARCHIVE_DIR)
                    archives = [old] if old and os.path.exists(old) else []
                else:
                    archive = None  # 新记录、从没写过归档
                    archives = []
            except ArchivePathError as e:
                raise DeleteFailed(f"归档路径不安全，没有删除：{e}") from e
            store_dir = getattr(self, "store_dir", None)
            if store_dir:
                path = os.path.join(store_dir, f"{job_id}.json")
                try:
                    os.remove(path)
                except FileNotFoundError:
                    if not os.path.isdir(store_dir):  # 记录目录本身不可用：删除结果没法落盘
                        raise DeleteFailed(f"对话记录目录不可用，删除没有生效：{store_dir}")
                except OSError as e:
                    raise DeleteFailed(f"无法删除对话记录（{e.strerror or e}），请稍后重试") from e
            with job.lock:
                job.deleted = True
                handle = job.handle
                running = job.state == "running"
            leftovers = (self._remove_snapshots(job_id) + self._remove_archive(archive)
                         + [p for a in archives for p in self._remove_archive(a)] + manual)
            with self._get_lock():
                if leftovers:
                    recent = self.__dict__.setdefault("_recent_leftovers", {})
                    recent[job_id] = list(leftovers)
                    while len(recent) > 50:  # 只记最近的一些（只在内存里，重启就没了）
                        recent.pop(next(iter(recent)))
                # 清理做完、结果记好之后才移出任务表：清理期间的重复删除会排队拿到同一份结果，而不是 404
                if self.jobs.get(job_id) is job:
                    self.jobs.pop(job_id, None)
        if running:
            handle.cancel()
        return DeleteResult(True, leftovers)

    # ---------- 删除时顺带清理的文件 ----------
    def _archive_dir(self, job_id, ws=None, base=ARCHIVE_DIR):
        """该对话的互审归档目录（ws\\<base>\\<id>，默认当前工作区、.roundtable）。没配置工作区返回 None；
        ID 不合法、目录越界、是符号链接 / 目录联接、或者没法核验时抛 ArchivePathError。"""
        ws = ws or getattr(self, "workspace", None)
        if not ws:
            return None
        if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
            raise ArchivePathError(f"对话 ID 不合法：{job_id!r}")
        try:
            ws_real = os.path.normcase(os.path.realpath(os.path.abspath(ws)))
            base = os.path.join(os.path.abspath(ws), base)
            d = os.path.join(base, job_id)
            for p in (base, d):  # 两层都不能是链接 / 联接
                if os.path.islink(p) or (hasattr(os.path, "isjunction") and os.path.isjunction(p)):
                    raise ArchivePathError(f"归档路径是链接或目录联接，不处理：{p}")
            base_real = os.path.normcase(os.path.realpath(base))
            if os.path.dirname(base_real) != ws_real:
                raise ArchivePathError(f"归档基目录不在工作区里：{base}")
            if os.path.dirname(os.path.normcase(os.path.realpath(d))) != base_real:
                raise ArchivePathError(f"归档目录越界：{d}")
        except ArchivePathError:
            raise
        except OSError as e:
            raise ArchivePathError(f"无法核验归档路径：{e}") from e
        return d

    @staticmethod
    def _remove_archive(d):
        """删归档目录；删不干净就返回 [目录]（交给用户手动删）。"""
        if not d:
            return []
        shutil.rmtree(d, ignore_errors=True)
        try:
            os.stat(d)
        except FileNotFoundError:
            return []
        except OSError:
            pass  # 查不清：保守地当成还在
        return [d]

    def _remove_snapshots(self, job_id):
        """删保存失败留下的 <id>.json.<线程>.tmp 快照（里面有对话正文）；返回删不掉的路径。"""
        store_dir = getattr(self, "store_dir", None)
        if not store_dir:
            return []
        prefix, left = f"{job_id}.json.", []
        try:
            entries = [e.path for e in os.scandir(store_dir)
                       if e.name.startswith(prefix) and e.name.endswith(".tmp")]
        except OSError:
            # 列不出目录：没法确认有没有快照，让用户自己看一眼
            return [os.path.join(store_dir, f"{prefix}*.tmp")]
        for p in entries:
            try:
                os.remove(p)
            except FileNotFoundError:
                pass
            except OSError:
                left.append(p)
        return left

    def retry(self, job_id, key):
        """直接模式里某一家失败 / 超时 / 被放弃后，只让这一家把这一轮再答一次（其他家的结果不动）。
        成功返回 Job；不满足条件抛 ValueError（说明原因）。"""
        with self._get_lock():
            if getattr(self, "closing", False):
                raise ValueError("服务正在关闭")
            job = self.jobs.get(job_id)
            if not job:
                raise ValueError("对话不存在")
            if key not in self.agents:
                raise ValueError("未知的智能体")
            with job.lock:
                if job.deleted:
                    raise ValueError("对话不存在")
                if job.state == "running":
                    raise ValueError("这个对话还在跑，等它结束再重试")
                if job.mode != "direct":
                    raise ValueError("只有“直接”模式能单独重试某一家；分工、互审请重新发送")
                if job.progress.get("verify_result"):
                    raise ValueError("原任务已经完成，请只补齐核验")
                if key not in (job.targets or []):
                    raise ValueError("这一家没参加这一轮")
                st = (job.agent_state or {}).get(key) or {}
                if st.get("state") == "done":
                    raise ValueError("这一家这一轮已经答好了")
                previous = job.state, job.handle, getattr(job, "_thread", None)
                worker = threading.Thread(target=self._run_retry, args=(job, key), daemon=True)
                job.state, job.handle, job._thread = "running", RunHandle(), worker
                try:
                    worker.start()
                except RuntimeError:
                    job.state, job.handle, job._thread = previous
                    raise
        return job

    def _run_retry(self, job, key):
        try:
            job.emit("system", "info", f"重试：{self.name(key)}")
            out = self.ask(job, key, self._task_text(job), "重试")
            others_ok = all(((job.agent_state or {}).get(k) or {}).get("state") == "done" for k in job.targets)
            if out is None:
                partial = any(st.get("state") == "done" or st.get("fragment") for st in job.agent_state.values())
                state, msg = "partial" if partial else "error", f"重试失败：{self.name(key)}"
            else:
                state, msg = ("done", "全部完成") if others_ok else ("partial", f"{self.name(key)} 重试完成")
                if state == "done" and job.opts.get("verify"):
                    state, msg = evidence.check_result(self, job, (state, msg))
        except AgentCancelled:
            state, msg = "cancelled", "已取消"
        except Exception as e:  # noqa
            state, msg = "error", f"重试出错：{e}"
        if state == "cancelled" and getattr(self, "closing", False):
            msg = SHUTDOWN_MSG
        job.finish(state, "error" if state == "error" else "info", msg)

    def retry_review(self, job_id, key, turn, event):
        """Retry the selected card without advancing the workflow or starting a new conversation turn."""
        with self._get_lock():
            if getattr(self, "closing", False):
                raise ValueError("服务正在关闭")
            job = self.jobs.get(job_id)
            if job is None:
                raise ValueError("对话不存在")
            with job.lock:
                if job.deleted:
                    raise ValueError("对话不存在")
                if job.state == "running":
                    raise ValueError("这个对话还在跑")
                card = next((c for c in job._retryable_reviews_locked()
                             if c["agent"] == key and c["turn"] == turn and c["event"] == event), None)
                if not card or key not in self.agents:
                    raise ValueError("此审查卡已交稿、已过期或无法重试")
                _, draft, starts, _ = job._review_stage_locked()
                # 旧会议没有额外的模型字段。原卡标题最后一段来自当次实际派发的模型。
                model = starts[key]["title"].rpartition(" · ")[2]
                if " · " not in starts[key]["title"] or (job.opts.get("sources") or {}).get(key):
                    model = (job.opts.get("models") or {}).get(key)
                old_state = job.state
                job.state = "running"
                job.handle = RunHandle()
                job._review_retry = card
                job._thread = threading.Thread(target=self._run_review_retry, args=(job, card, draft, model), daemon=True)
            try:
                job._thread.start()
            except RuntimeError:
                with job.lock:
                    job._review_retry = None
                    job.state = old_state
                raise
        return job

    def _run_review_retry(self, job, card, draft, model):
        key, round_no = card["agent"], card["round"]
        try:
            context = job.review_context
            if context.get("turn") == card["turn"] and context.get("round") == round_no:
                prompt = context["prompt"]
            else:
                # 老记录从本轮作者原文和历史附件设置还原；不会选到上一轮或其他审查者的意见。
                docdir = os.path.join(job.archive_ws or self.workspace, ".roundtable", job.id, f"t{job.turns}")
                path = os.path.join(docdir, f"r{round_no - 1}_{draft['agent']}.md")
                prompt = self._review_prompt(self._task_text(job), draft["agent"], draft["text"],
                                             path if os.path.isfile(path) else None)
            result = self.ask(job, key, prompt, f"第 {round_no} 轮审查", False, model_override=model)
            if result is None:
                state, msg = "partial", f"{self.name(key)} 的审查未交回，可在原卡重试"
            else:
                self._save_round_doc(job, round_no, key, result)
                with job.lock:
                    state, msg = job._review_result_locked(job._review_stage_locked(), self.name)
                if state == "done" and job.opts.get("verify"):
                    state, msg = evidence.check_result(self, job, (state, msg))
        except AgentCancelled:
            state, msg = "cancelled", SHUTDOWN_MSG if getattr(self, "closing", False) else "已取消补审"
        except Exception as exc:
            state, msg = "partial", f"单席补审出错：{exc}"
        job.finish(state, "error" if state == "partial" else "info", msg)

    def resume_review(self, job_id, turn, round_no, draft_event):
        """Continue a paused review from confirmed results for this exact author draft."""
        checkpoint = {"turn": turn, "round": round_no, "draft_event": draft_event}
        with self._get_lock():
            if getattr(self, "closing", False):
                raise ValueError("服务正在关闭")
            job = self.jobs.get(job_id)
            if job is None:
                raise ValueError("对话不存在")
            with job.lock:
                if job.deleted:
                    raise ValueError("对话不存在")
                if job.mode != "review" or turn != job.turns or not job.targets:
                    raise ValueError("互审轮次已改变")
                if job._continued_review == checkpoint or any(
                        e.get("continued_review") == checkpoint for e in reversed(job.events)):
                    return job  # 已派发的作者修订可安全重放请求，包括服务重启之后。
                if job.state not in ("cancelled", "interrupted", "partial", "needs_input"):
                    raise ValueError("当前状态无法续接互审")
                stage = job._review_stage_locked()
                if not stage or stage[0] != round_no or stage[1]["i"] != draft_event or round_no > configured_rounds(job.opts):
                    raise ValueError("指定作者稿已过期或修订已经开始")
                _, draft, starts, reviews = stage
                reviewers = set(job.targets) - {draft["agent"]}
                if not reviewers or set(starts) != reviewers or set(reviews) != reviewers:
                    raise ValueError("原审查稿尚未收齐")
                if not job._resume_review_locked(stage):
                    raise ValueError("现有审查结论无法直接交给作者修订")
                previous = job.state
                job.handle = RunHandle()
                job.state = "running"
                job._continued_review = checkpoint
                job._thread = threading.Thread(target=self._run, args=(job,), kwargs={"review_stage": stage}, daemon=True)
            try:
                job._thread.start()
            except RuntimeError:
                with job.lock:
                    job._continued_review = None
                    job.state = previous
                raise
        return job

    def cancel(self, job_id):
        """停止对话。对话不存在返回 False；存在就返回 True（正在跑才真的取消，已结束的保持原样）。"""
        with self._get_lock():
            job = self.jobs.get(job_id)
        if not job:
            return False
        with job.lock:
            if job.deleted:
                return False
            handle = job.handle
            running = job.state == "running"
        if running:
            handle.cancel()
        return True

    # ---------- 公共 ----------
    MODE_NAMES = {"direct": "直接下达", "collab": "分工合作", "review": "互相审查", "debate": "辩论",
                  "pipeline": "互审 · 接力", "workflow": "自动工作流"}

    def start(self, mode, prompt, targets, files, opts, conv_id=None) -> Job:
        """conv_id 为空：新对话（各家都开新会话）；否则在这个对话里接着问（续接它自己的会话）。"""
        unique_targets = list(dict.fromkeys(targets or []))
        files_copy = list(files or [])
        opts_copy = dict(opts or {})
        # 表决及核验只能由服务端产生，不能从新一轮客户端选项带入。
        for key in ("tie_decision", "tied_ballots", "pending_ballot"):
            opts_copy.pop(key, None)
        selected_paths = opts_copy.get("paths", [])
        if mode == "collab" and opts_copy.get("write") and opts_copy.get("isolate"):
            opts_copy["isolation_baseline"] = self.isolation_baseline(
                opts_copy.get("paths") or [], opts_copy.get("isolation_baseline"))
        if mode in ("review", "debate", "workflow"):
            opts_copy["rounds"] = configured_rounds(opts_copy)
        accept_only = (mode == "debate" and prompt == "采纳现有表决稿"
                       and not files_copy and not opts_copy.get("paths"))
        accepted = False
        with self._get_lock():
            if getattr(self, "closing", False):
                raise ValueError("服务正在关闭，不能再发送")
            # Bind the selected text-only routes to this turn while the seat registry is locked.
            revisions = opts_copy.pop("api_revisions", None)
            routes, versions = {}, {}
            opts_copy.pop("source_versions", None)
            sources = opts_copy.get("sources") or {}
            for key in unique_targets:
                source = sources.get(key)
                model = (opts_copy.get("models") or {}).get(key)
                seat = model_routes.resolve(self.agents.get(key), source, model)
                direct = getattr(seat, "TEXT_ONLY", False) is True
                revision = getattr(seat, "connection_id", "") if source or direct else ""
                if revisions is not None and revisions.get(key, "") != revision:
                    raise ValueError(provider_api.CHANGED)
                if source:
                    versions[key] = revision
                elif direct and isinstance(seat.app_config, dict):
                    versions[key] = seat.app_config.get(key+"_api_revision","")
                if direct:
                    if files_copy or selected_paths or opts_copy.get("write"):
                        raise ValueError(provider_api.TEXT_ONLY)
                    routes[key] = dict(seat.options)
            if versions:
                opts_copy["source_versions"] = versions
            opts_copy.pop("direct_api", None)
            if routes:
                opts_copy["direct_api"] = routes
            job = self.jobs.get(conv_id) if conv_id else None
            if conv_id and not job:
                raise ValueError("这个对话不存在了")
            if job:
                with job.lock:
                    if job.deleted:
                        raise ValueError("这个对话不存在了")
                    if job.state == "running":
                        raise ValueError("这个对话上一轮还没结束，等它跑完再接着问")
                    if (accept_only and job.state == "done" and job.events
                            and job.events[-1].get("accepted_ballot")):
                        return job  # 双击、并发发送或未收到响应后的重试，都沿用已保存的决定。
                    if job.state == "needs_input":
                        if (job.mode == "debate" and job.opts.get("tie_decision")
                                and job.opts["tie_decision"].get("status") != "choices_pending"):
                            raise ValueError("请在并列稿面板选择执行稿、暂不执行，或填写新约束后退回修订。")
                        if accept_only and job.opts.get("tied_ballots"):
                            raise ValueError("本轮有并列稿，尚未选中唯一稿件。请就并列稿的取舍继续讨论。")
                        prior = job.opts.get("decision_context", "")
                        last_question = job.events[-1]["text"]
                        ballot = job.opts.get("pending_ballot") if job.mode == "debate" else None
                        if isinstance(ballot, dict):
                            ref, draft = ballot.get("ref"), ballot.get("draft")
                            agreed, missing = ballot.get("agreed"), ballot.get("missing")
                            if (isinstance(ref, str) and re.fullmatch(rf"T{job.turns}-R[1-9]\d*-[\w-]+", ref)
                                    and isinstance(draft, str) and draft.strip()
                                    and all(isinstance(group, list) and group and
                                            all(isinstance(k, str) and k in job.targets for k in group)
                                            for group in (agreed, missing))
                                    and set(agreed).isdisjoint(missing) and set(agreed + missing) == set(job.targets)):
                                absent = "、".join(self.name(k) if k in self.agents else k for k in missing)
                                ballot_text = f"表决稿 {ref}：{draft}\n未投票成员：{absent}"
                                if accept_only:
                                    job.turns += 1
                                    job.turn_prompt = prompt
                                    job._append_event_locked("user", "user", prompt, self.MODE_NAMES[mode])
                                    job._append_event_locked("system", "info", f"用户采纳了现有表决稿。\n{ballot_text}")
                                    job.events[-1]["accepted_ballot"] = ref
                                    job.opts = {k: v for k, v in job.opts.items() if k != "pending_ballot"}
                                    job.state = "done"
                                    accepted = True
                                elif ref not in last_question or draft not in last_question or absent not in last_question:
                                    last_question += "\n" + ballot_text
                        if not accepted:
                            prior_request = next((e["text"] for e in reversed(job.events)
                                                  if e.get("kind") == "user"), job.turn_prompt)
                            opts_copy["decision_context"] = clip(
                                "\n\n".join(s for s in (prior, prior_request, last_question) if s))
                            files_copy = list(dict.fromkeys([*job.files, *files_copy]))
                            if not opts_copy.get("write"):
                                # 续答仍能读此前选的资料，可写轮次只放行本次显式选择的路径。
                                opts_copy["paths"] = list(dict.fromkeys([
                                    *(p for p in job.opts.get("paths", []) if os.path.exists(p)),
                                    *opts_copy.get("paths", []),
                                ]))
                    if not accepted:
                        job.record_attachment_paths(selected_paths)
                        job.mode = mode
                        job.targets = unique_targets
                        job.files = files_copy
                        job.opts = opts_copy
                        job.handle = RunHandle()
                        job.state = "running"
                        job.turn_prompt = prompt
                        job.turns += 1
                        job.summary_pending = False
                        job.review_context = {}
                        job.progress = {}
                        job._replay = {}
                        job.agent_state = {}   # 新的一轮：每家的状态从头算
            else:
                job = Job(mode, prompt, unique_targets, files_copy, opts_copy, getattr(self, "store_dir", None))
                job.record_attachment_paths(selected_paths)
                # 32 位 ID 实际上不会撞；万一撞上已有对话或磁盘记录，还是换一个，绝不覆盖
                store_dir = getattr(self, "store_dir", None)
                while job.id in self.jobs or (store_dir and os.path.exists(os.path.join(store_dir, f"{job.id}.json"))):
                    job.id = uuid.uuid4().hex
                job.turn_prompt = prompt
                job.turns = 1
                self.jobs[job.id] = job
        if accepted:
            job.save()
            return job
        shown = prompt
        if files_copy:
            # 上传 / 粘贴 / 拖进来的附件（网页里图片会显示缩略图）
            shown += "\n\n" + "\n".join(f"📎 `{f}`" for f in files_copy)
        if opts_copy.get("paths"):
            shown += "\n\n" + "\n".join(f"📁 `{p}`" for p in opts_copy["paths"])
        zip_uploads = [path for path in files_copy if path.lower().endswith(".zip")]
        job.emit("user", "user", shown, self.MODE_NAMES.get(mode, mode), zip_uploads=zip_uploads)
        t = threading.Thread(target=self._run, args=(job,), daemon=True)
        job._thread = t
        t.start()
        return job

    def running_jobs(self):
        with self._get_lock():
            jobs = list(self.jobs.values())
        return [j for j in jobs if j.state == "running" and not j.deleted]

    def shutdown(self, timeout=10.0):
        """关服务前调用：不再接新任务，取消正在跑的任务（结束各家的子进程），等它们收尾；
        超时还没收尾的直接记成“服务关闭，已取消”。返回被取消的对话 ID。"""
        with self._get_lock():
            self.closing = True
        jobs = self.running_jobs()
        for job in jobs:
            job.handle.cancel()
        deadline = time.time() + timeout
        for job in jobs:
            t = getattr(job, "_thread", None)
            if t is not None and t is not threading.current_thread():
                t.join(max(0.0, deadline - time.time()))
        for job in jobs:
            job.finish("cancelled", "info", SHUTDOWN_MSG)  # 已经自己收尾的会被忽略
        try:
            from agents import _ResidentCodex
            _ResidentCodex.shutdown_all()   # 常驻的 Codex 后台进程跟着关掉
        except Exception:
            pass
        return [j.id for j in jobs]

    def continue_step(self, job_id, turn, stamp, *, selections=None, proposal=None, substitute=None):
        """Resume only the checkpoint shown to the user, even across service restarts."""
        with self._get_lock():
            job = self.jobs.get(job_id)
            if not job or getattr(self, "closing", False):
                raise ValueError("会议不存在或正在关闭")
            with job.lock:
                point = job._continuation_locked()
                if (job.deleted or not point or point["turn"] != turn or point["stamp"] != stamp
                        or type(stamp) is not int or type(turn) is not int):
                    raise ValueError("这一步已处理或会议已更新，请刷新")
                kind = point["kind"]
                if selections is not None:
                    if kind != "choices" or point["missing"]:
                        raise ValueError("尚不能直接选择")
                    ChoiceAgenda(deepcopy(point["options"])).choose(selections)
                if not all(k in self.agents for k in job.targets):
                    raise ValueError("有成员未加载，请先恢复原成员")
                previous, old_opts, previous_progress = job.state, dict(job.opts), deepcopy(job.progress)
                flow = job.progress.get("flow", {})
                if substitute is not None and (kind != "workflow" or substitute not in job.targets
                                              or len(flow.get("missing", [])) != 1):
                    raise ValueError("只可改派一份未完成的分工给本场其他成员")
                if substitute is not None:
                    previous_owner = flow["missing"][0]
                    if substitute == flow.get("assigned", {}).get(previous_owner, previous_owner):
                        raise ValueError("改派需要选择其他成员")
                if kind == "choose" and (not isinstance(proposal, str) or proposal not in flow["candidates"]):
                    raise ValueError("请选择本轮候选提案")
                if kind == "approve":
                    flow["approved"] = True
                if kind == "choose":
                    flow.update(selected=proposal, chosen=flow["candidates"][proposal], candidates={})
                if substitute:
                    flow.setdefault("assigned", {})[flow["missing"][0]] = substitute
                extra = {}
                if kind == "choices":
                    extra["choice_step"] = (deepcopy(job.progress["choices"]), selections)
                elif kind == "recheck":
                    number, draft, starts, _ = job._review_stage_locked()
                    job.opts["rounds"] = number
                    extra["review_stage"] = (number, draft, starts, None)
                else:
                    # The titles in these modes identify a single step within one turn.
                    # Worktrees and tie adjudications have dedicated recovery protocols.
                    first = next((e["i"] for e in reversed(job.events) if e["kind"] == "user"), 0)
                    job._replay = {(e["agent"], e["title"].partition(" · ")[0]): e
                                   for e in _history_events(job.events[first:])
                                   if e["kind"] == "output" and (e.get("text") or "").strip()
                                   and "阶段结论" not in e["title"]}
                    if flow.get("retry_plan"):
                        job._replay.pop((job.opts.get("lead") or job.targets[0], "制定分工"), None)
                    for k in flow.get("missing_checks", []):
                        job._replay.pop((k, f"独立验收 {flow['revision'] + 1}"), None)
                    if kind == "verify":
                        extra["verify_only"] = tuple(job.progress["verify_result"])
                        for row in job.progress.get("evidence", []):
                            if row.get("missing"):
                                job._replay.pop((row["seat"], "独立验收 1"), None)
                job.state, job.handle = "running", RunHandle()
                job._thread = threading.Thread(target=self._run, args=(job,), kwargs=extra, daemon=True)
            try:
                job._thread.start()
            except RuntimeError:
                with job.lock:
                    job.state, job.opts, job.progress, job._replay = previous, old_opts, previous_progress, {}
                raise
        return job

    def _run(self, job: Job, *, review_stage=None, choice_step=None, verify_only=None):
        timer, expired = None, threading.Event()
        if job.opts.get("budget_minutes"):
            handle = job.handle
            def stop_on_budget():
                expired.set()
                handle.cancel()
            timer = threading.Timer(job.opts["budget_minutes"] * 60, stop_on_budget)
            timer.daemon = True
            timer.start()
        try:
            handler = {"direct": self._direct, "collab": self._collab, "review": self._review,
                       "debate": self._debate, "pipeline": self._pipeline,
                       "workflow": lambda active: cooperation.run(self, active)}[job.mode]
            with prepare_zip_materials(job, self.workspace) as material_dirs:
                job._zip_material_dirs = material_dirs
                try:
                    if verify_only:
                        res = verify_only
                    elif choice_step:
                        res = self._resume_choices(job, *choice_step)
                    else:
                        res = self._review(job, reviewed=review_stage) if review_stage else handler(job)
                    if (res and res[0] == "done" and job.mode != "workflow"
                            and (job.opts.get("verify") or job.opts.get("strategy") == "rigorous")):
                        res = evidence.check_result(self, job, res)
                finally:
                    job._zip_material_dirs = None
                    job._replay = {}
            if job.handle.cancelled:
                state, msg = "cancelled", "已取消"
            elif isinstance(res, tuple) and len(res) == 2:
                state, msg = res
            else:
                state, msg = "done", "全部完成"
        except AgentCancelled:
            state, msg = "cancelled", "已取消"
        except Exception as e:  # noqa
            if job.handle.cancelled:
                state, msg = "cancelled", "已取消"
            else:
                state, msg = "error", str(e)
        finally:
            if timer:
                timer.cancel()
        if state == "cancelled" and expired.is_set():
            msg = "已达到本次运行的时间预算，进度已保留。"
        if state == "cancelled" and getattr(self, "closing", False):
            msg = SHUTDOWN_MSG
        note = getattr(job, "cancel_note", "")
        if state == "cancelled" and note:
            msg += note   # 停止后成果在哪（分工 + 独立 worktree 时），结束消息里照样写着
        job.cancel_note = ""
        # 跑的过程中被删了也不用再按 ID 删记录：删除流程已经删过，save() 看到 deleted 不会写回；
        # 再按 ID 删一次反而可能删掉之后复用同一 ID 的新对话记录。
        job.finish(state, "error" if state == "error" else "info", msg)

    MEMORY_FILE = "共享记忆.md"

    def memory_path(self):
        return os.path.join(self.workspace, self.MEMORY_FILE)

    def read_memory(self, limit=4000):
        try:
            with open(self.memory_path(), encoding="utf-8-sig") as f:
                return f.read().strip()[:limit]
        except OSError:
            return ""

    def memory_state(self, limit=200000):
        """给设置页的编辑框用：区分“还没有（可新建）”“完整读到”“读不了”“太长只显示了一部分”。
        后两种不让保存，免得把读不到或没显示全的原文整份覆盖掉。"""
        p = self.memory_path()
        try:
            with open(p, encoding="utf-8-sig") as f:
                text = f.read(limit + 1)
        except FileNotFoundError:
            return {"path": p, "text": "", "exists": False, "readable": True, "truncated": False}
        except (OSError, UnicodeDecodeError) as e:
            return {"path": p, "text": "", "exists": True, "readable": False, "truncated": False,
                    "error": f"读取失败：{e}"}
        truncated = len(text) > limit
        return {"path": p, "text": text[:limit], "exists": True, "readable": True, "truncated": truncated}

    def _task_text(self, job):
        t = job.turn_prompt
        if job.opts.get("decision_context"):
            t = (f"【此前的任务及待决问题】\n{job.opts['decision_context']}\n\n"
                 f"【用户本次回复】\n{t}\n\n结合本次回复继续；若用户改变任务，以最新指令为准。")
        if job.opts.get("direct_api"):
            return t
        mem = self.read_memory()
        if mem:
            # 项目级共享记忆：四家都要知道的长期约定，每次都带上（文件在共享工作区，谁都能改）
            memory_note = "本轮只读" if job.opts.get("isolate") or not job.opts.get("write") else "需要长期记住的约定可以补充到这个文件里"
            t = (f"【项目共享记忆】（{self.MEMORY_FILE}，四家共用；{memory_note}）\n{mem}\n\n"
                 f"【这次的任务】\n{t}")
        elif not job.opts.get("decision_context"):
            t = f"【用户本轮原话】\n{t}"
        if job.files:
            t += ("\n\n用户上传的文件（请直接按绝对路径读取）：\n"
                  + "\n".join(f"- 文件：{os.path.abspath(os.path.join(self.workspace, f))}" for f in job.files))
        paths = job.opts.get("paths") or []
        if paths:
            t += ("\n\n用户指定的本机路径（请直接到这些位置读取；文件夹请自己浏览里面的内容）：\n"
                  + "\n".join(f"- {'文件夹' if os.path.isdir(p) else '文件'}：{p}" for p in paths))
        if job.mode == "debate" or not job.opts.get("write"):
            # 只读 ≠ 不能读：有的模型看到“只读沙箱”就不去试，直接说读不到
            t += ("\n\n（这一轮只读。可查阅本轮工作区和用户明确选择的文件或文件夹。"
                  "需要看文件时请实际去读；真的读不到，请附上报错原文。"
                  "用 Windows PowerShell 读文本文件时加 -Encoding UTF8，不然中文会乱码、行号也可能对不上。）")
        return t

    def extra_dirs(self, job, write: bool = False):
        """只放行明确选定的目录；单独选择的文件通过 SelectedFiles 提供。"""
        workspace = getattr(self, "workspace", None) or os.path.join(ROOT, "workspace")
        dirs = []
        for p in job.opts.get("paths") or []:
            d = os.path.realpath(p)
            if not os.path.isdir(d) or any(r.get("kind") == "file" and _norm_path(r["path"]) == _norm_path(p)
                                          for r in job.attachment_sources):
                continue
            if write and _overlaps_service_root(d, workspace=workspace, root=ROOT):
                continue
            if d not in dirs:
                dirs.append(d)
        return dirs

    def _save_round_doc(self, job: Job, round_no: int, agent_key: str, text: str) -> str | None:
        """将每轮作者成果或审查意见全文另存到 workspace\\.roundtable\\<job_id>\\r<轮次>_<agent>.md。"""
        # 一个对话的归档始终放在同一个工作区：第一次写时记下来，之后（哪怕换了工作区）都写到那里
        ws = job.archive_ws or getattr(self, "workspace", None)
        if not ws or not text:
            return None
        safe_agent = re.sub(r"[^0-9A-Za-z_.-]", "_", str(agent_key))
        # 按轮次（turns）分子目录：同一对话里再跑一次互审，不会覆盖上一次的全文
        doc_dir = os.path.join(os.path.abspath(ws), ".roundtable", job.id, f"t{job.turns}")
        path = os.path.join(doc_dir, f"r{round_no}_{safe_agent}.md")
        with job.save_lock:
            if job.deleted:  # 对话已删除：不要再把归档目录建回来
                return None
            try:
                os.makedirs(doc_dir, exist_ok=True)
                with open(path, "w", encoding="utf-8") as f:
                    f.write(text)
            except OSError:
                return None
            first = not job.archive_ws and not job.archive_legacy  # 旧记录不登记位置（见删除时的处理）
            if first:
                with job.lock:
                    job.archive_ws = os.path.realpath(os.path.abspath(ws))
        if first:
            job.save()  # 记下归档所在工作区
        return path

    CATCHUP_ITEM = 6000      # 补给接手者的对话记录：每条最多这么多字
    CATCHUP_TOTAL = 40000    # 总共最多这么多字（太长时留最近的）

    def _session_outputs(self, key, session_key, entry, events):
        """只认当前原生会话成功交回的答复。旧事件用模型和会话登记时间核对身份。"""
        agent = self.agents[key]
        sid = entry.get("id")
        if not sid:
            return []
        own = []
        for e in events:
            if e.get("agent") != key or e.get("kind") != "output":
                continue
            if "session_id" in e:
                if e["session_id"] == sid:
                    own.append(e)
                continue
            # 旧记录没有每条回复的原生会话 ID。新登记之前的同名会话不能冒充当前会话。
            match = re.search(r" · ([^ ·（）]+)（\d+ 秒）$", e.get("title") or "")
            registered = entry.get("updated")
            if (match and registered and registered <= e.get("ts", 0)
                    and agent.session_key(match[1]) == session_key):
                own.append(e)
        return own

    def _catch_up(self, evs, users, own):
        """接续时补缺席的发言；实际另开原生会话时，提供与其身份无关的历史。"""
        if not users:
            return ""
        cur = users[-1]
        if own and own[-1]["i"] > cur:
            return ""  # 本场前序调用已经成功；其余阶段各自传递所需材料。失败的 start 不算已读。
        start, coverage = -1, {}
        if own:
            start = max((i for i in users if i < own[-1]["i"]), default=-1)
        if start >= 0:
            end = next(i for i in users if i > start)
            coverage = _debate_coverage(evs[start:end], own)
        known_outputs = {e["i"] for e in own}
        body, total = [], 0
        for e in reversed(evs[start + 1:cur]):
            if e["kind"] not in ("user", "output") or e["i"] in known_outputs:
                continue
            excerpt = _missing_excerpt(e.get("text") or "", coverage.get(e["i"], 0), self.CATCHUP_ITEM)
            if not excerpt:
                continue
            if e["kind"] == "user":
                who = f"用户（{e.get('title') or '提问'}）"
            else:
                who = self.name(e["agent"]) if e["agent"] in self.agents else str(e["agent"])
            p = f"### {who}\n{excerpt}"
            if total + len(p) > self.CATCHUP_TOTAL and body:
                body.append("### （更早的内容太长，省略了）")
                break
            body.append(p)
            total += len(p)
        if not body:
            return ""
        return ("【这个对话里你还没看到的内容】（你不在时用户说的话和其他成员的回答，按时间顺序；"
                "提到的附件都在工作目录里。请在这些基础上接着做，不用从头再来）\n\n"
                + "\n\n".join(reversed(body)) + "\n\n【现在的任务】\n")

    def ask(self, job, key, prompt, title, write=None, dirs=None, *, card_id=None, card_summary=False, model_override=None):
        if job.handle.cancelled:
            raise AgentCancelled("已取消")
        phase = title.partition(" · ")[0]
        cached = job._replay.get((key, phase))
        if cached and cached["i"] >= job.progress.get("ballots", {}).get(phase, {}).get("start", 0):
            return cached["text"]
        tie_verification = isinstance(prompt, debate_tie_flow.VerificationPrompt)
        independent = isinstance(prompt, panel.Independent)
        write = job.opts.get("write", False) if write is None else write
        source = (job.opts.get("sources") or {}).get(key)
        model = model_override or (job.opts.get("models") or {}).get(key)
        try:
            agent = model_routes.resolve(self.agents[key], source, model)
        except ValueError as exc:
            raise AgentError(str(exc)) from None
        if source and (job.opts.get("source_versions") or {}).get(key) != getattr(agent,"connection_id",""):
            raise AgentError(provider_api.CHANGED)
        if not source and key in (job.opts.get("source_versions") or {}):
            if job.opts["source_versions"][key] != agent.app_config.get(key+"_api_revision",""):
                raise AgentError(provider_api.CHANGED)
        deepseek_opening = getattr(prompt, "deepseek_debate_opening", False)
        route = agent.options if getattr(agent, "TEXT_ONLY", False) is True else None
        if (job.opts.get("direct_api") or {}).get(key) != route:
            raise AgentError("接法或地址已变更，请恢复原设置后续跑，或开始新一轮。")
        if route and (write or job.files or job.opts.get("paths")):
            raise AgentError(provider_api.TEXT_ONLY)
        deepseek_web_first = getattr(prompt, "deepseek_web_first", False)
        model = model or agent.default_model()
        with job.lock:
            events = [] if card_summary or independent else _history_events(job.events)
        users = [e["i"] for e in events if e["kind"] == "user"]
        session_key = agent.session_key(model)
        tree = None
        sessions = job.agent_sessions
        if independent:
            sessions = ConversationSessions({}, lambda: None, label="独立核对")
        if write and job.mode == "collab" and job.opts.get("isolate"):
            if not dirs or len(dirs) != 1 or not os.path.isdir(dirs[0]):
                raise AgentError("隔离执行缺少已分配的工作树，已停止派发")
            tree = os.path.realpath(dirs[0])
            # 原生会话可能保留旧的 cwd 和写入授权。各工作树在独立会话中执行。
            sessions = ConversationSessions({}, lambda: None, label=job.agent_sessions.label)
        entry = sessions.snapshot().get(session_key) or {}
        own = self._session_outputs(key, session_key, entry, events)
        # 明确续辩时，完整指令已带议程、用户要求和查阅原文的入口。
        # 再补发上场原文会让新席位重读整场，老席位也可能重复收到主席结论。
        fresh_history = prefix = ""
        if not card_summary and not getattr(prompt, "includes_prior_agenda", False):
            fresh_history = self._catch_up(events, users, [])
            prefix = self._catch_up(events, users, own) if own else fresh_history
        user_request = job.turn_prompt
        if users and events[users[-1]].get("title") == "本次平票修订要求":
            user_request = events[users[-1]]["text"]

        def language_context(body, supply_request):
            # 补充汇总等阶段只发增量；若需新开会话，补足判断回答语言所需的本轮原话。
            if supply_request and user_request and user_request not in body:
                return f"{REPLY_LANGUAGE}\n\n【用户本轮原话】\n{user_request}\n\n{body}"
            return f"{REPLY_LANGUAGE}\n\n{body}"

        fresh_prompt = language_context(fresh_history + prompt, True)
        if users and own and isinstance(prompt, _DebatePrompt):
            prompt = prompt.for_resume(events[users[-1]:], own)
        prompt = language_context(prefix + prompt, tie_verification)
        role = "" if independent else ((job.opts.get("roles") or {}).get(key) or "").strip()
        if role:
            # 角色预设：比如“安全审查”“反方辩手”，让这一家从这个角度来做
            role_prompt = f"【你在这次协作里的角色：{role}】请从这个角度来做，并在回答里体现出来。\n\n"
            prompt = role_prompt + prompt
            fresh_prompt = role_prompt + fresh_prompt
            title = f"{title} · {role}"
        if source and getattr(agent,"source_name",""):
            title += " · " + agent.source_name
        display = agent.display_model(model) if isinstance(agent, (model_routes.HarnessSource, model_routes.CodexSource)) else model
        title = f"{title} · {display}"
        job.emit(key, "start", "", title)
        t0 = time.time()
        call_stats: dict = {}
        notices: list = []
        job.set_agent_state(key, "starting")
        on_state = lambda s, note="": job.set_agent_state(key, s, note)  # noqa: E731
        waits = 0
        while True:
            try:
                return self._ask_once(job, key, agent, prompt, title, write, model, t0, call_stats, notices,
                                      on_state, dirs, fresh_prompt, entry.get("id"), deepseek_opening, tree, sessions,
                                      card_id, card_summary, deepseek_web_first=deepseek_web_first)
            except _QuotaWait as q:
                if tie_verification:
                    job.set_agent_state(key, "failed", "本次平票核验额度不足")
                    job.emit(key, "error", "额度不足，本次平票回执未取得。", title)
                    return None
                # 额度用完：暂停这一家，到重置时间自动接着跑（最多等两次；可在 config 里用 auto_resume_quota 关掉）
                waits += 1
                when = time.strftime("%H:%M", time.localtime(q.until))
                job.set_agent_state(key, "waiting", f"额度用完，{when} 恢复后自动继续")
                job.emit(key, "notice", f"{agent.label} 的额度用完了，{when} 恢复后自动接着跑（按 ■ 停止可以不等）。", title)
                grace = float(self.cfg.get("quota_grace", 30))   # 到点后再多等一会儿，免得刚好卡在边上
                while time.time() < q.until + grace:
                    if job.handle.cancelled:
                        job.set_agent_state(key, "cancelled", "等额度时停止")
                        job.emit(key, "error", "已取消（在等额度恢复）", title)
                        raise AgentCancelled("已取消")
                    time.sleep(min(5, max(0.05, q.until + grace - time.time())))
                job.set_agent_state(key, "starting", "额度已恢复，接着跑")
                t0 = time.time()

    def _ask_once(self, job, key, agent, prompt, title, write, model, t0, call_stats, notices, on_state,
                  dirs=None, fresh_prompt=None, expected_session_id=None, deepseek_opening=False,
                  tree=None, sessions=None, card_id=None, card_summary=False, *, deepseek_web_first=False):
        try:
            allowed_dirs = list(dirs) if dirs is not None else self.extra_dirs(job, write=write)
            selected = []
            for path in job.opts.get("paths") or []:
                if os.path.normcase(os.path.abspath(path)) != _norm_path(path):
                    raise AgentError("选定的附件路径指向已改变，请重新选择")
                if _is_within(path, self.workspace) or any(_is_within(path, d) for d in allowed_dirs):
                    continue
                if write and not tree and _overlaps_service_root(path, self.workspace, ROOT):
                    raise AgentError("本轮不能改写圆桌程序目录里的附件")
                if os.path.isfile(path):
                    from tools.docreader_mcp import protected
                    if protected(path):
                        raise AgentError("此附件属于受保护的登录凭据")
                    selected.append(os.path.abspath(path))
                elif not os.path.isdir(path) or any(r.get("kind") == "file" and _norm_path(r["path"]) == _norm_path(path)
                                                     for r in job.attachment_sources):
                    raise AgentError("选定的附件已移动或类型已改变，请重新选择")
            # Standalone retries and reassigned cards run outside the main turn.
            current = getattr(job, "_zip_material_dirs", None)
            materials = prepare_zip_materials(job, self.workspace) if current is None else nullcontext(current)
            with SelectedFiles(selected) as files, materials as material_dirs:
                def task_text(value):
                    if not value:
                        return value
                    if files.copies:
                        note = "本轮单文件附件只使用以下副本路径，其他目录未获授权。"
                        value = note + "\n" + "\n".join(str(item[0]) for item in files.copies.values()) + "\n\n" + files.translate(value)
                    if material_dirs:
                        indexes = "\n".join(os.path.join(d, "INDEX.md") for d in material_dirs)
                        value += "\n\nZIP 附件已备好。请读取以下索引，再按包内路径查阅正文或原件。引用时注明包内文件名、页码或工作表。\n" + indexes
                    return value

                read_paths = [files.translate(p) for p in job.opts.get("paths") or []] if tree else []

                answer_timeout = int(self.cfg.get("timeout", 0)) or None
                out = agent.ask(
                    task_text(prompt), self.workspace, write, answer_timeout, job.handle,
                    model=model, sessions=sessions or job.agent_sessions,
                    **({"isolated_worktree": tree} if tree else {}),
                    **({"read_paths": read_paths + material_dirs} if tree or material_dirs else {}),
                    **({"scoped_files": True} if files.copies and write and not tree else {}),
                    extra_dirs=allowed_dirs if tree else allowed_dirs + files.directories + material_dirs, stats=call_stats,
                    preamble=(f"你是圆桌成员。本轮工作目录和唯一可写目录是 {tree}。共享目录 {self.workspace} 只供读取附件。"
                              if tree else PREAMBLE.format(ws=self.workspace)),
                    fresh_prompt=task_text(fresh_prompt), expected_session_id=expected_session_id,
                    on_state=on_state, notices=notices,
                    **({"deepseek_debate_opening": True} if deepseek_opening else {}),
                    **({"deepseek_web_first": True} if deepseek_web_first else {}),
                )
                if key == "deepseek" and _is_review_title(title):
                    out, checkpoint = split_deepseek_reply(out, review=True)
                    if checkpoint is not None:
                        raise DeepSeekToolOnlyReply(checkpoint)
                if (files.copies and write and not tree and not job.handle.cancelled and isinstance(out, str) and out.strip()
                        and not call_stats.get("_partial_timeout") and not call_stats.get("_deepseek_stage_timeout")):
                    files.publish()
                out = files.translate(out, back=True)
        except AgentCancelled as e:
            # 保留适配器给的说明（比如 Gemini “已放弃，之后的结果将忽略”）
            msg = str(e) or "已取消"
            job.set_agent_state(key, "abandoned" if msg.startswith("已放弃") else "cancelled", msg.split("。")[0])
            job.emit(key, "error", msg, title)
            raise
        except AgentTimeout as e:
            # 单成员超时只记为该成员失败，不取消整场
            job.set_agent_state(key, "timeout", "超时")
            job.emit(key, "error", str(e) or "超时", title)
            return None
        except AgentError as e:
            if job.handle.cancelled:
                job.set_agent_state(key, "cancelled")
                job.emit(key, "error", "已取消", title)
                raise AgentCancelled("已取消") from e
            if isinstance(e, GeminiQuotaExhausted):
                job.set_agent_state(key, "failed", str(e), quota=e)
                job.emit(key, "error", str(e), title, quota=e)
                return None
            incomplete_review = isinstance(e, DeepSeekToolOnlyReply) and _is_review_title(title)
            if isinstance(e, DeepSeekToolOnlyReply):
                if e.checkpoint:
                    label = "未交审查稿。核对进度" if incomplete_review else "未交最终答复。阶段结论"
                    job.emit(key, "notice", f"{label}：{e.checkpoint}", title)
            elif self.cfg.get("auto_resume_quota", True) is not False and getattr(job, "_quota_waits", {}).get(key, 0) < 2:
                try:
                    until = agent.quota_reset(str(e))
                except Exception:
                    until = None
                if isinstance(until, (int, float)) and not isinstance(until, bool):
                    job.__dict__.setdefault("_quota_waits", {})
                    job._quota_waits[key] = job._quota_waits.get(key, 0) + 1
                    job.emit(key, "error", str(e), title)
                    raise _QuotaWait(until) from e
            job.set_agent_state(key, "failed", str(e).split("\n")[0][:120], incomplete_review=incomplete_review)
            job.emit(key, "error", str(e), title)
            return None
        except Exception as e:  # noqa
            if job.handle.cancelled:
                job.set_agent_state(key, "cancelled")
                job.emit(key, "error", "已取消", title)
                raise AgentCancelled("已取消") from e
            job.set_agent_state(key, "failed", f"执行异常：{e}"[:120])
            job.emit(key, "error", f"执行异常：{e}", title)
            return None
        finally:
            sid = call_stats.pop("_session_id", None)
            stage_timeout = call_stats.pop("_deepseek_stage_timeout", False)
            partial_timeout = call_stats.pop("_partial_timeout", False)   # Claude 超时，交回已写出的部分
            gemini_final = call_stats.pop("_antigravity_final", False)
            if call_stats:
                with job.lock:
                    job.stats.setdefault(key, {}).update(call_stats)
        if job.handle.cancelled and not (gemini_final and out.strip()):
            job.set_agent_state(key, "cancelled")
            raise AgentCancelled("已取消")
        if (card_id is not None or card_summary or job._review_retry) and not (isinstance(out, str) and out.strip()):
            job.set_agent_state(key, "failed", "没有返回正文")
            job.emit(key, "error", "没有返回正文，需要重新执行本步", title)
            return None
        for n in notices:
            job.emit(key, "notice", n, title)   # 比如“对话被桌面版占用，已改用分叉”：单独显示在回答前面
        if stage_timeout:
            job.set_agent_state(key, "timeout", "已保留阶段结论")
            title += " · 超时，已保留阶段结论"
        elif partial_timeout:
            job.set_agent_state(key, "timeout", "已保留写出的部分", fragment=True)
            # A preserved fragment is never an acknowledgement, approval or merge candidate.
            job.emit(key, "error", "超时，已保留未完成的回复，本次未交稿。\n\n" + out, title,
                     card_id=card_id)
            return None
        else:
            job.set_agent_state(key, "done", f"{time.time() - t0:.0f} 秒")
        if sid is None:
            sid = (sessions or job.agent_sessions).get(agent.session_key(model))
        job.emit(key, "output", out, f"{title}（{time.time() - t0:.0f} 秒）", session_id=sid or "",
                 card_id=card_id, card_summary=card_summary)
        if job.handle.cancelled:
            raise AgentCancelled("已取消")
        return out

    def parallel(self, job, calls, write=None, dirs=None, partial=None):
        """calls: [(key, prompt, title)] -> {key: output | None}；dirs：{key: 只放行这些目录}（git worktree 隔离时用）；
        partial：传一个 dict 进来，被取消时也能拿到已经回来的结果（分工看板逐卡记录用）"""
        if not calls:
            return {}
        results = {}
        cancelled = False
        with ThreadPoolExecutor(max_workers=max(1, len(calls))) as ex:
            futs = [(k, ex.submit(self.ask, job, k, p, t, write, dirs=dirs[k]) if dirs and k in dirs
                     else ex.submit(self.ask, job, k, p, t, write)) for k, p, t in calls]
            for k, f in futs:
                try:
                    results[k] = f.result()
                except AgentCancelled:
                    cancelled = True
                    results[k] = None
                except Exception as e:  # noqa
                    if job.handle.cancelled:
                        cancelled = True
                    else:
                        job.emit(k, "error", f"执行异常：{e}")
                    results[k] = None
        if partial is not None:
            partial.update(results)
        if cancelled or job.handle.cancelled:
            raise AgentCancelled("已取消")
        return results

    def name(self, key):
        return self.agents[key].label

    def _needs_user_decision(self, job, questions):
        if job.handle.cancelled:
            raise AgentCancelled("已取消")
        return _decision_result(questions, self.name)

    # ---------- 模式一：直接下达 ----------
    def _direct(self, job):
        targets = list(dict.fromkeys(job.targets))
        if not targets:
            return "error", "没有可执行的智能体"
        task = self._task_text(job)
        results = self.parallel(job, [(k, task, "回复") for k in targets])
        failed = [k for k in targets if results.get(k) is None]
        if not failed:
            return "done", "全部完成"
        failed_names = "、".join(self.name(k) for k in failed)
        if any(job.agent_state.get(k, {}).get("fragment") for k in failed):
            return "partial", f"已保留未完成的回复。尚未交稿：{failed_names}，可单独重试。"
        if len(failed) == len(targets):
            return "error", f"全部成员失败：{failed_names}"
        return "partial", f"部分完成，以下成员失败：{failed_names}"

    # ---------- 模式二：分工合作 ----------
    def _collab(self, job):
        members = list(dict.fromkeys(job.targets))
        if not members:
            return "error", "没有可执行的智能体"
        lead = job.opts.get("lead") or members[0]
        if lead not in members:
            lead = members[0]
        roster = "\n".join(f"- {k}：{self.name(k)}" for k in members)
        plan_prompt = (
            f"你是本次任务的主持人。团队成员如下（含你自己）：\n{roster}\n\n"
            f"用户任务：\n{self._task_text(job)}\n\n"
            "请把任务拆分给成员，每人一份，互不冲突：每人负责不同的文件或目录，files 里写清楚"
            "（相对共享工作区的路径，目录以 / 结尾，可以用 * 通配；同一个文件只能分给一个人）。"
            "只输出一个 JSON 代码块，格式：\n"
            '```json\n{"plan": "一句话总体思路", "tasks": [{"agent": "claude", "task": "...", "files": ["src/a.py", "docs/"]}]}\n```\n'
            "agent 必须是上面列出的键名。现在只做规划，不要修改任何文件。"
        )
        plan_out = self.ask(job, lead, plan_prompt, "拆分任务", write=False)
        if job.handle.cancelled:
            raise AgentCancelled("已取消")
        if plan_out is None:
            return "error", f"主持人（{self.name(lead)}）拆分任务失败，已停止分工"
        tasks, unknown, blank = self._parse_plan_items(plan_out, members)
        # 计划能解析、但分给了没选的成员或有空任务：不管只读还是可写都直接报错，不退回“全员做整个任务”
        if unknown:
            return "error", ("分工里有无法识别的成员：" + "、".join(unknown)
                             + "（本次可用：" + "、".join(members) + "）；已停止派发，请重新分工")
        if blank:
            return "error", "以下成员的分工为空：" + "、".join(self.name(k) for k in blank) + "；已停止派发，请重新分工"
        if not tasks:
            if job.opts.get("write"):
                return "error", "未能解析出有效分工；当前为可写模式，为避免并发改写同一文件已停止执行，请重试或手动调整任务"
            job.emit("system", "info", "没能解析出分工（当前为只读模式），改为每人都完成整个任务")
            tasks = {k: job.turn_prompt for k in members}
        missing = [self.name(k) for k in members if k not in tasks]
        if missing:
            return "error", "分工未覆盖所选成员：" + "、".join(missing) + "；已停止派发，请重新分工"
        scopes = self._parse_scopes(plan_out, members)
        job.emit("system", "info", "分工：\n" + "\n".join(
            f"{self.name(k)}：{t}" + (f"\n  负责：{'、'.join(scopes[k])}" if scopes.get(k) else "")
            for k, t in tasks.items()))
        # 按文件划分范围：可写时检查有没有两家负责同一个文件 / 目录，或者有人没写范围
        if job.opts.get("write"):
            warn = []
            for a, b, what in self.scope_overlaps({k: scopes.get(k, []) for k in tasks}):
                warn.append(f"{self.name(a)} 和 {self.name(b)} 都负责 {what}")
            no_scope = [self.name(k) for k in tasks if not scopes.get(k)]
            if no_scope:
                warn.append("没写负责范围：" + "、".join(no_scope))
            if warn:
                job.emit("system", "notice", "注意，分工范围可能冲突（几家同时改同一个文件会互相覆盖）：\n- " + "\n- ".join(warn)
                         + "\n已提醒各家只改自己范围里的文件；重叠的部分请留意结果，必要时重新分工。")

        def scope_text(me):
            mine = scopes.get(me)
            if not mine:
                return ""
            theirs = "；".join(f"{self.name(k)}：{'、'.join(v)}" for k, v in scopes.items() if k != me and k in tasks and v)
            return (f"\n\n你负责的文件 / 目录：{'、'.join(mine)}。只改这些范围里的文件"
                    + (f"；别人负责的（不要改）：{theirs}" if theirs else "") + "。")

        # 可选：每家一个独立的 git worktree，做完把各家的分支合并到一个新分支，冲突列出来（不动用户当前的分支）
        iso = None
        if job.opts.get("write") and job.opts.get("isolate"):
            iso = self._worktrees_setup(job, list(tasks))
            if iso is None:
                # 勾了“独立 worktree”就是选了写在哪：建不成就在派发前停下（分工计划上面留着），不悄悄改成普通分工
                return "error", "独立 git worktree 没建成，已在派发前停下，没有成员动过文件；上面的分工计划保留着，处理好后重新发送即可"

        def where(me):
            if not iso:
                return ""
            return (f"\n\n你的独立工作目录（git worktree）：{iso['wt'][me]}\n这是仓库 {iso['repo']} 的一份独立副本，"
                    f"只在这里改文件，不要改 {iso['repo']} 本身；做完后圆桌会把各家的改动合并到新分支。")

        others = lambda me: "\n".join(f"- {self.name(k)}：{t}" for k, t in tasks.items() if k != me)
        prompts = {k: f"总任务：\n{self._task_text(job)}\n\n你的分工：\n{t}{scope_text(k)}{where(k)}\n\n其他人的分工（不要做他们的部分）：\n{others(k)}\n\n"
                      "完成后简要说明你改了哪些文件、怎么验证。" for k, t in tasks.items()}
        # 任务看板：每份分工一张卡片（负责人、状态、范围）；失败的卡片可以在界面上改派给别家
        with job.lock:
            job.board = [{"id": i, "agent": k, "owner": k, "task": t, "files": scopes.get(k, []), "state": "doing",
                          "turn": job.turns, "prompt": prompts[k], "dirs": [iso["wt"][k]] if iso else None,
                          **({"iso": True} if iso else {})}
                         for i, (k, t) in enumerate(tasks.items())]
        partial = {}
        try:
            results = self.parallel(job, [(k, prompts[k], "执行分工") for k in tasks],
                                    dirs={k: [iso["wt"][k]] for k in tasks} if iso else None, partial=partial)
        except AgentCancelled:
            self._board_after_cancel(job, partial, iso)
            raise
        with job.lock:
            for c in job.board:
                if c.get("turn") == job.turns:
                    c["state"] = "done" if results.get(c["agent"]) is not None else "failed"
        job.save()
        if job.handle.cancelled:
            self._board_after_cancel(job, results, iso)
            raise AgentCancelled("已取消")
        merged_note = ""
        failed = [k for k in tasks if results.get(k) is None]
        if iso:
            self._retain_failed_worktrees(job, iso, failed)
            if len(failed) < len(tasks):
                merged_note = self._worktrees_merge(job, iso, [k for k in tasks if results.get(k) is not None])
                self._note_included_failed_commits(job, iso)
        if len(failed) == len(tasks):
            failed_names = "、".join(self.name(k) for k in failed)
            return "error", f"所有成员执行分工失败：{failed_names}" + (self._iso_pending_note(job) if iso else "")
        report = "\n\n".join(f"### {self.name(k)} 的汇报\n{clip(results.get(k) or '（失败，没有输出）', 6000)}"
                             for k in tasks)
        if iso and iso.get("merged_ok") and not iso.get("merge_stuck"):
            # 主持人在自己的分支（<tag>/host，从汇总分支分出）上整合：它自己提交的、改到一半的，都不会混进汇总分支
            merged_note = self._worktrees_host(job, iso, merged_note)
        if iso and (not iso.get("merged") or not iso.get("host")):
            # 汇总分支或主持人分支没建成：不让主持人在别的地方动文件，直接交付已有成果
            return self._iso_deliver_without_host(job, iso, results)
        host_dir = iso.get("host") if iso else None
        if iso:
            if job.handle.cancelled:
                self._remember_dirs(job, [*iso["wt"].values(), host_dir], settled=True)
                job.cancel_note = f"。汇总工作目录 {host_dir}；已核实的提交 {iso['last_verified']}。" + self._iso_pending_note(job)
                raise AgentCancelled("已取消")
            iso["host_started"] = True
        try:
            summary_out = self.ask(
                job, lead,
                f"总任务：\n{self._task_text(job)}\n\n各成员已完成工作，汇报如下：\n{report}\n\n{merged_note}"
                "请检查工作目录里的实际结果，整合各部分（必要时修补衔接问题），"
                "最后给用户一份总结：完成了什么、还有什么问题。",
                "汇总整合",
                **({"dirs": [host_dir]} if iso else {}),
            )
        except Exception as ex:
            if not iso:
                raise
            recovery = self._worktrees_cleanup(job, iso, host_ok=False, lead=lead)
            note = self._iso_pending_note(job) + "\n" + recovery
            if iso.get("cleanup_note"):
                note += "\n" + iso["cleanup_note"]
            if isinstance(ex, AgentCancelled) or job.handle.cancelled:
                job.cancel_note = note
                raise AgentCancelled("已取消") from ex
            return "partial", f"主持人整合中断（{ex}）{note}"
        pending = ""
        delivery = ""
        cleanup = ""
        if iso:
            # 主持人没正常交回（失败 / 超时 / 取消）：不把它改到一半的东西当成正式整合提交，目录也留着
            outcome = self._worktrees_cleanup(job, iso, host_ok=summary_out is not None and not job.handle.cancelled, lead=lead)
            pending = self._iso_pending_note(job)
            if iso.get("cleanup_note"):
                cleanup = "\n" + iso["cleanup_note"]
            if iso.get("delivered"):
                delivery = "\n" + outcome
            else:
                pending += "\n" + outcome
        if job.handle.cancelled:
            job.cancel_note = pending + delivery + cleanup
            raise AgentCancelled("已取消")
        if summary_out is None:
            if lead not in failed:
                failed.append(lead)
            failed_names = "、".join(self.name(k) for k in failed)
            return "partial", f"汇总整合失败，失败成员：{failed_names}{pending}{cleanup}"
        if failed:
            failed_names = "、".join(self.name(k) for k in failed)
            return "partial", f"以下成员执行失败：{failed_names}{pending}{delivery}{cleanup}"
        if pending:
            return "partial", f"主持人已回复{pending}{delivery}{cleanup}"
        if iso and iso.get("cleanup_unverified"):
            return "partial", "目录待核实。" + delivery + cleanup
        return "done", ("分工与整合已完成" if iso else "全部完成") + delivery + cleanup

    # ---------- 分工任务看板：改派失败的卡片（一张卡同一时间只能被领一次） ----------
    def reassign(self, job_id, card_id, key):
        with self._get_lock():
            if getattr(self, "closing", False):
                raise ValueError("服务正在关闭")
            job = self.jobs.get(job_id)
        if not job:
            raise ValueError("对话不存在")
        if key not in self.agents:
            raise ValueError("未知的智能体")
        with job.lock:
            if job.deleted:
                raise ValueError("对话不存在")
            if job.state == "running":
                raise ValueError("这个对话还在跑，等它结束再改派")
            if job.mode != "collab":
                raise ValueError("只有普通分工的失败任务卡能改派")
            card = next((c for c in job.board or [] if c.get("id") == card_id), None)
            if not card or card.get("turn") != job.turns:
                raise ValueError("找不到这张任务卡（可能已经是上一轮的了）")
            if card.get("state") != "failed":
                raise ValueError("只有失败的任务卡能改派")
            if job.opts.get("isolate") or self._is_iso_card(card):
                raise ValueError("独立 worktree 分工的任务卡暂时不能改派（接手后的改动还不能可靠地合进汇总分支）。"
                                 "卡片上写了已有成果的位置，可以在那里查看，或者重新发起一次分工")
            card["state"], card["owner"] = "doing", key   # 在锁里领走：两个人同时点也只有一个能领到
            job.handle = RunHandle()
            job.state = "running"
        original = self.name(card["agent"]) if card["agent"] in self.agents else card["agent"]
        job.emit("system", "info", f"任务卡改派：{original} 的那份交给 {self.name(key)}", card_id=card_id)
        threading.Thread(target=self._run_card, args=(job, card, key), daemon=True).start()
        return job

    def _run_card(self, job, card, key):
        try:
            out = self.ask(job, key, card.get("prompt") or card.get("task", ""), "改派执行",
                           dirs=card.get("dirs"), card_id=card["id"])
            if out is not None and job.summary_pending:
                self._run_card_summary(job)
                return
            state, msg = ("partial", "改派的任务完成了，还有待补齐的卡片" if out is not None
                          else f"改派后 {self.name(key)} 也失败了")
        except AgentCancelled:
            state, msg = "cancelled", "已取消"
        except Exception as e:  # noqa
            state, msg = "error", f"改派出错：{e}"
        with job.lock:
            if card["state"] == "doing":
                card["state"] = "failed"
        job.finish(state, "error" if state == "error" else "info", msg)

    def retry_summary(self, job_id, turn):
        with self._get_lock():
            if getattr(self, "closing", False):
                raise ValueError("服务正在关闭")
            job = self.jobs.get(job_id)
        if not job:
            raise ValueError("对话不存在")
        with job.lock:
            if job.deleted:
                raise ValueError("对话不存在")
            if type(turn) is not int or turn != job.turns:
                raise ValueError("对话轮次已变化，请刷新后再试")
            if job.state == "running":
                raise ValueError("这个对话还在进行中")
            cards = [c for c in job.board if c.get("turn") == turn]
            if (not job.summary_pending or job.mode != "collab" or job.opts.get("isolate") or not cards
                    or any(c.get("state") != "done" or self._is_iso_card(c) for c in cards)):
                raise ValueError("本轮没有待补的主持人汇总")
            job.handle = RunHandle()
            job.state = "running"
        job.emit("system", "info", "仅重试主持人汇总")
        threading.Thread(target=self._run_card_summary, args=(job,), daemon=True).start()
        return job

    def _card_summary_prompt(self, job, lead):
        with job.lock:
            cards = [dict(c) for c in job.board if c.get("turn") == job.turns]
            start = next((e["i"] for e in reversed(job.events) if e.get("kind") == "user"), 0)
            events = _history_events(job.events[start:])
        originals = {c["agent"]: c["id"] for c in cards}
        names = {k: self.name(k) for k in self.agents}
        outputs, prior, reassigned = {}, None, None
        for e in events:
            agent, body = e.get("agent"), e.get("text", "")
            if agent == "system" and e.get("kind") == "info" and body.startswith("任务卡改派："):
                reassigned = e.get("card_id")
                if reassigned is None:  # 旧记录的调度通知还没有卡号，但写明了原分工成员。
                    reassigned = next((cid for k, cid in originals.items()
                                       if body.startswith(f"任务卡改派：{names.get(k, k)} 的那份交给 ")), None)
            if e.get("kind") != "output":
                continue
            stage = e.get("title", "").partition(" · ")[0]
            if agent == lead and (stage == "汇总整合" or e.get("card_summary")):
                prior = e
            elif stage == "执行分工" and agent in originals:
                outputs[originals[agent]] = e
            elif stage == "改派执行":
                outputs[e.get("card_id", reassigned)] = e
        sections = ["本次是普通分工补齐后的只读汇总。"]
        if prior:
            sections += ["上一次主持人汇总：\n" + prior["text"], "上次汇总后补齐的成果："]
        else:
            # user 事件已保留本轮附件和附加路径，旧格式没有该事件时沿用 turn_prompt。
            task = events[0]["text"] if events and events[0].get("kind") == "user" else job.turn_prompt
            context = job.opts.get("decision_context")
            if context:
                task = f"此前待决定的问题：\n{context}\n\n用户本轮回复：\n{task}"
            sections += ["本轮原任务：\n" + task, "本轮各卡最新成果："]
        for c in cards:
            result = outputs.get(c["id"])
            if result and prior and result["i"] <= prior["i"]:
                continue
            content = result["text"] if result else "（历史记录未找到可归属到此卡的成果，列为待核实。）"
            author = result["agent"] if result else c.get("owner", c["agent"])
            sections.append(f"任务卡 {c['id'] + 1}：{c['task']}（原分工：{names.get(c['agent'], c['agent'])}；"
                            f"实际交付：{names.get(author, author)}）\n{content}")
        sections.append("请根据上述成果给出完整交付结论，说明补齐了什么、此前哪些结论发生变化、"
                        "还有哪些风险或验证未完成。保留未核实的限定；需要修改文件时列为后续事项。")
        return "\n\n".join(sections)

    def _run_card_summary(self, job):
        try:
            lead = job.opts.get("lead")
            if lead not in job.targets:
                lead = job.targets[0]
            if lead not in self.agents:
                raise ValueError(f"原主持人 {lead} 当前不可用")
            out = self.ask(job, lead, self._card_summary_prompt(job, lead), "补充汇总", write=False, card_summary=True)
            state, msg = (("done", "任务卡已全部完成，主持人已补充汇总") if out is not None
                          else ("partial", "任务已完成，汇总待补。可仅重试主持人汇总。"))
            if state == "done" and job.opts.get("verify"):
                state, msg = evidence.check_result(self, job, (state, msg))
        except AgentCancelled:
            state, msg = "cancelled", "任务已完成，汇总待补。主持人汇总已停止，可单独重试。"
        except Exception as e:
            state, msg = "partial", f"任务已完成，汇总待补。主持人汇总出错：{e}"
        job.finish(state, "info", msg)

    # ---------- 分工的 git worktree 隔离 ----------
    @staticmethod
    def _git_bytes(args, cwd, timeout=120):
        r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = r.stdout or b""
        if r.returncode != 0:
            detail = (r.stderr or b"").decode("utf-8", "replace").strip()
            raise RuntimeError(detail or out.decode("utf-8", "replace").strip() or f"git {' '.join(args)} 失败")
        return out

    @classmethod
    def _git(cls, args, cwd, timeout=120):
        return cls._git_bytes(args, cwd, timeout).decode("utf-8", "replace").strip()

    @staticmethod
    def _git_path(directory, path):
        return os.path.normcase(os.path.realpath(os.path.join(directory, path)))

    def _git_common_dir(self, directory):
        raw = self._git_bytes(["rev-parse", "--git-common-dir"], directory).removesuffix(b"\n")
        return self._git_path(directory, os.fsdecode(raw))

    def _check_worktree(self, iso, directory, branch, *, allow_merge=False):
        """对实际检出的根、仓库、分支和工作树私有操作状态逐项核实。"""
        output = self._git_bytes(["rev-parse", "--show-toplevel", "--git-common-dir", "--git-dir",
                                  "--symbolic-full-name", "HEAD"], directory)
        parts = output.removesuffix(b"\n").split(b"\n")
        if len(parts) != 4 or not all(parts):
            raise ValueError("Git 未返回可核实的工作树身份")
        top, common, git_dir, head = map(os.fsdecode, parts)
        if self._git_path(directory, top) != self._git_path(directory, "."):
            raise ValueError(f"{directory} 不是预期工作树的根目录")
        if self._git_path(directory, common) != self._git_path(directory, iso["common_dir"]):
            raise ValueError(f"工作树 {directory} 已不属于原仓库")
        if head != f"refs/heads/{branch}":
            raise ValueError(f"这个目录现在检出的是 {head}，不是 {branch}")
        markers = {"CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply",
                   "BISECT_LOG", "sequencer", "index.lock"}
        if not allow_merge:
            markers.add("MERGE_HEAD")
        marker_names = {os.path.normcase(name) for name in markers}
        active = [name for name in os.listdir(self._git_path(directory, git_dir))
                  if os.path.normcase(name) in marker_names]
        if active:
            raise ValueError(f"工作树有进行中的 Git 操作（{'、'.join(sorted(active))}）")

    @staticmethod
    def _status_records(raw):
        """解析 porcelain v1 -z，新路径在前，重命名和复制的原路径占下一段。"""
        if raw and not raw.endswith(b"\0"):
            raise ValueError("Git 状态记录缺少结束符")
        pieces = iter(raw.split(b"\0")[:-1])
        for row in pieces:
            xy, name = row[:2], row[3:]
            if row[2:3] != b" " or not name:
                raise ValueError("Git 状态记录格式不完整")
            if xy not in (b"??", b"!!") and (xy == b"  " or any(c not in b" MTADRCU" for c in xy)):
                raise ValueError(f"无法识别 Git 状态码 {xy!r}")
            old_name = None
            if b"R" in xy or b"C" in xy:
                old_name = next(pieces, None)
                if not old_name:
                    raise ValueError("Git 重命名或复制记录缺少原路径")
            yield xy, name, old_name

    def _check_auto_stage(self, directory):
        """仅当 add -A 会覆盖既有暂存意图时拒绝；按 Git 的 NUL 记录读取原始路径。"""
        def read_paths(untracked):
            args = ["--no-replace-objects", "--no-optional-locks", "status", "--porcelain=v1", "-z",
                    f"--untracked-files={untracked}", "--ignore-submodules=none"]
            staged, changed = set(), set()
            for xy, name, old_name in self._status_records(self._git_bytes(args, directory)):
                if xy == b"!!":
                    continue
                if xy != b"??":
                    if b"U" in xy or (xy[0:1] != b" " and xy[1:] != b" "):
                        raise ValueError(f"文件 {os.fsdecode(name)!r} 有未合并或混合暂存的修改")
                # 改名移走原路径；复制的原路径仍独立存在。
                names = (name, old_name) if b"R" in xy else (name,)
                # Git 对未跟踪的嵌套仓库即使在 -uall 下也返回带尾斜杠的目录。
                paths = {tuple(os.path.normcase(os.fsdecode(p.rstrip(b"/"))).split(os.sep)) for p in names}
                if xy == b"??" or xy[1:] != b" ":
                    changed.update(paths)
                else:
                    staged.update(paths)
            return staged, changed

        staged, _ = read_paths("normal")
        if not staged:
            return
        current, changed = read_paths("all")
        if staged != current:
            raise ValueError("检查期间暂存区发生变化")
        staged_parents = {p[:i] for p in staged for i in range(1, len(p))}
        for p in changed:
            if p in staged_parents or any(p[:i] in staged for i in range(1, len(p) + 1)):
                raise ValueError(f"自动暂存 {os.sep.join(p)!r} 会覆盖已有暂存路径")

    def _read_round_ref(self, iso, kind):
        """读取直接指向提交的本轮引用。完整匹配，防止把嵌套引用或符号引用当成锚点。"""
        ref = iso[kind + "_ref"]
        rows = self._git(["--git-dir=.", "--no-replace-objects", "for-each-ref",
                          "--format=%(refname) %(objectname) %(objecttype) %(symref)", ref], iso["common_dir"])
        for row in rows.splitlines():
            fields = row.split()
            if (len(fields) == 3 and fields[0] == ref and fields[2] == "commit" and
                    re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", fields[1])):
                return fields[1]
        raise RuntimeError(f"{ref} 不存在或未直接指向提交")

    def _update_round_ref(self, iso, kind, target, expected):
        """按预期旧值更新，单独读回。写入异常即使读到目标值也不能补作成功。"""
        ref = iso[kind + "_ref"]
        error = None
        try:
            self._git(["--git-dir=.", "update-ref", "--no-deref", ref, target, expected], iso["common_dir"])
        except Exception as e:
            error = e
        try:
            actual = self._read_round_ref(iso, kind)
        except Exception as e:
            actual = f"未能核实（{e}）"
        if error is not None or actual != target:
            raise RuntimeError(f"{ref} 更新未确认（{error or '读回与目标不一致'}），"
                               f"核查时读到：{actual}；仓库 {iso['repo']}") from error
        return actual

    @staticmethod
    def _worktree_may_exist(directory):
        try:
            os.stat(directory)
        except FileNotFoundError:
            return False
        except OSError:
            pass  # 无法核实，保留位置供人工检查
        return True

    def _isolation_source(self, paths):
        """只从此次明确选择的仓库根创建工作树，文件与普通附件不隐式授权它们的上级仓库。"""
        for selected in paths:
            if not os.path.isdir(selected):
                continue
            try:
                top = self._git_bytes(["rev-parse", "--show-toplevel"], selected).removesuffix(b"\n")
            except (OSError, RuntimeError, subprocess.SubprocessError):
                continue
            repo = os.path.realpath(os.fsdecode(top))
            if _norm_path(repo) != _norm_path(selected):
                continue
            try:
                common_dir = self._git_common_dir(repo)
            except (OSError, RuntimeError, subprocess.SubprocessError) as e:
                raise ValueError(f"无法核实所选 Git 仓库：{e}") from e
            trees = os.path.join(self.service_root, "worktrees")
            if (_overlaps_service_root(repo, self.workspace, self.service_root)
                    or _overlaps_service_root(common_dir, self.workspace, self.service_root)
                    or _is_within(trees, repo) or _is_within(repo, trees)):
                raise ValueError("隔离分工不能在圆桌程序目录或工作树存放目录所涉及的仓库上创建工作树")
            return repo, common_dir
        raise ValueError("请添加要用于隔离分工的 Git 仓库根目录；文件或仓库内的子目录不能代替仓库根目录。")

    def _isolation_changes(self, repo):
        return self._git_bytes(["--no-replace-objects", "--no-optional-locks", "status", "--porcelain=v1",
                                "-z", "--no-renames", "--untracked-files=normal", "--ignore-submodules=none"], repo)

    def isolation_baseline(self, paths, confirmation=None):
        repo, common_dir = self._isolation_source(paths)
        try:
            head = self._git(["--no-replace-objects", "rev-parse", "--verify", "HEAD^{commit}"], repo)
            raw = self._isolation_changes(repo)
        except (OSError, RuntimeError, subprocess.SubprocessError) as e:
            raise ValueError(f"无法核实仓库的 HEAD 与工作树状态：{e}") from e
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", head):
            raise ValueError("当前仓库没有可核实的完整提交号")
        if confirmation is not None:
            if (not isinstance(confirmation, dict) or not isinstance(confirmation.get("repo"), str)
                    or not isinstance(confirmation.get("head"), str)
                    or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", confirmation["head"])
                    or _norm_path(confirmation["repo"]) != _norm_path(repo)):
                raise ValueError("确认的仓库或完整提交号无效，请重新选择仓库")
        changed_head = confirmation is not None and confirmation["head"] != head
        if (raw and confirmation is None) or changed_head:
            rows = raw.rstrip(b"\0").split(b"\0") if raw else []
            preview = {"repo": repo, "head": head, "changes": [os.fsdecode(row) for row in rows[:8]], "count": len(rows)}
            reason = "仓库 HEAD 已变化，请确认新的基线。" if changed_head else "仓库有未提交的改动。"
            raise IsolationBaselineRequired(reason, preview)
        return {"repo": repo, "head": head, "common_dir": common_dir, "confirmed": confirmation is not None}

    def _worktrees_setup(self, job, members):
        """从发送时核实的固定提交创建工作树。"""
        wt = {}
        pending_dir = None
        try:
            paths = job.opts.get("paths") or []
            pinned = job.opts.get("isolation_baseline") or self.isolation_baseline(paths)
            repo, common_dir = self._isolation_source(paths)
            base = pinned["head"]
            if (_norm_path(pinned["repo"]) != _norm_path(repo) or common_dir != pinned["common_dir"]
                    or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", base)
                    or self._git(["--no-replace-objects", "cat-file", "-t", base], repo) != "commit"):
                raise ValueError("发送时选定的仓库或基线提交已无法核实")
            if not pinned.get("confirmed") and self._isolation_changes(repo):
                raise ValueError(f"发送后仓库出现了未提交的改动。请重新发送，确认是否从 HEAD 开始：{repo}")
            tag = f"roundtable/{job.id[:8]}/t{job.turns}"
            root = os.path.join(self.service_root, "worktrees", job.id, f"t{job.turns}")
            if not _is_within(root, os.path.join(self.service_root, "worktrees")) or _is_within(root, repo):
                raise ValueError("本轮工作树目录不能位于源仓库内或离开圆桌工作树存放目录")
            prefix = f"refs/roundtable/{job.id}/t{job.turns}"
            iso = {"repo": repo, "common_dir": common_dir, "base": base, "tag": tag,
                   "root": root, "wt": wt, "merged": None, "merged_ok": False,
                   "verified_ref": prefix + "/verified", "delivered_ref": prefix + "/delivered"}
            iso["last_verified"] = self._update_round_ref(iso, "verified", base, "")
            for k in members:
                d = os.path.join(root, k)
                pending_dir = d
                self._track_worktree(job, d)
                self._git(["--no-replace-objects", "worktree", "add", "-f", "-b", f"{tag}/{k}", d, base], repo)
                wt[k] = d
                pending_dir = None
        except Exception as e:
            # 已经建好的几个还没派发、停在基准上：没人用过的回收掉（有任何文件变化就留着）
            left = [pending_dir] if pending_dir and self._worktree_may_exist(pending_dir) else []
            for k, d in list(wt.items()):
                try:
                    self._check_worktree(iso, d, f"{tag}/{k}")
                    if (self._git(["rev-parse", "HEAD"], d) == base and
                            not self._git(["--no-optional-locks", "status", "--porcelain", "--ignored",
                                           "--untracked-files=all", "--ignore-submodules=none"], d) and
                            self._read_round_ref(iso, "verified") == base):
                        self._git(["worktree", "remove", d], repo)
                        continue
                except Exception:
                    pass
                if self._worktree_may_exist(d):
                    left.append(d)
            self._remember_dirs(job, left, settled=True)
            job.emit("system", "notice", f"建 git worktree 失败（{e}），所以没有派发。"
                     + ("请核查保留位置：" + "；".join(left) if left else ""))
            return None
        job.emit("system", "info", f"已给每家开独立的 git worktree（仓库 {repo}，基于 {base[:8]}）：\n"
                 + "\n".join(f"{self.name(k)}：{d}（分支 {tag}/{k}）" for k, d in wt.items()))
        return iso

    @staticmethod
    def _is_iso_card(card):
        """独立 worktree 分工的卡（新记录有 iso 标记；旧记录看它的目录是不是圆桌建的 worktree）。"""
        if card.get("iso"):
            return True
        return any(re.search(r"[\\/](?:\.roundtable[\\/]worktrees[\\/]|worktrees[\\/][0-9a-f]{32}[\\/]t\d+[\\/])",
                             str(d)) for d in card.get("dirs") or [])

    def _card_set(self, job, k, **fields):
        with job.lock:
            for c in job.board or []:
                if c.get("turn") == job.turns and c.get("agent") == k:
                    c.update(fields)

    def _commit_with_oid(self, directory, branch, message):
        """从本次 Git 提交自身的回执取完整 OID；工作树的 HEAD 可能在命令返回前已经切走。"""
        output = self._git(["--no-replace-objects", "-c", "user.name=圆桌", "-c", "user.email=roundtable@localhost",
                            "-c", "core.abbrev=no", "-c", "color.ui=false", "commit", "-m", message], directory)
        # 已有基准的常规提交会给出 [分支 OID]。封装器省略、改变或重复该记录时，仍保留成功回执。
        ids = re.findall(r"^\[" + re.escape(branch) + r" ([0-9a-f]{40}|[0-9a-f]{64})\](?: |$)", output, re.M)
        return ids[0] if len(ids) == 1 else None

    def _returned_head(self, iso, directory, branch, receipt, auto_committed):
        if auto_committed and not receipt:
            raise ValueError("提交回执未提供可核实的完整提交号")
        if not auto_committed:
            self._check_worktree(iso, directory, branch)
        head = self._git(["--no-replace-objects", "rev-parse", "--verify", "HEAD^{commit}"], directory)
        if receipt and receipt != head:
            raise ValueError(f"工作树当前 HEAD {head} 已偏离本次提交回执")
        return head

    def _commit_recovery(self, iso, branch, commit, command, step, error):
        """只用原仓库的实际对象与包含关系给出取回位置；提交命令的回执单独报告。"""
        result = {None: "本次未执行自动提交", True: "提交命令已成功", False: "提交命令已发出，结果待核实"}[command]
        recovery_branch = None
        if commit:
            git = ["--git-dir=.", "--no-replace-objects"]
            try:
                self._git([*git, "cat-file", "-e", f"{commit}^{{commit}}"], iso["common_dir"])
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                commit = None
        if commit:
            result += f"；已核实的候选提交 {commit}"
            try:
                refs = self._git([*git, "for-each-ref", "--contains", commit, "--format=%(refname)", "refs/heads/"],
                                 iso["common_dir"])
                names = [ref.removeprefix("refs/heads/") for ref in refs.splitlines() if ref.startswith("refs/heads/")]
                recovery_branch = branch if branch in names else next(iter(names), None)
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                pass
            result += f"，可从分支 {recovery_branch} 取回" if recovery_branch else "，取回分支待核实"
        elif command is not None:
            result += "；提交号待核实"
        return f"{result}。{step}失败：{error}", commit, recovery_branch

    def _save_worktree(self, job, iso, k, message):
        """把成员 worktree 里的改动提交到它自己的分支，并在任务卡上记下成果在哪：
        saved = branch（已核实的分支）/ none（没有文件改动）/ dir（保留现场及实际原因）。返回 (类型, 说明)。"""
        d = iso["wt"].get(k)
        if not d:
            return "dir", ""
        branch = f"{iso['tag']}/{k}"
        physical = "--no-replace-objects"
        commit, command = None, None
        step = "核对成员工作树身份及进行中的 Git 操作"
        try:
            self._check_worktree(iso, d, branch)
            step = "检查自动暂存"
            self._check_auto_stage(d)
            step = "暂存并检查成员改动"
            self._git([physical, "add", "-A"], d)
            if self._git_bytes([physical, "diff", "--cached", "--name-only", "-z", "--"], d):
                step, command = "执行成员提交", False
                commit = self._commit_with_oid(d, branch, message)
                command = True
            step = "读取成员候选提交号"
            commit = self._returned_head(iso, d, branch, commit, command is True)
            step = "核对成员候选提交与基准的历史关系"
            self._git([physical, "merge-base", "--is-ancestor", iso["base"], commit], d)
            step = "读取成员候选提交的差异"
            stat = self._git([physical, "diff", "--stat", iso["base"], commit, "--"], d)
            step = "核对成员工作树和暂存区"
            if self._git_bytes([physical, "--no-optional-locks", "status", "--porcelain=v1", "-z",
                                "--untracked-files=normal", "--ignore-submodules=none"], d):
                raise ValueError("提交后工作树或暂存区仍有改动，交回版本未确认")
            step = "核对成员分支及工作树身份"
            self._check_worktree(iso, d, branch)
            if self._git(["--git-dir=.", physical, "rev-parse", "--verify", f"refs/heads/{branch}"],
                         iso["common_dir"]) != commit:
                raise ValueError("成员分支已偏离刚核实的交回提交")
        except Exception as e:
            iso["wt"].pop(k, None)   # 保存不了就别删它的目录
            reason, oid, recovery_branch = self._commit_recovery(iso, branch, commit, command, step, e)
            self._card_set(job, k, saved="dir", saved_where=d, saved_error=reason, branch=recovery_branch,
                           commit=oid, commit_succeeded=command is True)
            self._remember_dirs(job, [d])
            return "dir", f"{reason}。保留工作目录 {d}，该成员未进入合并队列。"
        if commit != iso["base"]:
            self._card_set(job, k, saved="branch", saved_where=branch, branch=branch, commit=commit)
            summary = stat.splitlines()[-1].strip() if stat else "已记录成员自己的提交，文件与基准相同"
            return "branch", summary + f"（提交 {commit[:8]}）"
        self._card_set(job, k, saved="none", saved_where=None, branch=None)
        return "none", "没有文件改动"

    def _iso_pending_note(self, job):
        """会议结束时说清楚：还有几份成果没保存成分支 / 没合进汇总分支，免得看到“完成”就走了。"""
        cards = [c for c in job.board or [] if c.get("turn") == job.turns and c.get("iso")]
        unsaved = [c for c in cards if c.get("saved") == "dir" and not c.get("merge_not_scheduled")]
        unconfirmed = [c for c in cards if c.get("saved") == "branch" and not c.get("merged") and c.get("state") != "failed"]
        parts = []
        for c in cards:
            if not c.get("merge_not_scheduled"):
                continue
            note = f"{self.name(c['agent'])} 未安排单独合并，工作树和暂存区保留在 {c['saved_where']}"
            if c.get("included_in") and c.get("observed_commit"):
                note += f"；提交 {c['observed_commit']} 已包含在汇总版本 {c['included_in']} 中"
            parts.append(note)
        for c in unsaved:
            reason = c.get("saved_error") or "保留原因未记录"
            parts.append(f"{self.name(c['agent'])} 保留工作目录 {c.get('saved_where')}。{reason}")
        for c in unconfirmed:
            state = c.get("merge_conflict") or ("合并结果待核实" if c.get("merge_unverified") else
                     "本次单独合并受阻" if c.get("merged") is False else "尚未确认单独合并")
            parts.append(f"{self.name(c['agent'])} {state}，成员分支 {c.get('saved_where')}")
        return (f"。注意（第 {job.turns} 轮）：" + "。".join(parts)) if parts else ""

    def _board_after_cancel(self, job, results, iso):
        """会议被停止：逐卡写清做到哪一步（已回复 / 被中断），隔离分工时写清文件留在哪个目录（停止后不提交、不删）。"""
        with job.lock:
            for c in job.board or []:
                if c.get("turn") != job.turns:
                    continue
                replied = results.get(c["agent"]) is not None
                c["state"] = "done" if replied else "stopped"
                if iso and c.get("dirs"):
                    c.update(saved="dir", saved_where=c["dirs"][0],
                             saved_error="会议已停止，没有提交；文件原样留在这个目录")
        job.save()
        if iso:
            self._remember_dirs(job, [*iso["wt"].values(), iso.get("merged"), iso.get("host")], settled=True)
            job.cancel_note = self._iso_pending_note(job)

    def _retain_failed_worktrees(self, job, iso, failed):
        """适配器未证明本轮全部写入者已经停止；失败现场只登记，绝不暂存、提交或回收。"""
        paths = []
        all_failed = bool(failed) and set(failed) == iso["wt"].keys()
        for key in failed:
            directory = iso["wt"].pop(key)
            paths.append(directory)
            fields = {"saved": "dir", "saved_where": directory, "merge_not_scheduled": True,
                      "saved_error": "尚未确认停写，工作树和原暂存区已保留"}
            if not all_failed:
                try:
                    self._check_worktree(iso, directory, f"{iso['tag']}/{key}")
                    head = self._git(["rev-parse", "--verify", "HEAD^{commit}"], directory)
                    if head != iso["base"]:
                        self._git(["--git-dir=.", "--no-replace-objects", "merge-base", "--is-ancestor",
                                   iso["base"], head], iso["common_dir"])
                        fields["observed_commit"] = head
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                    pass  # 仅报告可以核实的提交；得到提交号并不证明工作树已停止写入。
            self._card_set(job, key, **fields)
        self._remember_dirs(job, paths, settled=all_failed)

    def _note_included_failed_commits(self, job, iso):
        """仅对两个固定提交核实包含关系；工作分支的移动和合并顺序不构成归因。"""
        verified = iso.get("last_verified")
        if not verified:
            return
        with job.lock:
            commits = [(c["agent"], c["observed_commit"]) for c in job.board
                       if c.get("turn") == job.turns and c.get("merge_not_scheduled") and c.get("observed_commit")]
        for key, commit in commits:
            try:
                self._git(["--git-dir=.", "--no-replace-objects", "merge-base", "--is-ancestor",
                           commit, verified], iso["common_dir"])
            except (OSError, RuntimeError, subprocess.SubprocessError):
                continue
            self._card_set(job, key, included_in=verified)
            job.save()

    def _worktrees_host(self, job, iso, merged_note):
        """只从已核实的 M 建主持人分支，切换后再次核对身份、工作区与起点。"""
        work = iso["merged"]
        if not iso.get("merged_ok") or iso.get("merge_stuck"):
            return merged_note
        merged, host = f"{iso['tag']}/merged", f"{iso['tag']}/host"
        try:
            verified = self._read_round_ref(iso, "verified")
            if verified != iso["last_verified"]:
                raise RuntimeError(f"最后核实的 M 为 {iso['last_verified']}，verified 当前为 {verified}")
            self._check_worktree(iso, work, merged)
            if (self._git(["rev-parse", "HEAD"], work) != verified
                    or self._git(["--no-replace-objects", "status", "--porcelain", "-unormal"], work)):
                raise RuntimeError("汇总目录与已经核实的提交或工作区状态不符")
            self._git(["--no-replace-objects", "switch", "-c", host, verified], work)
            self._check_worktree(iso, work, host)
            if (self._git(["rev-parse", "HEAD"], work) != verified
                    or self._git(["--no-replace-objects", "status", "--porcelain", "-unormal"], work)):
                raise RuntimeError("主持人目录与已经核实的提交或工作区状态不符")
        except Exception as e:
            iso["host_setup_error"] = str(e)
            job.emit("system", "notice", f"主持人交接未核实，保留目录 {work}（{e}）。")
            return merged_note
        iso["host"] = work
        iso["merged_commit"] = verified
        job.emit("system", "info", f"已为主持人准备整合目录 {work}，起点为 {iso['verified_ref']}（{verified}）。")
        return merged_note.replace(f"请在合并后的工作目录 {work} 里检查和修补衔接问题（只改那里）。",
                                   f"请在工作目录 {work}（已切到你自己的分支 {iso['tag']}/host，内容和汇总分支一样）里检查和修补衔接问题（只改那里）。")

    def _track_worktree(self, job, directory):
        """Git 开始创建前登记，在收到创建回执前退出也能找到现场。"""
        with job.lock:
            if job.state == "running":
                if directory not in job._live_dirs:
                    job._live_dirs.append(directory)
            else:
                job.kept_dirs = job._kept_with_dirs_locked([directory])
        job.save()

    def _remember_dirs(self, job, dirs, *, settled=False):
        """登记明确保留的目录；本轮处置已结束时，同时清空运行中的目录。"""
        dirs = [d for d in dict.fromkeys(dirs) if d]
        if not dirs and not settled:
            return
        with job.lock:
            job.kept_dirs = job._kept_with_dirs_locked(dirs)
            if settled:
                job._live_dirs.clear()
            else:
                job._live_dirs = [d for d in job._live_dirs if d not in dirs]
        job.save()

    @staticmethod
    def _legacy_kept_notices(notices, job_id, turns):
        """从旧版圆桌的留存通知还原删除预览线索。候选必须位于当时的会议/轮次目录。"""
        path = (r"(?P<path>.+?[\\/]\.roundtable[\\/]worktrees[\\/]" + re.escape(job_id[:8])
                + r"[\\/]t(?P<turn>[1-9][0-9]{0,15})[\\/][\w.-]+)")
        list_templates = {
            "这些工作目录里有分支里没有的文件（没跟踪或被忽略的），所以目录留着没删：": "- " + path + "（.*）",
            "这些工作目录里还有分支里没有的东西，所以目录留着没删：": "- " + path + "（.*）",
            "这些工作目录没能删掉，还在磁盘上：": "- " + path + "（.*）",
            "已停止等待，但这些成员后台可能仍在写文件，目录原样保留（没有提交、不会删除）：": "- [^：]+：" + path,
            "失败成员已经写下的改动没有丢（未合并，需要的话手动查看或合并）：":
                r"- [^：]+：提交失败（.*），最新文件还在目录 " + path + "（不会被删除）",
        }
        host_templates = (
            r"第 [0-9]+ 轮主持人整合没有正常完成：整合前的版本在分支 .*；没提交的修补留在目录 " + path
            + r"（不会被删除）(?:，主持人后台可能仍在写入)?。",
            r"主持人的整合修补没能提交（.*），留在目录 " + path + r"（不会被删除）；整合前的版本在分支 .*。",
        )
        for text in notices:
            header, _, entries = text.partition("\n")
            if header in list_templates:
                matches = (re.fullmatch(list_templates[header], line) for line in entries.splitlines())
            elif text.startswith(("第 ", "主持人的整合修补没能提交（")):
                matches = (re.fullmatch(t, text, re.DOTALL) for t in host_templates)
            else:
                continue
            for match in matches:
                if match and int(match["turn"]) <= turns and os.path.isabs(match["path"]):
                    yield {"turn": int(match["turn"]), "path": match["path"]}

    def kept_dirs(self, job):
        """删除对话前列出来：kept = 各轮确定留在磁盘上的工作目录；running = 正在跑的这一轮已经建好、收尾时可能回收的目录。
        旧对话没有记录时，也从任务卡上找还在磁盘上的目录。"""
        with job.lock:
            rec = [dict(r) for r in list(job.kept_dirs or []) + list((job.opts or {}).get("kept_dirs") or []) if isinstance(r, dict)]
            running = job.state == "running"
            cur = job.turns
            notices = [e["text"] for e in job.events if e.get("agent") == "system" and e.get("kind") == "notice"
                       and isinstance(e.get("text"), str)]
            for d in getattr(job, "_live_dirs", None) or []:
                rec.append({"turn": cur, "path": d, "card": True})
            for c in job.board or []:
                for d in (c.get("dirs") or []) + [c.get(f) for f in ("saved_where", "extra_dir")
                                                 if c.get(f) and (f != "saved_where" or c.get("saved") == "dir")]:
                    rec.append({"turn": c.get("turn"), "path": d, "card": True})
        kept, maybe, unknown, seen = [], [], [], set()
        recorded = {r.get("path") for r in rec if not r.get("card")}
        for r in rec:
            pth = r.get("path")
            if not pth or pth in seen:
                continue
            seen.add(pth)
            item = {"turn": r.get("turn"), "path": pth}
            try:
                os.stat(pth)
            except FileNotFoundError:
                continue                   # 确实不在了
            except OSError:
                unknown.append(item)       # 读不了（权限、盘没接上……）：暂时无法核实
                continue
            if not os.path.isdir(pth):
                continue
            (maybe if running and r.get("turn") == cur and pth not in recorded else kept).append(item)
        # 旧通知仅作预览：不写回 kept_dirs（文件访问登记），失联、消失或指向别处的目录均不补列。
        known = {os.path.normcase(os.path.normpath(p)) for p in seen}
        for item in self._legacy_kept_notices(notices, job.id, cur):
            pth = item["path"]
            key = os.path.normcase(pth)
            if key in known or key != os.path.normcase(os.path.normpath(pth)):
                continue
            known.add(key)
            try:
                if os.path.normcase(os.path.realpath(pth, strict=True)) == key and os.path.isdir(pth):
                    kept.append(item)
            except (OSError, ValueError):
                continue
        return {"kept": kept, "running": maybe, "unknown": unknown}

    def _iso_deliver_without_host(self, job, iso, results):
        """汇总分支或主持人分支没建成：跳过主持人整合，交付已核实的成果（各成员的回复和实际保存位置、已合入的提交号）。"""
        lines = []
        verified = iso.get("last_verified")
        recovery = []
        if verified:
            recovery.append(f"最后核实的汇总提交 M：{verified}")
        try:
            actual = self._read_round_ref(iso, "verified")
            recovery.append(f"{iso['verified_ref']} 当前指向 {actual}")
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            recovery.append(f"目前无法核实 verified 引用（{exc}）")
        if iso.get("merged"):
            recovery.append(f"汇总工作目录：{iso['merged']}")
        with job.lock:
            cards = [dict(c) for c in job.board or [] if c.get("turn") == job.turns]
        for c in cards:
            k = c["agent"]
            where = (f"分支 {c.get('saved_where')}" if c.get("saved") == "branch" else
                     f"目录 {c.get('saved_where')}" if c.get("saved") == "dir" else
                     "没有文件改动" if c.get("saved") == "none" else "（没有记录）")
            if c.get("merged") is True and c.get("merged_commit"):
                recovery.append(f"{self.name(k)} 已核实合入，汇总提交 {c['merged_commit']}")
            state = ("已合入" + (f"（汇总提交 {c['merged_commit'][:8]}）" if c.get("merged_commit") else "") if c.get("merged") is True else
                     c["merge_conflict"] if c.get("merge_conflict") else
                     "已执行合并，结果待核实" if c.get("merge_unverified") else
                     "合并受阻" if c.get("merged") is False else
                     "未安排单独合并" if c.get("merge_not_scheduled") else
                     c.get("saved_error", "") if c.get("saved") == "dir" else
                     "尚未尝试合并" if c.get("saved") == "branch" else "")
            if c.get("commit") and c.get("saved") == "branch":
                state += f"；交回的提交 {c['commit'][:8]}"
            lines.append(f"- {self.name(k)}：{'已回复' if results.get(k) is not None else '失败'}，{where}{('，' + state) if state else ''}")
        why = (iso.get("merge_stop_reason") or iso.get("host_setup_error") or
               ("汇总分支没建成" if not iso.get("merged") else "未能核实主持人接手的版本"))
        job.emit("system", "notice", f"{why}，这一轮跳过主持人整合。成员成果和核实情况：\n" + "\n".join(lines))
        dirs = [*iso["wt"].values(), iso.get("merged"), iso.get("host")]
        self._remember_dirs(job, dirs, settled=True)
        return "partial", f"{why}。本轮保留工作树，跳过主持人整合。\n" + "\n".join(recovery) + self._iso_pending_note(job)

    def _merge_position(self, iso, expected=None):
        work = iso["merged"]
        self._check_worktree(iso, work, iso["tag"] + "/merged")
        head = self._git(["rev-parse", "--verify", "HEAD"], work)
        if expected is not None and head != expected:
            raise RuntimeError(f"汇总目录当前提交 {head} 与预期 {expected} 不同")
        if self._git(["--no-optional-locks", "status", "--porcelain", "--untracked-files=all",
                      "--ignore-submodules=none"], work):
            raise RuntimeError(f"汇总工作目录有改动：{work}")
        return head

    def _check_merge_anchor(self, iso):
        try:
            actual = self._read_round_ref(iso, "verified")
            if actual != iso["last_verified"]:
                raise RuntimeError(f"{iso['verified_ref']} 核查时为 {actual}，预期 {iso['last_verified']}")
        except Exception:
            iso["merge_ref_uncertain"] = True
            raise

    def _abort_member_conflict(self, iso, target, before):
        """仅撤销本次单目标合并产生、归属仍可核实的冲突。"""
        work = iso["merged"]
        self._check_worktree(iso, work, iso["tag"] + "/merged", allow_merge=True)
        if (self._git(["rev-parse", "HEAD"], work) != before or
                self._git(["rev-parse", "--verify", "ORIG_HEAD"], work) != before):
            raise RuntimeError("HEAD 或 ORIG_HEAD 不等于本次合并前的提交")
        path = self._git(["rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD"], work)
        with open(path, encoding="ascii") as f:
            if f.read().splitlines() != [target]:
                raise RuntimeError("MERGE_HEAD 不只含本次交回的一个提交")
        files = self._git_bytes(["--no-replace-objects", "diff", "--name-only", "--diff-filter=U", "-z", "--"], work)
        if not files or not files.endswith(b"\0"):
            raise RuntimeError("未找到本次合并的未解决条目")
        self._check_merge_anchor(iso)
        self._git(["merge", "--abort"], work)
        self._merge_position(iso, before)
        self._check_merge_anchor(iso)
        return "、".join(os.fsdecode(name) for name in files[:-1].split(b"\0"))

    def _worktrees_merge(self, job, iso, done):
        """按交回的固定提交逐人合并；更新本轮独立引用后再记录成员成果。"""
        ident = ["-c", "user.name=圆桌", "-c", "user.email=roundtable@localhost"]
        lines, branches = [], []
        for k in done:
            kind, note = self._save_worktree(job, iso, k, f"圆桌：{self.name(k)} 的分工")
            if kind == "branch":
                branches.append(k)
                self._card_set(job, k, merged=None, merge_pending=True, merge_conflict="尚未尝试合并")
            lines.append(f"{self.name(k)}：{note}")
        merged = os.path.join(iso["root"], "merged")
        conflicts = []
        iso["merged_ok"] = False
        try:
            self._track_worktree(job, merged)
            self._git(["--no-replace-objects", "worktree", "add", "-f", "-b",
                       f"{iso['tag']}/merged", merged, iso["base"]], iso["repo"])
            iso["merged"] = merged
            for k in branches:
                before = iso["last_verified"]
                attempted = False
                stage = "尚未尝试合并，合并前核验失败"
                try:
                    self._merge_position(iso, before)
                    self._check_merge_anchor(iso)
                    with job.lock:
                        card = next(c for c in job.board if c.get("turn") == job.turns and c.get("agent") == k)
                        target = card.get("commit")
                    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", target or ""):
                        raise RuntimeError("任务卡缺少交回的完整提交号")
                    attempted = True
                    try:
                        self._git(["--no-replace-objects", *ident, "merge", "--no-ff", "--no-squash", "-m",
                                   f"圆桌：合并 {self.name(k)} 的分工（{target[:8]}）", target], merged)
                    except (subprocess.TimeoutExpired, TimeoutError):
                        iso["merge_timed_out"] = True
                        stage = "合并超时，结果待核实"
                        raise RuntimeError("已保留合并现场")
                    except Exception as merge_error:
                        stage = "合并命令报错，恢复情况未知"
                        try:
                            files = self._abort_member_conflict(iso, target, before)
                        except Exception as abort_error:
                            raise RuntimeError(f"合并错误（{merge_error}），无法确认安全恢复（{abort_error}）") from abort_error
                        self._card_set(job, k, merged=False, merge_pending=False,
                                       merge_conflict=f"已确认冲突（已撤销本次合并）：{files}")
                        conflicts.append(f"{self.name(k)}（冲突文件：{files}）")
                        continue
                    stage = "合并命令成功，后续核验失败"
                    head = self._merge_position(iso)
                    if head == before:
                        self._git(["--no-replace-objects", "merge-base", "--is-ancestor", target, before], merged)
                    else:
                        raw = self._git(["--no-replace-objects", "cat-file", "-p", head], merged)
                        header = raw.partition("\n\n")[0]
                        parents = [line[7:] for line in header.splitlines() if line.startswith("parent ")]
                        if parents != [before, target]:
                            raise RuntimeError(f"汇总提交 {head} 的全部直接父提交与预期 ({before}, {target}) 不符")
                    try:
                        verified = self._update_round_ref(iso, "verified", head, before)
                    except Exception:
                        iso["merge_ref_uncertain"] = True
                        raise
                    iso["last_verified"] = verified
                    self._card_set(job, k, merged=True, merged_commit=verified, merge_pending=False, merge_conflict="")
                except Exception as e:
                    detail = f"{stage}（{e}）"
                    iso.update(merge_stuck=k, merge_stop_reason=f"{self.name(k)} {detail}")
                    self._card_set(job, k, merged=None, merge_pending=not attempted, merge_unverified=attempted,
                                   merge_conflict=detail)
                    break  # 其余已排队成员保留“尚未尝试”；之前核实的卡片保留对应的 M。
            if not iso.get("merge_stuck"):
                self._merge_position(iso, iso["last_verified"])
                self._check_merge_anchor(iso)
                iso.update(merged_ok=True, merged_commit=iso["last_verified"])
        except Exception as e:
            if iso.get("merged"):
                iso["merge_stop_reason"] = f"会议汇总核验失败（{e}）"
            else:
                iso["merge_stop_reason"] = f"会议未能确认汇总目录创建：{merged}（{e}）"
                if self._worktree_may_exist(merged):
                    self._remember_dirs(job, [merged])
        msg = "各家改动（git worktree 隔离）：\n" + "\n".join("- " + x for x in lines)
        if conflicts:
            msg += "\n下列成员的改动保留在各自分支：" + "；".join(conflicts)
        if not iso["merged_ok"]:
            msg += f"\n汇总已停止。{iso['merge_stop_reason']}。本轮引用 {iso['verified_ref']}，汇总目录 {merged}。"
            job.emit("system", "notice", msg)
            return msg
        msg += (f"\n\n已合并到分支 {iso['tag']}/merged（工作目录 {merged}），"
                f"本轮核实的版本 {iso['last_verified']} 可通过 {iso['verified_ref']} 取回。")
        job.emit("system", "notice" if conflicts else "info", msg)
        return f"【git worktree 合并结果】\n{msg}\n请在合并后的工作目录 {merged} 里检查和修补衔接问题（只改那里）。\n\n"

    @staticmethod
    def _cleanup_path_state(directory):
        try:
            os.stat(directory)
        except FileNotFoundError:
            return "missing", "收尾时未找到该路径"
        except OSError as e:
            return "inaccessible", f"收尾时路径无法访问（{e}）"
        return "exists", "收尾时路径存在"

    def _cleanup_contents(self, directory):
        raw = self._git_bytes(["--no-replace-objects", "--no-optional-locks", "status", "--porcelain=v1", "-z",
                               "--ignored", "--untracked-files=normal", "--ignore-submodules=none"], directory)
        shown, count, tracked = [], 0, False
        actions = {"M": "修改", "T": "类型变更", "A": "新增", "D": "删除", "R": "重命名", "C": "复制"}
        def quote(path):
            return json.dumps(path.decode("utf-8", "backslashreplace"), ensure_ascii=False)

        for xy, name, old in self._status_records(raw):
            count += 1
            extra = xy in (b"??", b"!!")
            tracked |= not extra
            path = quote(name)
            if extra:
                kind = "未跟踪" if xy == b"??" else "忽略"
                description = kind + ("目录 " if name.endswith(b"/") else "文件 ") + path
            elif xy in (b"DD", b"AU", b"UD", b"UA", b"DU", b"AA", b"UU") or b"U" in xy:
                description = f"未解决冲突 {path}（{xy.decode('ascii')}）"
            else:
                changes = []
                for prefix, code in zip(("已暂存", "工作区"), xy.decode("ascii")):
                    if code != " ":
                        label = "已删除" if prefix == "工作区" and code == "D" else actions[code]
                        pair = f"{quote(old)} → {path}" if code in "RC" else path
                        changes.append(f"{prefix}{label} {pair}")
                description = "、".join(changes)
            if len(shown) < 5:
                shown.append(description)
        contents = "；".join(shown)
        if count > len(shown):
            contents += f"（共 {count} 条，显示前 {len(shown)} 条）"
        return contents, tracked

    def _cleanup_worktree(self, iso, directory, branch):
        """正常回收只有一次。Git 拒删时重新核对实际现场，保留两次检查各自的事实。"""
        state, contents, unknown, error = "exists", "", False, ""
        removing = False
        try:
            self._check_worktree(iso, directory, branch)
            contents, unknown = self._cleanup_contents(directory)
            if contents:
                detail = "保留工作树"
            else:
                head = self._git(["--no-replace-objects", "rev-parse", "--verify", "HEAD^{commit}"], directory)
                reachable = self._git(["--no-replace-objects", "for-each-ref", "--contains", head, "--format=%(refname)",
                                       "refs/heads/", "refs/tags/", "refs/roundtable/"], iso["repo"])
                if not reachable:
                    raise RuntimeError(f"提交 {head} 无法从本地分支、标签或圆桌引用到达")
                removing = True
                self._git(["-c", "status.showUntrackedFiles=normal", "worktree", "remove", "--", directory], iso["repo"])
                state, detail = "removed", "已回收"
        except Exception as e:
            error = str(e) or type(e).__name__
            state, observation = self._cleanup_path_state(directory)
            detail = f"{'Git 回收命令报错' if removing else '回收前核查失败'}：{error}。{observation}"
            unknown = not removing or state == "inaccessible"
            if removing and state == "exists":
                try:
                    self._check_worktree(iso, directory, branch)
                    contents, unknown = self._cleanup_contents(directory)
                    detail += "；复查时目录有以下记录" if contents else "；复查时目录干净"
                except Exception as check_error:
                    unknown = True
                    detail += f"；复查失败：{check_error}"
        if contents:
            detail += f"：{contents}"
        if unknown:
            detail += "；目录待核实"
        return {"cleanup_path_state": state, "cleanup_detail": detail, "cleanup_error": error,
                "extra_files": contents, "extra_unverified": unknown}

    def _worktrees_cleanup(self, job, iso, host_ok=True, lead=None, skip_host=False):
        """主持人正常交回才发布 H。已接手后中断或写入结果不明时，保留本轮现场。"""
        owner = {d: k for k, d in iso["wt"].items()}
        dirs = list(dict.fromkeys([*owner, *(d for d in (iso.get("merged"), iso.get("host")) if d)]))
        work = None if skip_host else iso.get("host")
        branch = f"{iso['tag']}/host"
        base = iso.get("last_verified")
        note = ""
        with job.lock:
            retained_members = {c["saved_where"]: c["agent"] for c in job.board or []
                                if c.get("turn") == job.turns and c.get("saved") == "dir" and c.get("saved_where")}
        keep = set(retained_members)
        owner.update(retained_members)
        dirs.extend(d for d in retained_members if d not in dirs)
        if work and iso.get("host_started") and (not host_ok or job.handle.cancelled):
            # 此后只读。即使此刻干净，未交回的主持人也可能继续改目录或暂存区。
            with job.lock:
                known = [r["path"] for r in job.kept_dirs if r.get("turn") == job.turns and r.get("path")]
            dirs = list(dict.fromkeys(dirs + known))
            note = (f"主持人接手后中断。本轮工作树和暂存区原样保留：{'、'.join(dirs)}。"
                    f"最后核实的汇总提交 M：{base}。")
            try:
                current = self._read_round_ref(iso, "verified")
                note += f" {iso['verified_ref']} 当前为 {current}。"
            except Exception as e:
                note += f" 当前无法核实 verified 引用（{e}）。"
            try:
                self._check_worktree(iso, work, branch)
            except Exception as e:
                note += f" 主持人目录当前状态未完全核实（{e}）。"
            # 操作标记或目录身份变化不影响从原仓库只读检查此前已写入主持人分支的提交。
            try:
                head = self._git(["--no-replace-objects", "rev-parse", "--verify",
                                  f"refs/heads/{branch}^{{commit}}"], iso["repo"])
                self._git(["--no-replace-objects", "merge-base", "--is-ancestor", base, head], iso["repo"])
                if head != base:
                    note += f" 从原仓库核实到主持人分支 {branch} 在 M 之后的提交，最新为 {head}。"
            except Exception as e:
                note += f" 主持人后续提交目前无法核实（{e}）。"
            keep.update(dirs)
        elif work and host_ok:
            head, command = None, None
            step = "核对主持人工作树与汇总提交 M"
            try:
                self._check_worktree(iso, work, branch)
                if self._read_round_ref(iso, "verified") != base:
                    raise RuntimeError("verified 与主持人接手的 M 不一致")
                self._git(["--no-replace-objects", "merge-base", "--is-ancestor", base, "HEAD"], work)
                step = "检查主持人自动暂存"
                self._check_auto_stage(work)
                if job.handle.cancelled:
                    return self._worktrees_cleanup(job, iso, host_ok=False, lead=lead)
                step = "暂存并检查主持人改动"
                self._git(["--no-replace-objects", "add", "-A"], work)
                if self._git(["--no-replace-objects", "diff", "--cached", "--name-only", "-z"], work):
                    if job.handle.cancelled:
                        return self._worktrees_cleanup(job, iso, host_ok=False, lead=lead)
                    step, command = "执行主持人提交", False
                    head = self._commit_with_oid(work, branch, "圆桌：主持人整合")
                    command = True
                step = "读取主持人候选提交号"
                head = self._returned_head(iso, work, branch, head, command is True)
                step = "核对主持人候选提交与 M 的历史关系"
                self._git(["--no-replace-objects", "merge-base", "--is-ancestor", base, head], work)
                step = "核对主持人工作树和暂存区"
                self._check_worktree(iso, work, branch)
                if self._git(["--no-replace-objects", "status", "--porcelain", "-unormal"], work):
                    raise RuntimeError("主持人工作树或暂存区仍有改动")
                step = "核对主持人分支"
                if self._git(["--git-dir=.", "--no-replace-objects", "rev-parse", "--verify", f"refs/heads/{branch}"],
                             iso["common_dir"]) != head:
                    raise RuntimeError("主持人分支已偏离候选提交")
                step = "读回汇总引用 verified"
                if self._read_round_ref(iso, "verified") != base:
                    raise RuntimeError("汇总引用已偏离最后核实的 M")
                if job.handle.cancelled:
                    return self._worktrees_cleanup(job, iso, host_ok=False, lead=lead)
                step = "按预期旧值更新并读回 delivered"
                self._update_round_ref(iso, "delivered", head, "")
                iso["delivered"] = head
                note = (f"第 {job.turns} 轮已交付，最终提交 H 为 {head}（{iso['delivered_ref']}），"
                        f"包含已核实的 M {base}。确认后可在仓库中运行 git merge {head}。")
            except Exception as e:
                reason, _, _ = self._commit_recovery(iso, branch, head, command, step, e)
                note = (f"主持人最终交付未确认。{reason}。最后核实的汇总提交 M 为 {base}。"
                        f"本轮工作树和暂存区保留：{'、'.join(dirs)}。")
                keep.update(dirs)
        if note:
            iso["host_note"] = note
            if lead and not iso.get("delivered"):
                self._card_set(job, lead, host_recovery=note)
            job.emit("system", "info" if iso.get("delivered") else "notice", note)
        if iso.get("merge_timed_out") or iso.get("merge_ref_uncertain"):
            keep.update(dirs)

        cleanup_lines = []
        unverified = False
        for d in dirs:
            who = self.name(owner[d]) if d in owner else ("主持人" if d == iso.get("host") else "汇总")
            stuck = d == iso.get("merged") and (iso.get("merge_stuck") or iso.get("host_setup_error"))
            if d in keep or stuck:
                state, observation = self._cleanup_path_state(d)
                reason = "本轮未回收" if d in keep else "交接尚未核实"
                fields = {"cleanup_path_state": state, "cleanup_detail": f"{reason}，{observation}",
                          "extra_unverified": state == "inaccessible" or bool(stuck and d not in keep),
                          "extra_files": "", "cleanup_error": ""}
            else:
                expected = f"{iso['tag']}/{owner[d]}" if d in owner else (
                    branch if d == iso.get("host") else f"{iso['tag']}/merged")
                fields = self._cleanup_worktree(iso, d, expected)
                state = fields["cleanup_path_state"]
            if state in ("missing", "removed"):
                keep.discard(d)
            else:
                keep.add(d)
            unverified |= fields["extra_unverified"]
            cleanup_lines.append(f"{who}：{d}（{fields['cleanup_detail']}）")
            if d in owner:
                extra = (d in keep or fields["extra_unverified"]) and d not in retained_members
                self._card_set(job, owner[d], cleanup_path=d, extra_dir=d if extra else None, **fields)
            if lead and d == iso.get("host"):
                self._card_set(job, lead, host_cleanup_path=d, host_cleanup_detail=fields["cleanup_detail"])
        iso["cleanup_note"] = "工作目录收尾：\n" + "\n".join("- " + item for item in cleanup_lines) if cleanup_lines else ""
        iso["cleanup_unverified"] = unverified
        self._remember_dirs(job, [d for d in dirs if d in keep], settled=True)
        return note

    def _parse_plan_items(self, text, members):
        """解析主持人的分工 JSON → (tasks, unknown, blank)：
        tasks={成员: 任务}；unknown=计划里出现、但不在所选成员里的名字（空名字记为“（空）”）；
        blank=被分到空白任务的所选成员。格式不对时三项都为空。"""
        empty = ({}, [], [])
        if not text or not isinstance(text, str):
            return empty
        candidates = list(reversed(re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)))
        m_all = re.search(r"(\{.*\})", text, re.S)
        if m_all:
            candidates.append(m_all.group(1))
        data = None
        for raw in candidates:
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and isinstance(parsed.get("tasks"), list):
                data = parsed
                break
        if data is None:
            return empty
        raw_tasks = data.get("tasks")
        if not isinstance(raw_tasks, list):
            return empty
        member_map = {str(m).lower(): m for m in members}
        tasks, unknown, blank = {}, [], []
        for item in raw_tasks:
            if not isinstance(item, dict):
                return empty
            agent_val = item.get("agent")
            task_val = item.get("task")
            if not isinstance(agent_val, str) or not isinstance(task_val, str):
                return empty
            k_norm = agent_val.lower().strip()
            task_text = task_val.strip()
            if k_norm not in member_map:
                name = agent_val.strip() or "（空）"
                if name not in unknown:
                    unknown.append(name)
                continue
            orig_k = member_map[k_norm]
            if not task_text:
                if orig_k not in blank:
                    blank.append(orig_k)
                continue
            tasks[orig_k] = (tasks[orig_k] + "\n" if orig_k in tasks else "") + task_text
        return tasks, unknown, blank

    def _parse_scopes(self, text, members):
        """从分工 JSON 里取出每人负责的文件 / 目录（tasks[].files）→ {成员: [路径]}；没有就是空。"""
        member_map = {str(m).lower(): m for m in members}
        blocks = list(reversed(re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text or "", re.S)))
        m = re.search(r"(\{.*\})", text or "", re.S)
        for raw in blocks + ([m.group(1)] if m else []):
            try:
                data = json.loads(raw)
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
                continue
            out = {}
            for item in data["tasks"]:
                if not isinstance(item, dict):
                    continue
                k = member_map.get(str(item.get("agent", "")).lower().strip())
                files = item.get("files")
                if isinstance(files, str):
                    files = [files]
                if k and isinstance(files, list):
                    clean = [f.strip() for f in files if isinstance(f, str) and f.strip()]
                    out.setdefault(k, [])
                    out[k] += [f for f in clean if f not in out[k]]
            return out
        return {}

    @staticmethod
    def _norm_scope(p):
        p = p.strip().replace("\\", "/")
        while p.startswith("./"):
            p = p[2:]
        return p.lower()

    @classmethod
    def scope_overlaps(cls, scopes):
        """找出两两重叠的负责范围：同一个文件、一个是另一个所在的目录、或通配符能匹配到对方。
        返回 [(成员甲, 成员乙, 重叠的路径说明)]。"""
        import fnmatch
        keys = [k for k in scopes if scopes[k]]
        hits = []
        for i, a in enumerate(keys):
            for b in keys[i + 1:]:
                for pa in scopes[a]:
                    for pb in scopes[b]:
                        x, y = cls._norm_scope(pa), cls._norm_scope(pb)
                        xd, yd = x.rstrip("/"), y.rstrip("/")
                        if (xd == yd or y.startswith(xd + "/") or x.startswith(yd + "/")
                                or fnmatch.fnmatch(x, y) or fnmatch.fnmatch(y, x)
                                or (xd in ("", "*") or yd in ("", "*"))):
                            what = pa if len(pa) >= len(pb) else pb
                            hits.append((a, b, f"“{pa}”和“{pb}”" if xd != yd else f"“{what}”"))
        return hits

    def _parse_plan(self, text, members):
        """兼容旧接口：计划里有未知成员或空任务时返回 {}（整份不可信）。"""
        tasks, unknown, blank = self._parse_plan_items(text, members)
        return {} if unknown or blank else tasks

    # ---------- 模式三：互相审查 ----------
    # ---------- 模式五：流水线（一家做完自动交给下一家） ----------
    def _pipeline(self, job):
        """按顺序一家接一家：第一家（主持）先做，后面每一家拿到原始任务和上一家的成果，接着检查、改进、补全。
        顺序 = 主持人在前，其余按勾选顺序；某一步失败就停在那里（后面的没法接着做）。"""
        steps = list(dict.fromkeys(job.targets))
        if not steps:
            return "error", "没有可执行的智能体"
        lead = job.opts.get("lead")
        if lead in steps:
            steps.remove(lead)
            steps.insert(0, lead)
        task = self._task_text(job)
        job.emit("system", "info", "流水线：" + " → ".join(self.name(k) for k in steps))
        prev = None
        for i, k in enumerate(steps, 1):
            if job.handle.cancelled:
                raise AgentCancelled("已取消")
            if prev is None:
                prompt = (f"任务：\n{task}\n\n这是一条流水线的第 {i}/{len(steps)} 步，你先做。做完后说明你完成了什么、"
                          "改了哪些文件、还有什么留给下一步。")
            else:
                pk, pout = prev
                prompt = (f"原始任务：\n{task}\n\n这是一条流水线的第 {i}/{len(steps)} 步。上一步由 {self.name(pk)} 完成，它的结果：\n"
                          f"{clip(pout, 8000)}\n\n请在它的基础上接着做：检查有没有错、改进、补全；需要时直接看工作目录里的实际文件。"
                          "最后说明你这一步改了什么" + ("，以及还有什么留给下一步。" if i < len(steps) else "，并给用户一份最终总结。"))
            out = self.ask(job, k, prompt, f"第 {i} 步")
            if job.handle.cancelled:
                raise AgentCancelled("已取消")
            if out is None:
                if i == 1:
                    return "error", f"流水线第 1 步（{self.name(k)}）失败，已停止"
                return "partial", f"流水线停在第 {i} 步（{self.name(k)} 失败），前面 {i - 1} 步的结果已保留"
            prev = (k, out)
        return "done", "流水线完成"

    # ---------- 模式四：辩论（两轮起） ----------
    _TOPIC_CHANGE = re.compile(r"(?:另开|另起|切换到?|换(?:个|一[个项]|成)?)(?:别的|新的?|一个|另一[个项])?"
                               r"(?:议题|话题|主题)|改谈|改聊|转谈|改为讨论|新议题|新话题")

    @staticmethod
    def _continues_disagreements(request):
        if Orchestrator._TOPIC_CHANGE.search(request) or re.search(
                r"(?:不要|无需|不再|勿|别|不)(?:再)?(?:沿用|保留|采纳|继承|使用).{0,12}(?:共识|结论)", request):
            return False
        # 明确行动必须从请求开头发出，不能把后文引述的命令、提示词样例当成用户指令。
        first = request.strip().splitlines()[0] if request.strip() else ""
        return bool(re.match(
            r"(?:请你?|麻烦你?)?(?:(?:(?:保留|沿用|保持)(?:(?:原有|既有|上场|上轮)的?)?共识|"
            r"共识(?:都|已经|已)?(?:修好|改好)了?)[，,；;。\s]*)?(?:请|只|仅)?"
            r"(?:继续|接着|接续)(?:只|重点|专门)?(?:讨论|跑|看|研究|核对|聚焦|解决|处理)?\s*"
            r"(?:(?:上[一场轮次]+|剩下|剩余|尚存|之前|此前)的?)?(?:分歧|争议)(?:点|项)?(?:讨论|辩论)?"
            r"(?=$|[，,；;。！!？?：:\s])", first))

    @staticmethod
    def _agenda_sections(text):
        sections = {"共识": [], "分歧": []}
        active, depth = None, 0
        originals = (line for line in text.splitlines() if line.strip())
        for original, line in zip(originals, protocol_lines(text)):
            if not line:
                if active:
                    sections[active].append(original)  # 保留真实段落内的代码；代码中的例示标题不切换栏目。
                continue
            heading = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line)
            label = (heading[2] if heading else line).replace("**", "").replace("__", "").strip()
            label = re.sub(r"^(?:[一二三四五六七八九十]+[、.．]|\d+[、.．])\s*", "", label)
            title = re.fullmatch(r"(?:已达成的?|已有|既有|各方|上场|剩余|尚存|未解决的?|仍待解决的?)?"
                                 r"(共识|分歧)(?:[：:（(].*)?", label)
            level = len(heading[1]) if heading else depth or 1
            if title:
                active, depth = title[1], level
                inline = re.split(r"[：:]", label, maxsplit=1)
                if len(inline) == 2 and inline[1].strip():
                    sections[active].append(inline[1].strip())
            elif active and ((heading and level <= depth) or
                             re.match(r"^(?:立场变化|最强的?批评|建议结论)(?:[：:（(]|$)", label)):
                active = None
            elif active and line:
                sections[active].append(line)
        return {key: "\n".join(lines) for key, lines in sections.items()}

    @staticmethod
    def _agenda_source(job, turn):
        archive = os.path.join(job.archive_ws, ARCHIVE_DIR, job.id, f"t{turn}") if job.archive_ws else ""
        record = os.path.join(job.store_dir, job.id + ".json") if job.store_dir else ""
        if archive and os.path.isdir(archive) and glob.glob(os.path.join(archive, "r*_*.md")):
            return f"第 {turn} 场各席原文目录：{archive}"
        if record and os.path.isfile(record):
            return f"本对话的会议记录：{record}"
        return ""

    @staticmethod
    def _cancelled_debate_update(events, turn, source):
        """只从已派发并成功交回的发言恢复；未交回、失败和未投票的席位仍然缺席。"""
        stages, replies, last_reply, errors = {}, {}, {}, {}
        stage_pattern = re.compile(r"^第 ([1-9]\d*) 轮 · (各自回答|反驳与修正)(?: · |（|$)")
        for e in events:
            key, kind = e.get("agent"), e.get("kind")
            match = stage_pattern.match(e.get("title") or "")
            if key in (None, "user", "system") or not match:
                continue
            n = int(match[1])
            if (n == 1) != (match[2] == "各自回答"):
                continue
            if kind == "start":
                stages[key] = n
            elif stages.get(key) == n and kind == "output" and e.get("text"):
                if user_decision_question(e["text"]):
                    return ""  # 不能把尚待用户决定的问题消解成普通技术分歧。
                replies[n, key] = e
                last_reply[key] = (n, e)
                errors.pop(key, None)
            elif stages.get(key) == n and kind == "error":
                errors[key] = f"第 {n} 轮：" + clip((e.get("text") or "未交回").splitlines()[0], 160)
        if not replies or not source:
            return ""
        lines = [f"后续第 {turn} 场已取消，共有 {len(replies)} 条实际发言，没有主席综合。以下只代表各席最后交回的意见；"
                 "缺席、超时或取消不能算全员同意。本场仍需各席对同一稿重新确认。"]
        cited = {}
        for key in stages:
            if key not in last_reply:
                lines.append(f"- {key} 没有交回发言（{errors.get(key, '未交回')}）。")
                continue
            n, e = last_reply[key]
            body = e["text"]
            parts = protocol_lines(body)
            draft = Orchestrator._debate_draft(body)
            statement = parts[-1] if parts and parts[-1].startswith("立场：") else ""
            candidates = {f"T{turn}-R{n-1}-{author}": (e["i"], proposal)
                          for (number, author), e in replies.items() if number == n - 1
                          and (proposal := Orchestrator._debate_draft(e["text"]))}
            ballot = Orchestrator._debate_vote(body, candidates)
            refs = ()
            if ballot:
                refs = (ballot.opposed,) if ballot.opposed else ballot.approved
                vote = "表决：同意 " + "、".join(refs) if ballot.approved else "表决：仍有分歧 " + "、".join(refs)
                if ballot.preferred:
                    vote += "；首选：" + ballot.preferred
                cited.update((ref, candidates[ref]) for ref in refs)
            else:
                vote = "未核实对特定稿件的正式表决。"
            if draft and any(draft == candidates[ref][1] for ref in refs):
                detail = "该席提交的方案与下列所指稿件相同。"
            else:
                detail = "最新表决稿节选：" + clip(draft, 1500) if draft else "最新答复节选：" + clip(body, 850)
            lines.append(f"- {key} 第 {n} 轮（事件 {e['i']}）：{vote} {clip(statement, 320)}\n{detail}")
            if key in errors:
                lines.append(f"  此后未产生新答复（{errors[key]}）。")
        for ref, (idx, text) in cited.items():
            lines.append(f"表决所指草案 {ref}（事件 {idx}）节选：{clip(text, 1500)}")
        lines.append(source)
        return "\n".join(lines)

    @staticmethod
    def _prior_debate_agenda(job):
        if not Orchestrator._continues_disagreements(job.turn_prompt):
            return ""
        with job.lock:
            events = _history_events(job.events)
        users = [e for e in events if e.get("kind") == "user"]
        if (len(users) < 2 or users[-2].get("title") not in ("辩论", "debate") or not JOB_ID_RE.fullmatch(job.id)):
            return ""
        prev, current = users[-2:]
        stage = re.compile(r"^主席综合(?:（长会节选）)?(?: · |（\d+ 秒）$|$)")
        last_meeting = events[prev["i"] + 1:current["i"]]
        turn = len(users) - 1
        update = ""
        end = last_meeting[-1] if last_meeting else {}
        if end.get("agent") == "system" and end.get("kind") == "info" and end.get("text") == "已取消":
            if (len(users) < 3 or users[-3].get("title") not in ("辩论", "debate") or
                    not Orchestrator._continues_disagreements(prev.get("text", "")) or
                    any(e.get("kind") == "output" and stage.match(e.get("title") or "") for e in last_meeting)):
                return ""
            update = Orchestrator._cancelled_debate_update(last_meeting, turn, Orchestrator._agenda_source(job, turn))
            if not update:
                return ""
            last_meeting = events[users[-3]["i"] + 1:prev["i"]]
            turn -= 1  # 只跨过刚取消的这一场；不能把另一场未完成的工作当成结论。
        if not last_meeting or last_meeting[-1].get("agent") != "system":
            return ""
        end_text = last_meeting[-1].get("text") or ""
        if last_meeting[-1].get("kind") != "info" or end_text.startswith(("待你决定", "已取消", "已中断")):
            return ""
        chair = next((e for e in reversed(last_meeting) if e.get("kind") == "output"
                      and e.get("agent") not in ("user", "system", None) and stage.match(e.get("title") or "")), None)
        if not chair or not any(e.get("kind") == "start" and e.get("agent") == chair.get("agent")
                                and e["i"] < chair["i"] and stage.match(e.get("title", "")) for e in last_meeting):
            return ""
        sections = Orchestrator._agenda_sections(chair.get("text", ""))
        if not all(sections.values()) or sum(map(len, sections.values())) > 10000:
            return ""
        source = Orchestrator._agenda_source(job, turn)
        if not source:
            return ""

        # 对相邻辩论逐条保留用户条件，不猜测“我倾向第二种”能否取代更早的预算和限制。
        begin = len(users) - 2
        while begin > 0 and users[begin - 1].get("title") in ("辩论", "debate"):
            prior = users[begin].get("text", "")
            if Orchestrator._TOPIC_CHANGE.search(prior):
                break
            begin -= 1
        requests, total = [], 0
        for e in users[begin:-1]:
            request = (e.get("text") or "").strip()
            navigation = re.fullmatch(r"(?:保留共识[，,、 ]*)?(?:继续|接着)(?:(?:讨论|跑)?分歧(?:点)?(?:讨论)?|讨论)?[。.！! ]*",
                                      request)
            if not request or (requests and (navigation or requests[-1] == request)):
                continue
            total += len(request) + 1
            if total > 6000:
                return ""  # 无法同时带上必要约束时沿用常规会话，避免删掉中间的更正。
            requests.append(request)
        incomplete = any(e.get("agent") == "system" and e["i"] > chair["i"] and
                         re.search(r"失败|取消|中断|不足两家", e.get("text", "")) for e in last_meeting)
        status = ("上场有席位失败或会议中断，主席归纳不能代表缺席席位。" if incomplete else "")
        unresolved = f"上场尚待讨论的分歧：\n{sections['分歧']}"
        location = f"{source}（第 {turn} 次提问，主席事件 {chair['i']}）。已有充分依据时无需重读归档。"
        full = (f"{status}以下是上场主席归纳，本次全员表决仍按本场实际答复确认。\n"
                f"上场主席记录的共识：\n{sections['共识']}\n\n{unresolved}\n\n"
                "相邻辩论的原始请求及后续用户修正（仅沿用与本议题相关且仍适用的条件，权限和新约束以本次为准）：\n"
                + "\n".join(requests) + f"\n\n{location}")
        chair_brief = (f"{status}你已在本会话发表上场主席综合，沿用其中的共识，本次只判断以下争点。\n"
                       f"{unresolved}\n\n{location}")
        if update:
            full += "\n\n" + update
            chair_brief += "\n\n" + update
        return _PriorDebateAgenda(full, chair_brief, chair["i"])

    @staticmethod
    def _debate_draft(text):
        """每席每轮一稿。用协议行定位边界，从原文取正文，保留换行、缩进和 Markdown。"""
        raw = text.splitlines(keepends=True)
        nonempty = iter(protocol_lines(text))
        tags = [next(nonempty) if line.strip() else "" for line in raw]
        starts = [i for i, tag in enumerate(tags) if tag.startswith("表决稿：")]
        if len(starts) != 1:
            return ""
        start = starts[0]
        end = next((i for i in range(start + 1, len(tags)) if tags[i] == "表决稿结束"), len(raw))
        if end == len(raw):
            # 只有旧格式需要依靠票尾或投票说明推断稿尾。
            for i in range(start + 1, end):
                if tags[i].startswith(("定稿确认 ", "首选理由：", "首选理由:", "表决：", "首选：", "立场：", "核心结论：", "需要用户决定：")):
                    end = i
                    break
                if re.match(r"^(?:#{1,6}\s+)?(?:[一二三四五六七八九十\d]+[、.）)]\s*)?"
                            r"(?:本轮|本次|我的)?(?:表决说明|投票说明|表决理由|投票理由)(?:[：:\s（(]|$)", tags[i]):
                    end = i
                    while end > start + 1 and not raw[end - 1].strip():
                        end -= 1
                    if end > start + 1 and re.fullmatch(r"(?:-{3,}|\*{3,}|_{3,})", tags[end - 1]):
                        end -= 1
                    break
        body = raw[start:end]
        body[0] = body[0].partition("表决稿：")[2].lstrip(" \t")
        while body and not body[-1].strip():
            body.pop()
        if body and not body[0].strip():
            body = body[1:]
        draft = "".join(body).rstrip("\r\n")
        if draft.strip() in ("无", "暂无", "待定") or not re.search(r"\w", draft):
            return ""
        return draft

    @staticmethod
    def _debate_ballot_lines(text):
        """保留真实票尾与投票说明，排除显式表决稿内的示例。"""
        lines = protocol_lines(text)
        if "表决稿结束" in lines:
            end = lines.index("表决稿结束")
            starts = [i for i, line in enumerate(lines[:end]) if line.startswith("表决稿：")]
            if len(starts) == 1:
                # 稿中可包含未加代码围栏的示例票。保留稿尾占位，稿前的选票不能成为票尾。
                lines[starts[0]:end] = []
        return lines

    @staticmethod
    def _debate_vote(text, candidates):
        """只解析末尾整张选票。多选须在认可的稿号中指定一个首选。"""
        lines = Orchestrator._debate_ballot_lines(text)
        if len(lines) < 2 or not re.fullmatch(r"立场：(?:不变|(?:改变|不变)——\s*\S.*)", lines[-1]):
            return None
        marks = [line for line in lines if line.startswith(("表决：", "首选："))]
        if len(marks) not in (1, 2) or lines[-(len(marks) + 1):-1] != marks:
            return None
        vote = marks[0]
        if len(marks) == 1:
            if vote == "表决：仍有分歧":
                return DebateVote((), None, None)
            if vote.startswith("表决：仍有分歧 "):
                opposed = vote.removeprefix("表决：仍有分歧 ").strip()
                return DebateVote((), None, opposed) if opposed in candidates else None
        if not vote.startswith("表决：同意 "):
            return None
        approved = tuple(re.split(r"\s*[,，、]\s*", vote.removeprefix("表决：同意 ").strip()))
        if len(set(approved)) != len(approved) or not all(ref in candidates for ref in approved):
            return None
        if len(marks) == 1:
            # 保留旧式明确单选票；没有明写首选时不虚增首选票数。
            return DebateVote(approved, None, None) if len(approved) == 1 else None
        preferred = marks[1].removeprefix("首选：").strip()
        if not marks[1].startswith("首选：") or preferred not in approved:
            return None
        return DebateVote(approved, preferred, None)

    def _long_debate_record(self, history):
        lines = ["本次记录较长，下面只列各席最近发言的节选和早期线索。"
                 "总结分歧及立场变化时，请按需从所列目录读取对应轮次的原文；读不到的部分请注明。"]
        latest_limit = min(5000, 45000 // len(history))
        hint_limit = min(400, 4800 // len(history))
        for key, turns in history.items():
            number, latest, _ = turns[-1]
            lines.append(f"### {self.name(key)}\n最近发言（第 {number} 轮）：\n{clip(latest, latest_limit)}")
            earlier = turns[:-1]
            if earlier:
                for i in dict.fromkeys((0, len(earlier) // 2)):
                    n, text, _ = earlier[i]
                    lines.append(f"早期线索（第 {n} 轮）：\n{clip(text, hint_limit)}")
            paths = [path for _, _, path in turns if path]
            if paths:
                example = paths[-1]
                _, _, suffix = os.path.basename(example).partition("_")
                pattern = os.path.join(os.path.dirname(example), f"r<轮号>_{suffix}")
                lines.append(f"全文归档：{pattern}；已写入 {len(paths)}/{len(turns)} 份。最近一次成功写入：{example}")
            else:
                lines.append("该席没有成功写入的全文归档。")
        return "\n\n".join(lines)

    def _tie_user_texts(self, job):
        """本场用户原话，以及用户明确指定可在当前对话或工作区沿用的选稿准则。"""
        with job.lock:
            texts = [e["text"] for e in job.events if e.get("kind") == "user"] or [job.turn_prompt]
        workspace = os.path.normcase(os.path.realpath(self.workspace))
        with self._get_lock():
            jobs = list(self.jobs.values())
        for source in jobs:
            with source.lock:
                if source.deleted:
                    continue
                for event in source.events:
                    preference = event.get("tie_preference")
                    if not preference:
                        continue
                    if ((preference["scope"] == "conversation" and source.id == job.id) or
                            (preference["scope"] == "workspace" and preference.get("workspace") == workspace)):
                        texts.append(preference["note"])
        return list(dict.fromkeys(texts))

    def resolve_debate_tie(self, job_id, action, ref="", constraints="", decision_id="", scope="task"):
        """同一份冻结稿只能选定一次。重试沿用决定，旧页面不能选择新一轮的稿。"""
        with self._get_lock():
            if getattr(self, "closing", False):
                return False, "服务正在关闭"
            job = self.jobs.get(job_id)
        if not job:
            return False, "对话不存在"
        if action not in ("select", "pause", "revise") or not isinstance(constraints, str):
            return False, "无效的平票操作"
        constraints = constraints.strip()
        if scope not in ("task", "conversation", "workspace") or (scope != "task" and (action != "select" or not constraints)):
            return False, "请为后续选稿填写适用的条件或准则"
        with job.lock:
            current = job.opts.get("tie_decision") if job.mode == "debate" else None
            if job.deleted or not current or not decision_id or current["decision_id"] != decision_id:
                return False, "此决定已失效，请刷新查看当前稿件"
            status = current["status"]
            if ((action == "select" and status == "selected" and ref == current.get("selected")
                 and scope == current.get("selection_scope", "task") and constraints == current.get("selection_note", ""))
                    or (action == "pause" and status == "paused")
                    or (action == "revise" and status == "revising" and constraints == current.get("requested"))):
                return True, "此操作已记录"
            if job.state != "needs_input" or status not in ("waiting", "paused"):
                return False, "这批稿件已经处理"
            decision = dict(current)
            if action == "select":
                if ref not in decision["representatives"]:
                    return False, "请选择本次平票的一份代表稿"
                decision.update(status="selected", selected=ref, selection_scope=scope, selection_note=constraints)
                message = debate_tie_flow.selected_text(decision, ref)
                if constraints:
                    label = {"task": "本次任务", "conversation": "本对话", "workspace": "本工作区"}[scope]
                    message += f"\n\n用户指定的适用范围（{label}）：{constraints}"
                job.state = "done"
            elif action == "pause":
                decision["status"] = "paused"
                message = "本任务暂不执行，已保留各组代表稿及全部核验记录。"
            else:
                if not constraints:
                    return False, "请填写要澄清的表述或新增的偏好、约束"
                decision.update(status="revising", requested=constraints)
                job._append_event_locked("user", "user", constraints, "本次平票修订要求")
                job.handle = RunHandle()
                job.state = "running"
                message = "已退回原作者。修订后须取得原四席的原样认可。"
            job.opts["tie_decision"] = decision
            job._append_event_locked("system", "info", message, "平票决定")
            if action == "select" and scope != "task":
                job.events[-1]["tie_preference"] = {
                    "scope": scope, "note": constraints,
                    "workspace": decision.get("workspace") or os.path.normcase(os.path.realpath(job.archive_ws or self.workspace))}
        job.save()
        if action == "revise":
            worker = threading.Thread(target=self._run_tie_revision, args=(job, decision, constraints), daemon=True)
            job._thread = worker
            worker.start()
        return True, message

    def _run_tie_revision(self, job, decision, constraints):
        try:
            state, message = debate_tie_flow.revise(self, job, decision, constraints)
        except AgentCancelled:
            state, message = "cancelled", "已取消"
        except Exception as exc:
            state, message = debate_tie_flow.interrupted(job, str(exc))
        if job.handle.cancelled:
            state, message = "cancelled", "已取消"
        job.finish(state, "info", message)

    def _tally_debate(self, job, round_no, candidates, replies, seats=None):
        votes = {seat: self._debate_vote(reply, candidates) for seat, reply in replies.items()}
        approvals = {ref: sum(1 for vote in votes.values() if vote and ref in vote.approved) for ref in candidates}
        firsts = {ref: sum(1 for vote in votes.values() if vote and vote.preferred == ref) for ref in candidates}
        count = len(seats or job.targets)
        lines = [f"{ref}：认可 {approvals[ref]}/{count}，首选 {firsts[ref]} 票" for ref in candidates]
        invalid = [self.name(seat) for seat, vote in votes.items() if vote is None]
        missing = [self.name(seat) for seat in (seats or job.targets) if seat not in replies]
        if invalid:
            lines.append("未交有效选票：" + "、".join(invalid))
        if missing:
            lines.append("缺席：" + "、".join(missing))
        job.emit("system", "info", "\n".join(lines), f"第 {round_no} 轮 · 计票")
        common = [ref for ref in candidates if approvals[ref] == len(votes) and len(votes) >= 2]
        return common, firsts

    def _resume_choices(self, job, point, selections):
        ref, draft = point["ref"], point["draft"]
        if selections is not None:
            agenda = ChoiceAgenda(point["items"])
            agenda.choose(selections)
            state, result = "done", agenda.summary()
        else:
            # One extra rebuttal only if the old budget really ran out.
            number = point["number"]
            limit = max(point["limit"], number)
            state, result = self._finalize_debate_choices(job, ref, draft, {}, number, limit, saved=point)
        if state != "done":
            return state, result
        with job.lock:
            tie = job.opts.get("tie_decision")
            if tie and tie.get("status") == "choices_pending" and tie.get("selected") == ref:
                tie.update(status="resolved", execution_choices=result)
            job.progress.pop("choices", None)
        return "done", f"已选中 {ref}。\n{draft}\n\n执行做法以以下选择为准。\n{result}"

    def _finalize_debate_choices(self, job, ref, draft, replies, round_no, max_rounds, history=None, *, saved=None):
        """整稿全票后冻结原文；缺确认只问对应席，落地选择按原反驳预算逐项收票。"""
        seats = list(dict.fromkeys(job.targets))
        if max_rounds is None:
            max_rounds = configured_rounds(job.opts)
        agenda = ChoiceAgenda(deepcopy(saved["items"]) if saved else None)

        def checkpoint(start=None, previous_round=False):
            with job.lock:
                job.progress["choices"] = dict(ref=ref, draft=draft, missing=list(missing), items=agenda.snapshot(),
                                                number=round_no - int(previous_round), limit=max_rounds, start=start)
            job.save()

        def accept_checks(seat_keys, responses):
            unresolved = []
            for key in seat_keys:
                items = confirmation(responses.get(key) or "", ref)
                if items is None:
                    unresolved.append(key)
                else:
                    agenda.add(items)
            return unresolved

        missing = list(saved["missing"]) if saved else accept_checks(seats, replies)
        if not missing and not agenda:
            return "done", f"全席已确认 {ref} 可直接定稿。"
        anchor = f"已冻结全体认可稿 {ref}"
        start = saved.get("start") if saved else None
        checkpoint(start)
        job.emit("system", "info", f"{anchor}。仅继续核对执行选项。\n" + agenda.summary(), "定稿核对")
        while round_no <= max_rounds:
            if job.handle.cancelled:
                raise AgentCancelled("已取消")
            round_no += 1
            stage = "定稿核对" if missing else "逐项表决"
            title = f"第 {round_no} 轮 · {stage}"
            invite = missing or seats
            if missing:
                instructions = (f"{anchor}。你的上一张回复尚缺此稿的有效定稿确认。只核对此稿是否"
                                "还有会改变最终成品、尚未选定的互斥做法。\n" + CHECK_INSTRUCTIONS +
                                f"\n本轮只需在回复末尾直接给出此稿的定稿确认行，稿号为 {ref}。")
                if agenda:
                    instructions += "\n已登记的项目如下。同一问题请沿用其题目和做法名称。\n" + agenda.summary()
            else:
                instructions = (f"{anchor}。只讨论仍待选择的做法，结合各方的理由逐项投票，"
                                "已定条款继续沿用。\n" + agenda.prompt())
            instructions += "\n" + DECISION_INSTRUCTION
            full = f"本轮用户要求：\n{job.turn_prompt}\n\n冻结稿 {ref} 全文：\n{draft}\n\n{instructions}"
            # 首次读取冻结稿或新开会话时提供原文；续接投票只送当前剩余选项。
            prompt = _DebatePrompt(full, job.turn_prompt, instructions, [], 0, includes_prior_agenda=True,
                                   resume_full=full if missing or saved else instructions)
            with job.lock:
                if start is None:
                    start = len(job.events)
                response = {e["agent"]: e["text"] for e in _history_events(job.events[start:])
                            if e["kind"] == "output" and e["agent"] in invite
                            and e["title"].startswith(title + " · ") and e.get("text")}
            checkpoint(start, previous_round=True)
            response.update(self.parallel(job, [(k, prompt, title) for k in invite if k not in response], write=False))
            if job.handle.cancelled:
                raise AgentCancelled("已取消")
            for k in invite:
                if response.get(k) is not None:
                    path = self._save_round_doc(job, round_no, k, response[k])
                    if history is not None:
                        history[k].append((round_no, response[k], path))
            questions = [(k, q) for k in invite if (q := user_decision_question(response.get(k)))]
            absent = [self.name(k) for k in invite if response.get(k) is None]
            if absent:
                questions.append(("system", "缺少" + "、".join(absent) + "的定稿意见。可在席位恢复后补齐本轮。"))
                state, question = self._needs_user_decision(job, questions)
                return state, f"{question}\n{anchor}。\n{agenda.summary()}"
            start = None
            if missing:
                missing = accept_checks(invite, response)
            else:
                agenda.vote(response, seats)
            if missing or (agenda and not agenda.complete) or questions:
                checkpoint()
            else:
                with job.lock:
                    job.progress.pop("choices", None)
            if questions:
                state, question = self._needs_user_decision(job, questions)
                return state, f"{question}\n{anchor}。\n{agenda.summary()}"
            if not missing and not agenda:
                return "done", f"第 {round_no} 轮（第 {round_no - 1} 次反驳）全席已确认 {ref} 可直接定稿。"
            if not missing and agenda.complete:
                return "done", f"第 {round_no} 轮（第 {round_no - 1} 次反驳）全席一致选定 {ref} 的执行做法：\n{agenda.summary()}"
            job.emit("system", "info", agenda.summary() if not missing else
                     "待补定稿确认：" + "、".join(self.name(k) for k in missing), title + " · 结果")

        pending = ("\n尚缺有效定稿确认：" + "、".join(self.name(k) for k in missing)) if missing else ""
        return self._needs_user_decision(job, [("system",
            f"{anchor}，已达到设定的 {max_rounds} 轮反驳上限，尚未形成唯一执行稿。"
            f"{pending}\n{agenda.summary()}\n请决定剩余做法，或指定继续讨论。")])

    def _debate(self, job, *, expanded=None):
        """第 1 轮各自独立回答；此后各席可认可上一轮的多份稿件，并标一份首选。
        全员同意或反驳轮数用完后由主席综合；遇到用户必决问题时交回用户。全程只读。
        综合时不把“大家一致”当成“正确”：几家拿到的是同一个描述和同一套假设。"""
        targets = list(dict.fromkeys(job.targets))
        if len(targets) < 2:
            return "error", "辩论模式至少要选两个智能体"
        chair = job.opts.get("lead") or targets[0]
        if chair not in targets:
            chair = targets[0]
        blind = bool(job.opts.get("blind"))
        quick = job.opts.get("strategy") == "quick" and len(targets) > 2 and expanded is None
        if quick:
            targets = [chair, next(key for key in targets if key != chair)]
            job.emit("system", "info", f"快速模式先由 2/{len(job.targets)} 席核对，有分歧时扩大到全部席位。")
        rounds = configured_rounds(job.opts)
        task = self._task_text(job)
        agenda = self._prior_debate_agenda(job)
        if agenda:
            guidance = ("沿用上场共识，围绕尚存分歧逐项判断，不重写全案。已有证据按来源与版本复用，"
                        "只核查能改变判定的新证据或已变化的条件。若本地读取遇到同一环境错误且条件无变化，"
                        "不重复探测，列出缺少的证据或条件性意见。本地代码现状须有本地证据，公开网页不能替代。")
            resume_task = f"{task}\n\n{guidance}"
            task = f"{resume_task}\n\n{agenda.full}"
        else:
            resume_task = task
        failed: list[str] = []
        proposal_format = ("每席只提交一份表决稿。将全部执行选择和条件写在“表决稿：”与单独一行“表决稿结束”之间，"
                           "正文可分段、列条款。论证、投票说明和票尾放在稿外。")

        first_action = "请独立判断上场尚存的分歧，说明哪些证据会改变你的判断" if agenda else "请独立给出你的答案和理由"
        first_instructions = (f"这是一场多方辩论的第 1 轮：{first_action}（不要修改任何文件）。"
                              f"把关键前提和不确定的地方写清楚。{proposal_format}最后单独一行，以“核心结论：”开头概括立场。\n"
                              f"{DECISION_INSTRUCTION}")

        def opening_prompt(key):
            instructions = first_instructions
            if blind:
                instructions += "\n本场匿名评审。请勿署名、提及模型或使用可识别作者的自我介绍。"
            web_first = key == "deepseek" and requests_web_lookup(job.turn_prompt)
            if key == "deepseek":
                starting_point = ("依据已有议程或用户已确认的信息，复用仍适用的证据，用一两句话写出对未决问题的初步结论。"
                                  if agenda or job.opts.get("decision_context") else
                                  "根据题目和已知材料，用一两句话写出可独立理解的初步结论，交代对象、判断和关键前提。")
                instructions = ("第一次请求工具之前，先用面向用户的普通回答文字单独一行写“阶段结论：……”。"
                                + starting_point + "材料不足时给条件性判断，或指出还缺哪项决定性事实。此行仅记录初步立场，"
                                "不得算作投票，也不得声称已经核实。\n"
                                "只核查最可能改变结论的证据，最多三步；已有材料足够就直接交稿。"
                                "同一来源已经读过的同一范围，只在内容有变化或需要核对具体矛盾时再查。"
                                "查证结束后继续提交下述表决稿，说明证据是否改变了判断，将未核实的推测与已核实的事实分开。\n\n"
                                + ("用户本轮明确要求查网。第一批工具优先使用网页搜索或抓取，核对直接来源。"
                                   "若联网失败，记录缺少的证据，再用余下批次查本地材料。\n" if web_first else "")
                                + instructions)
            full = f"任务：\n{task}\n\n{instructions}"
            if not agenda and key != "deepseek":
                return full
            chair_first = f"任务：\n{resume_task}\n\n{agenda.chair_brief}\n\n{instructions}" if agenda else None
            prompt = _DebatePrompt(full, resume_task, "", [], 6000, includes_prior_agenda=bool(agenda),
                                   resume_full=chair_first, prior_chair_index=agenda.chair_index if agenda else None)
            prompt.deepseek_debate_opening = key == "deepseek"
            prompt.deepseek_web_first = web_first
            return prompt

        first = dict(expanded or {})
        first.update(self.parallel(job, [(k, opening_prompt(k), "第 1 轮 · 各自回答")
                                         for k in targets if k not in first], write=False))
        def expand():
            job.emit("system", "info", "快速核对未取得可直接执行的共同结论，扩大到全部所选席位，复用已有初稿。")
            return self._debate(job, expanded={k: v for k, v in first.items() if v is not None})
        if job.handle.cancelled:
            raise AgentCancelled("已取消")
        latest = {k: v for k, v in first.items() if v is not None}
        failed += [k for k in targets if first.get(k) is None]
        history = {k: [(1, v, self._save_round_doc(job, 1, k, v))] for k, v in latest.items()}
        questions = [(k, q) for k in targets if k in latest and (q := user_decision_question(latest[k]))]
        if questions:
            return self._needs_user_decision(job, questions)
        if len(latest) < 2:
            if quick:
                return expand()
            names = "、".join(self.name(k) for k in failed) or "无"
            return "error" if not latest else "partial", f"第 1 轮只有 {len(latest)} 家答出来，辩论没法进行（失败：{names}）"

        stop_reason = f"已达到设定的 {rounds} 轮反驳上限，未取得全体对同一稿的明确同意。"
        for r in range(2, rounds + 2):
            if job.handle.cancelled:
                raise AgentCancelled("已取消")
            alive = [k for k in targets if k in latest]
            calls = []
            speeches = [(r - 1, k, self.name(k), latest[k]) for k in alive]
            candidates, choices, authors = {}, [], {}
            stage_name = "快速核对" if quick else f"第 {r} 轮"
            aliases = panel.labels(job, stage_name, alive) if blind else {k: k for k in alive}
            panel.ballot_context(job, stage_name, aliases, latest)
            for source in alive:
                draft = self._debate_draft(latest[source])
                if draft:
                    ref = f"T{job.turns}-R{r - 1}-{aliases[source]}"
                    authors[ref] = source
                    candidates[ref] = draft
                    label = f"{ref} = " + (draft if blind else f"{self.name(source)} 上一轮的表决稿")
                    if not blind and draft not in clip(latest[source], 6000):
                        label += "，全文：" + draft
                    choices.append(label)
            ballot = "上一轮没有明确列出可表决的具体方案。这一轮请先形成表决稿，不能据此认定全体共识。"
            if candidates:
                ballot = ("本轮候选稿（按稿号表决，对应上轮发言中的原文）：\n" + "\n".join(choices) +
                          "\n同意表示整份可原样执行。列出所有可接受的稿号（可多选），在其中标一个首选。"
                          "需要改条款或附条件的稿不要列入，可另写新稿供下一轮投票。"
                          f"\n{CHECK_INSTRUCTIONS}\n紧挨“表决：”上一行写“首选理由：”简述原因。"
                          "答复结尾按顺序独立写三行：\n表决：同意 <认可的稿号，用顿号分隔>\n首选：<其中一个稿号>\n立场：不变"
                          "\n都不能接受时写“表决：仍有分歧”，省略首选行。立场可按下文格式标明改变及理由。")
            revision = "只修正仍有实质分歧的判断，并写明支持变化的新依据" if agenda else "给出你修正后的完整答案"
            instructions = (f"这是辩论的第 {r} 轮。请：\n"
                            "1. 指出其他人答案里你认为最有问题的地方（具体引用，说明为什么错或不充分）；\n"
                            "2. 指出别人说得比你好、说服了你的地方；\n"
                            f"3. {revision}（不要修改任何文件）；\n"
                            f"4. {proposal_format}\n{ballot}\n"
                            "最后单独一行写立场：“立场：不变”，或“立场：改变——改了什么、为什么”。\n"
                            f"{DECISION_INSTRUCTION}")
            for k in alive:
                if blind:
                    shuffled = panel.shuffle(choices)
                    neutral = instructions.replace("\n".join(choices), "\n".join(shuffled), 1) if choices else instructions
                    context = "\n\n".join(f"### {aliases[o]}\n{clip(latest[o], 6000)}" for o in panel.shuffle(alive))
                    full = (f"原始任务：\n{task}\n\n匿名发言（不推断作者，不署名）：\n{context}\n\n"
                            "在定稿确认和正式票尾之前，按正确性与可执行性给每份候选稿单独一行"
                            "“独立评分 <稿号>：<0 到 10 的整数>”。\n" + neutral)
                    calls.append((k, panel.Independent(full), stage_name + " · 匿名评审"))
                    continue
                others = "\n\n".join(f"### {self.name(o)} 的答案\n{clip(latest[o], 6000)}" for o in alive if o != k)
                full = (f"原始任务：\n{task}\n\n你上一轮的答案：\n{clip(latest[k], 6000)}\n\n"
                        f"其他人上一轮的答案：\n{others}\n\n{instructions}")
                prompt = _DebatePrompt(full, resume_task, instructions, speeches, 6000, includes_prior_agenda=bool(agenda))
                calls.append((k, prompt, stage_name + " · 反驳与修正"))
            res = self.parallel(job, calls, write=False)
            if job.handle.cancelled:
                raise AgentCancelled("已取消")
            for k in alive:
                v = res.get(k)
                if v is None:
                    failed.append(k)
                    latest.pop(k, None)
                else:
                    latest[k] = v
                    history[k].append((r, v, self._save_round_doc(job, r, k, v)))
            questions = [(k, q) for k in alive if k in latest and (q := user_decision_question(latest[k]))]
            if questions:
                return self._needs_user_decision(job, questions)
            if blind and candidates:
                panel.rate(job, stage_name, authors, latest, self.name, protocol_lines)
            common, firsts = self._tally_debate(job, r, candidates, latest, targets) if candidates else ([], {})
            if quick:
                if len(common) != 1 or failed or not all(confirmation(v, common[0]) == () for v in latest.values()):
                    return expand()
                ref = common[0]
                stop_reason = (f"快速模式 2/{len(job.targets)} 席参与，仅代表"
                               + "、".join(self.name(k) for k in targets)
                               + f"。两席明确选定 {ref}，其余席位未投票。\n{candidates[ref]}")
                break
            if common:
                best = max(firsts[ref] for ref in common)
                leaders = [ref for ref in common if firsts[ref] == best]
                details = "\n".join(f"{ref}（首选 {firsts[ref]} 票）：{candidates[ref]}" for ref in common)
                if len(leaders) > 1:
                    if len(targets) == 4 and not failed:
                        return debate_tie_flow.adjudicate(
                            self, job, f"T{job.turns}-R{r}", {ref: candidates[ref] for ref in leaders},
                            {ref: firsts[ref] for ref in leaders}, latest, authors, candidates)
                    who = "在场席位" if failed else "全体席位"
                    question = (f"{who}均认可下列稿件：\n{details}\n首选最高票并列：" + "、".join(leaders) +
                                "。尚未选定执行稿。四席完整表决时才能进入自动核验；本次取舍待决定。")
                    if failed:
                        question += "\n尚缺以下席位的投票：" + "、".join(self.name(k) for k in targets if k not in latest)
                    with job.lock:
                        job.opts["tied_ballots"] = leaders
                    return self._needs_user_decision(job, [("system", question)])
                ref = leaders[0]
                draft = candidates[ref]
                if failed:
                    agreed = [k for k in targets if k in latest]
                    missing_keys = [k for k in targets if k not in latest]
                    present = "、".join(self.name(k) for k in agreed)
                    missing = "、".join(self.name(k) for k in missing_keys)
                    question = (f"{present} 共同认可的稿件：\n{details}\n在场表决选中 {ref}。\n"
                                f"尚缺 {missing} 的投票。要接受在场席位的结论，请在原对话单独回复“采纳现有表决稿”；"
                                "要听取缺席席位的意见，请在席位恢复后发起复议。")
                    with job.lock:
                        job.opts["pending_ballot"] = {"ref": ref, "draft": draft, "agreed": agreed,
                                                      "missing": missing_keys}
                    return self._needs_user_decision(job, [("system", question)])
                state, settlement = self._finalize_debate_choices(job, ref, draft, latest, r, rounds, history)
                if state != "done":
                    return state, settlement
                stop_reason = (f"第 {r - 1} 轮反驳后，全体明确同意的稿件：\n{details}\n"
                               f"本次选中 {ref}（首选 {best} 票）。\n{settlement}")
                break
            if len(latest) < 2:
                stop_reason = "能继续辩论的席位不足两家，未取得全体共识。"
                break

        if job.handle.cancelled:
            raise AgentCancelled("已取消")
        if chair not in latest:
            chair = next(k for k in targets if k in latest) if latest else chair
        speeches = [(number, k, self.name(k), text) for k in targets for number, text, _ in history.get(k, [])]
        instructions = (
            f"你是这场辩论的主席，请写综合（不要修改任何文件）。本次停止原因：{stop_reason}\n"
            "若有选中稿，按冻结稿原文和实际票数综合。逐项表决选定的做法覆盖稿中的备选项；"
            "共识只写席位实际通过的条款，主席的个人建议须另行标明。\n分这几节：\n"
            "## 共识：各方都同意的点\n"
            "## 分歧：还没谈拢的点，每点写清各方立场和理由\n"
            "## 立场变化：谁在第几轮改了什么、为什么改\n"
            "## 最强的批评：辩论中最有分量的反对意见\n"
            "## 建议结论：你的结论，并列出可能推翻这个结论的前提。注意“大家一致”不等于“正确”——各方拿到的是同一份描述和同一套假设。\n"
            f"{DECISION_INSTRUCTION}"
        )
        if agenda:
            instructions += ("\n本次只总结相对上场的增量：共识栏用简短具体条目保留仍有效的基线，并区分新增共识；"
                             "分歧栏列出已解决的争点及理由和仍待判断的争点。没有新证据的共识无需重新论证。")
        if sum(min(len(text), 5000) + len(name) + 60 for _, _, name, text in speeches) > 60000:
            record = self._long_debate_record(history)
            prompt = f"原始任务：\n{task}\n\n{record}\n\n{instructions}"
            if agenda:
                prompt = _DebatePrompt(prompt, resume_task, instructions, [], 5000, includes_prior_agenda=True,
                                       resume_full=f"原始任务：\n{resume_task}\n\n{record}\n\n{instructions}")
            title = "主席综合（长会节选）"
        else:
            record = "\n\n".join(f"### 第 {number} 轮 · {name}\n{clip(text, 5000)}" for number, _, name, text in speeches)
            full = f"原始任务：\n{task}\n\n下面是各方在辩论里每一轮的发言：\n\n{record}\n\n{instructions}"
            prompt = _DebatePrompt(full, resume_task, instructions, speeches, 5000, includes_prior_agenda=bool(agenda))
            title = "主席综合"
        summary = self.ask(job, chair, prompt, title, write=False)
        if job.handle.cancelled:
            raise AgentCancelled("已取消")
        if summary is None:
            failed.append(chair)
        elif question := user_decision_question(summary):
            return self._needs_user_decision(job, [(chair, question)])
        if failed:
            names = "、".join(dict.fromkeys(self.name(k) for k in failed))
            return "partial", f"{stop_reason} 有成员失败：{names}"
        return "done", stop_reason

    def _review_prompt(self, task, author, work, work_path):
        work_ref = f"\n（成果全文已保存至：{work_path}，如上方有截断请直接读取该文件）" if work_path else ""
        return (f"原始任务：\n{task}\n\n{self.name(author)} 的成果说明：\n{clip(work) if work_path else work}{work_ref}\n\n"
                "请你作为审查者：检查工作目录里的实际文件和上面的说明，找出错误、遗漏、风险和不清楚的地方，"
                "并提出具体问题。不要修改文件。按严重程度列出，每条给出位置和建议。"
                "最后单独一行写结论，二选一：“结论：通过”（没有任何需要修改的地方）或“结论：需要修改”。"
                f"\n{DECISION_INSTRUCTION}")

    def _review(self, job, *, reviewed=None):
        targets = list(dict.fromkeys(job.targets))
        if not targets:
            return "error", "没有可执行的智能体"
        author = job.opts.get("lead") or targets[0]
        if author not in targets:
            author = targets[0]
        reviewers = [k for k in targets if k != author]
        if not reviewers:
            return "error", "互审模式缺少独立审查者，无法执行审查"
        rounds = configured_rounds(job.opts)
        task = self._task_text(job)

        if reviewed:
            first_round, draft, _, saved_reviews = reviewed
            work = draft["text"]
        else:
            first_round, saved_reviews = 1, None
            work = self.ask(job, author,
                            f"任务：\n{task}\n\n请完成它，并说明你的思路和改动的文件。\n{DECISION_INSTRUCTION}", "初稿")
        if job.handle.cancelled:
            raise AgentCancelled("已取消")
        if work is None:
            return "error", f"作者（{self.name(author)}）初稿失败"

        work_path = self._save_round_doc(job, first_round - 1, author, work)
        question = user_decision_question(work)
        if question:
            return self._needs_user_decision(job, [(author, question)])
        ever_failed: list[str] = []
        if first_round > 1:
            with job.lock:
                recent = next(e["i"] for e in reversed(job.events) if e["kind"] == "user")
                submitted = {(e["agent"], e["title"].partition(" · ")[0]) for e in _history_events(job.events[recent:])
                             if e["kind"] == "output" and e.get("text", "").strip()}
            ever_failed = [k for k in reviewers if any((k, f"第 {r} 轮审查") not in submitted for r in range(1, first_round))]

        for r in range(first_round, rounds + 1):
            if job.handle.cancelled:
                raise AgentCancelled("已取消")
            work_ref = f"\n（成果全文已保存至：{work_path}，如上方有截断请直接读取该文件）" if work_path else ""
            if r == first_round and saved_reviews is not None:
                reviews = saved_reviews
            else:
                review_prompt = self._review_prompt(task, author, work, work_path)
                with job.lock:
                    job.review_context = {"turn": job.turns, "round": r, "prompt": review_prompt}
                reviews = self.parallel(job, [(k, review_prompt, f"第 {r} 轮审查") for k in reviewers], write=False)
            if job.handle.cancelled:
                raise AgentCancelled("已取消")

            failed_reviewers = [k for k in reviewers if reviews.get(k) is None]
            quota_failed = any(job.agent_state.get(k, {}).get("quota_exhausted") for k in failed_reviewers)
            for k in failed_reviewers:
                if k not in ever_failed:
                    ever_failed.append(k)
            if len(failed_reviewers) == len(reviewers) and not quota_failed:
                failed_names = "、".join(self.name(k) for k in failed_reviewers)
                return "partial", f"第 {r} 轮所有审查者均失败（{failed_names}），已停止修订"

            verdicts = {}
            fb_parts = []
            questions = []
            for k in reviewers:
                v = reviews.get(k)
                if v is None:
                    verdicts[k] = "失败"
                    fb_parts.append(f"### {self.name(k)} 的意见\n（失败）")
                else:
                    verdicts[k] = parse_verdict(v)
                    rev_path = self._save_round_doc(job, r, k, v)
                    question = user_decision_question(v)
                    if question:
                        questions.append((k, question))
                    path_note = f"（全文已保存至：{rev_path}，如上方有截断请直接读取该文件）\n" if rev_path else ""
                    fb_parts.append(f"### {self.name(k)} 的意见（结论：{verdicts[k]}）\n{path_note}{clip(v, 6000)}")
            if quota_failed:
                return "partial", f"第 {r} 轮审查因额度耗尽暂停。已保留交稿，可在原卡单独重试。"
            if any(job.agent_state.get(k, {}).get("fragment") for k in failed_reviewers):
                return "partial", f"第 {r} 轮审查有未完成的回复。已保留其他意见，可在原卡单独重试。"
            if questions:
                return self._needs_user_decision(job, questions)
            if ("deepseek" in failed_reviewers and job.agent_state.get("deepseek", {}).get("incomplete_review")
                    and all(v == "通过" for k, v in verdicts.items() if k not in failed_reviewers)):
                return "partial", f"第 {r} 轮 DeepSeek 未交审查稿。已保留其他席位的意见，可在原卡单独重试。"
            fb = "\n\n".join(fb_parts)

            if not failed_reviewers and all(verdicts[k] == "通过" for k in reviewers):
                job.emit("system", "info", "审查者都给出“通过”，提前结束")
                if ever_failed:
                    failed_names = "、".join(self.name(k) for k in ever_failed)
                    return "partial", f"审查者已全部通过，但此前存在失败成员：{failed_names}"
                return "done", "全部完成"

            unconfirmed = [self.name(k) for k in reviewers if verdicts.get(k) == "待确认"]
            if unconfirmed:
                job.emit("system", "info", f"第 {r} 轮审查结论待确认（不计为通过）：{'、'.join(unconfirmed)}")

            revised = self.ask(
                job, author,
                f"原始任务：\n{task}\n\n你之前的成果：\n{clip(work)}{work_ref}\n\n审查意见：\n{fb}\n\n"
                "请逐条回应：同意的就修改，不同意的说明理由；回答审查者的问题。最后列出这轮改了什么。"
                f"\n{DECISION_INSTRUCTION}",
                f"第 {r} 轮修改",
            )
            if job.handle.cancelled:
                raise AgentCancelled("已取消")
            if revised is None:
                if author not in ever_failed:
                    ever_failed.append(author)
                failed_names = "、".join(self.name(k) for k in ever_failed)
                return "partial", f"第 {r} 轮作者修订失败，已停止后续轮次；失败成员：{failed_names}"
            work = revised
            work_path = self._save_round_doc(job, r, author, work)
            question = user_decision_question(work)
            if question:
                return self._needs_user_decision(job, [(author, question)])

        if ever_failed:
            failed_names = "、".join(self.name(k) for k in ever_failed)
            return "partial", f"已达最大审查轮数（{rounds} 轮），最终修订待复审；失败成员：{failed_names}"
        # 最后一版修订没有人再审过，不能算“完成”
        return "partial", f"已达最大审查轮数（{rounds} 轮），最终修订待复审"
