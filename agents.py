"""圆桌席位的本机适配器，包括 Claude Code、Codex、Gemini CLI / Antigravity 和 DeepSeek Harness。

网页对话各自保存席位和模型的原生会话 ID。隔离分工在分配的工作树中另开会话。
Codex 默认走 app-server，也支持 exec。Gemini 使用配置选定的后端。
独立调用未指定会话表时使用 sessions.json。
"""
from __future__ import annotations

import glob
import io
import json
import sys
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import closing
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
ROOT = os.path.dirname(os.path.abspath(__file__))
SESSION_PREFIX = "圆桌"
# 模型名、推理强度只允许这些字符（会被拼进命令行参数和 Codex 的 -c 配置）
SAFE_TOKEN = re.compile(r"[A-Za-z0-9._-]+")


class AgentError(RuntimeError):
    pass


class AgentCancelled(AgentError):
    """用户取消了整场任务。"""


class DeepSeekToolOnlyReply(AgentError):
    """本轮交回了工具标记。阶段结论与用于判定登录、额度和重试的错误消息分开。"""

    def __init__(self, checkpoint=""):
        super().__init__("DeepSeek 本轮仅返回工具标记或核对计划，未提交最终答复。")
        self.checkpoint = checkpoint


class AgentTimeout(AgentError):
    """单个成员这次调用超时；不影响其他成员。"""


class GeminiQuotaExhausted(AgentError):
    """A provider-confirmed quota failure for one Antigravity request."""

    def __init__(self, reset_at=None):
        self.reset_at = reset_at
        estimate = ("预计重置时间为 " + time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(reset_at)) + "（本地时间）。"
                    if reset_at is not None else "Antigravity 未提供预计重置时间。")
        super().__init__("Gemini 个人额度已用尽（HTTP 429）。" + estimate)

    @classmethod
    def from_provider(cls, data, reported_at=None):
        if not re.search(r"\b(?:QUOTA_EXHAUSTED|individual quota reached)\b", data, re.I):
            return None
        if not re.search(r"\b(?:429|RESOURCE_EXHAUSTED)\b", data, re.I):
            return None
        stamp = re.search(r'"quotaResetTimeStamp"\s*:\s*"([^"]{1,48})"', data, re.I)
        if stamp:
            try:
                reset = datetime.fromisoformat(stamp[1].replace("Z", "+00:00"))
                if reset.tzinfo is not None:
                    return cls(reset.timestamp())
            except (ValueError, OverflowError, OSError):
                pass
        delay = re.search(r'(?:Resets in\s+|"(?:quotaResetDelay|retryDelay)"\s*:\s*")'
                          r'(?:(\d+)h)?(?:(\d+)m)?(?:(\d+(?:\.\d+)?)s)?', data, re.I)
        if reported_at is not None and delay and any(delay.groups()):
            seconds = sum(float(n or 0) * unit for n, unit in zip(delay.groups(), (3600, 60, 1)))
            if seconds <= 366 * 86400:
                return cls(reported_at + seconds)
        return cls()


# Claude 的“读任意文件”工具（tools/docreader_mcp.py，只读）
FILES_SERVER = "roundtable_files"
FILES_TOOL = f"mcp__{FILES_SERVER}__read_any_file"
FILES_HINT = (f"读不了的文件（Word / Excel / PowerPoint、旧版 .doc/.xls/.ppt、视频、音频、zip 压缩包、其他二进制文件），"
              f"用 {FILES_TOOL} 工具读取（只读，不会修改文件）；读 ZIP 时先列出成员，再用同一工具的 member 参数读取包内文档。文本、图片、PDF 也可以照常用 Read。")

# 错误消息里“给人看的一句话”和“原始输出”之间的分隔；页面按它把原始输出折叠起来
RAW_MARK = "\n\n【原始输出】\n"

# 登录 / 认证失效：认出来就换成一句怎么重新登录的提示
_AUTH_PATTERNS = {
    "claude": re.compile(r"authentication_failed|authentication_error|Failed to authenticate|"
                         r"OAuth (?:token|session)[^\n]{0,30}(?:revoked|expired|could not be refreshed)|"
                         r"\"api_error_status\"\s*:\s*401|Invalid API key|Please run /login|run `?claude`? .*?/login|"
                         r"not logged in|Please log in again", re.I),
    "codex": re.compile(r"401 Unauthorized|\bunauthorized\b|refresh[_ ]token[^\n]{0,60}(?:expired|invalid|revoked|reused)|"
                        r"token_expired|invalid_grant|not logged in|Please (?:log|sign) in|login required|"
                        r"your (?:access|auth(?:entication)?) token[^\n]{0,40}(?:expired|invalid)", re.I),
    "antigravity": re.compile(r"UNAUTHENTICATED|\"code\"\s*:\s*401|status(?:Code)?\W{1,3}401\b|not (?:signed|logged) in|"
                              r"sign in again|re-?authenticat|invalid authentication credentials", re.I),
    "deepseek": re.compile(r"MISSING_CREDENTIAL|no API key for provider|DEEPSEEK_API_KEY|\b401\b|Unauthorized|"
                           r"invalid[_ ]api[_ ]key|Authentication Fails|authentication_error", re.I),
    "gemini": re.compile(r"authentication page|Please set an Auth method|GEMINI_API_KEY|UNAUTHENTICATED|"
                         r"\b401\b|invalid authentication credentials|login required|re-?authenticat", re.I),
}
AUTH_HINTS = {
    "claude": "Claude 登录已失效（登录令牌被撤销或过期）。点右上角 Claude 旁边的「登录」重新登录"
              "（或在终端运行 claude 输入 /login），然后再发一次。",
    "codex": "Codex 登录已失效。点右上角 Codex 旁边的「登录」重新登录（或在终端运行 codex login），然后再发一次。",
    "antigravity": "Gemini（Antigravity）登录已失效。点右上角 Gemini 旁边的「登录」打开 Antigravity，重新登录 Google 账号，然后再发一次。",
    "deepseek": "DeepSeek 没有可用的登录：命令行方式只认 API Key（环境变量 DEEPSEEK_API_KEY），或者在设置里允许圆桌沿用"
                "DeepSeek Harness 桌面版的登录。点右上角 DeepSeek 旁边的「登录」查看说明。",
    "gemini": "Gemini CLI 还没登录（或登录过期了）。点右上角 Gemini 旁边的「登录」，在浏览器里用你的 Google 账号登录，"
              "登录好后再发一次（也可以自己设置环境变量 GEMINI_API_KEY）。",
}


class AuthState:
    """各家的登录是否失效（给右上角的“需要登录”提示用）。只在内存里，重启后由启动时的检查重新得出。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.data: dict[str, dict] = {}

    def mark(self, key, msg):
        with self.lock:
            self.data[key] = {"bad": True, "msg": msg, "at": time.time()}

    def clear(self, key):
        with self.lock:
            self.data.pop(key, None)

    def get(self, key):
        with self.lock:
            v = self.data.get(key)
            return dict(v) if v else None


AUTH = AuthState()


def _claude_api_error(raw):
    """从 Claude 的 stream-json 输出里找出接口报的那句错误（比如额度用完、过载）。"""
    found = None
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
        if ev.get("type") == "assistant" and (ev.get("error") or ev.get("is_api_error_message") or msg.get("is_api_error_message")):
            texts = [c.get("text") for c in msg.get("content") or [] if c.get("type") == "text" and c.get("text")]
            if texts:
                found = texts[-1]
        elif ev.get("type") == "result" and ev.get("is_error") and isinstance(ev.get("result"), str):
            found = ev["result"]
    return found


def explain_error(agent_key, text):
    """把看不懂的报错换成一句话 + 折叠的原始输出；认不出来就返回 None（保持原样）。"""
    if not text or text.startswith(tuple(AUTH_HINTS.values())):
        return None
    raw = text.split(RAW_MARK, 1)[1] if RAW_MARK in text else text
    head = text.split(RAW_MARK, 1)[0]
    pat = _AUTH_PATTERNS.get(agent_key)
    if pat and pat.search(text):
        return AgentError(AUTH_HINTS[agent_key] + RAW_MARK + raw[-4000:])
    if agent_key == "claude":
        msg = _claude_api_error(raw)
        if msg:
            return AgentError(f"Claude 出错：{msg.strip()[:500]}（{head.strip()}）" + RAW_MARK + raw[-4000:])
    return None


class RpcError(AgentError):
    """codex app-server 返回的 JSON-RPC 错误，保留结构化的 code / message。"""

    def __init__(self, text, code=None, message=""):
        super().__init__(text)
        self.rpc_code = code
        self.rpc_message = message or ""


def _kill_tree(p, timeout=10):
    """结束进程及其子进程（不持有任何锁时调用）。"""
    try:
        if p.poll() is not None:
            return
    except Exception:
        pass
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)],
                           capture_output=True, creationflags=CREATE_NO_WINDOW, timeout=timeout)
        else:
            p.kill()
    except Exception:
        pass
    try:
        if p.poll() is None:
            p.kill()
    except Exception:
        pass


def _reap(p, timeout=5):
    """回收已结束的进程，关闭管道；成功时返回已完整排空的 stdout。"""
    try:
        out, _ = p.communicate(timeout=timeout)
        return out
    except Exception:
        try:
            p.kill()
        except Exception:
            pass


@dataclass
class RunHandle:
    """用来在任务被取消时杀掉子进程。"""
    procs: list = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)
    cancelled: bool = False
    cancelled_at: float | None = None

    def add(self, p):
        """登记子进程；如果已经取消，立刻结束它并抛 AgentCancelled（调用方负责回收）。"""
        with self.lock:
            if not self.cancelled:
                self.procs.append(p)
                return
        _kill_tree(p)
        raise AgentCancelled("已取消")

    def remove(self, p):
        with self.lock:
            if p in self.procs:
                self.procs.remove(p)

    def cancel(self):
        # 锁内只做标记和取列表；taskkill 在锁外做，避免卡住其他线程的 add/remove
        with self.lock:
            if not self.cancelled:
                self.cancelled_at = time.time()
            self.cancelled = True
            procs = list(self.procs)
        for p in procs:
            _kill_tree(p)


class SessionStore:
    """agent|model -> 会话 ID，存在 sessions.json。"""

    def __init__(self, path=os.path.join(ROOT, "sessions.json")):
        self.path = path
        self.lock = threading.Lock()
        self.key_locks: dict[str, threading.Lock] = {}
        try:
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)
        except Exception:
            self.data = {}

    def _save(self):
        tmp = f"{self.path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.data, f, ensure_ascii=False, indent=2)
        _replace(tmp, self.path)

    def get(self, key):
        with self.lock:
            return (self.data.get(key) or {}).get("id")

    def name(self, key):
        with self.lock:
            return (self.data.get(key) or {}).get("name")

    def set(self, key, sid, name):
        with self.lock:
            self.data[key] = {"id": sid, "name": name, "updated": time.time()}
            self._save()

    def drop(self, prefix):
        with self.lock:
            for k in [k for k in self.data if k == prefix or k.startswith(prefix + "|")]:
                del self.data[k]
            self._save()

    def all(self):
        with self.lock:
            return dict(self.data)

    def key_lock(self, key):
        # 同一个会话不能同时跑两条消息，按会话串行
        with self.lock:
            return self.key_locks.setdefault(key, threading.Lock())


def _replace(tmp, path, tries=10):
    """原子替换；Windows 上目标偶尔被占用（拒绝访问），重试几次，仍失败就抛出（保留 tmp 便于恢复）。"""
    for i in range(tries):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.05 * (i + 1))


SESSIONS = SessionStore()
_LOCAL = threading.local()


def _store():
    """当前线程这次调用用的会话表（Agent.ask 里设置）。"""
    return getattr(_LOCAL, "store", None) or SESSIONS


class UsageStore:
    """各家账号额度的最近一次读数，存在 data/usage.json（重启后还能显示上次的值）。"""

    def __init__(self, path=os.path.join(ROOT, "data", "usage.json")):
        self.path = path
        self.lock = threading.Lock()
        try:
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)
        except Exception:
            self.data = {}

    def get(self, key):
        with self.lock:
            return self.data.get(key)

    def set(self, key, value):
        with self.lock:
            self.data[key] = dict(value, at=time.time())
            tmp = f"{self.path}.{os.getpid()}.{threading.get_ident()}.tmp"
            try:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(self.data, f, ensure_ascii=False)
                _replace(tmp, self.path)
            except OSError:
                # 额度只是展示用，写不进去不影响任务；清掉残留的临时文件
                try:
                    os.remove(tmp)
                except OSError:
                    pass


USAGE = UsageStore()


def _stats():
    """当前线程这次调用的上下文 / 缓存统计（写进网页对话里）。"""
    s = getattr(_LOCAL, "stats", None)
    return s if s is not None else {}


def pct(a, b):
    return round(100.0 * a / b, 1) if b else None


# 开场说明的开头（orchestrator.PREAMBLE），读旧会话时去掉它；改名前（“三方会谈”）的旧会话也要认得
PREAMBLE_HEADS = ("你是“圆桌”中的一员", "你是“三方会谈”中的一员")
PREAMBLE_HEAD = PREAMBLE_HEADS[0]


def _set_state(state, note=""):
    """报告这一家的进度（排队中 / 启动中 / 运行中），由编排器显示在每家的状态条上。"""
    cb = getattr(_LOCAL, "state_cb", None)
    if cb:
        try:
            cb(state, note)
        except Exception:
            pass


def _notice(text):
    """给用户的一句说明（比如对话被桌面版占用、已改用分叉），在回答前面单独显示，不混进回答正文。"""
    lst = getattr(_LOCAL, "notices", None)
    if lst is not None:
        lst.append(text)


# 冷启动失败（进程没起来）可以安全地重试一次：这时智能体还没开始干活
_TRANSIENT_START = re.compile(r"启动[^\n]{0,40}失败|没有响应 initialize|failed to start", re.I)


_OPENING = ContextVar("roundtable_opening", default=("", None))


def _opening(prompt, prefix=""):
    """真正新建会话时发送完整指令，并保留开场说明和适配器的接续记录。"""
    preamble, fresh_prompt = _OPENING.get()
    body = prefix + (prompt if fresh_prompt is None else fresh_prompt)
    return f"{preamble}\n\n{body}" if preamble else body


def session_title(model, label=""):
    """会话显示名：圆桌-模型｜对话标题（没起标题时用第一条指令的开头）。"""
    name = f"{SESSION_PREFIX}-{model or '默认'}"
    return f"{name}｜{label}" if label else name


def _read_roots(workspace, cwd):
    paths = [workspace, cwd, *_extra_dirs(), *(getattr(_LOCAL, "read_paths", None) or [])]
    return list(dict.fromkeys(os.path.realpath(p) for p in paths if p))


def _credential_deny_rules():
    from tools.docreader_mcp import CREDENTIAL_PATHS
    home = Path.home().resolve().as_posix()
    if re.match(r"^[A-Za-z]:/", home):
        home = home[0].lower() + home[2:]
    prefix = "//" + home.strip("/")
    return [f"{tool}({prefix}/{pattern})" for tool in ("Read", "Glob", "Grep") for pattern in CREDENTIAL_PATHS]


def _claude_scope_settings(tree=None, scoped_files=False):
    script = Path(ROOT, "tools", "docreader_mcp.py").as_posix()
    args = [Path(sys.executable).as_posix(), script, "--claude-hook"]
    if tree:
        args.append(Path(tree).as_posix())
    elif scoped_files:
        args.append("--write-scoped-files")
    # 只读时钩子同时检查命令工具：只放行单条只读 git 命令（见 docreader_mcp.check_git_command）
    matcher = "Edit|Write|NotebookEdit" if tree or scoped_files else "Read|Grep|Glob|Bash|PowerShell"
    command = " ".join(shlex.quote(arg) for arg in args)
    return json.dumps({"hooks": {"PreToolUse": [{"matcher": matcher, "hooks": [
        {"type": "command", "command": command}]}]}}, ensure_ascii=False)


def _readonly_read_rules(roots):
    rules = []
    for root in roots:
        path = Path(root).resolve().as_posix()
        if re.match(r"^[A-Za-z]:/", path):
            path = path[0].lower() + path[2:]
        pattern = "//" + path.strip("/") + ("/**" if os.path.isdir(root) else "")
        rules.extend(f"{tool}({pattern})" for tool in ("Read", "Glob", "Grep"))
    return rules


# 只读时放行的命令：只有 git，具体子命令和选项由钩子逐条核对
READONLY_GIT_RULES = ["Bash(git:*)", "PowerShell(git:*)"]


def _readonly_env(provider):
    """Keep this CLI's authentication while dropping unrelated well-known credentials."""
    allowed = {"claude": ("CLAUDE_", "ANTHROPIC_"), "gemini": ("GEMINI_", "GOOGLE_"),
               "deepseek": ("DEEPSEEK_", "DSH_")}[provider]
    return {key: value for key, value in os.environ.items() if key.upper().startswith(allowed) or
            not re.search(r"(?:API_KEY|ACCESS_KEY(?:_ID)?|SECRET(?:_KEY)?|PASSWORD|TOKEN|CREDENTIALS?)$", key, re.I)}


def _readonly_git_env():
    """只读 Claude 的环境：它跑的 git 不拿索引锁、不调 fsmonitor 等外部程序、不弹登录框、不用分页器。"""
    env = {k: v for k, v in _readonly_env("claude").items() if not k.upper().startswith("GIT_")}
    env.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "PAGER": "cat",
                "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_NO_LAZY_FETCH": "1",
                "GIT_ALLOW_PROTOCOL": ""})
    pairs = [("core.fsmonitor", "false"), ("core.pager", "cat"), ("core.hooksPath", os.devnull)]
    env["GIT_CONFIG_COUNT"] = str(len(pairs))
    for i, (k, v) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = k, v
    return env


def _worktree():
    return getattr(_LOCAL, "worktree", None)


def _extra_dirs():
    """当前线程这次调用要额外放行的目录（Agent.ask 里设置）。"""
    return getattr(_LOCAL, "extra_dirs", None) or []


class ConversationSessions:
    """一个网页对话自己的会话表：agent|model -> 会话 ID，存在对话记录里。"""

    def __init__(self, data: dict, save, label=""):
        self.data = data          # 直接引用对话里的 dict
        self._save = save
        self.label = label
        self.lock = threading.Lock()
        self.key_locks: dict[str, threading.Lock] = {}

    def get(self, key):
        with self.lock:
            return (self.data.get(key) or {}).get("id")

    def name(self, key):
        with self.lock:
            return (self.data.get(key) or {}).get("name")

    def set(self, key, sid, name):
        with self.lock:
            self.data[key] = {"id": sid, "name": name, "updated": time.time()}
        self._save()

    def rename_if_current(self, key, sid, name):
        with self.lock:
            entry = self.data.get(key)
            if not entry or entry.get("id") != sid:
                return False
            entry["name"] = name
        self._save()
        return True

    def key_lock(self, key):
        with self.lock:
            return self.key_locks.setdefault(key, threading.Lock())

    def snapshot(self):
        """在自己的锁内复制一份会话表（给网页显示用）。"""
        with self.lock:
            return {k: dict(v) if isinstance(v, dict) else v for k, v in self.data.items()}


def _run(cmd, prompt: str, cwd, timeout: int | None, handle: RunHandle | None, env=None, *, timeout_stdout=None):
    """返回 (stdout, stderr)；退出码非 0 时抛错。
    取消 -> AgentCancelled；本次超时 -> AgentTimeout（只结束本进程，不取消整场任务）。"""
    if handle and handle.cancelled:
        raise AgentCancelled("已取消")
    try:
        p = subprocess.Popen(
            cmd, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, creationflags=CREATE_NO_WINDOW,
        )
    except OSError as e:
        raise AgentError(f"启动失败：{e}")
    if handle:
        try:
            handle.add(p)  # 先登记再继续：取消发生在启动后、登记前也不会漏掉
        except AgentCancelled:
            _reap(p)
            raise
    _set_state("running")
    try:
        try:
            out, err = p.communicate(input=prompt.encode("utf-8"), timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(p)
            recovered = _reap(p)
            if handle and handle.cancelled:
                raise AgentCancelled("已取消")
            if timeout_stdout is not None and recovered and p.returncode is not None:
                timeout_stdout(recovered)
            raise AgentTimeout(f"超时（{timeout} 秒）")
        except OSError as e:
            _kill_tree(p)
            _reap(p)
            if handle and handle.cancelled:
                raise AgentCancelled("已取消")
            raise AgentError(f"与子进程通信失败：{e}")
    finally:
        if handle:
            handle.remove(p)
    if handle and handle.cancelled:
        raise AgentCancelled("已取消")
    out_s = out.decode("utf-8", errors="replace").strip()
    err_s = err.decode("utf-8", errors="replace").strip()
    if p.returncode != 0:
        raise AgentError(f"退出码 {p.returncode}{RAW_MARK}{(err_s or out_s)[-3000:]}")
    return out_s, err_s


CLAUDE_MAX_FACTOR = 2   # Claude 一直有输出时最多等单次超时的几倍


def _run_stream(cmd, prompt: str, cwd, timeout: int | None, handle: RunHandle | None, env=None, *, max_factor=CLAUDE_MAX_FACTOR):
    """设置时限时，连续 timeout 秒没有新输出、或总时长到 timeout × max_factor 才结束进程。
    超时抛 AgentTimeout，异常的 partial_stdout 带着已经收到的输出，调用方可以从里面取已写出的内容。"""
    if handle and handle.cancelled:
        raise AgentCancelled("已取消")
    try:
        p = subprocess.Popen(
            cmd, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, creationflags=CREATE_NO_WINDOW,
        )
    except OSError as e:
        raise AgentError(f"启动失败：{e}")
    if handle:
        try:
            handle.add(p)
        except AgentCancelled:
            _reap(p)
            raise
    _set_state("running")
    lines, errs, last = [], [], [time.time()]

    def pump_out():
        try:
            for raw in iter(p.stdout.readline, b""):
                lines.append(raw)
                last[0] = time.time()
        except (OSError, ValueError):
            pass

    def pump_err():
        try:
            errs.append(p.stderr.read())
        except (OSError, ValueError):
            pass

    def feed():
        try:
            p.stdin.write(prompt.encode("utf-8"))
            p.stdin.close()
        except (OSError, ValueError):
            pass

    threads = [threading.Thread(target=f, daemon=True) for f in (pump_out, pump_err, feed)]
    for t in threads:
        t.start()
    hard = time.time() + timeout * max_factor if timeout is not None else None
    why = None
    try:
        while p.poll() is None:
            now = time.time()
            if hard is not None and now >= hard:
                why = f"已运行 {int(timeout * max_factor // 60)} 分钟（单次超时的 {max_factor} 倍）仍没结束"
            elif timeout is not None and now >= last[0] + timeout:
                why = f"连续 {max(1, int(timeout // 60))} 分钟没有新输出"
            if why:
                _kill_tree(p)
                break
            try:
                p.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
        for t in threads:
            t.join(timeout=10)
    finally:
        if handle:
            handle.remove(p)
    if handle and handle.cancelled:
        raise AgentCancelled("已取消")
    out_s = b"".join(lines).decode("utf-8", errors="replace").strip()
    err_s = b"".join(errs).decode("utf-8", errors="replace").strip()
    if why:
        e = AgentTimeout(f"超时（{why}）")
        e.partial_stdout = out_s
        e.reason = why
        raise e
    if p.returncode != 0:
        raise AgentError(f"退出码 {p.returncode}{RAW_MARK}{(err_s or out_s)[-3000:]}")
    return out_s, err_s


class _JsonRpc:
    """codex app-server 的最小 JSON-RPC 客户端（每行一个 JSON）。"""

    def __init__(self, cmd, cwd, handle):
        import queue
        if handle and handle.cancelled:
            raise AgentCancelled("已取消")
        try:
            self.p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW)
        except OSError as e:
            raise AgentError(f"启动 Codex app-server 失败：{e}")
        self.handle = handle
        if handle:
            try:
                handle.add(self.p)  # 先登记再继续
            except AgentCancelled:
                _reap(self.p)
                raise
        _set_state("running")
        self.q = queue.Queue()
        self.pending = []  # 等待 response 时顺带收到的通知
        self.next_id = 0
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        try:
            for line in self.p.stdout:
                line = line.strip()
                if not line:
                    continue
                try:
                    self.q.put(json.loads(line.decode("utf-8", errors="replace")))
                except json.JSONDecodeError:
                    continue
        except (OSError, ValueError):
            pass
        self.q.put(None)

    def _send(self, obj):
        try:
            self.p.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
            self.p.stdin.flush()
        except (OSError, ValueError) as e:
            if self.handle and self.handle.cancelled:
                raise AgentCancelled("已取消")
            raise AgentError(f"Codex app-server 连接中断：{e}")

    def notify(self, method, params=None):
        self._send({"method": method, **({"params": params} if params is not None else {})})

    def _get(self, deadline):
        import queue
        while True:
            if self.handle and self.handle.cancelled:
                raise AgentCancelled("已取消")
            wait = 1.0
            if deadline is not None:
                left = deadline - time.time()
                if left <= 0:
                    raise AgentTimeout("等待 Codex 超时")
                wait = min(left, wait)
            try:
                msg = self.q.get(timeout=wait)
            except queue.Empty:
                continue
            if msg is None:
                if self.handle and self.handle.cancelled:
                    raise AgentCancelled("已取消")
                raise AgentError("Codex app-server 意外退出")
            if "method" in msg and "id" in msg:
                # 服务端发来的请求（审批等）：approvalPolicy=never 时不该出现，一律拒绝
                self._send({"id": msg["id"], "error": {"code": -32601, "message": "not supported by 圆桌"}})
                continue
            return msg

    def request(self, method, params, timeout):
        self.next_id += 1
        rid = self.next_id
        self._send({"id": rid, "method": method, "params": params})
        deadline = time.time() + timeout
        while True:
            msg = self._get(deadline)
            if msg.get("id") == rid and "method" not in msg:
                if "error" in msg:
                    err = msg["error"] if isinstance(msg["error"], dict) else {"message": str(msg["error"])}
                    raise RpcError(f"{method} 失败：{json.dumps(err, ensure_ascii=False)[:1000]}",
                                   code=err.get("code"), message=str(err.get("message") or ""))
                return msg.get("result") or {}
            self.pending.append(msg)

    def next_notification(self, deadline):
        if self.pending:
            return self.pending.pop(0)
        return self._get(deadline)

    def close(self, *, force=False):
        if force:
            # 先按仍存活的父进程结束进程树。先发 EOF 可能使父进程退出，留下子进程。
            _kill_tree(self.p)
        try:
            self.p.stdin.close()
        except Exception:
            pass
        try:
            self.p.wait(timeout=5)
        except Exception:
            _kill_tree(self.p)
            try:
                self.p.wait(timeout=5)
            except Exception:
                pass
        if self.handle:
            self.handle.remove(self.p)


def running_processes() -> list[str]:
    """当前所有进程的完整路径（小写）。用 Windows API，不调模型，几十毫秒。"""
    if os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes
    psapi, k32 = ctypes.WinDLL("psapi"), ctypes.WinDLL("kernel32")
    arr = (wintypes.DWORD * 8192)()
    needed = wintypes.DWORD()
    if not psapi.EnumProcesses(ctypes.byref(arr), ctypes.sizeof(arr), ctypes.byref(needed)):
        return []
    paths = []
    buf = ctypes.create_unicode_buffer(1024)
    for pid in arr[:needed.value // ctypes.sizeof(wintypes.DWORD)]:
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            continue
        size = wintypes.DWORD(len(buf))
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            paths.append(buf.value.lower())
        k32.CloseHandle(h)
    return paths


def window_process_paths() -> set[str]:
    """拥有顶层窗口（包括隐藏到托盘的）的进程的完整路径（小写）。

    用来区分“桌面版开着”和“圆桌自己在后台起的命令行进程”：后者（比如以 Node 方式运行的
    DeepSeek Harness.exe）没有任何窗口，桌面版的主进程哪怕缩到托盘也有窗口。"""
    if os.name != "nt":
        return set()
    import ctypes
    from ctypes import wintypes
    u32, k32 = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    pids = set()
    proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, _):
        pid = wintypes.DWORD()
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        pids.add(pid.value)
        return True
    u32.EnumWindows(proto(cb), 0)
    paths = set()
    buf = ctypes.create_unicode_buffer(1024)
    for pid in pids:
        h = k32.OpenProcess(0x1000, False, pid)
        if not h:
            continue
        size = wintypes.DWORD(len(buf))
        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            paths.add(buf.value.lower())
        k32.CloseHandle(h)
    return paths


def pid_alive(pid) -> bool:
    if os.name != "nt" or not pid:
        return False
    import ctypes
    k32 = ctypes.WinDLL("kernel32")
    h = k32.OpenProcess(0x1000, False, int(pid))
    if not h:
        return False
    code = ctypes.c_ulong()
    ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
    k32.CloseHandle(h)
    return bool(ok) and code.value == 259  # STILL_ACTIVE


def check_model(model: str):
    """模型值形如 “名称” 或 “名称@强度”，每段只允许字母、数字和 .-_。"""
    if not model:
        return  # 空值 = 用各家 CLI 自己的默认模型
    parts = model.split("@")
    if len(parts) > 2 or not all(SAFE_TOKEN.fullmatch(x) for x in parts):
        raise AgentError(f"模型名不合法：{model!r}")


class Agent:
    """所有编程智能体共用的适配器接口。网页、编排器只通过这几个动作和各家打交道，
    以后加一家（比如 Qwen、Kimi）只要写一个子类、登记进 ADAPTERS：

      检测   detect()        装了没有、桌面应用开着没有、登录状况（子类实现 find / running / check_login）
      启动   ask()           发一条指令并等回答（子类实现 _ask）；每次起一个新进程，答完退出
      状态   on_state 回调    排队中 / 启动中 / 运行中；完成、失败、超时等由编排器记录
      取消   RunHandle.cancel 结束这家的子进程；CANCEL = "abandon" 的（Gemini）没法结束，只能放弃、忽略结果
      续接   session_id()    这个对话里这家这个模型对应的会话 ID，下次提问在它上面接着聊

    其他可选：precheck（发前检查）、start_login（打开登录）、usage（额度 / 余额）、rename（会话改名）、
    project_dir（项目文件夹）。设置页能改的项由 MODEL_FIELD（默认模型存在哪个字段）和 SETTINGS（额外的开关）声明。"""
    key = ""
    label = ""
    short = ""            # 界面上的短名字
    color = "#888"
    MODEL_FIELD = "model"  # 默认模型存在 config 的哪个字段
    SETTINGS: dict = {}    # 设置页上这家额外的开关：字段名 -> 说明（都是布尔值）
    CANCEL = "kill"        # 取消方式：kill = 结束进程；abandon = 结束不了，只能放弃并忽略结果
    INSTALLABLE = True     # 设置页能不能一键安装（走 setup_gui.ps1）；插件接入的是 False，按 note() 的说明自己装
    PLUGIN = ""            # 从 plugins 文件夹加载的：来源文件名（内置的为空）

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.app_config = {}  # build_agents 绑定正在使用的配置；界面切换语言时原地更新

    def find(self) -> str | None:
        raise NotImplementedError

    def models(self) -> list[str]:
        return []

    def default_model(self) -> str:
        return self.cfg.get("model") or (self.models() or [""])[0]

    def detect(self, procs=None) -> dict:
        """检测：装了没有、桌面应用开着没有、登录状况（最近一次查到的）。"""
        exe = self.find()
        running, why = self.running(procs if procs is not None else running_processes())
        return {"installed": bool(exe), "path": exe or "", "note": self.note(exe),
                "running": running, "running_note": why, "auth": AUTH.get(self.key)}

    def session_id(self, sessions, model=None):
        """续接：这个对话里这家这个模型对应的会话 ID（还没聊过返回 None）。"""
        return (sessions or SESSIONS).get(self.session_key(model or self.default_model()))

    def status(self, procs=None) -> dict:
        d = self.detect(procs)
        return {"key": self.key, "label": self.label, "short": self.short or self.label, "color": self.color,
                "available": d["installed"], "path": d["path"], "note": d["note"],
                "running": d["running"], "running_note": d["running_note"],
                "models": self.models(), "default_model": self.default_model(),
                "auth": d["auth"], "cancel": self.CANCEL, "plugin": self.PLUGIN,
                "connection": self.connection_kind(), "backend": getattr(self, "backend", ""),
                "project_name": self.project_name() if self.PROJECT_NAME and not self.PLUGIN else None}

    def connection_kind(self):
        return ""

    # ---------- 登录状态 ----------
    def check_login(self, timeout=30):
        """主动查一次登录状态：True 已登录 / False 未登录 / None 查不了（这家没有查询办法或查询失败）。"""
        return None

    def login_command(self):
        """登录命令（在后台跑，不弹命令行窗口，登录页在浏览器里打开）；返回 None 表示这家没有。"""
        return None

    LOGIN_INPUT = b""        # 登录命令需要的键盘输入（比如 Gemini CLI 问“要不要打开浏览器 [Y/n]”）
    _login_procs: dict = {}  # 家 -> 正在后台跑的登录进程

    def start_login(self):
        """打开这家的登录：在后台跑登录命令，浏览器里会打开登录页。上一次没登完的会先结束掉（可以随时重新点）。"""
        cmd = self.login_command()
        if not cmd:
            raise AgentError(f"{self.label} 没有可以自动打开的登录方式")
        old = Agent._login_procs.get(self.key)
        if old is not None and old.poll() is None:
            _kill_tree(old)
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             cwd=self.project_dir(ROOT), creationflags=CREATE_NO_WINDOW,
                             env=dict(os.environ, **self.login_env()))
        try:
            if self.LOGIN_INPUT:
                p.stdin.write(self.LOGIN_INPUT)
            p.stdin.close()
        except OSError:
            pass
        Agent._login_procs[self.key] = p
        return "已在浏览器里打开登录页，按提示用你自己的账号登录；登录好后这里会自动发现"

    def login_env(self):
        return {}

    # ---------- 退出登录 / 安装（设置页“账号与安装”用） ----------
    LOGOUT_IN_APP = False    # 没有退出登录的命令，但可以打开它的应用、在里面退出
    INSTALL_KEY = None       # install.ps1 -Agents 里的名字（默认就是 key）

    def logout_command(self):
        """退出登录的命令（后台跑，不弹窗口）；返回 None 表示没有。"""
        return None

    def logout_kind(self):
        """退出登录的方式："cli"（后台命令）、"app"（打开应用在里面退出）、None（不支持）。"""
        if self.find() and self.logout_command():
            return "cli"
        return "app" if self.LOGOUT_IN_APP else None

    def logout(self):
        """退出这家的登录，返回给用户看的说明。"""
        cmd = self.find() and self.logout_command()
        if cmd:
            old = Agent._login_procs.pop(self.key, None)
            if old is not None and old.poll() is None:
                _kill_tree(old)
            try:
                r = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
                                   creationflags=CREATE_NO_WINDOW, cwd=tempfile.gettempdir())
            except subprocess.TimeoutExpired:
                raise AgentError("退出登录超时了，请稍后再试")
            if r.returncode != 0:
                tail = (r.stderr or r.stdout or b"").decode("utf-8", "replace").strip()[-300:]
                raise AgentError(f"退出登录失败：{tail or r.returncode}")
            AUTH.mark(self.key, "已退出登录，点【登录】重新登录")
            return "已退出登录 / Signed out"
        if self.LOGOUT_IN_APP:
            self.start_login()
            return f"已打开 {self.label}，请在它的设置里退出账号 / Sign out inside the app"
        raise AgentError(f"{self.label} 没有可以自动退出登录的办法")

    def install_key(self):
        return self.INSTALL_KEY or self.key

    def login_state(self):
        """后台登录进程的情况：{"running": 还在等你在浏览器里登录, "code": 结束时的退出码}；没有登录进程返回 None。"""
        p = Agent._login_procs.get(self.key)
        if p is None:
            return None
        code = p.poll()
        return {"running": code is None, "code": code}

    def refresh_login(self, timeout=30):
        """查一次并更新登录状态记录，返回 check_login 的结果。"""
        ok = self.check_login(timeout)
        if ok is True:
            AUTH.clear(self.key)
        elif ok is False:
            AUTH.mark(self.key, AUTH_HINTS.get(self.key, "登录已失效"))
        return ok

    def running(self, procs) -> tuple[bool, str]:
        """对应的桌面应用有没有在后台开着。"""
        return True, ""

    def note(self, exe):
        return "" if exe else "未找到"

    # 默认项目文件夹名（放在圆桌文件夹里）和在各家应用里的项目名
    PROJECT_FOLDER = None
    PROJECT_NAME = None
    # 改名前（“三方会谈”时期）的文件夹名和项目名：老用户已有的旧文件夹继续用，各家应用里的历史会话不断开
    LEGACY_PROJECT_FOLDER = None
    LEGACY_PROJECT_NAME = None

    def _legacy_in_use(self):
        """没手动指定文件夹、新文件夹还没有、旧文件夹已经在：沿用旧的。"""
        if self.cfg.get("project_dir") or not self.PROJECT_FOLDER or not self.LEGACY_PROJECT_FOLDER:
            return False
        return (not os.path.isdir(os.path.join(ROOT, self.PROJECT_FOLDER))
                and os.path.isdir(os.path.join(ROOT, self.LEGACY_PROJECT_FOLDER)))

    def project_path(self):
        """会话归属的路径。查询或翻译显示名时不创建目录。"""
        folder = self.LEGACY_PROJECT_FOLDER if self._legacy_in_use() else self.PROJECT_FOLDER
        return self.cfg.get("project_dir") or (os.path.join(ROOT, folder) if folder else None)

    def project_dir(self, workspace):
        """智能体自己的项目文件夹（会话挂在这里）。

        config 里写了 project_dir 就用它；没写就用圆桌文件夹里的默认文件夹（圆桌claude 等）——
        老用户已经有改名前的旧文件夹（三方会谈claude 等）、又还没有新文件夹时，继续用旧的。
        文件夹不存在时自动建。建不了才退回共享工作区。"""
        d = self.project_path()
        if d:
            try:
                os.makedirs(d, exist_ok=True)
                return d
            except OSError:
                pass
        return workspace

    def execution_dir(self, workspace):
        return _worktree() or self.project_dir(workspace)

    def default_project_names(self):
        """圆桌曾为此成员生成的标题。外部客户端里手工起的其他名称必须沿用。"""
        if self.PLUGIN or not self.PROJECT_NAME:
            return ()
        return (f"圆桌 – {self.short}", f"Roundtable – {self.short}", self.PROJECT_NAME, self.LEGACY_PROJECT_NAME)

    def project_name(self):
        if self.cfg.get("project_name"):
            return self.cfg["project_name"]
        names = self.default_project_names()
        if names:
            return names[1] if self.app_config.get("language") == "en" else names[0]
        return self.PROJECT_NAME or os.path.basename(self.project_dir(ROOT).rstrip("\\/"))

    def session_name(self, model):
        return session_title(model, getattr(_store(), "label", ""))

    def rename(self, sid, name) -> bool:
        """把已有会话改名。True = 已经改好；False = 这家没有单独改名的办法，下次发消息时随消息改名。"""
        return False

    def session_key(self, model):
        return f"{self.key}|{model or 'default'}"

    def usage(self):
        return {"ok": False, "note": "无法获取"}

    def precheck(self):
        """发任务前的快速检查；返回给用户看的一句话表示现在用不了（比如应用没开），None 表示可以。"""
        return None

    # 额度用完的报错（各家措辞不同）；按量付费的余额不足不算（等不回来）
    QUOTA_RE = re.compile(r"usage limit|rate[ _-]?limit|limit (?:reached|exceeded)|quota|too many requests|\b429\b|"
                          r"额度(?:已)?用(?:完|尽)|超出.{0,6}限额|out of (?:credits|messages)|resets? (?:at|in)", re.I)
    QUOTA_NOT = re.compile(r"insufficient (?:balance|funds)|余额不足|balance", re.I)

    def quota_reset(self, text, now=None, max_wait=6 * 3600):
        """这个报错是不是“额度用完”，是的话返回额度恢复的时间（Unix 秒）；不是、或者等太久、或者不知道什么时候恢复，返回 None。
        恢复时间先从报错里找（“resets at 3pm”“try again in 2 hours”），找不到再看用量面板里已用完的那个窗口。"""
        now = time.time() if now is None else now
        text = str(text or "")
        if not self.QUOTA_RE.search(text) or self.QUOTA_NOT.search(text):
            return None
        when = None
        m = re.search(r"(?:try again|retry|resets?)\s+in\s+(\d+(?:\.\d+)?)\s*(second|sec|minute|min|hour|hr|h|m|s)", text, re.I)
        if m:
            n, unit = float(m.group(1)), m.group(2).lower()
            when = now + n * (3600 if unit.startswith("h") else 60 if unit.startswith("m") else 1)
        if when is None:
            m = re.search(r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", text, re.I)
            if m:
                h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
                if ap == "pm" and h < 12:
                    h += 12
                if ap == "am" and h == 12:
                    h = 0
                if h < 24 and mi < 60:
                    lt = time.localtime(now)
                    cand = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, h, mi, 0, 0, 0, -1))
                    when = cand if cand > now else cand + 86400
        if when is None:
            m = re.search(r"\b(1[6-9]\d{8})\b", text)        # 报错里直接给了 Unix 时间
            if m:
                when = float(m.group(1))
        if when is None:
            try:
                u = self.usage() or {}
            except Exception:
                u = {}
            spent = [w.get("resets") for w in u.get("windows") or []
                     if w.get("left") is not None and w.get("left") <= 2 and w.get("resets")]
            if spent:
                when = max(float(x) for x in spent)
        if when is None or when <= now or when - now > max_wait:
            return None
        return when

    def ask(self, prompt, workspace, write, timeout, handle=None, model=None, sessions=None,
            extra_dirs=None, stats=None, preamble="", on_state=None, notices=None, fresh_prompt=None,
            expected_session_id=None, deepseek_debate_opening=False, deepseek_web_first=False, isolated_worktree=None, read_paths=None,
            scoped_files=False) -> str:
        """sessions：这次对话自己的会话表（网页里每个对话一份）；不传就用全局 sessions.json。
        timeout：答复时限（秒）；0 或 None 表示一直等到完成、失败或手动停止。
        extra_dirs：用户指定的本机目录，要给智能体放行读取（允许改文件时也可写）。
        preamble：开场说明，只在新建会话的第一条消息里发。
        fresh_prompt：新会话专用的完整指令；续接或沿用完整分叉时发送 prompt。
        expected_session_id：短指令所依赖的会话，排队或重试后若已更换则发送完整指令。"""
        if timeout == 0:
            timeout = None
        if write and scoped_files and not getattr(self, "SCOPED_FILE_WRITES", False):
            raise AgentError(f"{self.label} 没有可核验的单文件写入边界。可上传副本到工作区，或换一个支持限定写入目录的席位。")
        model = model or self.default_model()
        if getattr(self, "TEXT_ONLY", False) is True:
            if model != self.default_model():
                raise AgentError("API 模型已更改，请重新选择模型。")
        else:
            check_model(model)
        key = self.session_key(model)
        store = sessions or SESSIONS
        _LOCAL.store = store
        _LOCAL.read_paths = list(read_paths or [])
        _LOCAL.scoped_files = scoped_files
        _LOCAL.worktree = isolated_worktree
        _LOCAL.extra_dirs = [] if isolated_worktree else list(extra_dirs or [])
        _LOCAL.stats = stats if stats is not None else {}
        _LOCAL.state_cb = on_state
        _LOCAL.notices = notices if notices is not None else []
        _LOCAL.deepseek_debate_opening = deepseek_debate_opening and self.key == "deepseek" and not write
        _LOCAL.deepseek_web_first = _LOCAL.deepseek_debate_opening and deepseek_web_first
        lock = store.key_lock(key)
        opening = _OPENING.set((preamble, fresh_prompt))
        try:
            why = self.precheck()
            if why:
                raise AgentError(why)
            # 会话锁：同一个会话同时只跑一条，后来的排队；排队时也能被“停止”打断
            if not lock.acquire(blocking=False):
                _set_state("queued", "同一个会话上一条还没跑完，排队等它")
                while not lock.acquire(timeout=0.5):
                    if handle and handle.cancelled:
                        raise AgentCancelled("已取消（还在排队，没有开始）")
            try:
                for attempt in (1, 2):
                    _set_state("starting")
                    try:
                        task = prompt
                        if fresh_prompt is not None and expected_session_id and store.get(key) != expected_session_id:
                            task = fresh_prompt
                        out = self._ask(task, workspace, write, timeout, handle, model, key)
                        if not getattr(self, "source", ""):
                            AUTH.clear(self.key)
                        if stats is not None and "_session_id" not in stats:
                            session_id = store.get(key)
                            if session_id:
                                stats["_session_id"] = session_id
                        return out
                    except (AgentCancelled, AgentTimeout):
                        raise
                    except AgentError as e:
                        if attempt == 1 and _TRANSIENT_START.search(str(e).split(RAW_MARK)[0]) \
                                and not (handle and handle.cancelled):
                            _set_state("starting", "第一次没启动起来，2 秒后自动重试一次")
                            time.sleep(2)
                            continue
                        if getattr(self, "source", "") and self.source != "native":
                            if self.source.startswith("dsh-") and _AUTH_PATTERNS["deepseek"].search(str(e)):
                                raise AgentError("请在 Harness 中检查所选服务商的凭据和模型权限。") from None
                            raise
                        nicer = explain_error(self.key, str(e))
                        if nicer is None:
                            raise
                        if str(nicer).startswith(AUTH_HINTS.get(self.key, "\0")):
                            AUTH.mark(self.key, AUTH_HINTS[self.key])   # 右上角提示“需要登录”
                        raise nicer from e
            finally:
                lock.release()
        finally:
            _LOCAL.store = None
            _LOCAL.extra_dirs = []
            _LOCAL.worktree = None
            _LOCAL.read_paths = []
            _LOCAL.scoped_files = False
            _LOCAL.stats = None
            _OPENING.reset(opening)
            _LOCAL.state_cb = None
            _LOCAL.notices = None
            _LOCAL.deepseek_debate_opening = False
            _LOCAL.deepseek_web_first = False

    def _ask(self, prompt, workspace, write, timeout, handle, model, key):
        raise NotImplementedError


class ClaudeAgent(Agent):
    key, label, color = "claude", "Claude Code", "#d97757"
    SCOPED_FILE_WRITES = True
    short = "Claude"
    SETTINGS = {"allow_bash": "允许 Claude 运行命令（只在勾了“允许改文件”时生效）",
                "allow_readonly_web": "允许 Claude 在只读任务中搜索和访问网页"}
    # Claude Code 命令行按运行目录归组会话（~/.claude/projects/<目录>），文件夹本身就是它的“项目”
    PROJECT_FOLDER = PROJECT_NAME = "圆桌claude"
    LEGACY_PROJECT_FOLDER = LEGACY_PROJECT_NAME = "三方会谈claude"

    def find(self):
        return self.cfg.get("path") or shutil.which("claude")

    # 模型 + 思考强度（--effort），值写成 “模型@强度”；会话只按模型区分
    LEVELS = ["low", "medium", "high", "xhigh", "max"]
    FAMILIES = [
        ("claude-opus-5-5", "Opus 5.5"),
        ("claude-sonnet-5-5", "Sonnet 5.5"),
        ("claude-fable-5-2", "Fable 5.2（需使用额度）"),
        ("claude-haiku-5-5", "Haiku 5.5"),
        ("claude-opus-5", "更多：Opus 5"),
        ("claude-opus-4-8", "更多：Opus 4.8"),
    ]
    # 只读时一律禁用的工具：改文件、跑命令、开子智能体（子智能体可能绕开本层的限制）
    READONLY_DENY = ["Edit", "Write", "NotebookEdit", "Bash", "PowerShell", "Agent", "Task"]

    def models(self):
        return [f"{b}@{lv}" for b, _ in self.FAMILIES for lv in self.LEVELS]

    def default_model(self):
        return self.cfg.get("model") or "claude-opus-5-5@medium"

    def status(self, procs=None):
        s = super().status(procs)
        s["families"] = [{"base": b, "label": l, "levels": self.LEVELS, "sep": "@", "word": "思考"} for b, l in self.FAMILIES]
        return s

    def session_key(self, model):
        return super().session_key(model.split("@")[0])

    def session_name(self, model):
        return super().session_name(model.split("@")[0])

    def running(self, procs):
        backend = self.app_config.get("claude_backend", "auto")
        if backend == "local" or (backend == "auto" and self.connection_kind() == "api_key"):
            return True, ""
        # Claude 桌面版（Claude.exe）；排除我们自己调用的 ~/.local/bin/claude.exe
        ok = any(p.endswith("\\claude.exe") and "\\.local\\bin\\" not in p for p in procs)
        return ok, "" if ok else "Claude 桌面版没有在后台打开，打开后几秒内自动恢复"

    def readonly_args(self, mcp=None, git=False):
        """只读调用共用的参数：禁用写 / 命令 / 子代理工具和 allow_mcp 里的 MCP，并且不加载用户级 MCP 配置。
        git=True：命令工具不整个禁掉，改由 READONLY_GIT_RULES 放行 git、钩子逐条核对只读子命令。"""
        mcp = [str(x) for x in (mcp if mcp is not None else (self.cfg.get("allow_mcp") or []))]
        deny = [t for t in self.READONLY_DENY if not (git and t in ("Bash", "PowerShell"))]
        if not self.cfg.get("allow_readonly_web", False):
            deny += ["WebFetch", "WebSearch"]
        return ["--strict-mcp-config", "--disallowedTools"] + deny + mcp

    def build_cmd(self, exe, model, write, workspace):
        """拼出 claude 命令行（不含会话参数），返回 (cmd, cwd)。"""
        base, _, effort = model.partition("@")
        # stream-json 会顺带返回额度信息（rate_limit_event），用来显示剩余额度；
        # 逐段输出（--include-partial-messages）用来判断是否还在干活，超时时也能保留已写出的内容
        cmd = [exe, "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages", "--model", base]
        if effort:
            cmd += ["--effort", effort]
        mcp = [str(x) for x in (self.cfg.get("allow_mcp") or [])]
        cwd = self.execution_dir(workspace)
        reader = self.files_mcp(workspace, cwd)
        scoped = bool(_worktree() or getattr(_LOCAL, "scoped_files", False))
        if write:
            cmd += ["--permission-mode", "acceptEdits"]
            # Claude 没有 Codex 那样的沙箱，跑命令（很多 skill 要跑脚本）由 allow_bash 控制；
            # allow_mcp 里列的 MCP 工具（如 mcp__solidworks）也只在“允许改文件”时放行
            # Windows 上 Claude Code 的命令工具叫 PowerShell，也可能用 Bash，两个都放行
            unrestricted_tools = self.cfg.get("allow_bash") and not scoped
            allowed = (["Bash", "PowerShell"] if unrestricted_tools else []) + ([] if scoped else mcp) + ([FILES_TOOL] if reader else [])
            if allowed:
                cmd += ["--allowedTools"] + allowed
            if not unrestricted_tools:
                # 关掉时显式禁用，防止用户全局设置里放行了命令工具
                cmd += ["--disallowedTools", "Bash", "PowerShell"]
            if scoped:
                cmd += ["Agent", "Task", *mcp, "--strict-mcp-config"]
        else:
            git = not _worktree()   # 隔离分工的钩子只管写入，不核对命令，那里不放行 git
            cmd += self.readonly_args(mcp, git=git) + _credential_deny_rules()
            cmd += (["--allowedTools"] + _readonly_read_rules(_read_roots(workspace, cwd)) + (READONLY_GIT_RULES if git else [])
                    + (["WebFetch", "WebSearch"] if self.cfg.get("allow_readonly_web") else [])
                    + ([FILES_TOOL] if reader else []))
        if not write or scoped:
            cmd += ["--settings", _claude_scope_settings(_worktree(), scoped_files=scoped)]
        if reader:
            # 读任意文件：Word / Excel / PPT / PDF / 图片 / 视频 / 压缩包……（只读，范围同本轮可读的文件夹）
            cmd += ["--mcp-config", reader, "--append-system-prompt", FILES_HINT]
        if not _worktree() and os.path.normcase(cwd) != os.path.normcase(workspace):
            cmd += ["--add-dir", workspace]  # 会话在自己的项目里，同时能读写共享工作区
        for d in _extra_dirs():
            cmd += ["--add-dir", d]  # 用户指定的路径（只读模式下照样禁止改文件）
        return cmd, cwd

    def files_mcp(self, workspace, cwd):
        """“读任意文件”MCP 的配置（JSON 字符串）；找不到脚本或 Python 时返回 None（照旧运行）。"""
        script = os.path.join(ROOT, "tools", "docreader_mcp.py")
        if not os.path.exists(script) or self.cfg.get("files_reader") is False:
            return None
        py = sys.executable or "python"
        # 用 pythonw 启动，免得弹出黑色窗口（脚本自己直接用 0 / 1 号句柄收发，不依赖控制台）
        w = os.path.join(os.path.dirname(py), "pythonw.exe")
        if os.name == "nt" and os.path.exists(w):
            py = w
        return json.dumps({"mcpServers": {FILES_SERVER: {
            "type": "stdio", "command": py, "args": [script],
            "env": {"ROUNDTABLE_DOC_ROOTS_JSON": json.dumps(_read_roots(workspace, cwd)), "PYTHONIOENCODING": "utf-8"}}}}, ensure_ascii=False)

    def _ask(self, prompt, workspace, write, timeout, handle, model, key):
        exe = self.find()
        if not exe:
            raise AgentError("找不到 claude 命令")
        cmd, cwd = self.build_cmd(exe, model, write, workspace)
        env = None if write else _readonly_git_env()
        if env is not None:
            env["ROUNDTABLE_DOC_ROOTS_JSON"] = json.dumps(_read_roots(workspace, cwd))
        elif getattr(_LOCAL, "scoped_files", False):
            env = dict(os.environ, ROUNDTABLE_WRITE_ROOTS_JSON=json.dumps(_read_roots(workspace, cwd)))
        sid = _store().get(key)
        name = self.session_name(model)
        if sid:
            try:
                # 网页里改过对话标题：续接时带上 --name，这一轮就把会话名同步过去
                renamed = _store().name(key) != name
                extra = ["--name", name] if renamed else []
                out = self._call(cmd + ["--resume", sid] + extra, prompt, cwd, timeout, handle, env)
                if renamed:
                    _store().set(key, sid, name)
                return out
            except (AgentCancelled, AgentTimeout):
                raise
            except AgentError as e:
                if "No conversation found" not in str(e):
                    raise
                # 会话被删掉了，新建一个
        sid = str(uuid.uuid4())
        out = self._call(cmd + ["--session-id", sid, "--name", name], _opening(prompt), cwd, timeout, handle, env)
        _store().set(key, sid, name)
        return out

    def _call(self, cmd, prompt, cwd, timeout, handle, env):
        """跑一次 claude；超时时如果已经写出了内容，就把这些内容交回去（标成超时），不整段丢掉。"""
        try:
            return self._parse_stream(_run_stream(cmd, prompt, cwd, timeout, handle, env)[0])
        except AgentTimeout as e:
            partial = self._partial_text(getattr(e, "partial_stdout", ""))
            if not partial:
                raise
            _stats()["_partial_timeout"] = True
            notes = getattr(_LOCAL, "notices", None)
            if notes is not None:
                notes.append(f"Claude {getattr(e, 'reason', '超时')}，已停止。下面是它停止前已经写出的内容，可能不完整。")
            return partial

    @staticmethod
    def _partial_text(raw):
        """从（被中途结束的）stream-json 输出里取已经写出的文字：已完成的文字段 + 正在写的那一段。"""
        texts, cur = [], []
        for line in (raw or "").splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            t = ev.get("type")
            if t == "assistant":
                for c in (ev.get("message") or {}).get("content") or []:
                    if c.get("type") == "text" and c.get("text", "").strip():
                        texts.append(c["text"].strip())
                cur = []
            elif t == "stream_event":
                inner = ev.get("event") or {}
                if inner.get("type") == "message_start":
                    cur = []
                elif inner.get("type") == "content_block_delta":
                    d = inner.get("delta") or {}
                    if d.get("type") == "text_delta":
                        cur.append(d.get("text") or "")
        tail = "".join(cur).strip()
        if tail:
            texts.append(tail)
        out = []
        for s in texts:
            if not out or out[-1] != s:
                out.append(s)
        return "\n\n".join(out)

    @staticmethod
    def _parse_stream(raw):
        """从 stream-json 输出里取最终回复，并记下额度信息。"""
        result, texts, last_usage = None, [], None
        for line in raw.splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            t = ev.get("type")
            if t == "rate_limit_event" and ev.get("rate_limit_info"):
                USAGE.set("claude", {"rate_limit": ev["rate_limit_info"]})
            elif t == "assistant":
                msg = ev.get("message") or {}
                if msg.get("usage"):
                    last_usage = msg["usage"]
                for c in msg.get("content") or []:
                    if c.get("type") == "text" and c.get("text"):
                        texts.append(c["text"])
            elif t == "result":
                result = ev
        if result is not None:
            # 上下文 = 最后一次请求的输入（含缓存）；缓存命中 = 本次读缓存 / 全部输入
            tot = result.get("usage") or {}
            u = last_usage or tot
            ctx = (u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0)
            win = max([m.get("contextWindow") or 0 for m in (result.get("modelUsage") or {}).values()] or [0])
            allin = (tot.get("input_tokens") or 0) + (tot.get("cache_read_input_tokens") or 0) + (tot.get("cache_creation_input_tokens") or 0)
            _stats().update({"context_tokens": ctx, "context_window": win or None, "context_pct": pct(ctx, win),
                             "cache_pct": pct(tot.get("cache_read_input_tokens") or 0, allin)})
            if result.get("is_error"):
                raise AgentError(str(result.get("result") or result.get("subtype") or "Claude 出错"))
            if result.get("result"):
                return result["result"]
        return texts[-1] if texts else raw[-3000:]

    def usage(self):
        u = USAGE.get("claude")
        if not u:
            return {"ok": False, "note": "发送一次 Claude 任务后显示，或点“查询”"}
        info = u["rate_limit"]
        wins = info.get("unifiedWindows") or {}
        names = {"five_hour": "5小时", "seven_day": "7天", "seven_day_opus": "7天Opus", "seven_day_sonnet": "7天Sonnet"}
        out = [{"name": names.get(k, k), "left": round(100 - 100 * float(w.get("utilization") or 0)),
                "resets": w.get("resetsAt")} for k, w in wins.items()]
        return {"ok": True, "windows": out, "at": u["at"], "status": info.get("status")}

    def connection_kind(self):
        return "api_key" if (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")
                             or getattr(self, "_cli_key", False)) else "account"

    def check_login(self, timeout=30):
        """Keep only the login type from the CLI status, never profile or token details."""
        self._cli_key = False
        if self.connection_kind() == "api_key":
            return True
        exe = self.find()
        if not exe:
            return None
        try:
            r = subprocess.run([exe, "auth", "status"], capture_output=True, timeout=timeout,
                               creationflags=CREATE_NO_WINDOW, cwd=tempfile.gettempdir())
            data = json.loads(r.stdout.decode("utf-8", "replace").strip() or "{}")
            self._cli_key = bool(data.get("loggedIn") and
                                 str(data.get("authMethod", "")).lower() in ("api_key", "apikey", "api-key"))
            return bool(data["loggedIn"]) if "loggedIn" in data else None
        except Exception:
            return None

    def login_command(self):
        exe = self.find()
        return [exe, "auth", "login"] if exe and self.connection_kind() != "api_key" else None   # 弹出浏览器登录 Anthropic 账号

    def logout_command(self):
        return None if self.connection_kind() == "api_key" else [self.find(), "auth", "logout"]

    def probe_usage(self, timeout=120):
        """用户点“查询”时：用最小的 Haiku 调用拿一次额度（不保存会话）。"""
        exe = self.find()
        if not exe:
            raise AgentError("找不到 claude 命令")
        raw, _ = _run([exe, "-p", "--output-format", "stream-json", "--verbose", "--model", "claude-haiku-5-5",
                       "--no-session-persistence"] + self.readonly_args() + ["--", "只回复 OK"],
                      "", tempfile.gettempdir(), timeout, None)
        self._parse_stream(raw)
        return self.usage()


# thread/resume 报错里出现这些字样，才认为“线程不存在”，可以新建
# 只认“线程本身不存在”的说法：thread not found / thread <本次的线程 ID> not found / no rollout found 等。
# “cannot resume thread X: model not found”“thread metadata not found”“no thread access …” 都不算。
_THREAD_MISSING = re.compile(
    r"\b(?:thread|rollout|session|conversation)\s+(?:(?P<id>[0-9a-f][0-9a-f-]{7,})\s+)?(?:was\s+)?"
    r"(?:not\s+found|does\s+not\s+exist|is\s+missing)\b(?:\s*[:：]\s*(?P<id2>[0-9a-f][0-9a-f-]{7,}))?"
    r"|\bno\s+such\s+(?:thread|rollout|session)\b|\bno\s+(?:thread|rollout|session)\s+(?:found|exists?)\b"
    r"|\bunknown\s+thread\b|(?:线程|会话)\S{0,20}不存在", re.I)


def _thread_missing(message, sid=None):
    """服务端错误是否明确说“这个线程不存在”。消息里带了线程 ID 时，必须就是本次请求的 ID。"""
    message = message or ""
    if not _THREAD_MISSING.search(message):
        return False
    # 只核对“标明是线程 / 会话”的 ID（thread <ID>、for thread <ID>、thread not found: <ID> …），
    # 其他 ID（比如 request_id）不管。标明的 ID 只要有一个不是本次请求的，就不算本线程不存在。
    if sid:
        ids = {x.lower() for x in _labelled_ids(message)}
        if ids and ids != {str(sid).lower()}:
            return False
    return True


_ID = r"([0-9a-f]{8}(?:-[0-9a-f]{4,12}){0,4})\b"
_LABELLED_THREAD_ID_RE = re.compile(
    r"\b(?:thread|session|rollout|conversation)(?:[\s_-]*id)?(?:\s*[:=]\s*|\s+)" + _ID
    + r"|\b(?:thread|session|rollout|conversation)\s+(?:was\s+)?(?:not\s+found|does\s+not\s+exist|is\s+missing)\s*[:：]\s*" + _ID,
    re.I)


def _labelled_ids(message):
    return [a or b for a, b in _LABELLED_THREAD_ID_RE.findall(message or "")]


def _sandbox_type(res):
    """从 thread/start、thread/resume 的返回里取有效沙箱类型（readOnly / workspaceWrite / ...）。"""
    s = (res or {}).get("sandbox")
    if isinstance(s, dict):
        return s.get("type")
    return s if isinstance(s, str) else None


class _ResidentCodex:
    """常驻复用的 codex app-server（设置里打开“常驻 Codex 服务”才用）。

    每个工作文件夹一个，同一时间只给一个回合用（锁住）；被占着时调用方临时起一个新的，所以不会变慢也不会串。
    回合出错、被取消、进程退出时把它关掉，下次用时重新起。回合之间清掉残留的通知，旧回合的消息不会混进来。"""
    _all: dict = {}
    _guard = threading.Lock()

    def __init__(self, exe, cwd):
        self.exe, self.cwd = exe, cwd
        self.lock = threading.Lock()
        self.rpc = None

    @classmethod
    def acquire(cls, exe, cwd, handle):
        k = (os.path.normcase(exe), os.path.normcase(os.path.realpath(cwd)))
        with cls._guard:
            r = cls._all.setdefault(k, cls(exe, cwd))
        if not r.lock.acquire(blocking=False):
            return None
        try:
            if r.rpc is None or r.rpc.p.poll() is not None:
                if r.rpc is not None:
                    r.rpc.close()
                r.rpc = _JsonRpc([exe, "app-server"], cwd, None)
                r.rpc.request("initialize", {"clientInfo": {"name": "roundtable", "title": "圆桌", "version": "0.2.0"}}, 60)
                r.rpc.notify("initialized")
            import queue
            while True:                       # 上一回合残留的通知不要带进这一回合
                try:
                    r.rpc.q.get_nowait()
                except queue.Empty:
                    break
            r.rpc.pending = []
            r.rpc.handle = handle
            if handle:
                handle.add(r.rpc.p)           # 取消时结束这个进程（下次用时会重新起）
            _set_state("running")
            return r
        except BaseException:
            if r.rpc is not None:
                r.rpc.handle = None
                r.rpc.close(force=True)
                r.rpc = None
            r.lock.release()
            raise

    def release(self, handle, keep=True):
        try:
            if self.rpc is not None:
                if handle:
                    handle.remove(self.rpc.p)
                self.rpc.handle = None
                if not keep or self.rpc.p.poll() is not None:
                    self.rpc.close(force=not keep)
                    self.rpc = None
        finally:
            self.lock.release()

    @classmethod
    def shutdown_all(cls):
        with cls._guard:
            items = list(cls._all.values())
        for r in items:
            if r.rpc is not None:
                try:
                    r.rpc.close(force=r.lock.locked())
                except Exception:
                    pass
                r.rpc = None


class CodexAgent(Agent):
    key, label, color = "codex", "ChatGPT Codex", "#10a37f"
    SCOPED_FILE_WRITES = True
    short = "Codex"
    SETTINGS = {"persistent_app_server": "常驻 Codex 服务：复用同一个 Codex 后台进程，省掉每次提问 1–3 秒的启动时间（实验性，出问题关掉即可）"}
    provider_override = ""
    _usage_lock = threading.Lock()  # 额度查询：并发请求只启动一个 app-server
    PROJECT_FOLDER, PROJECT_NAME = "圆桌codex", "圆桌-codex"
    LEGACY_PROJECT_FOLDER, LEGACY_PROJECT_NAME = "三方会谈codex", "三方会谈-codex"
    _project_ids = {}               # 文件夹 -> Codex 项目 ID（本次运行里查过的）
    _assigned = set()               # 本次运行里已经挂进项目的会话
    _projects_lock = threading.Lock()

    def __init__(self, cfg, backend="auto"):
        super().__init__(cfg)
        self.backend = backend
        self._login_kind = ""
        self._login_at = None
        self._login_lock = threading.Lock()

    @staticmethod
    def _home():
        return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")

    def connection_kind(self):
        if self._config("model_provider") not in ("", "openai"):
            return "provider"
        return self._login_kind or "unknown"

    def _api_auth(self):
        return self.connection_kind() in ("provider", "api_key")

    def sync_project_title(self, folder):
        exe = self.find()
        if exe:
            self.ensure_project(exe, folder, existing_only=True)

    def ensure_project(self, exe, cwd, thread_id=None, *, existing_only=False):
        """把会话挂进 Codex 桌面版里以 cwd 为根目录的项目（没有这个项目就新建）。

        Codex 现在按会话上记的 projectId 归组，不再按运行目录自动归，所以每个新会话都要明确挂一次：
        用 app-server 的实验接口 project/list、project/create、thread/metadata/update（桌面版自己也用它们）。
        已经有根目录相同的项目就沿用（包括你手动建的、改过名的）。本次运行第一次用到时，
        还会把这个文件夹里以前没挂上的会话一起补挂进去。失败不影响回答。"""
        if self.cfg.get("register_project", True) is False:
            return None
        k = os.path.normcase(os.path.realpath(cwd))
        with self._projects_lock:
            title = self.project_name()
            cached_id, previous_title = self._project_ids.get(k, (None, None))
            pid = cached_id
            if previous_title != title:
                pid = None  # 切换语言后按根路径查回原 ID，也识别用户在客户端手动改过的名字。
            if pid and (not thread_id or thread_id in self._assigned):
                return pid
            try:
                rpc = _JsonRpc([exe, "app-server"], cwd, None)
            except AgentError:
                return None
            try:
                rpc.request("initialize", {"clientInfo": {"name": "roundtable", "title": "圆桌", "version": "0.2.0"},
                                           "capabilities": {"experimentalApi": True}}, 30)
                rpc.notify("initialized")
                todo = []
                if not pid:
                    cursor, found = None, None
                    for _ in range(20):
                        res = rpc.request("project/list", {"limit": 100, "cursor": cursor}, 30) or {}
                        for pr in res.get("data") or []:
                            if any(os.path.normcase(os.path.realpath(r.get("path", ""))) == k for r in pr.get("roots") or []):
                                found = pr
                                break
                        cursor = res.get("nextCursor")
                        if found or not cursor:
                            break
                    if not found:
                        if existing_only:
                            return None
                        found = (rpc.request("project/create", {
                            "idempotencyKey": "roundtable-" + uuid.uuid5(uuid.NAMESPACE_URL, k).hex,
                            "name": title, "roots": [{"path": os.path.realpath(cwd)}]}, 30) or {}).get("project") or {}
                    elif (found.get("id") and found.get("name") != title
                          and found.get("name") in self.default_project_names()):
                        try:
                            rpc.request("project/update", {"projectId": found["id"], "name": title}, 30)
                        except AgentError:
                            pass  # 旧客户端不支持修改标题时，仍用原 ID 续接。
                    pid = found.get("id")
                    if not pid:
                        return None
                    if existing_only:
                        if cached_id == pid:
                            self._project_ids[k] = (pid, title)
                        return pid  # 切界面语言不改变会话归属。
                    self._project_ids[k] = (pid, title)
                    # 补挂：这个文件夹里还没归到任何项目的旧会话
                    try:
                        res = rpc.request("thread/list", {"cwd": [os.path.realpath(cwd)], "projectId": None, "limit": 200}, 60) or {}
                        todo += [t.get("id") for t in res.get("data") or [] if t.get("id")]
                    except AgentError:
                        pass
                if thread_id:
                    todo.append(thread_id)
                for tid in dict.fromkeys(todo):
                    try:
                        rpc.request("thread/metadata/update", {"threadId": tid, "projectId": pid}, 30)
                        self._assigned.add(tid)
                    except AgentError:
                        pass
                return pid
            except AgentError:
                return None
            finally:
                rpc.close()

    FORKED_NOTE = ("原来的 Codex 对话正在 Codex 桌面版里打开着，被它占用；"
                   "已经从它分叉出一个新对话（名字带“（续）”）接着聊，之前的内容都带过去了。")
    LOCKED_MSG = ("这个对话正在 Codex 桌面版里打开着，被桌面版占用，圆桌没法接着往里写，"
                  "自动分叉新对话也没成功。在 Codex 桌面版里点开别的对话（或者关掉 Codex），再发一次就行。")

    def _fork_locked(self, rpc, common, sid, write, key, model):
        """原对话被占用时分叉出新对话（带全部内容），记成这个对话以后用的会话。返回新会话 ID。"""
        try:
            res = rpc.request("thread/fork", dict(common, threadId=sid, excludeTurns=True), 120)
        except (AgentCancelled, AgentTimeout):
            raise
        except AgentError as e:
            raise AgentError(self.LOCKED_MSG + RAW_MARK + str(e)[-2000:]) from e
        self._check_sandbox(res, write, "thread/fork")
        new = (res.get("thread") or {}).get("id")
        if not new:
            raise AgentError(self.LOCKED_MSG + RAW_MARK + str(res)[:500])
        name = self.session_name(model) + "（续）"   # 在 Codex 里看得出是接着原对话的，不像重复
        try:
            rpc.request("thread/name/set", {"threadId": new, "name": name}, 30)
        except (AgentCancelled, AgentTimeout):
            raise
        except AgentError:
            pass
        _store().set(key, new, name)
        return new

    def find(self):
        if self.cfg.get("path"):
            return self.cfg["path"]
        exe = shutil.which("codex.exe") or shutil.which("codex")
        if exe:
            if Path(exe).suffix.lower() in (".cmd", ".bat"):
                # npm may expose only a command shim. Launch the native binary directly when possible.
                scope = Path(exe).parent / "node_modules" / "@openai"
                arch, target = (("arm64", "aarch64") if os.environ.get("PROCESSOR_ARCHITECTURE", "").lower() == "arm64"
                                else ("x64", "x86_64"))
                package = "codex-win32-" + arch
                for folder in (scope / "codex" / "node_modules" / "@openai" / package, scope / package, scope / "codex"):
                    binary = folder / "vendor" / (target + "-pc-windows-msvc") / "codex" / "codex.exe"
                    if binary.is_file():
                        return str(binary)
            return exe
        # Codex 桌面版自带的 CLI，目录名里带哈希，取最新的一个
        base = os.path.expandvars(r"%LOCALAPPDATA%\OpenAI\Codex\bin\*\codex.exe")
        hits = sorted(glob.glob(base), key=os.path.getmtime, reverse=True)
        return hits[0] if hits else None

    # 值写成 “模型@推理强度”，推理强度通过 -c model_reasoning_effort 传入；会话只按模型区分
    def _families(self):
        try:
            with (self._home() / "models_cache.json").open(encoding="utf-8-sig") as f:
                data = json.load(f)
            fams = [{"base": m["slug"], "label": m.get("display_name") or m["slug"],
                     "levels": [l.get("effort") if isinstance(l, dict) else l
                                for l in (m.get("supported_reasoning_levels") or [])],
                     "default": m.get("default_reasoning_level"), "sep": "@"}
                    for m in data.get("models", []) if m.get("visibility") == "list"]
        except Exception:
            fams = []
        # Providers can expose models that are not in the desktop catalogue.
        configured = self.cfg.get("model") or self._config("model")
        if configured:
            base, _, effort = configured.partition("@")
            effort = effort or self._config("model_reasoning_effort")
            if SAFE_TOKEN.fullmatch(base) and (not effort or SAFE_TOKEN.fullmatch(effort)):
                current = next((f for f in fams if f["base"] == base), None)
                if current is None:
                    fams.insert(0,dict(base=base,label=base,levels=[effort] if effort else [],
                                       default=effort,sep="@"))
                elif effort and effort not in current["levels"]:
                    current["levels"].append(effort)
        return fams or [{"base": "gpt-5.6-sol", "label": "GPT-5.6-Sol",
                         "levels": ["low", "medium", "high"], "default": "medium", "sep": "@"}]

    def models(self):
        return [f"{f['base']}@{lv}" if lv else f["base"]
                for f in self._families() for lv in (f["levels"] or [""])]

    def status(self, procs=None):
        s = super().status(procs)
        s["families"] = self._families()
        s["connection"] = self.connection_kind()
        s["backend"] = self.backend
        return s

    def _config(self, key):
        try:
            with (self._home() / "config.toml").open(encoding="utf-8-sig") as f:
                for line in f:
                    if line.lstrip().startswith("["):
                        break
                    m = re.match(rf"""\s*{key}\s*=\s*["']([^"']+)["']\s*(?:#.*)?$""", line)
                    if m:
                        return m.group(1)
        except Exception:
            pass
        return ""

    def default_model(self):
        if self.cfg.get("model"):
            return self.cfg["model"]
        base = self._config("model") or self._families()[0]["base"]
        effort = self._config("model_reasoning_effort")
        return f"{base}@{effort}" if effort else base

    def session_key(self, model):
        return super().session_key(model.split("@")[0])

    def session_name(self, model):
        return super().session_name(model.split("@")[0])

    def running(self, procs):
        # Codex 桌面版（WindowsApps\OpenAI.Codex_*）；排除我们自己调用的 %LOCALAPPDATA%\OpenAI\Codex\bin\codex.exe
        if self.backend == "local":
            return True, ""
        if self.backend == "auto":
            if self._login_at is None or time.monotonic() - self._login_at > 60:
                with self._login_lock:
                    if self._login_at is None or time.monotonic() - self._login_at > 60:
                        self.refresh_login(timeout=5)
            if self._api_auth():
                return True, ""
        ok = any("\\openai.codex_" in p for p in procs)
        return ok, "" if ok else "Codex 桌面版没有在后台打开，打开后几秒内自动恢复"

    def usage(self, max_age=60):
        """通过 app-server 的 account/rateLimits/read 查额度（不调用模型），缓存 60 秒。"""
        if self._api_auth():
            return {"ok": False, "note": "API 用量和费用请在服务商后台查看。"}
        u = USAGE.get("codex")
        if not u or time.time() - u.get("at", 0) > max_age:
            with self._usage_lock:
                # 拿到锁后再看一次：别的请求可能刚刷新过
                u = USAGE.get("codex")
                if not u or time.time() - u.get("at", 0) > max_age:
                    # 刚失败过（10 秒内）：排队的请求共用那次失败结果，不逐个重试
                    last = getattr(self, "_last_usage_fail", None)
                    if last and time.time() - last[0] < 10:
                        return last[1]
                    err = self._refresh_usage()
                    if err:
                        self._last_usage_fail = (time.time(), err)
                        return err
                    self._last_usage_fail = None
                    u = USAGE.get("codex")
        rl = u.get("rate_limits") or {}
        out = []
        for slot in ("primary", "secondary"):
            w = rl.get(slot)
            if not w:
                continue
            mins = w.get("windowDurationMins") or 0
            name = f"{mins // 60}小时" if mins and mins < 1440 else (f"{mins // 1440}天" if mins else slot)
            out.append({"name": name, "left": 100 - int(w.get("usedPercent") or 0), "resets": w.get("resetsAt")})
        if rl.get("credits") and isinstance(rl["credits"], dict) and rl["credits"].get("balance") is not None:
            try:
                bal = f"{float(rl['credits']['balance']):.2f}"
            except (TypeError, ValueError):
                bal = str(rl["credits"]["balance"])
            out.append({"name": "积分余额", "value": bal})
        return {"ok": bool(out), "windows": out, "at": u["at"], "note": "" if out else "接口没有返回额度"}

    def _refresh_usage(self):
        """查一次额度写进 USAGE；失败返回给前端的错误字典，成功返回 None。"""
        exe = self.find()
        if not exe:
            return {"ok": False, "note": "找不到 codex.exe"}
        try:
            rpc = _JsonRpc([exe, "app-server"], tempfile.gettempdir(), None)
        except AgentError as e:
            return {"ok": False, "note": f"查询失败：{e}"}
        try:
            rpc.request("initialize", {"clientInfo": {"name": "roundtable", "title": "圆桌", "version": "0.2.0"}}, 30)
            rpc.notify("initialized")
            res = rpc.request("account/rateLimits/read", {"excludeResetCreditDetails": True}, 30)
            USAGE.set("codex", {"rate_limits": res.get("rateLimits") or {}})
        except AgentError as e:
            return {"ok": False, "note": f"查询失败：{e}"}
        finally:
            rpc.close()
        return None

    def _ask(self, prompt, workspace, write, timeout, handle, model, key):
        invoke = self._ask_exec if self.cfg.get("use_exec") else self._ask_app_server
        try:
            return invoke(prompt, workspace, write, timeout, handle, model, key)
        except (AgentCancelled, AgentTimeout):
            raise
        except AgentError as error:
            if self._api_auth() and (_AUTH_PATTERNS["codex"].search(str(error)) or
                    re.search(r"\b(?:401|403)\b|api[ _-]?key|authorization:|bearer ", str(error), re.I)):
                raise AgentError("本机 Codex 的 API 验证失败，请检查本机登录、服务商配置和模型权限。") from None
            raise

    @staticmethod
    def _check_sandbox(res, write, method):
        """核对 app-server 实际生效的沙箱：不能比这次授权更宽。"""
        t = _sandbox_type(res)
        allowed = ("readOnly", "workspaceWrite") if write else ("readOnly",)
        if t not in allowed:
            want = "可写工作区" if write else "只读"
            raise AgentError(f"Codex {method} 返回的沙箱是 {t or '（未返回）'}，与本次授权（{want}）不符，已停止")

        tree = _worktree()
        policy = (res or {}).get("sandbox")
        if not write and isinstance(policy, dict) and policy.get("networkAccess", False) is not False:
            raise AgentError(f"Codex {method} 未确认只读会话已禁用联网，已停止")
        if tree and isinstance(policy, dict) and t == "workspaceWrite":
            actual = [os.path.normcase(os.path.realpath(p)) for p in policy.get("writableRoots", [])]
            if any(p != os.path.normcase(os.path.realpath(tree)) for p in actual):
                raise AgentError(f"Codex {method} 返回了分配工作树以外的可写目录，已停止")

    def _ask_app_server(self, prompt, workspace, write, timeout, handle, model, key):
        """走 codex app-server（桌面版用的协议），会话会出现在 Codex 桌面版对应项目里。"""
        exe = self.find()
        if not exe:
            raise AgentError("找不到 codex.exe")
        base, _, effort = model.partition("@")
        cwd = self.execution_dir(workspace)
        config = {} if write else {"web_search": "disabled", "shell_environment_policy": {"inherit": "core"}}
        roots = [cwd] if _worktree() else ([workspace] if os.path.normcase(cwd) != os.path.normcase(workspace) else [])
        if write:
            roots += _extra_dirs()  # 允许改文件时，用户指定的目录也可写；读取本来就不受限
        if write and roots:
            config["sandbox_workspace_write"] = {"writable_roots": roots}
        if write:
            config.setdefault("sandbox_workspace_write", {})
            config["sandbox_workspace_write"].update(exclude_tmpdir_env_var=True, exclude_slash_tmp=True)
        common = {"cwd": cwd, "model": base, "approvalPolicy": "never",
                  "sandbox": "workspace-write" if write else "read-only", "config": config or None}
        sid = None
        # 可选：复用常驻的 app-server（省掉每轮 1–3 秒冷启动）。常驻的那个正被别的任务占着时，照旧临时起一个
        resident = _ResidentCodex.acquire(exe, cwd, handle) if self.cfg.get("persistent_app_server") and not _worktree() else None
        command = [exe, "app-server"]
        if self.provider_override:
            common["modelProvider"] = self.provider_override
            command += ["-c", "model_provider=" + json.dumps(self.provider_override)]
        rpc = resident.rpc if resident else _JsonRpc(command, cwd, handle)
        ok = False
        try:
            if not resident:
                rpc.request("initialize", {"clientInfo": {"name": "roundtable", "title": "圆桌", "version": "0.2.0"}}, 60)
                rpc.notify("initialized")
            sid = _store().get(key)
            writable_sid = None
            fresh = forked = False
            if sid:
                try:
                    res = rpc.request("thread/resume", dict(common, threadId=sid, excludeTurns=True), 120)
                    if not write and _sandbox_type(res) == "workspaceWrite":
                        # An author thread can retain its write policy. Start the review on a new thread.
                        writable_sid, sid = sid, None
                    else:
                        self._check_sandbox(res, write, "thread/resume")
                except (AgentCancelled, AgentTimeout):
                    raise
                except AgentError as e:
                    if isinstance(e, RpcError) and re.search(r"active writer", e.rpc_message or "", re.I):
                        # 这个对话正在 Codex 桌面版里打开着（被它占着写）：分叉出一个新对话接着聊，
                        # 分叉会带上原对话的全部内容，上下文不丢
                        sid = self._fork_locked(rpc, common, sid, write, key, model)
                        forked = True
                    # 只看服务端错误里的 message（不含方法名 thread/resume），避免 “model not found” 被误判成线程不存在
                    elif not (isinstance(e, RpcError) and _thread_missing(e.rpc_message, sid)):
                        raise  # 不是“线程不存在”就别悄悄换新线程，免得上下文断掉
                    else:
                        sid = None  # 会话不在了，新建
            if not sid:
                res = rpc.request("thread/start", common, 120)
                self._check_sandbox(res, write, "thread/start")
                new_sid = (res.get("thread") or {}).get("id")
                if not isinstance(new_sid, str) or not new_sid.strip():
                    raise AgentError("Codex 没有返回有效的新会话 ID，已停止")
                if new_sid == writable_sid:
                    raise AgentError("Codex 新建只读会话时返回了原可写会话 ID，已停止")
                sid = new_sid
                name = self.session_name(model)
                try:
                    rpc.request("thread/name/set", {"threadId": sid, "name": name}, 30)
                except (AgentCancelled, AgentTimeout):
                    raise
                except AgentError:
                    pass
                _store().set(key, sid, name)
                fresh = True
            text = _opening(prompt) if fresh else prompt
            # 每一回合都明确给出这次的权限：线程已经在常驻服务里以只读方式加载过时，thread/resume 会沿用旧的只读沙箱，
            # 勾了“允许改文件”也写不了。turn/start 的 sandboxPolicy 会覆盖它（之后的回合也按这个）。
            if write:
                policy = {"type": "workspaceWrite", "writableRoots": roots, "networkAccess": False}
                policy.update(excludeTmpdirEnvVar=True, excludeSlashTmp=True)
            else:
                policy = {"type": "readOnly", "networkAccess": False}
            turn = {"threadId": sid, "input": [{"type": "text", "text": text}], "model": base,
                    "approvalPolicy": "never", "sandboxPolicy": policy}
            if effort:
                turn["effort"] = effort
            started = rpc.request("turn/start", turn, 120) or {}
            # 记下这一回合的 ID：只收这一回合的消息和结束通知，避免把同一线程里别的回合的内容当成回复
            tid = (started.get("turn") or {}).get("id") if isinstance(started, dict) else None
            if not tid:
                # 拿不到本回合 ID 就没法区分新旧消息；不冒险把别的回合的输出当回复
                raise AgentError("Codex 没有返回本回合 ID，无法确认这次任务的状态；后台可能仍在运行，状态未知")

            def ours(params):
                # 严格归属：线程和回合 ID 都要对得上；缺回合 ID 的通知一律不当成本回合的
                return params.get("threadId") == sid and params.get("turnId") == tid

            texts = []
            deadline = time.time() + timeout if timeout is not None else None
            while True:
                msg = rpc.next_notification(deadline)
                m, p = msg.get("method"), msg.get("params") or {}
                if m == "turn/completed":
                    if p.get("threadId") != sid or (p.get("turn") or {}).get("id") != tid:
                        continue  # 别的回合（或没写回合 ID）的结束通知，不是这一回合
                if m == "item/completed" and ours(p):
                    item = p.get("item") or {}
                    if item.get("type") == "agentMessage" and item.get("text"):
                        texts.append(item["text"])
                elif m == "thread/tokenUsage/updated" and ours(p):
                    tu = p.get("tokenUsage") or {}
                    last, win = tu.get("last") or {}, tu.get("modelContextWindow")
                    ctx = (last.get("inputTokens") or 0) + (last.get("outputTokens") or 0)
                    _stats().update({"context_tokens": ctx, "context_window": win, "context_pct": pct(ctx, win),
                                     "cache_pct": pct(last.get("cachedInputTokens") or 0, last.get("inputTokens") or 0)})
                elif m == "account/rateLimits/updated":
                    pass
                elif m == "turn/completed" and p.get("threadId") == sid:
                    t = p.get("turn") or {}
                    status = t.get("status")
                    if status == "failed":
                        raise AgentError(f"Codex 运行失败：{json.dumps(t.get('error'), ensure_ascii=False)[:2000]}")
                    if status != "completed":
                        # interrupted 等：回合没有正常结束，输出可能只有一半
                        raise AgentError(f"Codex 回合没有正常完成（状态：{status or '未返回'}）")
                    break
                elif (m == "error" and not p.get("willRetry")
                      and (ours(p) or (p.get("threadId") is None and not p.get("turnId")))):
                    # 本回合的错误，或两个 ID 都没有的连接级错误；同线程里归属不明 / 别的回合的错误不算
                    raise AgentError(f"Codex 报错：{json.dumps(p, ensure_ascii=False)[:2000]}")
            reply = texts[-1] if texts else "（Codex 没有给出文字回复）"
            if forked:
                _notice(self.FORKED_NOTE.strip())
            ok = True
            return reply
        finally:
            if resident:
                resident.release(handle, keep=ok and not (handle and handle.cancelled))
            else:
                rpc.close(force=not ok or bool(handle and handle.cancelled))
            # 回答完（或出错）后把这个会话挂进 Codex 桌面版的项目；本次运行挂过的不再重复
            if sid and not _worktree() and os.path.normcase(cwd) != os.path.normcase(workspace):
                try:
                    self.ensure_project(exe, cwd, sid)
                except Exception:
                    pass

    def check_login(self, timeout=30):
        """Keep only the credential type. New CLI status output may contain a masked key."""
        self._login_at = time.monotonic()
        self._login_kind = ""
        exe = self.find()
        if not exe:
            return None
        if self.connection_kind() == "provider":
            # A custom model provider may use its own auth instead of the OpenAI login.
            return None
        try:
            r = subprocess.run([exe, "login", "status"], capture_output=True, timeout=timeout,
                               creationflags=CREATE_NO_WINDOW, cwd=tempfile.gettempdir())
        except Exception:
            return None
        text = (r.stdout + r.stderr).decode("utf-8", "replace")
        if re.search(r"not logged in|no (?:credentials|auth)|logged out", text, re.I):
            return False
        if r.returncode == 0 and re.search(r"API key configured|logged in using (?:an? )?API key", text, re.I):
            self._login_kind = "api_key"
            return True
        if r.returncode == 0 and re.search(r"logged in", text, re.I):
            self._login_kind = "chatgpt"
            return True
        return None

    def refresh_login(self, timeout=30):
        result = super().refresh_login(timeout)
        if self.connection_kind() == "provider":
            AUTH.clear(self.key)
        return result

    def login_command(self):
        if self._api_auth():
            return None
        exe = self.find()
        return [exe, "login"] if exe else None   # 弹出浏览器登录 ChatGPT 账号

    def logout_command(self):
        if self._api_auth():
            return None
        return [self.find(), "logout"]

    def rename(self, sid, name) -> bool:
        """通过 app-server 的 thread/name/set 直接改名（不调用模型）。"""
        exe = self.find()
        if not exe or not sid:
            return False
        rpc = _JsonRpc([exe, "app-server"], self.cfg.get("project_dir") or None, None)
        try:
            rpc.request("initialize", {"clientInfo": {"name": "roundtable", "title": "圆桌", "version": "1.0.0"}}, 60)
            rpc.notify("initialized")
            rpc.request("thread/name/set", {"threadId": sid, "name": name}, 30)
            return True
        finally:
            rpc.close()

    def _ask_exec(self, prompt, workspace, write, timeout, handle, model, key):
        exe = self.find()
        if not exe:
            raise AgentError("找不到 codex.exe")
        sandbox = "workspace-write" if write else "read-only"
        fd, last = tempfile.mkstemp(prefix="codex_last_", suffix=".txt")
        os.close(fd)
        try:
            sid = _store().get(key)
            base, _, effort = model.partition("@")  # Agent.ask 里已用 check_model 校验过字符
            cwd = self.execution_dir(workspace)
            common = ["--skip-git-repo-check", "--json", "-o", last, "-m", base]
            if self.provider_override:
                common += ["-c", "model_provider=" + json.dumps(self.provider_override)]
            if effort:
                common += ["-c", f'model_reasoning_effort="{effort}"']
            # 可写根：会话挂在自己的项目文件夹时加上共享工作区；允许改文件时再加用户指定的目录（与 app-server 一致）
            roots = [cwd] if _worktree() else ([workspace] if os.path.normcase(cwd) != os.path.normcase(workspace) else [])
            if write:
                roots += _extra_dirs()
            if roots:
                # json.dumps 产生的带引号字符串同时是合法的 TOML 基本字符串，路径里的特殊字符会被正确转义
                common += ["-c", "sandbox_workspace_write.writable_roots="
                           + json.dumps([r.replace(os.sep, "/") for r in roots], ensure_ascii=False)]
            if write:
                common += ["-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
                           "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
                           "-c", "sandbox_workspace_write.network_access=false"]
            else:
                common += ["-c", 'web_search="disabled"', "-c", 'shell_environment_policy.inherit="core"']
            if sid:
                cmd = [exe, "exec", "resume", sid] + common + ["-c", f'sandbox_mode="{sandbox}"', "-"]
                body = prompt
            else:
                name = self.session_name(model)
                cmd = [exe, "exec", "-C", cwd, "-s", sandbox] + common + ["-"]
                # Codex 用第一条消息的开头当会话标题
                body = f"【{name}】\n\n{_opening(prompt)}"
            out, _ = _run(cmd, body, cwd, timeout, handle)
            if not sid:
                tid = None
                for line in out.splitlines():
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    tid = ev.get("thread_id") or ev.get("session_id") or tid
                    if tid:
                        break
                if tid:
                    _store().set(key, tid, self.session_name(model))
            with open(last, encoding="utf-8", errors="replace") as f:
                text = f.read().strip()
            return text or out[-3000:]
        finally:
            try:
                os.remove(last)
            except OSError:
                pass


# Antigravity：这些状态字样表示步骤还没结束
_STEP_UNFINISHED = re.compile(r"RUNNING|PENDING|IN_PROGRESS|WAITING|EXECUTING|QUEUED|STARTED", re.I)
_STEP_FAILED = ("ERROR", "FAILED", "CANCELED", "CANCELLED")
# 后台任务：开始时写一步 “Tool is running as a background task with task id: <id>”（状态一直是 RUNNING），
# 完成时另发系统消息 “Task id "<id>" finished ...”
_BG_TASK = re.compile(r"running as a background task with task id:\s*(\S+)", re.I)
_BG_TASK_DONE = re.compile(r'Task id "([^"]+)" (?:finished|completed|failed|(?:was )?cancell?ed)\b', re.I)
_GEMINI_SYSTEM_MESSAGE = (
    r"(?:The following is a <SYSTEM_MESSAGE>[^\n]*\n\n)?<SYSTEM_MESSAGE>\n"
    r"\[Message\] timestamp=\S+ sender=system priority=MESSAGE_PRIORITY_"
)
_GEMINI_FORWARDED_REQUEST = re.compile(_GEMINI_SYSTEM_MESSAGE + r"\w+ content=")
_GEMINI_RESTART_NOTICE = re.compile(
    _GEMINI_SYSTEM_MESSAGE + r"LOW content=\[Notice\] All your subagents and background tasks "
    r"have been stopped due to server restart\.(?:\s|$)"
)
_GEMINI_REQUEST_ID = re.compile(r"\[Roundtable request [0-9a-f]{32}\]\n")
_GEMINI_CLIP = re.compile(r"\n<truncated [0-9]+ bytes>")
_GEMINI_CLIP_FOOTER = ("\n\nNOTE: The output was truncated because it was too long. "
                       "Use a more targeted query or a smaller range to get the information you need.")
_GEMINI_FULL_PREFIX_BYTES = 48 * 1024
_GEMINI_BRIEF_PREFIX_BYTES = 2 * 1024
GEMINI_MAX_FACTOR = 4   # Gemini 一直有进展时最多等单次超时的几倍
GEMINI_BACKGROUND_UNKNOWN = "Gemini 在 Antigravity 里可能还在继续做这一步（Antigravity 没有提供从外面取消的办法），需要的话到 Antigravity 里点停止"
GEMINI_STOPPED = "已放弃，之后的结果将忽略。" + GEMINI_BACKGROUND_UNKNOWN + "。"
PROMPT_FILE_LIMIT = 30000  # 超过这个字数就把提示词写进文件（Windows 命令行上限约 32767 字符）


class AntigravityAgent(Agent):
    """通过 Antigravity 自带的 agentapi 发任务（实验性，需 Antigravity 开着）。"""
    key, label, color = "antigravity", "Gemini / Antigravity", "#4285f4"
    short = "Gemini"
    MODEL_FIELD = "agentapi_model"   # 历史原因：Gemini 的默认模型存在 agentapi_model
    CANCEL = "abandon"               # agentapi 没有取消命令
    PROJECT_FOLDER = PROJECT_NAME = "圆桌gemini"
    LEGACY_PROJECT_FOLDER = LEGACY_PROJECT_NAME = "三方会谈gemini"
    PROJECTS_DIR = os.path.expanduser(r"~\.gemini\config\projects")

    def _ls(self):
        p = os.path.expandvars(r"%LOCALAPPDATA%\Programs\Antigravity\resources\bin\language_server.exe")
        return p if os.path.exists(p) else None

    def _hub(self):
        # 目录里可能留着旧的 hub 文件，只用进程还活着的那个；都不活就返回 None（旧端口可能已被别的程序占用）
        files = glob.glob(os.path.expanduser(r"~\.gemini\antigravity\daemon\hub_*.json"))
        for f in sorted(files, key=os.path.getmtime, reverse=True):
            try:
                with open(f, encoding="utf-8") as fh:
                    h = json.load(fh)
            except Exception:
                continue
            if pid_alive(h.get("pid")):
                return h
        return None

    def usage(self):
        return {"ok": False, "note": "无法获取（Antigravity 没有公开额度接口，请在它的模型菜单里点“查看用量”）"}

    LOGOUT_IN_APP = True

    def start_login(self):
        """Antigravity 没有命令行登录：打开它，让用户在里面重新登录 Google 账号。"""
        exe = os.path.expandvars(r"%LOCALAPPDATA%\Programs\Antigravity\Antigravity.exe")
        if not os.path.exists(exe):
            raise AgentError("没有找到 Antigravity，请手动打开它重新登录")
        subprocess.Popen([exe], creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
        return "已打开 Antigravity，请在里面重新登录 Google 账号；登录好后点“我已登录”"

    @staticmethod
    def folder_uri(path):
        """Antigravity 项目文件里的写法：file:///d%3A/%E5%9C%86...（盘符小写、冒号也编码）。"""
        from urllib.parse import quote
        p = os.path.realpath(path).replace("\\", "/")
        if len(p) > 1 and p[1] == ":":
            p = p[0].lower() + p[1:]
        return "file:///" + quote(p, safe="/")

    def precheck(self):
        if not self._hub():
            return ("Antigravity 没有开着，或者它的智能体服务还没启动好，Gemini 现在用不了。"
                    "打开 Antigravity、等它加载完（右上角 Gemini 变亮）再发。")
        return None

    _project_lock = threading.Lock()

    def sync_project_title(self, folder):
        with self._project_lock:
            self._find_or_create_project(folder, existing_only=True)

    def _project_id(self):
        with self._project_lock:
            return self._find_or_create_project(self.project_dir(ROOT))

    def _find_or_create_project(self, folder, existing_only=False):
        """找圆桌在 Antigravity 里的项目 ID（~/.gemini/config/projects/*.json）。

        已登记的目录决定项目身份；兼容只有名称、没有目录的旧记录。"""
        name = self.project_name()
        want = self.folder_uri(folder).lower()
        by_name = None
        for f in glob.glob(os.path.join(self.PROJECTS_DIR, "*.json")):
            try:
                with open(f, encoding="utf-8") as fh:
                    original = fh.read()
                    p = json.loads(original)
            except Exception:
                continue
            if not isinstance(p, dict):
                continue
            resources = (p.get("projectResources") or {}).get("resources") or []
            folders = [(r["gitFolder"].get("folderUri") or "").lower() for r in resources
                       if isinstance(r, dict) and isinstance(r.get("gitFolder"), dict)]
            if want in folders and p.get("id"):
                if (self.cfg.get("register_project", True) and p.get("name") != name
                        and p.get("name") in self.default_project_names()):
                    p["name"] = name
                    self._write_project(f, p, original)
                return p["id"]
            if not folders and (p.get("name") == name or p.get("name") in self.default_project_names()):
                by_name = by_name or p.get("id")
        if by_name or existing_only or self.cfg.get("register_project", True) is False:
            return by_name
        return self._create_project(name, folder)

    def _create_project(self, name, folder):
        pid = str(uuid.uuid4())
        data = {"id": pid, "name": name,
                "projectResources": {"resources": [{"gitFolder": {"folderUri": self.folder_uri(folder)}}]},
                "permissionGrants": {"v2Migrated": True}, "settings": {}, "isWorkspaceOnly": False}
        path = os.path.join(self.PROJECTS_DIR, pid + ".json")
        return pid if self._write_project(path, data) else None

    def _write_project(self, path, data, original=None):
        tmp = path + "." + uuid.uuid4().hex + ".tmp"
        try:
            os.makedirs(self.PROJECTS_DIR, exist_ok=True)
            with open(tmp, "x", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
            if original is not None:
                with open(path, encoding="utf-8") as fh:
                    if fh.read() != original:
                        return False  # 项目同时被客户端修改，下一次使用时重新读取。
            os.replace(tmp, path)
            return True
        except OSError:
            return False
        finally:
            try:
                os.remove(tmp)
            except FileNotFoundError:
                pass

    def running(self, procs):
        # 需要 Antigravity 开着，并且它的本地服务（language_server）在运行
        if not any(p.endswith("\\antigravity.exe") for p in procs):
            return False, "Antigravity 没有在后台打开，打开后几秒内自动恢复"
        if not self._hub():
            return False, "Antigravity 开着，但它的智能体服务还没启动，加载完后几秒内自动恢复"
        return True, ""

    def find(self):
        if self.cfg.get("use_agentapi") and self._ls():
            return self._ls()
        return None

    def note(self, exe):
        if exe:
            return "使用 Antigravity agentapi（实验性，需 Antigravity 开着）"
        if self._ls():
            return "可在 config.json 打开 use_agentapi 走 Antigravity（实验性）"
        return "未找到 Antigravity"

    # Antigravity 模型选择器里的模型，后缀是推理等级（来自 language_server 里的模型 ID）
    FAMILIES = [
        ("gemini-4-neon", "Gemini 4 Neon", ["low", "medium", "high", "xhigh"]),
        ("gemini-4-carbon", "Gemini 4 Carbon", ["low", "medium", "high"]),
        ("gemini-4-argon", "Gemini 4 Argon", ["low", "medium", "high"]),
        ("gemini-4-hydrogen", "Gemini 4 Hydrogen", ["low", "medium", "high", "xhigh"]),
        ("gemini-3.8-flash", "Gemini 3.8 Flash", ["low", "medium", "high"]),
        ("claude-opus-5-5", "Claude Opus 5.5", ["low", "medium", "high", "max"]),
        ("claude-sonnet-5-5", "Claude Sonnet 5.5", ["low", "medium", "high", "max"]),
        ("gpt-oss-120b-maas", "GPT-OSS 120B", []),
    ]

    def models(self):
        if self.cfg.get("models"):
            return self.cfg["models"]
        out = []
        for base, _, levels in self.FAMILIES:
            out += [f"{base}-{lv}" for lv in levels] or [base]
        return out + ["flash", "pro", "flash_lite"]

    def status(self, procs=None):
        s = super().status(procs)
        if not self.cfg.get("models"):
            # 配置了自定义模型清单时不给模型族，网页就只显示一个下拉框，选项严格来自清单
            s["families"] = [{"base": b, "label": l, "levels": lv} for b, l, lv in self.FAMILIES]
        return s

    def default_model(self):
        return self.cfg.get("agentapi_model") or "gemini-4-carbon-medium"

    def _agentapi(self, args, timeout, handle):
        hub = self._hub()
        if not hub:
            raise AgentError("没有找到正在运行的 Antigravity 本地服务，请先打开 Antigravity")
        env = dict(os.environ)
        env["ANTIGRAVITY_LS_ADDRESS"] = f"127.0.0.1:{hub.get('httpPort')}"
        env["ANTIGRAVITY_CSRF_TOKEN"] = hub.get("csrfToken", "")
        pid = None if _worktree() else self._project_id()
        if _worktree():
            env.pop("ANTIGRAVITY_PROJECT_ID", None)
        if pid:
            # 让新对话挂到 Antigravity 里对应的项目下（实验性）
            env["ANTIGRAVITY_PROJECT_ID"] = pid
        try:
            out, _ = _run([self._ls(), "agentapi"] + args, "", self.execution_dir(ROOT),
                          timeout, handle, env=env)
        except (AgentTimeout, AgentCancelled):
            raise
        except AgentError as exc:
            quota = GeminiQuotaExhausted.from_provider(str(exc), time.time())
            if quota:
                raise quota from exc
            raise
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            return {"raw": out}
        if isinstance(data, dict) and data.get("error"):
            quota = GeminiQuotaExhausted.from_provider(json.dumps(data["error"], ensure_ascii=False), time.time())
            if quota:
                raise quota
            raise AgentError(str(data["error"]))
        return data

    def _prepare_text(self, prompt, workspace, write):
        """返回 (发给 Gemini 的文字, 提示词文件路径或 None, 回执口令或 None)。
        提示词太长时写进共享工作区的文件，只把路径交给 Gemini，并要求它在回复第一行写出口令，以此确认它读过文件。"""
        rule = "可以在该目录内创建和修改文件。" if write else "这次只读，不要修改任何文件。"
        scope = (f"本次唯一可写目录：{_worktree()}。共享附件只读：{workspace}。" if _worktree()
                 else f"共享工作目录：{workspace}（{rule}）")
        text = f"{scope}\n\n{prompt}"
        if len(text) <= PROMPT_FILE_LIMIT:
            return text, None, None
        # 口令只写在文件末尾、文件名用另一个随机值：只有真正读到文件结尾才能答出口令
        token = uuid.uuid4().hex[:8]
        d = os.path.join(workspace, ".roundtable", "prompts")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, f"prompt_{uuid.uuid4().hex[:8]}.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text + f"\n\n---\n读取回执口令：{token}\n")
        short = (f"{scope}\n\n"
                 f"本次任务的完整说明较长，已保存在文件：{path}\n"
                 f"请先用读文件工具完整读取这个文件（共 {len(text)} 字），再按其中的要求完成任务。\n"
                 "文件最后一行有一个“读取回执口令”。完成后，请在回复的第一行只写：已读取 <口令>")
        return short, path, token

    @staticmethod
    def _check_receipt(reply, token):
        """有口令时：去掉回执行；回执缺失或口令不对，说明 Gemini 没读完整任务文件，按失败处理。"""
        if not token:
            return reply
        lines = reply.splitlines()
        # 只看第一个非空行，整行必须是“已读取 <口令>”（允许两端空白和成对的 * / ** 强调）
        for i, line in enumerate(lines):
            if not line.strip():
                continue
            if re.fullmatch(rf"\s*(\*{{0,2}})已读取[:：]?\s*{re.escape(token)}\1\s*", line):
                return "\n".join(lines[i + 1:]).strip()
            break
        raise AgentError("Gemini 没有给出正确的读取回执，可能没读完整的任务文件；这次回复不采用。"
                         f"回复开头：{reply[:200]}")

    def _ask(self, prompt, workspace, write, timeout, handle, model, key):
        if not self.find():
            raise AgentError(self.note(None))
        files, token = [], {}

        def prepare(first):
            # first=True：新开对话，带开场说明；续接时不带
            text, prompt_file, tok = self._prepare_text(_opening(prompt) if first else prompt, workspace, write)
            if prompt_file:
                files.append(prompt_file)
            token["v"] = tok
            return text

        try:
            reply = self._dispatch(prepare, timeout, handle, model, key)
            return self._check_receipt(reply, token.get("v"))
        finally:
            for prompt_file in files:
                try:
                    os.remove(prompt_file)
                except OSError:
                    pass

    def _dispatch(self, prepare, timeout, handle, model, key):
        """prepare(first) -> 要发的文字；first=True 表示新开对话。也可以直接传字符串（新旧对话都发它）。"""
        if isinstance(prepare, str):
            fixed = prepare
            prepare = lambda first: fixed
        conv = _store().get(key)
        name = self.session_name(model)
        if conv:
            path = self._transcript(conv)
            before = len(self._steps(conv, path))
            # A long forwarded request can lose its tail even in the full native log.
            prompt = prepare(False).replace("\r\n", "\n")
            text = f"[Roundtable request {uuid.uuid4().hex}]\n{prompt}"
            sent = False
            if _store().name(key) != name:
                # 网页里改过对话标题：带上 --title 把新名字同步到 Antigravity；万一这样发不出去，再按原样发一次
                try:
                    self._agentapi(["send-message", f"--title={name}", conv, text], timeout, handle)
                    sent = True
                except (AgentCancelled, AgentTimeout, GeminiQuotaExhausted):
                    raise
                except AgentError:
                    pass
            if not sent:
                try:
                    self._agentapi(["send-message", conv, text], timeout, handle)
                except (AgentCancelled, AgentTimeout, GeminiQuotaExhausted):
                    raise
                except AgentError:
                    conv = None  # 只有发送本身失败（比如对话被删）才新开对话
            if conv:
                # 消息已经送达：等待阶段出的任何错都直接抛出，绝不重发（避免同一任务执行两次）
                if sent:
                    _store().set(key, conv, name)
                return self._wait_transcript(conv, timeout, handle, after=before, path=path, expected_prompt=text)
        data = self._agentapi(["new-conversation", f"--model={model}", f"--title={name}", prepare(True)], timeout, handle)
        conv = ((data.get("response") or {}).get("newConversation") or {}).get("conversationId")
        if not conv:
            raise AgentError(f"Antigravity 没有返回对话 ID：{json.dumps(data, ensure_ascii=False)[:500]}")
        _store().set(key, conv, name)
        return self._wait_transcript(conv, timeout, handle, after=0)

    @staticmethod
    def _transcript(conv):
        """优先用完整版日志（transcript_full.jsonl）；精简版会把长回复截断。
        完整版的第一条记录不像步骤（没有 type/source 字段）时，说明格式不同，退回精简版。"""
        d = os.path.expanduser(rf"~\.gemini\antigravity\brain\{conv}\.system_generated\logs")
        full, brief = os.path.join(d, "transcript_full.jsonl"), os.path.join(d, "transcript.jsonl")
        try:
            with open(full, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    first = json.loads(line)
                    if isinstance(first, dict) and ("type" in first or "source" in first):
                        return full
                    break
        except (OSError, json.JSONDecodeError):
            pass
        return brief

    @staticmethod
    def _read_steps(path):
        steps = []
        if os.path.exists(path):
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        try:
                            steps.append(json.loads(line))
                        except json.JSONDecodeError:
                            pass
        return steps

    def _steps(self, conv, path=None):
        return self._read_steps(path or self._transcript(conv))

    def stable_seconds(self):
        try:
            return max(1.0, float(self.cfg.get("stable_seconds", 8)))
        except (TypeError, ValueError):
            return 8.0

    @staticmethod
    def _latest_steps(new):
        """同一个 step_index 在日志里可能先记 RUNNING 后记 DONE：每步只保留最新的一条。"""
        latest, order = {}, []
        for i, s in enumerate(new):
            k = s.get("step_index", f"_{i}")
            if k not in latest:
                order.append(k)
            latest[k] = s
        return [latest[k] for k in order]

    @staticmethod
    def _final_reply(s):
        """模型的 DONE 回复，并且没有再发起工具调用。"""
        return (s.get("source") == "MODEL" and s.get("type") == "PLANNER_RESPONSE"
                and s.get("status") == "DONE" and not s.get("tool_calls"))

    @classmethod
    def _turn_finished(cls, new):
        """本回合是否结束：最后一步是不带工具调用的 DONE 回复，且（按每步最新状态）没有仍在进行中的步骤。
        后台任务（“Tool is running as a background task with task id: X”）在日志里会一直停在 RUNNING，
        Antigravity 不回写它的状态，而是另发一条系统消息“Task id "X" finished”——收到这条就算它完成了。"""
        steps = cls._latest_steps(new)
        if not steps or not cls._final_reply(steps[-1]):
            return False
        done_tasks = cls._finished_background_tasks(steps)
        for s in steps:
            if not _STEP_UNFINISHED.search(str(s.get("status") or "")):
                continue
            m = _BG_TASK.search(str(s.get("content") or ""))
            if m and m.group(1) in done_tasks:
                continue
            return False
        return True

    @staticmethod
    def _finished_background_tasks(steps):
        found = set()
        for s in steps:
            if s.get("type") == "SYSTEM_MESSAGE" or s.get("source") == "SYSTEM":
                found.update(_BG_TASK_DONE.findall(str(s.get("content") or "")))
        return found

    @staticmethod
    def _restart_notice(step):
        return (step.get("source") == "SYSTEM" and step.get("type") == "SYSTEM_MESSAGE"
                and _GEMINI_RESTART_NOTICE.match((step.get("content") or "").replace("\r\n", "\n")) is not None)

    @classmethod
    def _request_text(cls, step):
        """Return (visible request text, was clipped) only for native request records."""
        source, kind = step.get("source"), step.get("type")
        if (source, kind) not in {("USER_EXPLICIT", "USER_INPUT"), ("SYSTEM", "SYSTEM_MESSAGE")}:
            return None
        content = (step.get("content") or "").replace("\r\n", "\n")
        brief_clip = "content" in (step.get("truncated_fields") or [])
        if source == "SYSTEM":
            # Task senders share this envelope and must never open a user turn.
            match = _GEMINI_FORWARDED_REQUEST.match(content)
            if not match or cls._restart_notice(step):
                return None
            body = content[match.end():]
            if not brief_clip and body.endswith("\n</SYSTEM_MESSAGE>"):
                return body.removesuffix("\n</SYSTEM_MESSAGE>"), False
        else:
            body = content.removeprefix("<USER_REQUEST>\n")
            if not brief_clip and body != content:
                request, closing, metadata = body.rpartition("\n</USER_REQUEST>")
                if closing and (not metadata.strip() or metadata.startswith("\n<ADDITIONAL_METADATA>")):
                    return request, False

        # The full log drops the suffix and appends a native notice. A brief
        # log may additionally elide a middle segment and retain the suffix.
        for clip in _GEMINI_CLIP.finditer(body):
            if brief_clip or body[clip.end():] == _GEMINI_CLIP_FOOTER:
                return body[:clip.start()], True
        return (content, False) if source == "USER_EXPLICIT" else None

    @staticmethod
    def _matches_clipped_request(step, visible, expected):
        if not _GEMINI_REQUEST_ID.match(visible):
            return False
        if expected.startswith(visible):
            return True
        if not visible.endswith("\ufffd"):
            return False
        # If the native byte limit splits a UTF-8 character, its rendered
        # replacement must occur at precisely that boundary in our own prompt.
        # Keep genuine replacement characters throughout the comparison.
        content = step["content"].replace("\r\n", "\n")
        header = content[:content.index(visible)]
        limit = (_GEMINI_BRIEF_PREFIX_BYTES if "content" in (step.get("truncated_fields") or [])
                 else _GEMINI_FULL_PREFIX_BYTES)
        remaining = limit - len(header.encode("utf-8"))
        if remaining <= 0:
            return False
        predicted = expected.encode("utf-8")[:remaining].decode("utf-8", errors="replace")
        return visible == predicted

    @classmethod
    def _followup_steps(cls, steps, expected_prompt):
        start = None
        for i, step in enumerate(steps):
            request = cls._request_text(step)
            if request is None:
                continue
            if start is not None:
                return steps[start:i]
            body, clipped = request
            if expected_prompt is None:
                matches = step.get("source") == "USER_EXPLICIT"
            elif clipped:
                # The unique ID identifies this dispatch, including identical back-to-back prompts.
                matches = cls._matches_clipped_request(step, body, expected_prompt)
            else:
                matches = body == expected_prompt
            if matches:
                start = i
        return steps[start:] if start is not None else []

    @staticmethod
    def _native_quota_error(conv, last_index):
        """The transcript omits the native error-message step (type 17). Only accept
        the immediate successor of this turn's last matched step in its own database."""
        if type(last_index) is not int or not re.fullmatch(r"[0-9a-fA-F-]{36}", conv):
            return None
        path = Path.home() / ".gemini" / "antigravity" / "conversations" / (conv + ".db")
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)) as db:
                row = db.execute("SELECT metadata, step_payload FROM steps WHERE idx=? "
                                 "AND step_type=17 AND status=3 AND idx=(SELECT MAX(idx) FROM steps)",
                                 (last_index + 1,)).fetchone()
        except (sqlite3.Error, OSError, ValueError):
            return None
        if not row or not isinstance(row[1], bytes):
            return None
        # Native step metadata starts with protobuf field 1, a Timestamp with its
        # epoch seconds in field 1. It anchors relative delays even on late replay.
        reported_at = None
        meta = row[0]
        if isinstance(meta, bytes) and len(meta) >= 4 and meta[:1] == b"\x0a" and meta[2] == 8:
            seconds = 0
            for shift, byte in enumerate(meta[3:2 + min(meta[1], 11)]):
                seconds |= (byte & 127) << (7 * shift)
                if byte < 128:
                    if 0 < seconds < 4102444800:
                        reported_at = seconds
                    break
        return GeminiQuotaExhausted.from_provider(row[1].decode("utf-8", "replace"), reported_at)

    def _wait_transcript(self, conv, timeout, handle, after=0, path=None, *, expected_prompt=None):
        """等对话记录里出现第 after 步之后的模型回复，且回合已结束、日志在稳定窗口内不再变化。
        path：续接时固定用发送前选定的那份日志，保证 after 的步数对得上。
        timeout=None 时等待终稿、停止或报错；有限时按无进展时间及 GEMINI_MAX_FACTOR 倍总时长判定。"""
        if expected_prompt is not None:
            expected_prompt = expected_prompt.replace("\r\n", "\n")
        start = time.time()
        hard_deadline = None if timeout is None else start + timeout * GEMINI_MAX_FACTOR
        stable = self.stable_seconds()
        last_size, stable_since = -1, start
        last_activity = start
        while timeout is None or time.time() < min(hard_deadline, last_activity + timeout):
            p = path or self._transcript(conv)
            if os.path.exists(p):
                size = os.path.getsize(p)
                if size != last_size:
                    last_size, stable_since = size, time.time()
                    last_activity = stable_since
            new = self._read_steps(p)[after:]
            if after or expected_prompt is not None:
                new = self._followup_steps(self._latest_steps(new), expected_prompt)
            stopping = bool(handle and handle.cancelled)
            if stopping:
                # 只收下停止前已写入当前回合的最终正文。停止后的客户端输出不会补进会议。
                if not new or not os.path.isfile(p) or handle.cancelled_at is None or os.path.getmtime(p) > handle.cancelled_at:
                    raise AgentCancelled(GEMINI_STOPPED)
            if new:
                steps = self._latest_steps(new)
                last = steps[-1]
                # The service can also append its restart notice after an already written reply.
                # Keep the native tail for error-step lookup below.
                reply_steps = [s for s in steps if not self._restart_notice(s)]
                quiet = time.time() - stable_since
                # 只有回合真正结束（最后一步是不带工具调用的 DONE 回复，且没有仍在进行的步骤）并稳定一段时间才算完。
                # 不再用“日志很久没动”兜底：工具还在跑时宁可等到超时，也不提前拿半截回复。
                if self._turn_finished(reply_steps) and (quiet >= stable or stopping):
                    content = reply_steps[-1].get("content") or ""
                    if stopping and not content.strip():
                        raise AgentCancelled(GEMINI_STOPPED)
                    if content.strip():
                        _stats()["_antigravity_final"] = True
                    m = [s for s in new if s.get("source") == "MODEL" and s.get("input_tokens")]
                    if m:
                        inp, cache = m[-1].get("input_tokens") or 0, m[-1].get("cache_read_tokens") or 0
                        win = self.cfg.get("context_window")  # Antigravity 不告诉窗口大小，可在 config 里手动填
                        _stats().update({"context_tokens": inp, "context_window": win, "context_pct": pct(inp, win),
                                         "cache_pct": pct(cache, inp if cache <= inp else inp + cache)})
                    # 回复只取最后那条最终回复；它为空时不能拿前面调用工具前的开场白充数
                    return content or "（Antigravity 没有给出文字回复）"
                if stopping:
                    raise AgentCancelled(GEMINI_STOPPED)
                if last.get("status") in _STEP_FAILED:
                    quota = GeminiQuotaExhausted.from_provider(str(last.get("content") or ""))
                    if quota:
                        raise quota
                    raise AgentError(f"Antigravity 运行出错：{str(last.get('content', ''))[:2000]}")
                if not self._final_reply(last) and self._request_text(steps[0]) is not None:
                    quota = self._native_quota_error(conv, last.get("step_index"))
                    # A newly opened CLI conversation may also receive a later
                    # user message directly in Antigravity before we poll.
                    if quota and not any(self._request_text(s) is not None for s in steps[1:]):
                        raise quota
            time.sleep(1.5)
        if time.time() >= hard_deadline:
            why = f"已等了 {int(timeout * GEMINI_MAX_FACTOR // 60)} 分钟（单次超时的 {GEMINI_MAX_FACTOR} 倍）仍没结束"
        else:
            why = f"连续 {int(timeout // 60)} 分钟没有新进展"
        raise AgentTimeout(f"等待 Antigravity 回复超时：{why}（对话 ID：{conv}）；{GEMINI_BACKGROUND_UNKNOWN}")


class DshProjects:
    """把圆桌开的 DeepSeek 会话挂进 DeepSeek Harness 桌面版的一个项目（侧边栏里的 Workspace）。

    桌面版的项目列表存在 ~/.dsh/storages/workspace.json：每个项目有 path、title、sessionIds。
    headless 命令行不会把会话登记进项目（桌面版是它自己的会话控制器调 attachSession 登记的），所以这里补登记。
    这个文件没有跨进程锁、最后写的为准，桌面版开着时它内存里有一份，会覆盖掉我们写的。
    所以桌面版开着时只记进待登记清单（data/deepseek_projects_pending.json），等它关掉后再写
    （每次 DeepSeek 回答完、以及服务每 10 分钟检查一次时都会试）。桌面版下次打开就能在项目下看到这些对话。
    """
    def __init__(self, project_dir, title, home=None, pending_file=None, default_titles=()):
        self.project_dir = project_dir
        self.title = title
        self.default_titles = default_titles
        self.home = home or os.path.join(os.path.expanduser("~"), ".dsh")
        self.pending_file = pending_file or os.path.join(ROOT, "data", "deepseek_projects_pending.json")
        self.lock = threading.Lock()

    @property
    def file(self):
        return os.path.join(self.home, "storages", "workspace.json")

    # 圆桌文件夹整体搬了地方（tools/move_root.py）：桌面版项目列表里旧路径的那个项目，路径改成新的，
    # 会话、标题都不动。和登记会话一样要躲开桌面版的覆盖，所以也走待登记清单 + 后台小助手。
    @property
    def relocate_file(self):
        return os.path.join(os.path.dirname(self.pending_file), "deepseek_relocate.json")

    def _relocation(self):
        try:
            with open(self.relocate_file, encoding="utf-8") as f:
                r = json.load(f)
            return (r["from"], r["to"]) if isinstance(r.get("from"), str) and isinstance(r.get("to"), str) else None
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None

    def clear_relocation(self):
        try:
            os.remove(self.relocate_file)
        except OSError:
            pass

    def _apply_relocation(self, table):
        """把项目列表里旧路径的项目改成新路径；改了返回 True。"""
        r = self._relocation()
        if not r:
            return False
        old = os.path.normcase(os.path.abspath(r[0]))
        changed = False
        for w in table.values():
            if isinstance(w, dict) and os.path.normcase(os.path.abspath(w.get("path", ""))) == old:
                w["path"] = r[1]
                changed = True
        return changed

    def _pending(self):
        try:
            with open(self.pending_file, encoding="utf-8") as f:
                v = json.load(f)
            return [x for x in v if isinstance(x, str)] if isinstance(v, list) else []
        except (OSError, ValueError):
            return []

    def _save_pending(self, ids):
        if not ids:
            try:
                os.remove(self.pending_file)
            except OSError:
                pass
            return
        os.makedirs(os.path.dirname(self.pending_file), exist_ok=True)
        tmp = self.pending_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(ids, f, ensure_ascii=False)
        os.replace(tmp, self.pending_file)

    @staticmethod
    def desktop_running():
        """DeepSeek Harness 桌面版开着没有（不算圆桌自己起的 headless 命令行进程）。"""
        if os.name != "nt":
            return False
        try:
            r = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command",
                 "Get-CimInstance Win32_Process -Filter \"Name='DeepSeek Harness.exe' OR Name='DSH NEXT.exe'\" | "
                 "Where-Object { $_.CommandLine -notmatch '--profile\\s+headless' } | Measure-Object | "
                 "Select-Object -ExpandProperty Count"],
                capture_output=True, text=True, timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return int((r.stdout or "0").strip() or 0) > 0
        except (OSError, ValueError, subprocess.SubprocessError):
            return True          # 判断不了就当开着，宁可晚点登记也不要冲掉桌面版的数据

    def add(self, session_id):
        """记下一个要挂进项目的会话，然后试着写进去。"""
        with self.lock:
            ids = self._pending()
            if session_id and session_id not in ids:
                ids.append(session_id)
                self._save_pending(ids)
        done = self.flush()
        if self._pending():
            self.start_waiter()
        return done

    # 后台小助手（tools/dsh_project_flush.pyw）：圆桌关了也继续等桌面版退出，退出后马上写
    WAITER = os.path.join(ROOT, "tools", "dsh_project_flush.pyw")
    spawn_waiter = True

    def start_waiter(self):
        if not self.spawn_waiter or os.name != "nt" or not os.path.exists(self.WAITER):
            return False
        exe = sys.executable
        w = os.path.join(os.path.dirname(exe), "pythonw.exe")
        flags = (getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                 | getattr(subprocess, "CREATE_NO_WINDOW", 0))
        # 脱离启动者的作业对象：圆桌要是被别的程序（启动器、终端）拉起来的，那个程序退出时不连带杀掉小助手。
        # 作业对象不允许脱离时会报错，就退回普通方式启动。
        for extra in (0x01000000, 0):          # CREATE_BREAKAWAY_FROM_JOB
            try:
                subprocess.Popen([w if os.path.exists(w) else exe, self.WAITER], cwd=ROOT, close_fds=True,
                                 creationflags=flags | extra)
                return True
            except OSError:
                continue
        return False

    def missing(self):
        """待登记的会话里，项目列表文件里还没有的（被桌面版覆盖掉的也算）。"""
        ids = self._pending()
        try:
            with open(self.file, encoding="utf-8") as f:
                table = json.load(f)["tables"]["workspaces"]
        except (OSError, ValueError, KeyError, TypeError):
            return ids
        r = self._relocation()
        if r and any(os.path.normcase(os.path.abspath(w.get("path", ""))) == os.path.normcase(os.path.abspath(r[0]))
                     for w in table.values() if isinstance(w, dict)):
            return ids or ["(relocate)"]   # 旧路径的项目还在：没改完
        want = os.path.normcase(os.path.realpath(self.project_dir))
        matching = [w for w in table.values() if os.path.normcase(os.path.realpath(w.get("path", ""))) == want]
        if any(w.get("title") in self.default_titles and w.get("title") != self.title for w in matching):
            return [*ids, "(title)"]
        have = {sid for w in matching for sid in w.get("sessionIds", [])}
        return [sid for sid in ids if sid not in have]

    def flush(self, running=None, keep_pending=False, *, title_only=False):
        """把待登记的会话写进项目；返回这次写进去的会话。

        默认只在桌面版没开时写，写完清掉待登记清单。keep_pending=True 是后台小助手用的：
        桌面版开着也写，但清单留着，被桌面版覆盖掉就再补（见 tools/dsh_project_flush.pyw）。"""
        with self.lock:
            ids = [] if title_only else self._pending()
            if not os.path.exists(self.file):
                return []          # 桌面版还没初始化过项目列表；它第一次启动时会按目录自动分组
            if (self.desktop_running() if running is None else running):
                return []
            try:
                with open(self.file, encoding="utf-8") as f:
                    data = json.load(f)
                g = data["global"]
                table = data["tables"]["workspaces"]
            except (OSError, ValueError, KeyError, TypeError):
                return []
            if not g.get("initialized") or g.get("pendingMutation"):
                return []          # 桌面版自己的操作还没收尾，别碰
            moved = self._apply_relocation(table) if ids else False
            want = os.path.normcase(os.path.realpath(self.project_dir))
            wid = next((k for k, w in table.items()
                        if os.path.normcase(os.path.realpath(w.get("path", ""))) == want), None)
            now = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + ".%03dZ" % (int(time.time() * 1000) % 1000)
            if not ids and (wid is None or table[wid].get("title") not in self.default_titles
                            or table[wid].get("title") == self.title):
                return []  # 语言切换只更新已有的默认名称，不能新建项目或触碰自定义标题。
            if wid is None:
                wid = str(uuid.uuid4())
                table[wid] = {"path": os.path.realpath(self.project_dir), "title": self.title,
                              "sessionIds": [], "createdAt": now, "updatedAt": now}
                g["workspaceIds"] = [wid] + [x for x in g.get("workspaceIds", []) if x != wid]
            elif ids and wid not in g.get("workspaceIds", []):
                g["workspaceIds"] = [wid] + list(g.get("workspaceIds", []))
            taken = {sid for w in table.values() for sid in w.get("sessionIds", [])}
            new = [sid for sid in ids if sid not in taken]
            w = table[wid]
            renamed = w.get("title") in self.default_titles and w.get("title") != self.title
            if renamed:
                w["title"] = self.title
                w["updatedAt"] = now
            if new:
                w["sessionIds"] = list(reversed(new)) + list(w.get("sessionIds", []))
                w["updatedAt"] = now
            elif keep_pending and not moved and not renamed:
                return []          # 都已经在里面了，不用写
            bak = self.file + ".bak-roundtable"
            try:
                if not os.path.exists(bak):
                    shutil.copy2(self.file, bak)
                tmp = self.file + ".roundtable-tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                os.replace(tmp, self.file)
            except OSError:
                return []
            if ids and not keep_pending:
                self._save_pending([])
                self.clear_relocation()
            return new or (["(relocate)"] if moved else ["(title)"] if renamed else [])


_DSML_TAG = re.compile(r"<(?P<close>/?)\s*[|｜]{1,2}DSML[|｜]{1,2}\s*"
                       r"(?P<name>(?:function_|tool_)?calls|invoke|parameter)\b[^>]*>", re.I)


def is_deepseek_tool_only(text):
    """只识别占据整份答复的工具标记；参数作为不透明文本，不执行。"""
    if not isinstance(text, str) or not text.lstrip().startswith("<"):
        return False
    end, stack = 0, []
    for tag in _DSML_TAG.finditer(text):
        parent = stack[-1] if stack else ""
        if parent != "parameter" and text[end:tag.start()].strip():
            return False
        name = tag["name"].lower()
        if tag["close"]:
            if parent != name:
                return False
            stack.pop()
        else:
            if parent.endswith("calls") and name != "invoke":
                return False
            if parent == "parameter" or ((name == "parameter") != (parent == "invoke")):
                return False
            stack.append(name)
        end = tag.end()
    return bool(end) and not text[end:].strip() and not stack


_CHECKPOINT_LABEL = re.compile(r"^(?:\*{2})?(?:阶段结论|核对计划|核查计划|审查计划|检查计划|"
                               r"checkpoint|review plan)\s*[:：](?:\*{2})?\s*", re.I)
_CHECK_PLAN = re.compile(
    r"(?:(?:但(?:是)?|不过|还|现在|首先|接下来|下一步|这版|本轮|我(?:们)?)\s*)*"
    r"(?:应当|应该|应|需(?:要)?|准备|打算|会|将|要)?"
    r"(?:先|再|重点|直接|逐项|逐页|进一步|继续)*(?:核对|核查|核实|查阅|查看|检查|检索|对照|阅读|读取|读|确认)"
    r"(?!结果|发现|出|了|完|后|无误|失败|到)"
    r"|(?:(?:i|we)(?:\s+(?:will|shall|need to|plan to)|['’]ll)|let(?:['’]s| me))\s+"
    r"(?:(?:first|then)\s+)?(?:check|verify|inspect|read|review|compare|look)\b", re.I)
_REVIEW_FINDING = re.compile(
    r"可见|(?:可(?:以)?|能(?:够)?)(?:看出|确认|确定|得出|断定)|"
    r"发现|显示|表明|证实|揭示|观察到|看出|缺少|缺失|有误|不一致|"
    r"建议|应为|应当?改|需要?补|请(?:将|把|改|补|修)|改(?:为|成)")


def split_deepseek_reply(text, *, review=False):
    """返回 (可交正文, None) 或 ('', 未完成的公开进度)。审查席另拒收纯核对计划。"""
    if not isinstance(text, str):
        return text, None
    if not _DSML_TAG.search(text):
        progress = _deepseek_check_plan(text) if review else None
        return ("", progress) if progress is not None else (text, None)
    # 从最后一个已闭合 Markdown 围栏后查找。未闭合围栏里的调用也是示例。
    fence, offset = "", 0
    for mark in re.finditer(r"^ {0,3}(\x60{3,}|~{3,})([^\r\n]*)", text, re.M):
        if not fence:
            fence = mark[1]
        elif mark[1].startswith(fence) and not mark[2].strip():
            fence, offset = "", mark.end()
    first = _DSML_TAG.search(text, offset)
    if fence or not first or not is_deepseek_tool_only(text[first.start():]):
        return text, None
    before = text[:first.start()]
    prefix = before.rstrip()
    if not prefix:
        return "", ""
    line = before.rsplit("\n", 1)[-1]
    if (line.lstrip().startswith(">") or line.startswith(("    ", "\t"))
            or re.search(r"(?:示例|例子|例如|举例|原样如下|example|e\.g\.)\s*[:：]?$", prefix, re.I)):
        return text, None
    progress = _deepseek_check_plan(prefix)
    return ("", progress) if progress is not None else (prefix, None)


def _deepseek_check_plan(text):
    # 只有每一分句都是待做的检查或待回答的问题，才降为进度。
    # 已经给出的发现、修正建议或表决行即使紧随核对计划，也应完整保留。
    progress = _CHECKPOINT_LABEL.sub("", text.strip(), count=1)
    clauses = [s.strip(" \t-*•") for s in re.split(r"[。；;！!？?，,\n]+|\.(?=\s|$)", progress) if s.strip()]
    for i, clause in enumerate(clauses):
        # “表 2 是否…”可延续前一句计划；“表 2 未说明是否…”或“核对后发现…”
        # 已经在陈述检查结果。孤立出现的 whether/是否 不能作为计划标志。
        if re.search(r"已(?:经)?(?:核|确认|查|发现)|(?:后|时)发现|没有说明|未(?:注明|说明|标出)", clause):
            return None
        # “检查表 2 显示数值有误”有发现；“检查表 2 是否显示…”还在提问。
        assertion = re.split(r"是否|能否|有没有", clause, maxsplit=1)[0]
        if _REVIEW_FINDING.search(assertion):
            return None
        # “这版应已…，但我需要确认…”中的预计进度仍待核实；单独的判断照常保留。
        if (i == 0 and len(clauses) > 1 and _CHECK_PLAN.match(clauses[1])
                and re.match(r"^(?:这版|新版|当前版本|本版)(?:应(?:该)?|可能|预计)已", clause)):
            continue
        if (_CHECK_PLAN.match(clause) or re.match(r"^(?:是否|能否|whether\b)", clause, re.I)
                or (i and re.search(r"是否|能否", clause))):
            continue
        return None
    return progress if clauses else None


class DeepSeekAgent(Agent):
    """DeepSeek Harness 自带的命令行 dsh，用 headless 模式：一次一问、输出 JSON 事件、按会话 ID 续接。

    - 权限：只读用 read-only 预设及本轮文件范围守卫。可写用 workspace-write 预设并用 --add-dir 放行共享工作区和用户指定的目录；
      --approval-policy never（不会弹出确认等人）。
    - 模型：headless 没有选模型的参数，用 --patch 叠一层只改 agent-default-model 的配置。
    - 登录：headless 默认只认环境变量 DEEPSEEK_API_KEY；cfg["use_desktop_login"] 为 true 时，
      再叠一层补丁打开凭据和 DeepSeek 账号插件，沿用桌面版的登录（需要用户在设置里明确同意）。
    """
    key, label, color = "deepseek", "DeepSeek", "#4d6bfe"
    SCOPED_FILE_WRITES = True
    short = "DeepSeek"
    SETTINGS = {"use_desktop_login": "让 DeepSeek 沿用 DeepSeek Harness 桌面版的登录",
                "prefer_next": "DeepSeek Harness 官方版和社区版 DSH NEXT 都装了、又都没开时，优先用 DSH NEXT"}
    PROJECT_FOLDER = PROJECT_NAME = "圆桌deepseek"
    LEGACY_PROJECT_FOLDER = LEGACY_PROJECT_NAME = "三方会谈deepseek"
    APP_DIR = os.path.expandvars(r"%LOCALAPPDATA%\Programs\DeepSeek Harness")
    NEXT_DIR = os.path.expandvars(r"%LOCALAPPDATA%\Programs\DSH NEXT")
    # 两个版本（同一套 dsh 命令行、同一个 ~/.dsh 数据目录，会话互通）：名字、程序名、命令行入口（在 app.asar 里）
    EDITIONS = (
        ("official", "DeepSeek Harness", "DeepSeek Harness.exe",
         ("dsh", "node_modules", "@deepseek-ai", "dsh-desktop-host", "lib", "cli.js")),
        ("next", "DSH NEXT", "DSH NEXT.exe", ("lib", "desktop-cli.js")),
    )
    EXE_NAMES = ("DeepSeek Harness.exe", "DSH NEXT.exe")
    # 模型 + 思考强度，值写成 “模型@强度”（和 Claude 一样）；会话只按模型区分
    LEVELS = ["off", "low", "high", "max"]          # DeepSeek Harness 自己的四档：不思考 / 低 / 高（默认）/ 最高
    FAMILIES = [("deepseek-flash", "DeepSeek-V4.1-Flash"), ("deepseek-v4-pro", "DeepSeek-V4-Pro")]

    @staticmethod
    def _registry_dirs(name):
        """“已安装的应用”里登记的安装位置（装到别处时用）。"""
        if os.name != "nt":
            return []
        import winreg
        out = []
        for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(root, r"Software\Microsoft\Windows\CurrentVersion\Uninstall") as k:
                    for i in range(winreg.QueryInfoKey(k)[0]):
                        try:
                            with winreg.OpenKey(k, winreg.EnumKey(k, i)) as sub:
                                if str(winreg.QueryValueEx(sub, "DisplayName")[0]).startswith(name):
                                    out.append(str(winreg.QueryValueEx(sub, "InstallLocation")[0]))
                        except OSError:
                            continue
            except OSError:
                continue
        return out

    def editions(self):
        """装了的版本：[(版本, 名字, 程序, 命令行入口)]。config 写了 app_dir 时只看那个文件夹。"""
        found = []
        for key, name, exe, cli in self.EDITIONS:
            if self.cfg.get("app_dir"):
                dirs = [self.cfg["app_dir"]]
            else:
                default = self.APP_DIR if key == "official" else self.NEXT_DIR
                dirs = [default] if os.path.exists(os.path.join(default, exe)) else [default] + self._registry_dirs(name)
            for base in dirs:
                e = os.path.join(base or "", exe)
                if base and os.path.exists(e) and os.path.exists(os.path.join(base, "resources", "app.asar")):
                    found.append((key, name, e, os.path.join(base, "resources", "app.asar", *cli)))
                    break
        return found

    def edition(self):
        """这次用哪个版本：只装了一个就用它；两个都装了时用开着的那个，都开着或都没开按设置（默认官方版）。"""
        eds = self.editions()
        if len(eds) <= 1:
            return eds[0] if eds else None
        wins = window_process_paths()
        up = [e for e in eds if os.path.normcase(e[2]).lower() in wins]
        if len(up) == 1:
            return up[0]
        want = "next" if self.cfg.get("prefer_next") else "official"
        return next((e for e in eds if e[0] == want), eds[0])

    def _paths(self):
        ed = self.edition()
        if ed:
            return ed[2], ed[3]
        base = self.cfg.get("app_dir") or self.APP_DIR
        return (os.path.join(base, "DeepSeek Harness.exe"),
                os.path.join(base, "resources", "app.asar", *self.EDITIONS[0][3]))

    def find(self):
        # 命令行入口在 app.asar 里面（Electron 能直接读），这里只检查程序本身和 asar 包
        ed = self.edition()
        return ed[2] if ed else None

    def note(self, exe):
        if not exe:
            return "未找到 DeepSeek Harness（官方版或社区版 DSH NEXT）"
        name = "DSH NEXT" if os.path.basename(exe).lower() == "dsh next.exe" else "DeepSeek Harness"
        return f"使用 {name} 自带的 dsh 命令行（headless）"

    def bases(self):
        return [b for b, _ in self.FAMILIES]

    def models(self):
        return [f"{b}@{lv}" for b in self.bases() for lv in self.LEVELS]

    def normalize(self, model):
        """没写强度的旧值（“deepseek-flash”）按默认的 high 处理。"""
        if model and "@" not in model and model in self.bases():
            return f"{model}@high"
        return model

    def default_model(self):
        m = self.normalize(self.cfg.get("model"))
        return m if m in self.models() else f"{self.bases()[0]}@high"

    def status(self, procs=None):
        s = super().status(procs)
        # short：参会条上显示的短名字（下拉框里用全名）；default：默认思考强度
        s["families"] = [{"base": b, "label": l, "short": l.replace("DeepSeek-", "").replace("-", " "),
                          "levels": self.LEVELS, "default": "high", "sep": "@", "word": "思考"} for b, l in self.FAMILIES]
        try:
            s["pending_projects"] = len(self.projects(self.project_path())._pending())   # 还没挂进桌面版项目的对话数
        except Exception:
            s["pending_projects"] = 0
        return s

    def session_key(self, model):
        return super().session_key((self.normalize(model) or "").split("@")[0] or None)

    def session_name(self, model):
        return super().session_name((self.normalize(model) or "").split("@")[0])

    def sync_project_title(self, folder):
        pr = self.projects(folder)
        if "(title)" in pr.missing() and not pr.flush(title_only=True):
            pr.start_waiter()

    def projects(self, folder=None):
        return DshProjects(folder or self.project_dir(ROOT), self.project_name(),
                           home=self.cfg.get("dsh_home"), pending_file=self.cfg.get("projects_pending_file"),
                           default_titles=self.default_project_names())

    def _register_project(self, sid):
        """新会话挂进桌面版的“圆桌deepseek”项目（cfg["register_project"] 为 false 时不挂）。失败不影响回答。"""
        if _worktree() or self.cfg.get("register_project", True) is False:
            return
        try:
            self.projects().add(sid)
        except Exception:
            pass

    # ---------- 余额（DeepSeek 是按量付费，显示账户余额而不是订阅额度） ----------
    _usage_lock = threading.Lock()
    _balance_stale = False
    BALANCE_PLUGIN = os.path.join(ROOT, "tools", "dsh_balance.mjs")
    BALANCE_MAX_AGE = 300

    def usage(self, max_age=None):
        """账户余额，缓存 5 分钟（每次 DeepSeek 回答完会让缓存过期，下次显示最新余额）。"""
        max_age = self.BALANCE_MAX_AGE if max_age is None else max_age
        stale = lambda u: not u or DeepSeekAgent._balance_stale or time.time() - u.get("at", 0) > max_age
        u = USAGE.get("deepseek")
        if stale(u):
            with self._usage_lock:
                u = USAGE.get("deepseek")
                if stale(u):
                    last = getattr(self, "_last_usage_fail", None)
                    if last and time.time() - last[0] < 60:
                        return last[1]
                    try:
                        bal = self.balance()
                    except AgentError as e:
                        err = {"ok": False, "note": f"余额查询失败：{str(e).split(RAW_MARK)[0][:200]}"}
                        self._last_usage_fail = (time.time(), err)
                        return err
                    if bal is None:
                        err = {"ok": False, "note": "余额：需要先登录（API Key 或沿用桌面版登录）"}
                        self._last_usage_fail = (time.time(), err)
                        return err
                    self._last_usage_fail = None
                    DeepSeekAgent._balance_stale = False
                    USAGE.set("deepseek", {"balance": bal})
                    u = USAGE.get("deepseek")
        return self.balance_view(u.get("balance") or {}, u.get("at"))

    @staticmethod
    def _money(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return 0.0

    @classmethod
    def balance_view(cls, bal, at=None):
        """{"wallets": [{"currency","total","topped_up","granted"}]} → 用量面板的格式。"""
        sym = {"CNY": "¥", "USD": "$"}
        out = []
        for w in bal.get("wallets") or []:
            total = cls._money(w.get("total"))
            if total == 0 and w.get("currency") != "CNY" and len(bal["wallets"]) > 1:
                continue                     # 没钱的外币钱包不占一行
            parts = []
            if cls._money(w.get("topped_up")):
                parts.append(f"充值 {cls._money(w.get('topped_up')):.2f}")
            if cls._money(w.get("granted")):
                parts.append(f"赠送 {cls._money(w.get('granted')):.2f}")
            val = f"{sym.get(w.get('currency'), (w.get('currency') or '') + ' ')}{total:.2f}" + (f"（{' + '.join(parts)}）" if len(parts) > 1 else "")
            out.append({"name": "余额", "value": val, "low": total < 5})
        if not out:
            return {"ok": False, "note": "接口没有返回余额"}
        return {"ok": True, "windows": out, "at": at, "note": "", "top_up": bal.get("top_up") or "https://platform.deepseek.com/top_up"}

    def balance(self, timeout=60):
        """查一次余额。有 DEEPSEEK_API_KEY 用开放平台的 /user/balance；同意沿用桌面登录时，
        让 DeepSeek Harness 自己的账号插件去查（tools/dsh_balance.mjs，登录凭据不出它的进程）。
        都没有返回 None。"""
        key = None if self.uses_desktop_account() else os.environ.get("DEEPSEEK_API_KEY")
        if key:
            import urllib.request
            req = urllib.request.Request("https://api.deepseek.com/user/balance",
                                         headers={"Authorization": "Bearer " + key, "Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    data = json.loads(r.read().decode("utf-8"))
            except Exception as e:
                raise AgentError(f"开放平台没有回应（{type(e).__name__}）")
            return {"wallets": [{"currency": b.get("currency"), "total": b.get("total_balance"),
                                 "topped_up": b.get("topped_up_balance"), "granted": b.get("granted_balance")}
                                for b in data.get("balance_infos") or []]}
        if not self.uses_desktop_account():
            return None
        electron, cli = self._paths()
        if not self.find() or not os.path.exists(self.BALANCE_PLUGIN):
            raise AgentError("找不到 DeepSeek Harness")
        from urllib.parse import quote
        uri = "file:///" + quote(os.path.realpath(self.BALANCE_PLUGIN).replace("\\", "/"), safe="/:")
        lines = []
        for pid in ("authorization", "deepseek-account", "credentials"):
            lines += [f"- id: {pid}", "  disabled: false"]
        lines += ["- id: headless-runner", "  disabled: true",            # 不跑任务、不调用模型
                  "- insert:", "    - id: roundtable-balance", f"      name: '{uri}'"]
        fd, patch = tempfile.mkstemp(prefix="dsh_balance_", suffix=".yml")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        try:
            r = subprocess.run([electron, "--expose-internals", cli, "--profile", "headless", "--patch", patch],
                               capture_output=True, timeout=timeout, cwd=tempfile.gettempdir(),
                               env=dict(os.environ, ELECTRON_RUN_AS_NODE="1"),
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise AgentError("查询超时")
        except OSError as e:
            raise AgentError(f"启动 DeepSeek Harness 失败：{e}")
        finally:
            try:
                os.remove(patch)
            except OSError:
                pass
        return self.parse_balance(r.stdout.decode("utf-8", "replace"))

    @staticmethod
    def parse_balance(out):
        ev = None
        for line in out.splitlines():
            try:
                x = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(x, dict) and x.get("type") == "roundtable-balance":
                ev = x
        if ev is None:
            raise AgentError("DeepSeek Harness 没有返回余额")
        if ev.get("error"):
            raise AgentError(ev["error"])
        if not ev.get("signedIn"):
            return None
        b = ev.get("balance") or {}
        if b.get("status") != "ready":
            raise AgentError("账号接口暂时没有返回余额")
        wallets = {}
        for kind, rows in (("topped_up", b.get("value") or []), ("granted", b.get("bonusWallets") or [])):
            for w in rows:
                c = w.get("currency")
                cur = wallets.setdefault(c, {"currency": c, "topped_up": 0.0, "granted": 0.0})
                try:
                    cur[kind] += float(w.get("balance") or 0)
                except (TypeError, ValueError):
                    pass
        for w in wallets.values():
            w["total"] = w["topped_up"] + w["granted"]
        order = sorted(wallets.values(), key=lambda w: (w["currency"] != "CNY", w["currency"] or ""))
        return {"wallets": order, "top_up": ((ev.get("links") or {}).get("topUpUrl"))}

    def uses_desktop_account(self):
        mode = self.app_config.get("deepseek_backend", "auto")
        return mode == "desktop" or (mode == "auto" and bool(self.cfg.get("use_desktop_login")))

    def connection_kind(self):
        if self.uses_desktop_account():
            return "desktop_account"
        return "api_key" if os.environ.get("DEEPSEEK_API_KEY") else "unknown"

    def logout_kind(self):
        return None if self.connection_kind() == "api_key" else super().logout_kind()

    def running(self, procs, windows=None):
        """DeepSeek 桌面版（官方版或 DSH NEXT，哪个都行）开着没有（圆桌自己起的命令行进程没有窗口，不算）。"""
        if self.connection_kind() == "api_key" or self.app_config.get("deepseek_backend") == "local":
            return True, ""
        eds = self.editions()
        exes = [os.path.normcase(e[2]).lower() for e in eds] or [os.path.normcase(self._paths()[0]).lower()]
        name = " / ".join(e[1] for e in eds) or "DeepSeek Harness"
        if not any(p in exes for p in procs):
            return False, f"{name} 没有在后台打开，打开后几秒内自动恢复"
        wins = window_process_paths() if windows is None else windows
        if not any(x in wins for x in exes):
            return False, f"{name} 没有在后台打开，打开后几秒内自动恢复"
        return True, ""

    def check_login(self, timeout=30):
        """没有 API Key、也没同意沿用桌面登录：肯定用不了（不实际调用、不读任何凭据）。其他情况查不了，返回 None。"""
        if os.environ.get("DEEPSEEK_API_KEY") or self.uses_desktop_account():
            return None
        return False

    LOGOUT_IN_APP = True

    def start_login(self):
        """打开 DeepSeek Harness 桌面版（账号、模型都在它的设置里）；命令行方式另外需要 API Key 或用户同意沿用桌面登录。"""
        exe = self.find()
        if not exe:
            raise AgentError("没有找到 DeepSeek Harness")
        subprocess.Popen([exe], creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
        return ("已打开 DeepSeek Harness。圆桌调用它的命令行时，需要环境变量 DEEPSEEK_API_KEY，"
                "或在 ⚙ 设置里勾选“沿用 DeepSeek Harness 桌面版的登录”。设置好后点“我已登录”。")

    def _model_lines(self, model, effort):
        provider = self.cfg.get("provider") or ("deepseek-account" if self.uses_desktop_account() else "deepseek-official")
        return ["- id: agent-default-model", "  config:", f"    provider: {provider}", f"    model: {model}"]

    def _patch_file(self, model, effort=None, *, answer_timeout=None, readonly_roots=None):
        """生成本次启动的模型、登录及工具权限补丁。调用方在进程退出后删除。"""
        # 沿用桌面版登录时走账号通道（deepseek-account，和桌面版一样按账号余额计费）；否则走 API Key 通道
        lines = self._model_lines(model, effort)
        if effort:
            lines.append(f"    reasoningEffort: {effort}")
        if self.uses_desktop_account():
            for pid in ("authorization", "deepseek-account", "credentials"):
                lines += [f"- id: {pid}", "  disabled: false"]
        if getattr(_LOCAL, "deepseek_debate_opening", False):
            # 设置了回答时限时，预留至少一半时间成稿；不限时时只按工具步数收稿。
            opening_budget = None if answer_timeout is None else min(180, answer_timeout / 2)
            plugin = (Path(ROOT) / "tools" / "dsh_debate_opening.mjs").as_uri()
            lines += ["- insert:", "    - id: roundtable-debate-opening", f"      name: {json.dumps(plugin)}",
                      "      config:", f"        budgetSeconds: {json.dumps(opening_budget)}"]
            if getattr(_LOCAL, "deepseek_web_first", False):
                lines.append("        webFirst: true")
        if readonly_roots is not None:
            scope_plugin = Path(ROOT, "tools", "dsh_read_scope.mjs")
            if not scope_plugin.is_file():
                raise AgentError("缺少 DeepSeek 只读范围组件，无法安全启动本轮")
            # DSH may continue with an inactive optional plugin. The runner itself
            # must wait for the guard to install before it can start a model turn.
            lines += ["- id: headless-runner", "  inject: [headlessStartup, roundtableReadScope]",
                      "- id: tool-executor-native", "  disabled: false",
                      "- id: tool-executor-ptc", "  disabled: true",    # Only scoped native tools are served.
                      "- id: agent-instructions", "  disabled: true",   # Automatically reads ancestor/global files.
                      "- id: skill-filesystem", "  disabled: true",    # Automatically discovers local skill files.
                      "- insert:", "    - id: roundtable-read-scope",
                      f"      name: {json.dumps(scope_plugin.as_uri())}", "      config:",
                      f"        roots: {json.dumps(readonly_roots, ensure_ascii=False)}"]
        fd, path = tempfile.mkstemp(prefix="dsh_patch_", suffix=".yml")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        return path

    def _ask(self, prompt, workspace, write, timeout, handle, model, key):
        electron, cli = self._paths()
        if not self.find():
            raise AgentError("找不到 DeepSeek Harness")
        model = self.normalize(model) or self.default_model()
        check_model(model)
        mbase, _, effort = model.partition("@")
        if effort and effort not in self.LEVELS and model not in self.models():
            raise AgentError(f"DeepSeek 没有这个思考强度：{effort}")
        cwd = self.execution_dir(workspace)
        patch = self._patch_file(mbase, effort or None, answer_timeout=timeout,
                                 readonly_roots=None if write else _read_roots(workspace, cwd))
        env = dict(os.environ if write else _readonly_env("deepseek"), ELECTRON_RUN_AS_NODE="1")
        if self.cfg.get("dsh_home"):
            env["DSH_HOME"] = str(self.cfg["dsh_home"])
        try:
            base = [electron, "--expose-internals", cli, "--profile", "headless", "--patch", patch, "--json",
                    "--permission-mode", "workspace-write" if write else "read-only", "--approval-policy", "never"]
            if write:
                dirs = [workspace] if not _worktree() and os.path.normcase(cwd) != os.path.normcase(workspace) else []
                for d in dirs + _extra_dirs():
                    base += ["--add-dir", d]
            sid = _store().get(key)
            if sid:
                try:
                    return self._run_events(base + ["--session-id", sid, "-"], prompt, cwd, timeout, handle, env, key, model)
                except (AgentCancelled, AgentTimeout):
                    raise
                except AgentError as e:
                    if str(e).startswith(self.LOCKED_MSG):
                        # 旧对话被桌面版占着：先试“完整复制一份”接着聊（像 Codex 的分叉，上下文一点不丢）
                        new = self.copy_session(sid)
                        if new:
                            try:
                                _store().set(key, new, self.session_name(model))
                                out = self._run_events(base + ["--session-id", new, "-"], prompt, cwd, timeout, handle, env, key, model)
                                _notice(self.COPIED_NOTE.strip())
                                return out
                            except (AgentCancelled, AgentTimeout, DeepSeekToolOnlyReply):
                                raise
                            except AgentError:
                                _store().set(key, sid, self.session_name(model))   # 复制的那份不能用：退回下面的摘要接续
                        # 复制不了：开个新对话，先把旧对话的问答整理好交给它读
                        note = self.handoff(sid, cwd)
                        out = self._run_events(base + ["-"], _opening(prompt, prefix=note), cwd, timeout, handle, env, key, model)
                        _notice("原来的 DeepSeek 对话正在 DeepSeek Harness 桌面版里打开着，被它占用；"
                                "已经开了一个新对话接着聊，并把之前聊过的内容交给它了。")
                        return out
                    if not re.search(r"unknown (?:session|id)|session[^\n]{0,40}not found|no such session", str(e), re.I):
                        raise
                    # 会话被删掉了，新建一个
            return self._run_events(base + ["-"], _opening(prompt), cwd, timeout, handle, env, key, model)
        finally:
            try:
                os.remove(patch)
            except OSError:
                pass

    @staticmethod
    def _opening_checkpoint(stdout, cwd=None, *, completed=False):
        """只从本次 NDJSON 的完整公开 text 记录恢复独立声明，不读思考、工具或最终错误。"""
        body, sid = "", ""
        header_seen = False
        fence, finished_body = "", ""
        tool_depth = 0
        for raw in io.BytesIO(stdout):
            if not raw.endswith(b"\n"):
                break
            try:
                event = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "session":
                native = event.get("sessionId")
                here = event.get("cwd")
                if (cwd is not None and not header_seen and not event.get("truncated") and isinstance(native, str)
                        and re.fullmatch(r"session-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", native)
                        and isinstance(here, str) and os.path.isabs(here) and "\0" not in here
                        and os.path.normcase(os.path.realpath(here)) == os.path.normcase(os.path.realpath(cwd))):
                    sid = native
                else:
                    sid = ""
                header_seen = True
            elif kind == "final":
                if not completed:
                    return "", ""
                reason = event.get("reason")
                finished_body = body if isinstance(reason, dict) and reason.get("kind") in ("completed", "stop") else ""
                body, fence, tool_depth = "", "", 0
            elif kind == "status":
                if event.get("phase") == "turn_start":
                    body, fence, tool_depth = "", "", 0
                elif event.get("phase") == "turn_end":
                    reason = event.get("reason")
                    if not isinstance(reason, dict) or reason.get("kind") != "completed":
                        if not completed:
                            return "", ""
                        body, fence, tool_depth = "", "", 0
            elif kind == "text" and not event.get("truncated") and isinstance(event.get("text"), str):
                for line in event["text"].splitlines():
                    if not fence and (tool_depth or _DSML_TAG.search(line)):
                        for tag in _DSML_TAG.finditer(line):
                            tool_depth = max(0, tool_depth + (-1 if tag["close"] else 1))
                        continue  # 参数里即使出现独立的“阶段结论”也不是公开声明。
                    mark = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
                    if mark:
                        if not fence:
                            fence = mark[1]
                        elif mark[1].startswith(fence) and not mark[2].strip():
                            fence = ""
                        continue
                    if fence or not line.startswith("阶段结论："):
                        continue
                    candidate = line.removeprefix("阶段结论：").strip()
                    if (not candidate.isprintable() or not any(c.isalnum() for c in candidate)
                            or candidate.rstrip("。.!！… ") in ("无", "暂无", "待定", "待核实", "待核查", "尚无结论")
                            or re.match(r"^(?:表决稿?|立场|需要用户决定)[：:]", candidate)
                            or re.fullmatch(r"(?:(?:接下来)?我(?:会|将|准备)|正在)(?:先|继续|进一步)?"
                                            r"(?:查阅|阅读|查看|核查|检查|检索|搜索|分析)[^，,。；;：:！？!?]*[。.!！]?",
                                            candidate)):
                        continue
                    body = candidate
        return (finished_body if completed else body), sid

    def _run_events(self, cmd, text, cwd, timeout, handle, env, key, model):
        checkpoint = None
        def check_stdout(stdout):
            nonlocal checkpoint
            checkpoint = self._opening_checkpoint(stdout, cwd)

        capture = {"timeout_stdout": check_stdout} if getattr(_LOCAL, "deepseek_debate_opening", False) else {}
        try:
            out, _ = _run(cmd, text, cwd, timeout, handle, env=env, **capture)
        except AgentCancelled:
            raise
        except AgentTimeout:
            if handle and handle.cancelled:
                raise AgentCancelled("已取消")
            if not checkpoint or not checkpoint[0]:
                raise
            body, sid = checkpoint
            if "--session-id" in cmd and sid != cmd[cmd.index("--session-id") + 1]:
                sid = ""
            if sid:
                try:
                    path = self.session_file(sid)
                    if not path or not os.path.isfile(path):
                        sid = ""
                except OSError:
                    sid = ""
            if handle and handle.cancelled:
                raise AgentCancelled("已取消")
            if sid and _store().get(key) != sid:
                _store().set(key, sid, self.session_name(model))
                self._register_project(sid)
            _stats().update(_session_id=sid, _deepseek_stage_timeout=True)
            DeepSeekAgent._balance_stale = True
            return f"【阶段结论，超时未完成核查】\n阶段结论：{body}"
        except AgentError as e:
            # 退出码非 0 时也看看事件里给的错误原因
            msg = str(e)
            raw = msg.split(RAW_MARK, 1)[1] if RAW_MARK in msg else msg
            if re.search(r"already owned by an active write handle", raw, re.I):
                raise AgentError(self.LOCKED_MSG + RAW_MARK + raw[-3000:]) from e
            reason = self._final_error(raw)
            if not reason:
                # 不是 JSON 事件、而是命令行自己报的错（“dsh: ……”），取出那一句
                m = re.search(r"^dsh:\s*(.+)$", raw, re.M)
                reason = m.group(1).strip()[:300] if m else None
            if reason:
                raise AgentError(f"DeepSeek 出错：{reason}" + RAW_MARK + raw[-3000:]) from e
            raise
        return self._parse_events(out, key, model)

    COPIED_NOTE = ("原来的 DeepSeek 对话正在 DeepSeek Harness 桌面版里打开着，被它占用；"
                   "已经把它完整复制了一份（名字带“（续）”）接着聊，之前的内容都带过去了。")

    def copy_session(self, sid):
        """把被桌面版占着的会话完整复制成一个新会话（新 ID），返回新 ID；做不到返回 None。

        DeepSeek Harness 的会话记录是 ~/.dsh/sessions/<目录>/<会话ID>/session.v4.jsonl.zstd：
        第一帧必须正好是一行会话头，后面是事件。复制时换掉会话 ID，标题后面加“（续）”。
        桌面版的写锁是按会话目录加的，新目录不受影响，所以能接着往里写，上下文完整。"""
        path = self.session_file(sid)
        if not path:
            return None
        try:
            with open(path, "rb") as f:
                raw = f.read()
            packed = path.endswith(".zstd")
            if packed:
                from compression import zstd       # Python 3.14 自带
                raw = zstd.decompress(raw)
            text = raw.decode("utf-8")
            new = "session-" + str(uuid.uuid4())
            lines = []
            for line in text.replace(sid, new).splitlines():
                if line.startswith('{"type":"session/title"'):
                    try:
                        e = json.loads(line)
                        t = (e.get("data") or {}).get("title")
                        if isinstance(t, str) and not t.endswith("（续）"):
                            e["data"]["title"] = t + "（续）"
                            line = json.dumps(e, ensure_ascii=False, separators=(",", ":"))
                    except (ValueError, TypeError, AttributeError):
                        pass
                lines.append(line)
            if not lines or not lines[0].startswith('{"type":"session"'):
                return None
            head, rest = lines[0] + "\n", "\n".join(lines[1:]) + ("\n" if len(lines) > 1 else "")
            folder = os.path.join(os.path.dirname(os.path.dirname(path)), new)
            os.makedirs(folder)
            out = os.path.join(folder, os.path.basename(path))
            with open(out, "wb") as f:
                if packed:
                    f.write(zstd.compress(head.encode("utf-8")))
                    if rest:
                        f.write(zstd.compress(rest.encode("utf-8")))
                else:
                    f.write((head + rest).encode("utf-8"))
            return new
        except Exception:
            return None

    HANDOFF_INLINE = 8000          # 交接内容直接放进第一条消息的上限（字数），完整记录另存文件

    def session_file(self, sid):
        """旧会话的记录文件（~/.dsh/sessions/<目录>/<会话>/session.*.jsonl[.zstd]）。"""
        home = self.cfg.get("dsh_home") or os.path.join(os.path.expanduser("~"), ".dsh")
        hits = sorted(glob.glob(os.path.join(home, "sessions", "*", glob.escape(sid), "session*.jsonl*")),
                      key=os.path.getmtime, reverse=True)
        return hits[0] if hits else None

    @staticmethod
    def read_turns(path):
        """从会话记录里取出每一轮“用户问了什么 / DeepSeek 最后怎么答的”（不含思考过程和工具细节）。"""
        with open(path, "rb") as f:
            raw = f.read()
        if path.endswith(".zstd"):
            try:
                from compression import zstd       # Python 3.14 自带
            except ImportError:
                return []
            raw = zstd.decompress(raw)
        turns, cur = [], None
        for line in raw.decode("utf-8", "replace").splitlines():
            try:
                e = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            t, d = e.get("type"), e.get("data") or {}
            if t == "user/message" and (d.get("source") or {}).get("kind") == "user":
                text = "".join(c.get("text", "") for c in d.get("content") or [] if c.get("type") == "text")
                if text.startswith(PREAMBLE_HEADS):
                    text = text.split("\n\n", 1)[1] if "\n\n" in text else ""
                cur = {"user": text.strip(), "answer": ""}
                turns.append(cur)
            elif t == "assistant/message" and cur is not None:
                texts = [c.get("text", "") for c in ((d.get("message") or {}).get("content") or []) if c.get("type") == "text"]
                if texts and texts[-1].strip():
                    last = texts[-1].strip()
                    cur["answer"], _ = split_deepseek_reply(last)
        return turns

    def handoff(self, sid, cwd):
        """把旧对话整理成交接记录：完整内容存成文件，最近的部分直接放进新对话的第一条消息。"""
        path = self.session_file(sid)
        turns = self.read_turns(path) if path else []
        if not turns:
            return (f"（说明：你之前和用户在另一个对话（{sid}）里聊过，但那份记录读不出来。"
                    "如果下面的问题需要之前的上下文，请先向用户确认。）\n\n")
        blocks = [f"### 第 {i} 轮\n**用户：**\n{t['user']}\n\n**你（DeepSeek）的回答：**\n{t['answer'] or '（这一轮没有文字回答）'}"
                  for i, t in enumerate(turns, 1)]
        full = "\n\n".join(blocks)
        saved = ""
        try:
            d = os.path.join(cwd, "接续记录")
            os.makedirs(d, exist_ok=True)
            saved = os.path.join(d, f"{sid}.md")
            with open(saved, "w", encoding="utf-8") as f:
                f.write(f"# 之前的对话（{sid}）\n\n{full}\n")
        except OSError:
            saved = ""
        shown, used = [], 0
        for b in reversed(blocks):                         # 放不下时保留最近的几轮
            if used + len(b) > self.HANDOFF_INLINE and shown:
                break
            shown.insert(0, b[: self.HANDOFF_INLINE])
            used += len(b)
        cut = len(shown) < len(blocks)
        return ("（说明：这是接着之前的对话继续。之前那个对话在 DeepSeek Harness 桌面版里被占用，没法接着写，"
                "所以换到这个新对话。下面是之前聊过的内容，请先读完再回答这次的问题。"
                + (f"前面还有 {len(blocks) - len(shown)} 轮没放进来，" if cut else "")
                + (f"完整记录在 {saved}，需要时可以去读。" if saved else "") + "）\n\n"
                + "\n\n".join(shown) + "\n\n---\n\n这次的问题：\n")

    LOCKED_MSG = ("这个对话正在 DeepSeek Harness 桌面版里打开着，被桌面版占用，圆桌没法接着往里写。"
                  "在桌面版里点开别的对话（或者把桌面版关掉），再发一次就行。")

    @staticmethod
    def _final_error(raw):
        for line in reversed(raw.splitlines()):
            try:
                ev = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            err = ((ev.get("reason") or {}).get("error") or {}) if isinstance(ev, dict) else {}
            if err.get("message"):
                return f"{err.get('code') + '：' if err.get('code') else ''}{err['message']}"
        return None

    def _parse_events(self, out, key, model):
        sid, final, texts, usage = None, None, [], None
        for line in out.splitlines():
            try:
                ev = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if not isinstance(ev, dict):
                continue
            t = ev.get("type")
            if t == "session" and ev.get("sessionId"):
                sid = ev["sessionId"]
            elif t == "final":
                final = ev
            elif t in ("message", "assistant", "text") and isinstance(ev.get("text"), str):
                texts.append(ev["text"])
            if isinstance(ev.get("usage"), dict):
                usage = ev["usage"]
        if sid and _store().get(key) != sid:
            _store().set(key, sid, self.session_name(model))
            self._register_project(sid)
        if usage:
            inp = usage.get("inputTokens") or usage.get("input_tokens") or 0
            cache = usage.get("cacheReadTokens") or usage.get("cache_read_tokens") or usage.get("cachedInputTokens") or 0
            # dsh 报的 inputTokens 有时不含命中缓存的部分（缓存比输入还多），这时总输入 = 两者相加，免得显示 290% 这种命中率
            total = inp if cache <= inp else inp + cache
            win = self.cfg.get("context_window")
            _stats().update({"context_tokens": total, "context_window": win, "context_pct": pct(total, win),
                             "cache_pct": pct(cache, total)})
        if final is None:
            raise AgentError("DeepSeek 没有给出结束事件" + RAW_MARK + out[-3000:])
        reason = final.get("reason") or {}
        if reason.get("kind") == "error":
            err = reason.get("error") or {}
            raise AgentError(f"DeepSeek 出错：{err.get('code') + '：' if err.get('code') else ''}{err.get('message', '')}"
                             + RAW_MARK + out[-3000:])
        DeepSeekAgent._balance_stale = True           # 花了钱，下次显示时重新查余额
        text = final.get("text") or (texts[-1] if texts else "")
        text, body = split_deepseek_reply(text)
        if body is not None:
            if not body:
                body, _ = self._opening_checkpoint(out.encode("utf-8") + b"\n", completed=True)
            raise DeepSeekToolOnlyReply(body)
        return text or "（DeepSeek 没有给出文字回复）"


def _is_batch(exe):
    return Path(exe).suffix.lower() in (".cmd", ".bat") or Path(exe).name.lower() in ("cmd", "cmd.exe")


def _gemini_entry(exe):
    if not _is_batch(exe):
        return [exe]
    # Resolve only the official package beside the npm shim. Never execute or parse the batch file.
    package = Path(exe).resolve().parent / "node_modules" / "@google" / "gemini-cli"
    try:
        meta = json.loads((package / "package.json").read_text(encoding="utf-8"))
        entry = meta.get("bin")
        if isinstance(entry, dict):
            entry = entry.get("gemini")
        if meta["name"] != "@google/gemini-cli" or not isinstance(entry, str):
            raise ValueError("入口描述无效")
        entry = (package / entry).resolve(strict=True)
        if not entry.is_relative_to(package.resolve()) or not entry.is_file() or entry.suffix.lower() not in (".js", ".mjs", ".cjs"):
            raise ValueError("入口路径无效")
    except (OSError, ValueError, TypeError, KeyError) as e:
        raise AgentError("无法定位官方 Gemini CLI 的 JavaScript 入口，请检查 npm 安装或指定独立可执行程序") from e
    node = package.parents[2] / "node.exe"
    if not node.is_file():
        node = shutil.which("node.exe" if os.name == "nt" else "node")
    if not node:
        raise AgentError("找不到运行 Gemini CLI 的 Node.js")
    return [str(node), str(entry)]


class GeminiCliAgent(Agent):
    """官方 Gemini CLI（npm 包 @google/gemini-cli）：gemini -p 无界面模式，一次一问，输出 JSON。

    - 权限：只读用 --approval-mode plan（只读模式）；允许改文件用 auto_edit（自动同意改文件，跑命令仍要确认，
      无界面时等于不跑）。共享工作区和用户指定的目录用 --include-directories 放行。
    - 续接：新会话用 --session-id 指定一个 UUID，之后 --resume <UUID> 接着聊（会话按运行目录存，所以固定在项目文件夹里跑）。
    - 登录：用户自己在终端运行 gemini 用 Google 账号登录一次（或设 GEMINI_API_KEY）。圆桌只看登录文件在不在，不读内容。
    和 Antigravity 二选一：config 的 gemini_backend = "cli"（这个）或 "antigravity"。"""
    key, label, color = "gemini", "Gemini CLI", "#4285f4"
    SCOPED_FILE_WRITES = True
    short = "Gemini"
    PROJECT_FOLDER = PROJECT_NAME = "圆桌gemini"
    LEGACY_PROJECT_FOLDER = LEGACY_PROJECT_NAME = "三方会谈gemini"
    MODELS = ["auto", "pro", "flash", "flash-lite", "gemini-3.8-flash", "gemini-3.5-flash", "gemini-3.1-pro-preview",
              "gemini-3-pro-preview", "gemini-3-flash-preview", "gemini-2.5-pro", "gemini-2.5-flash"]

    def find(self):
        if self.cfg.get("path"):
            return self.cfg["path"]
        for name in ("gemini.exe", "gemini", "gemini.cmd"):
            p = shutil.which(name)
            if p:
                return p
        p = os.path.expandvars(r"%APPDATA%\npm\gemini.cmd")
        return p if os.path.exists(p) else None

    def note(self, exe):
        return "使用官方 Gemini CLI" if exe else "没有装 Gemini CLI（npm install -g @google/gemini-cli）"

    def models(self):
        return list(self.cfg.get("models") or self.MODELS)

    def default_model(self):
        m = self.cfg.get("model")
        return m if m in self.models() else "auto"

    def running(self, procs):
        return True, ""          # 命令行工具，不需要开着什么桌面应用

    def connection_kind(self):
        if os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"):
            return "api_key"
        if any(os.environ.get(k, "").lower() in ("1", "true", "yes")
               for k in ("GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_GCA")):
            return "provider"
        return "account"

    @staticmethod
    def logged_in():
        """只看有没有登录凭据（文件在不在 / 环境变量有没有），不读内容。"""
        if (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
                or any(os.environ.get(k, "").lower() in ("1", "true", "yes")
                       for k in ("GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_GENAI_USE_GCA"))):
            return True
        return os.path.exists(os.path.join(os.path.expanduser("~"), ".gemini", "oauth_creds.json"))

    def check_login(self, timeout=30):
        return self.logged_in()

    @staticmethod
    def creds_file():
        return os.path.join(os.path.expanduser("~"), ".gemini", "oauth_creds.json")

    def logout_kind(self):
        # Gemini CLI 没有退出登录的命令：用户同意后，退出 = 删掉它的 Google 登录文件（只删，不读内容）
        return "cli" if self.connection_kind() == "account" and self.find() and os.path.exists(self.creds_file()) else None

    def logout(self):
        if self.connection_kind() != "account":
            raise AgentError("当前使用环境变量登录，不会移除 Google 账号。")
        f = self.creds_file()
        if not os.path.exists(f):
            raise AgentError("Gemini CLI 现在没有登录")
        old = Agent._login_procs.pop(self.key, None)
        if old is not None and old.poll() is None:
            _kill_tree(old)
        try:
            os.remove(f)
        except OSError as e:
            raise AgentError(f"删不掉登录文件：{e}")
        AUTH.mark(self.key, "已退出登录，点【登录】重新登录")
        return "已退出 Gemini 的 Google 账号 / Signed out"

    def precheck(self):
        # 没登录时 CLI 会停下来问要不要打开浏览器（无界面模式下会卡住），所以先拦住
        return None if self.logged_in() else AUTH_HINTS["gemini"]

    LOGIN_INPUT = b"Y\n"   # 回答 CLI 的“要不要打开浏览器登录？[Y/n]”

    def login_command(self):
        exe = self.find()
        if not exe:
            return None
        if self.connection_kind() != "account":
            return None
        # 让 CLI 在后台走一遍 Google 登录（浏览器里完成），登录好后它顺手回答一句就退出
        return [*_gemini_entry(exe), "-p", "只回复 OK", "-o", "json", "--approval-mode", "plan", "--skip-trust"]

    def start_login(self):
        if not self.find():
            raise AgentError("没有装 Gemini CLI：先重新运行安装（或 npm install -g @google/gemini-cli）")
        super().start_login()
        return "已在浏览器里打开 Google 登录页，用你自己的 Google 账号登录；登录好后这里会自动发现"

    def build_cmd(self, exe, model, write, workspace, sid, new):
        dirs = [] if _worktree() else [workspace] + [d for d in _extra_dirs() if d]
        cmd = [*_gemini_entry(exe), "-p", " ", "-o", "json", "--skip-trust",
               "--approval-mode", "auto_edit" if write else "plan"]
        if dirs:
            if any("," in d for d in dirs):
                raise AgentError("Gemini CLI 的目录参数不能表示含英文逗号的路径，请另选目录")
            cmd += ["--include-directories", ",".join(dict.fromkeys(dirs))]
        if model and model != "auto":
            cmd += ["-m", model]
        cmd += ["--session-id", sid] if new else ["--resume", sid]
        return cmd

    def _ask(self, prompt, workspace, write, timeout, handle, model, key):
        exe = self.find()
        if not exe:
            raise AgentError("没有装 Gemini CLI（npm install -g @google/gemini-cli）")
        cwd = self.execution_dir(workspace)
        env = dict(os.environ if write else _readonly_env("gemini"), NO_BROWSER="true", GEMINI_CLI_NO_RELAUNCH="true")
        sid = _store().get(key)
        if sid:
            try:
                return self._run_once(self.build_cmd(exe, model, write, workspace, sid, False), prompt, cwd, timeout,
                                      handle, env, key, model, sid, False)
            except (AgentCancelled, AgentTimeout):
                raise
            except AgentError as e:
                if not re.search(r"Invalid session identifier|No previous sessions found", str(e), re.I):
                    raise
                # 会话找不到了（被删掉、换了文件夹）：开个新的
        sid = str(uuid.uuid4())
        return self._run_once(self.build_cmd(exe, model, write, workspace, sid, True), _opening(prompt), cwd, timeout,
                              handle, env, key, model, sid, True)

    def _run_once(self, cmd, text, cwd, timeout, handle, env, key, model, sid, new):
        try:
            out, err = _run(cmd, text, cwd, timeout, handle, env=env)
        except AgentError as e:
            msg = str(e)
            raw = msg.split(RAW_MARK, 1)[1] if RAW_MARK in msg else msg
            data = self.parse(raw)
            if data and isinstance(data.get("error"), dict):
                raise AgentError(f"Gemini 出错：{data['error'].get('message', '')}" + RAW_MARK + raw[-3000:]) from e
            raise
        data = self.parse(out)
        if data is None:
            raise AgentError("Gemini CLI 没有返回 JSON" + RAW_MARK + (out or err or "")[-3000:])
        if isinstance(data.get("error"), dict):
            raise AgentError(f"Gemini 出错：{data['error'].get('message', '')}" + RAW_MARK + out[-3000:])
        if new:
            _store().set(key, data.get("session_id") or sid, self.session_name(model))
        stats = data.get("stats") or {}
        try:
            models_ = (stats.get("models") or {})
            inp = sum(((m.get("tokens") or {}).get("prompt") or 0) for m in models_.values())
            cached = sum(((m.get("tokens") or {}).get("cached") or 0) for m in models_.values())
            if inp:
                _stats().update({"context_tokens": inp, "cache_pct": pct(cached, inp)})
        except (AttributeError, TypeError):
            pass
        return (data.get("response") or "").strip() or "（Gemini 没有给出文字回复）"

    @staticmethod
    def parse(out):
        """取输出里的 JSON 对象（前面可能夹着几行提示文字）。"""
        out = out or ""
        i = out.find("{")
        while i != -1:
            try:
                v = json.loads(out[i:])
                return v if isinstance(v, dict) else None
            except ValueError:
                i = out.find("{", i + 1)
        return None


# 登记的适配器（顺序 = 界面上的顺序）。加新的一家：写一个 Agent 子类，加到这里。
# Gemini 有两种接法，二选一（config 的 gemini_backend）：官方 CLI（"cli"）或 Antigravity 本地进程（"antigravity"）
ADAPTERS: list[type[Agent]] = [ClaudeAgent, CodexAgent, AntigravityAgent, GeminiCliAgent, DeepSeekAgent]
BUILTIN_KEYS = frozenset(c.key for c in ADAPTERS)


# ---------- 插件：不改圆桌代码，接入别的编程智能体命令行 ----------
# 圆桌文件夹下的 plugins\ 里放：
#   *.json  —— 不写代码的“命令行插件”：描述怎么调用这个 CLI，由 CliAgent 统一处理（大多数 CLI 用这个就够了）
#   *.py    —— Python 插件：写一个 Agent（或 CliAgent）子类，想怎么接都行
# 文件名以 _ 或 . 开头的不加载。plugins\ 属于本机数据：更新圆桌不会动它，也不进 git。
# 写法见 docs\接入新AI.md，样例在 docs\plugin-examples\。加好后重启圆桌生效。
PLUGIN_DIR = os.path.join(ROOT, "plugins")
PLUGIN_KEY = re.compile(r"[a-z][a-z0-9_-]{1,31}")
RESERVED_KEYS = frozenset({"system", "user", "all", "lead", "host"})
PLUGIN_REPORT: dict = {"dir": PLUGIN_DIR, "loaded": [], "errors": []}
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")


def _dig(data, path):
    """按 "a.b.0.c" 取 JSON 里的值；取不到返回 None。"""
    cur = data
    for part in str(path or "").split("."):
        if not part:
            continue
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.lstrip("-").isdigit() and -len(cur) <= int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return None
    return cur


class CliAgent(Agent):
    """通用命令行智能体：由一份 JSON 描述（SPEC）驱动，一次一问，答完退出。字段见 docs\\接入新AI.md。

    - 指令默认从标准输入（stdin）发；prompt_via = "arg" 时放进参数里的 {prompt}。Windows 直接调用程序入口。
    - 只读 / 允许改文件分别加 read_args / write_args；模型加 model_args；放行目录按 dir_args 每个目录加一组。
    - 输出 output = "text"（整段文字）、"json"（取 text_field）或 "jsonl"（从最后一行往前找有 text_field 的）。
    - 续接：给了 session_field 和 resume_args 就记下会话 ID，下次带上 resume_args 接着聊；续接失败自动开新会话。"""
    SPEC: dict = {}
    INSTALLABLE = False

    def _spec_list(self, name):
        v = self.SPEC.get(name) or []
        return [str(x) for x in (v if isinstance(v, list) else [v])]

    def find(self):
        if self.cfg.get("path"):
            return self.cfg["path"] if os.path.exists(self.cfg["path"]) else None
        batch = None
        for name in self._spec_list("exe"):
            name = os.path.expandvars(os.path.expanduser(name))
            p = (name if os.path.isfile(name) else None) if os.path.isabs(name) else shutil.which(name)
            if not p:
                continue
            if not _is_batch(p):
                return p
            batch = batch or p
        return batch  # 给旧配置显示准确的迁移提示

    def note(self, exe):
        if exe:
            return self.SPEC.get("note") or ""
        hint = self.SPEC.get("install_hint") or ""
        names = " / ".join(self._spec_list("exe")) or self.key
        return f"没找到 {names}" + (f"（{hint}）" if hint else "")

    def models(self):
        return [str(m) for m in (self.cfg.get("models") or self.SPEC.get("models") or [])]

    def default_model(self):
        ms = self.models()
        m = self.cfg.get("model")
        return m if m and (m in ms or not ms) else (ms[0] if ms else "")

    def running(self, procs):
        return True, ""      # 命令行工具，不需要开着桌面应用

    # 登录：login_files 里任一文件在、或 login_env 里任一环境变量有值，就算已登录（只看在不在，不读内容）
    def check_login(self, timeout=30):
        files, envs = self._spec_list("login_files"), self._spec_list("login_env")
        if not files and not envs:
            return None
        if any(os.environ.get(k) for k in envs):
            return True
        return any(os.path.exists(os.path.expandvars(os.path.expanduser(f))) for f in files)

    def login_command(self):
        args, exe = self._spec_list("login_args"), self.find()
        return [self.direct_entry(exe)] + args if args and exe else None

    def logout_command(self):
        args, exe = self._spec_list("logout_args"), self.find()
        return [self.direct_entry(exe)] + args if args and exe else None

    def direct_entry(self, exe):
        if _is_batch(exe):
            raise AgentError(f"{self.label}：请将 exe 指向实际程序，例如 node.exe，并把脚本入口列为第一个参数。")
        return exe

    @staticmethod
    def _fill(args, values):
        out = []
        for a in args:
            for k, v in values.items():
                a = a.replace("{" + k + "}", v)
            out.append(a)
        return out

    def build_cmd(self, exe, prompt, model, write, workspace, sid):
        """返回 (命令行列表, 要从 stdin 发的文字)。"""
        values = {"model": model or "", "session": sid or "", "workspace": workspace,
                  "project": self.execution_dir(workspace)}
        via_arg = self.SPEC.get("prompt_via") == "arg"
        if via_arg:
            values["prompt"] = prompt
        cmd = [self.direct_entry(exe)] + self._fill(self._spec_list("args"), values)
        cmd += self._fill(self._spec_list("write_args" if write else "read_args"), values)
        if model and model not in ("default", "auto") and self.SPEC.get("model_args"):
            cmd += self._fill(self._spec_list("model_args"), values)
        if self.SPEC.get("dir_args") and not _worktree():
            for d in dict.fromkeys([workspace] + [x for x in _extra_dirs() if x]):
                cmd += self._fill(self._spec_list("dir_args"), dict(values, dir=d))
        if sid:
            cmd += self._fill(self._spec_list("resume_args"), values)
        return cmd, ("" if via_arg else prompt)

    def resumable(self):
        return bool(self.SPEC.get("session_field") and self.SPEC.get("resume_args"))

    def _ask(self, prompt, workspace, write, timeout, handle, model, key):
        exe = self.find()
        if not exe:
            raise AgentError(self.note(None))
        sid = _store().get(key) if self.resumable() else None
        if sid:
            try:
                return self._run_once(exe, prompt, model, write, workspace, timeout, handle, key, sid)
            except (AgentCancelled, AgentTimeout):
                raise
            except AgentError:
                pass     # 续接失败（会话没了、换了文件夹）：开个新的
        return self._run_once(exe, _opening(prompt), model, write, workspace, timeout, handle, key, None)

    def _run_once(self, exe, prompt, model, write, workspace, timeout, handle, key, sid):
        cmd, stdin_text = self.build_cmd(exe, prompt, model, write, workspace, sid)
        env = dict(os.environ, NO_COLOR="1")
        env.update({str(k): str(v) for k, v in (self.SPEC.get("env") or {}).items()})
        out, err = _run(cmd, stdin_text, self.execution_dir(workspace), timeout, handle, env=env)
        text, new_sid = self.parse_output(out)
        if text is None:
            raise AgentError(f"{self.label} 的输出里找不到回答" + RAW_MARK + (out or err or "")[-3000:])
        if new_sid and new_sid != sid and SAFE_TOKEN.fullmatch(new_sid):
            _store().set(key, new_sid, self.session_name(model))
        return text.strip() or f"（{self.label} 没有给出文字回复）"

    def parse_output(self, out):
        """返回 (回答文字, 会话 ID)；格式不对返回 (None, None)。"""
        fmt = self.SPEC.get("output") or "text"
        out = _ANSI.sub("", out or "")
        if fmt == "text":
            return out, None
        field_, sfield = self.SPEC.get("text_field") or "response", self.SPEC.get("session_field")
        if fmt == "jsonl":
            text = sid = None
            for line in reversed(out.splitlines()):
                try:
                    v = json.loads(line)
                except ValueError:
                    continue
                if text is None and isinstance(_dig(v, field_), str):
                    text = _dig(v, field_)
                if sfield and sid is None and _dig(v, sfield) is not None:
                    sid = str(_dig(v, sfield))
                if text is not None and (sid is not None or not sfield):
                    break
            return text, sid
        data = GeminiCliAgent.parse(out)
        if data is None:
            return None, None
        text = _dig(data, field_)
        sid = _dig(data, sfield) if sfield else None
        return (str(text) if text is not None else None), (str(sid) if sid is not None else None)


_LIST_FIELDS = ("exe", "args", "read_args", "write_args", "model_args", "dir_args", "resume_args",
                "login_args", "logout_args", "models", "login_files", "login_env")


def make_cli_agent(spec: dict, source="") -> type[CliAgent]:
    """按 JSON 描述生成一个 CliAgent 子类（字段不对抛 ValueError，说明哪里不对）。"""
    if not isinstance(spec, dict):
        raise ValueError("文件内容必须是一个 JSON 对象 { ... }")
    key = spec.get("key")
    if not isinstance(key, str) or not PLUGIN_KEY.fullmatch(key):
        raise ValueError('key 必须是 2–32 个小写字母 / 数字 / - / _，并以字母开头，比如 "qwen"')
    if not spec.get("exe"):
        raise ValueError('缺少 exe：要运行的实际程序名，比如 ["mycli.exe", "mycli"]')
    for name in _LIST_FIELDS:
        v = spec.get(name)
        if v is not None and not (isinstance(v, str) or (isinstance(v, list) and all(isinstance(x, str) for x in v))):
            raise ValueError(f"{name} 必须是字符串列表")
    if spec.get("env") is not None and not isinstance(spec.get("env"), dict):
        raise ValueError('env 必须是 {"变量名": "值"}')
    if spec.get("output", "text") not in ("text", "json", "jsonl"):
        raise ValueError('output 只能是 "text"、"json" 或 "jsonl"')
    if spec.get("prompt_via", "stdin") not in ("stdin", "arg"):
        raise ValueError('prompt_via 只能是 "stdin" 或 "arg"')
    if spec.get("prompt_via") == "arg" and not any("{prompt}" in a for a in spec.get("args") or []):
        raise ValueError('prompt_via 是 "arg" 时，args 里要有一个 "{prompt}"')
    for m in spec.get("models") or []:
        if not isinstance(m, str) or (m not in ("default", "auto") and not all(SAFE_TOKEN.fullmatch(x) for x in m.split("@"))):
            raise ValueError(f"模型名不合法：{m!r}（只能用字母、数字和 . - _）")
    label = str(spec.get("label") or key)
    attrs = {"key": key, "label": label, "short": str(spec.get("short") or label),
             "color": str(spec.get("color") or "#888888"), "SPEC": dict(spec), "PLUGIN": source,
             "__doc__": f"插件 {source}：{label}"}
    return type(f"Plugin_{key.replace('-', '_')}", (CliAgent,), attrs)


def register_agent(cls, source=""):
    """登记一家（插件用）。检查 key、名字、颜色、接口，不对抛 ValueError。也可以当装饰器用：@register_agent"""
    if not (isinstance(cls, type) and issubclass(cls, Agent)) or cls is Agent:
        raise ValueError("必须是 Agent 的子类")
    if not isinstance(cls.key, str) or not PLUGIN_KEY.fullmatch(cls.key) or cls.key in RESERVED_KEYS:
        raise ValueError(f"key {cls.key!r} 不合法：要 2–32 个小写字母 / 数字 / - / _，以字母开头")
    if any(c.key == cls.key for c in ADAPTERS):
        raise ValueError(f"key {cls.key!r} 已经有人用了（{'内置的' if cls.key in BUILTIN_KEYS else '另一个插件'}）")
    if not isinstance(cls.color, str) or not re.fullmatch(r"#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?", cls.color):
        raise ValueError(f"color {cls.color!r} 要写成 #rrggbb")
    if not cls.label:
        cls.label = cls.key
    missing = [m for m in ("find", "_ask") if getattr(cls, m) is getattr(Agent, m)]
    if missing:
        raise ValueError("还没实现：" + "、".join(missing))
    if source:
        cls.PLUGIN = source
    ADAPTERS.append(cls)
    return cls


def load_plugins(folder=None):
    """加载 plugins 文件夹里的插件（启动时调一次），返回报告 {dir, loaded, errors}。
    单个插件出错只记进 errors，不影响圆桌启动和别的插件。"""
    import importlib.util
    folder = folder or PLUGIN_DIR
    report = {"dir": folder, "loaded": [], "errors": []}
    try:
        names = sorted(os.listdir(folder))
    except OSError:
        names = []
    for name in names:
        path = os.path.join(folder, name)
        ext = os.path.splitext(name)[1].lower()
        if name.startswith(("_", ".")) or ext not in (".json", ".py") or not os.path.isfile(path):
            continue
        before = len(ADAPTERS)
        try:
            if ext == ".json":
                with open(path, encoding="utf-8-sig") as f:
                    found = [make_cli_agent(json.load(f), name)]
            else:
                modname = "roundtable_plugin_" + re.sub(r"\W", "_", name[:-3])
                spec = importlib.util.spec_from_file_location(modname, path)
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                found = ADAPTERS[before:]            # 插件里自己用 register_agent 登记过的
                del ADAPTERS[before:]
                if not found:
                    found = [v for v in vars(mod).values()
                             if isinstance(v, type) and issubclass(v, Agent) and v.__module__ == mod.__name__
                             and v.key and not v.__name__.startswith("_")]
                if not found:
                    raise ValueError("文件里没有找到 Agent 子类（要设置 key，并实现 find 和 _ask）")
            for cls in found:
                register_agent(cls, name)
                report["loaded"].append({"file": name, "key": cls.key, "label": cls.label,
                                         "kind": "json" if ext == ".json" else "python"})
        except Exception as e:
            del ADAPTERS[before:]                    # 这个文件里一个都不登记，免得半套
            report["loaded"] = [x for x in report["loaded"] if x["file"] != name]
            if isinstance(e, json.JSONDecodeError):
                msg = f"JSON 格式不对（第 {e.lineno} 行第 {e.colno} 列附近，常见是少了或多了逗号、引号没配对）：{e.msg}"
            else:
                msg = str(e) if isinstance(e, ValueError) else f"{type(e).__name__}: {e}"
            report["errors"].append({"file": name, "error": msg})
    PLUGIN_REPORT.clear()
    PLUGIN_REPORT.update(report)
    PLUGIN_REPORT["_done"] = True
    return report



def gemini_backend(cfg: dict) -> str:
    """没写的是更新前的老配置：当时只有 Antigravity，照旧。新装的配置里写的是 "cli"。"""
    b = cfg.get("gemini_backend")
    return b if b in ("cli", "antigravity", "direct") else "antigravity"


class DirectApiAgent(Agent):
    """A built-in seat using its text API without a local agent runtime."""
    INSTALLABLE = False
    TEXT_ONLY = True
    backend = "direct"
    MODEL_FIELD = "api_model"
    profile_id = ""

    def __init__(self, adapter, cfg, options):
        super().__init__(cfg)
        import provider_api
        self.key, self.color = adapter.key, adapter.color
        self.label = self.short = provider_api.PROVIDERS[self.key][0] + " API"
        self.connection_id = uuid.uuid4().hex
        self.options = dict(options) if isinstance(options, dict) else {}
        self.error = ""
        try:
            self.options = provider_api.validate_settings(self.options, self.key)
        except ValueError as e:
            self.error = str(e)

    def connection_kind(self):
        return "keyless" if self.options.get("keyless") else "direct"

    def session_key(self, model):
        return self.key + "|direct|" + (self.profile_id + "|" if self.profile_id else "") + model

    def find(self):
        return "API"

    def models(self):
        return [self.default_model()] if self.default_model() else []

    def default_model(self):
        return self.options.get("model", "") if not self.error else ""

    def _key(self):
        import provider_api
        if self.error:
            return ""
        try:
            if self.profile_id:
                return provider_api.get_key(ROOT, self.options["base_url"], self.key, self.profile_id)
            return provider_api.get_key(ROOT, self.options["base_url"], self.key)
        except (ValueError, ImportError):
            return ""

    def check_login(self, timeout=30):
        return not self.error and (self.options.get("keyless") is True or bool(self._key()))

    def refresh_login(self, timeout=30):
        AUTH.clear(self.key)
        return self.check_login()

    def running(self, procs):
        import provider_api
        return (True, "") if self.check_login() else (False, self.error or provider_api.KEY_REQUIRED)

    def status(self, procs=None):
        info = super().status(procs)
        info.update(text_only=True, connection_id=self.connection_id)
        return info

    def usage(self):
        return {"ok":False,"note":"API 用量和费用请在服务商后台查看。"}

    def _ask(self, prompt, workspace, write, timeout, handle, model, key):
        import provider_api
        if write or _extra_dirs() or _worktree() or getattr(_LOCAL, "read_paths", None):
            raise AgentError(provider_api.TEXT_ONLY)
        secret = "" if self.options.get("keyless") else self._key()
        return self.request(prompt, secret, timeout, handle)

    def request(self, prompt, secret, timeout, handle):
        import provider_api
        if self.error or (not self.options.get("keyless") and not secret):
            raise AgentError(self.error or provider_api.KEY_REQUIRED)
        request = dict(key=secret, provider=self.key, options=self.options, prompt=prompt, timeout=timeout)
        if self.key == "claude":
            # Installations may split SDK dependencies between a virtual environment and the user site.
            request["sdk_paths"] = [p for p in sys.path if p and os.path.isabs(p)
                                    and Path(p).name.lower() in ("site-packages", "dist-packages")]
        # Use the existing process handle for timeouts and cancellation. No secrets on the command line.
        cmd = [sys.executable, "-I", "-B", os.path.join(ROOT, "provider_api.py")]
        try:
            # Only pass runtime paths. Do not inherit provider keys, auth tokens or proxy settings.
            allowed = {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "USERPROFILE", "LOCALAPPDATA", "APPDATA",
                       "PROGRAMDATA", "TEMP", "TMP", "PATH", "PYTHONUSERBASE"}
            env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
            out, _ = _run(cmd, json.dumps(request), ROOT, timeout, handle, env=env)
            result = json.loads(out)
        except (AgentTimeout, AgentCancelled):
            raise
        except (AgentError, ValueError):
            raise AgentError("API 请求未完成，请检查连接和配置。") from None
        if result.get("text"):
            if getattr(_LOCAL, "stats", None) is not None:
                _stats().update(result.get("usage", {}))
            return result["text"]
        if result.get("error") == "timeout":
            raise AgentTimeout("API 请求超时")
        code = result.get("status")
        if code in (401,403):
            raise AgentError(f"API 身份验证失败（HTTP {code}），请核对地址、密钥和模型权限。")
        if code:
            raise AgentError(f"API 请求失败（HTTP {code}），请检查协议、模型 ID 和服务商额度。")
        if result.get("error") == "sdk":
            raise AgentError("未安装 Claude API 组件，请运行安装目录中的 install.ps1 补齐依赖。")
        if result.get("error") == "incomplete":
            raise AgentError("API 未返回完整的文本答复，本次未交稿。")
        raise AgentError("API 请求未完成，请检查连接和配置。")


def make_seat(cfg, key):
    adapter = next(cls for cls in ADAPTERS if cls.key == key)
    options = cfg.setdefault("agents", {}).setdefault(key, {})
    backend = cfg.get(key + "_backend", "auto")
    if backend == "direct" and not adapter.PLUGIN and key in ("claude", "codex", "gemini", "deepseek"):
        seat = DirectApiAgent(adapter, options, cfg.get(key + "_api"))
    elif adapter is CodexAgent:
        seat = adapter(options, backend)
    else:
        seat = adapter(options)
    seat.app_config = cfg
    return seat


def build_agents(cfg: dict) -> dict[str, Agent]:
    """按登记的适配器建出各家。cfg["agents"][key] 的 dict 直接交给适配器引用（设置页改了马上生效）。"""
    if not PLUGIN_REPORT.get("_done"):
        load_plugins()           # 第一次建时顺便加载 plugins 文件夹里的插件
    skip = "gemini" if gemini_backend(cfg) == "antigravity" else "antigravity"
    return {cls.key: make_seat(cfg, cls.key) for cls in ADAPTERS if cls.key != skip}
