"""圆桌的本地 HTTP 服务，连接 Claude Code、Codex、Gemini 和 DeepSeek。

运行 python server.py 后，按终端显示的本机地址打开网页。默认端口为 8765。
"""
from __future__ import annotations

import base64
import binascii
import errno
import hmac
import io
import json
import os
import re
import secrets
import socket
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from agents import AUTH, PLUGIN_REPORT, SESSIONS, Agent, build_agents, make_seat, AgentError, RunHandle, running_processes, gemini_backend
from contextlib import nullcontext
import provider_api
import model_routes
from orchestrator import DeleteFailed, IsolationBaselineRequired, Orchestrator, browser_rounds, configured_rounds
import desktop

ROOT = os.path.dirname(os.path.abspath(__file__))
# 设置页“接入新 AI”里显示的指南（随程序发布）；样例插件在 docs\plugin-examples\
ADD_AI_GUIDE = os.path.join(ROOT, "docs", "接入新AI.md")
ADD_AI_GUIDE_EN = os.path.join(ROOT, "docs", "add-ai.md")
TOKEN = secrets.token_urlsafe(32)
JSON_LIMIT = 1024 * 1024
UPLOAD_LIMIT = 50 * 1024 * 1024
CFG_PATH = os.path.join(ROOT, "config.json")
DEFAULT_CFG = {
    "port": 8765,
    "workspace": "workspace",
    "timeout": 0,
    "default_mode": "direct",
    "browser": "window",
    "auto_exit": True,
    # Gemini 走哪条路：cli = 官方 Gemini CLI（新装默认）；antigravity = Antigravity 本地进程（要开着 Antigravity）
    "gemini_backend": "cli",
    "codex_backend": "auto",
    "claude_backend": "auto",
    "deepseek_backend": "auto",
    "language": "zh",          # 界面语言：zh 中文 / en English（安装时选，设置里能改）
    "agents": {
        "claude": {"path": "", "allow_bash": False, "allow_mcp": [], "model": ""},
        "codex": {"path": "", "model": ""},
        "gemini": {"path": "", "model": ""},
        # 走 Antigravity 时：用它自带的 agentapi；模型留空 = 用 Antigravity 列出的默认模型
        "antigravity": {"gemini_path": "", "model": "", "use_agentapi": True, "agentapi_model": ""},
        "deepseek": {"model": "", "use_desktop_login": False},
    },
}


def load_cfg():
    if not os.path.exists(CFG_PATH):
        with open(CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_CFG, f, ensure_ascii=False, indent=2)
    with open(CFG_PATH, encoding="utf-8-sig") as f:
        return json.load(f)


_CFG_LOCK = threading.Lock()


def save_cfg(cfg):
    """原子写回 config.json（先写临时文件再替换），保留文件里其他字段。"""
    tmp = f"{CFG_PATH}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    for i in range(10):
        try:
            os.replace(tmp, CFG_PATH)
            return
        except PermissionError:
            if i == 9:
                raise
            time.sleep(0.05 * (i + 1))


CFG = load_cfg()
WORKSPACE = os.path.abspath(os.path.join(ROOT, CFG.get("workspace", "workspace")))
UPLOADS = os.path.join(WORKSPACE, "uploads")
os.makedirs(UPLOADS, exist_ok=True)
AGENTS = build_agents(CFG)

ORCH: Orchestrator
MODES = ("direct", "collab", "review", "debate", "pipeline", "workflow")


def meeting_options(body, mode):
    settings = {}
    for field in ("blind", "verify", "approve_plan"):
        if field in body:
            if type(body[field]) is not bool:
                raise RequestError(f"{field} 必须为布尔值")
            if (field == "verify" or (field == "approve_plan" and mode == "workflow")
                    or (field == "blind" and mode in ("debate", "workflow"))):
                settings[field] = body[field]
    if "strategy" in body and mode in ("debate", "workflow"):
        if body["strategy"] not in ("quick", "balanced", "rigorous"):
            raise RequestError("运行策略无效")
        settings["strategy"] = body["strategy"]
    if "budget_minutes" in body:
        minutes = body["budget_minutes"]
        if type(minutes) is not int or not 0 <= minutes <= 1440:
            raise RequestError("时间预算须为 0 到 1440 的整数")
        settings["budget_minutes"] = minutes
    if mode == "workflow" or settings.get("strategy") == "rigorous":
        settings["verify"] = True
    return settings
# 打开方式：window = 独立桌面窗口（WebView2）；app = 浏览器的应用窗口；default = 默认浏览器标签页
BROWSERS = ("window", "app", "default")
try:
    with open(os.path.join(ROOT, "static", "icon.png"), "rb") as _f:
        ICON_B64 = base64.b64encode(_f.read())  # 网页标签图标（内联，符合页面的 CSP）
except OSError:
    ICON_B64 = b""
# 每家默认模型存在哪个字段（由适配器声明；Antigravity 历史上用 agentapi_model）
MODEL_FIELD = {k: a.MODEL_FIELD for k, a in list(AGENTS.items())}


def current_settings():
    """设置页能改的那些项。"""
    a = CFG.get("agents", {})
    return {
        "default_mode": CFG.get("default_mode") if CFG.get("default_mode") in MODES else "direct",
        **_connections(),
        "timeout": int(CFG.get("timeout", DEFAULT_CFG["timeout"])),
        "port": int(CFG.get("port", 8765)),
        "browser": CFG.get("browser") if CFG.get("browser") in BROWSERS else "window",
        "window_available": desktop.available(),
        "auto_exit": CFG.get("auto_exit", True) is not False,
        "language": ui_language(),
        # 每家：默认模型 + 适配器声明的开关（SETTINGS）
        "agents": {k: dict({"model": a.get(k, {}).get(ag.MODEL_FIELD, "")},
                           **{f: bool(a.get(k, {}).get(f)) for f in ag.SETTINGS})
                   for k, ag in list(AGENTS.items())},
    }


def _connections():
    values = {}
    for key in provider_api.PROVIDERS:
        backend = gemini_backend(CFG) if key == "gemini" else CFG.get(key + "_backend", "auto")
        values[key + "_backend"] = backend
        raw = CFG.get(key + "_api")
        options = provider_api.defaults(key)
        if isinstance(raw, dict):
            options.update({k: raw[k] for k in options if isinstance(raw.get(k), str)})
            if raw.get("keyless") is True:
                options["keyless"] = True
        values[key + "_api"] = options
        seat = AGENTS.get(key)
        direct = getattr(seat, "TEXT_ONLY", False) is True
        values[key + "_revision"] = seat.connection_id if direct else ""
        values[key + "_has_key"] = bool(direct and not options.get("keyless") and seat.check_login())
        rows = model_routes.profiles(CFG, key)
        values[key + "_profiles"] = rows
        values[key + "_profiles_revision"] = model_routes.fingerprint(rows)
    return values


def _connection_update(key, body, new):
    backend_field = key + "_backend"
    api_field = key + "_api"
    revision_field = key + "_revision"
    backend = body.get(backend_field, CFG.get(backend_field, "auto"))
    modes = ("cli", "antigravity", "direct") if key == "gemini" else provider_api.MODES
    if backend not in modes:
        raise RequestError("接入方式无效")
    new[backend_field] = backend
    if backend == "direct" and CFG.get(backend_field) != "direct":
        new[key + "_native_backend"] = CFG.get(backend_field, "cli" if key == "gemini" else "auto")
    secret = body.get(key + "_key", "")
    forget = body.get("forget_" + key + "_key", False)
    revision = getattr(AGENTS.get(key), "connection_id", "")
    if revision_field in body and body[revision_field] != revision:
        raise RequestError(provider_api.CHANGED)
    if (not isinstance(secret, str) or type(forget) is not bool or
            (secret and (forget or not re.fullmatch(r"[!-~]{1,1280}", secret)))):
        raise RequestError("API 密钥格式无效")
    if backend != "direct":
        if secret or forget or api_field in body:
            raise RequestError("请先选择 API 直连")
        return None
    try:
        options = provider_api.validate_settings(body.get(api_field, CFG.get(api_field)), key)
    except ValueError as exc:
        raise RequestError(str(exc)) from None
    new[api_field] = options
    new[key + "_api_revision"] = secrets.token_hex(16)
    if options.get("keyless"):
        if secret or forget:
            raise RequestError("免密连接不能提交密钥。")
        return None
    if forget and (not revision or body.get(revision_field) != revision or body.get(api_field) != CFG.get(api_field)):
        raise RequestError("只能移除当前地址已保存的密钥")
    url = options["base_url"]
    try:
        old = provider_api.get_key(ROOT, url, key)
    except (ImportError, ValueError):
        raise RequestError(provider_api.VAULT_ERROR) from None
    if not secret and not old and not forget:
        raise RequestError(provider_api.KEY_REQUIRED)
    return (key, url, old, secret) if secret or forget else None


def _save_connections(changes, disk):
    # Validate all seats before touching the vault. If any write fails, restore prior keys.
    applied = []
    try:
        for key, url, old, secret, *profile in changes:
            try:
                provider_api.set_key(ROOT, url, secret, key, *profile)
            except (ImportError, ValueError):
                raise RequestError(provider_api.VAULT_ERROR) from None
            applied.append((key, url, old, profile))
        save_cfg(disk)
    except Exception:
        rollback_failed = False
        for key, url, old, profile in reversed(applied):
            try:
                provider_api.set_key(ROOT, url, old, key, *profile)
            except (ImportError, ValueError):
                rollback_failed = True
        if rollback_failed:
            raise RequestError("恢复密钥失败，请检查 Windows 凭据管理器。") from None
        raise


def test_connection(body):
    key = body.get("provider")
    if not isinstance(key, str) or key not in provider_api.PROVIDERS:
        raise RequestError("接入方式无效")
    api_field = key + "_api"
    proposed = {key + "_backend": "direct", api_field: body.get("options"),
                key + "_key": body.get("secret", ""), key + "_revision": body.get("revision", "")}
    cfg = {}
    with _CFG_LOCK:
        if "profile" in body:
            try:
                options, secret = model_routes.test_profile(ROOT, key, model_routes.profiles(CFG,key),
                                                             body["profile"], body.get("model"))
            except ValueError as exc:
                raise RequestError(str(exc)) from None
            seat = make_seat({key+"_backend":"direct", api_field:options}, key)
        else:
            change = _connection_update(key, proposed, cfg)
            seat = make_seat(cfg, key)
            secret = change[-1] if change else ("" if seat.options.get("keyless") else seat._key())
    # This explicit test never saves a setting or includes workspace, meeting or account data.
    try:
        seat.request("Reply with exactly OK.", secret, 30, RunHandle())
    except AgentError as exc:
        raise RequestError(str(exc)) from None
    return {"ok": True}


def apply_settings(body):
    """校验并保存设置（可以只传要改的项）。返回 (新设置, 需要重启才生效的项)。"""
    new = {}
    if "default_mode" in body:
        if body["default_mode"] not in MODES:
            raise RequestError("默认模式无效")
        new["default_mode"] = body["default_mode"]
    if "timeout" in body:
        v = body["timeout"]
        if type(v) is not int or (v != 0 and not 60 <= v <= 7200):
            raise RequestError("单次超时请填 0（不限时）或 60–7200 秒的整数")
        new["timeout"] = v
    if "port" in body:
        v = body["port"]
        if type(v) is not int or not 1024 <= v <= 65535:
            raise RequestError("端口必须是 1024–65535 的整数")
        new["port"] = v
    if "browser" in body:
        if body["browser"] not in BROWSERS:
            raise RequestError("打开方式无效")
        new["browser"] = body["browser"]
    if "auto_exit" in body:
        if type(body["auto_exit"]) is not bool:
            raise RequestError("auto_exit 必须是布尔值")
        new["auto_exit"] = body["auto_exit"]
    if "language" in body:
        if body["language"] not in ("zh", "en"):
            raise RequestError("界面语言只能是 zh 或 en")
        new["language"] = body["language"]
    agent_new = {}
    agents_body = body.get("agents", {})
    if not isinstance(agents_body, dict) or any(k not in AGENTS for k in agents_body):
        raise RequestError("agents 包含未知智能体或格式错误")
    for k, v in agents_body.items():
        if not isinstance(v, dict):
            raise RequestError(f"{k} 的设置格式错误")
        upd = {}
        if "model" in v:
            m = v["model"]
            if not isinstance(m, str) or (m and m not in AGENTS[k].models()):
                raise RequestError(f"{AGENTS[k].label} 的默认模型无效")
            upd[MODEL_FIELD[k]] = m
        for f in v:
            if f == "model":
                continue
            # 只能改适配器声明过的开关（比如 Claude 的“允许运行命令”、DeepSeek 的“沿用桌面版登录”），而且必须是布尔值
            if f not in AGENTS[k].SETTINGS:
                raise RequestError(f"{AGENTS[k].label} 没有“{f}”这个设置")
            if type(v[f]) is not bool:
                raise RequestError(f"{AGENTS[k].label} 的“{AGENTS[k].SETTINGS[f]}”必须是布尔值")
            upd[f] = v[f]
        if upd:
            agent_new[k] = upd
    changed = [k for k in provider_api.PROVIDERS
               if {k + "_backend", k + "_api", k + "_key", "forget_" + k + "_key"}.intersection(body)]
    profiles_changed = [k for k in provider_api.PROVIDERS if k + "_profiles" in body]
    orch = globals().get("ORCH")
    affected = set(changed + profiles_changed)
    with _CFG_LOCK, (orch._get_lock() if affected and orch else nullcontext()):
        if "gemini" in affected:
            affected.add("antigravity")
        if affected and orch and any(j.state == "running" and affected.intersection(j.targets) for j in orch.jobs.values()):
            raise RequestError(provider_api.BUSY)
        credentials = [item for k in changed if (item := _connection_update(k, body, new))]
        for key in profiles_changed:
            previous = model_routes.profiles(CFG, key)
            if body.get(key + "_profiles_revision") != model_routes.fingerprint(previous):
                raise RequestError(provider_api.CHANGED)
            try:
                rows, changes = model_routes.prepare_profiles(ROOT, key, previous, body[key + "_profiles"])
            except ValueError as exc:
                raise RequestError(str(exc)) from None
            new[key + "_profiles"] = rows
            credentials.extend(changes)
        with open(CFG_PATH, encoding="utf-8-sig") as f:
            disk = json.load(f)  # 以磁盘上的为底，保留手动加的其他字段
        disk.update(new)
        disk.setdefault("agents", {})
        for k, upd in agent_new.items():
            disk["agents"].setdefault(k, {}).update(upd)
        _save_connections(credentials, disk)
        # 写盘成功后再改内存：智能体和调度器引用的是同一批 dict，原地更新马上生效
        language_changed = "language" in new and new["language"] != ui_language()
        CFG.update(new)
        for k, upd in agent_new.items():
            CFG["agents"][k].update(upd)
        for k in changed:
            active = "antigravity" if k == "gemini" and gemini_backend(CFG) == "antigravity" else k
            if k == "gemini":
                old = "gemini" if active == "antigravity" else "antigravity"
                AGENTS.pop(old, None)
                MODEL_FIELD.pop(old, None)
                AUTH.clear(old)
            AGENTS[active] = make_seat(CFG, active)
            MODEL_FIELD[active] = AGENTS[active].MODEL_FIELD
            AUTH.clear(active)
    if language_changed:
        threading.Thread(target=sync_project_titles, daemon=True).start()
    restart = []
    if SERVER_PORT and current_settings()["port"] != SERVER_PORT:
        restart.append("port")
    return current_settings(), restart


# ---------- 应用模式：网页关掉后自动退出 ----------
SERVER_PORT = None
APP_MODE = False
PAGES: dict[str, float] = {}   # 打开着的网页 -> 最近一次心跳时间
PAGES_LOCK = threading.Lock()
PAGES_EVER = False   # 有没有网页连上来过（在心跳时记下，不靠定时检查碰巧看到）
PAGE_STALE = 150     # 这么久没心跳就当网页已关（后台标签页的定时器最慢约一分钟一次）
EXIT_GRACE = 15      # 最后一个网页关掉后再等这么久（刷新页面不算关）
FIRST_PAGE_WAIT = 180  # 启动后这么久都没有网页连上来，也退出


def page_seen(page_id):
    global PAGES_EVER
    with PAGES_LOCK:
        PAGES[page_id] = time.time()
        PAGES_EVER = True


def page_gone(page_id):
    with PAGES_LOCK:
        PAGES.pop(page_id, None)


def open_pages(now=None):
    now = now or time.time()
    with PAGES_LOCK:
        for k in [k for k, t in PAGES.items() if now - t > PAGE_STALE]:
            del PAGES[k]
        return len(PAGES)


def parent_pid_arg(argv=None):
    """--parent-pid N：由 圆桌.exe 启动时传入它自己的进程号。"""
    argv = sys.argv if argv is None else argv
    if "--parent-pid" in argv:
        i = argv.index("--parent-pid")
        if i + 1 < len(argv) and argv[i + 1].isdigit():
            return int(argv[i + 1])
    return None


def parent_watcher(srv, pid, check=3.0, alive=None, sleep=time.sleep):
    """服务跟着 圆桌.exe 走：窗口程序没了（包括意外崩溃）就关服务。
    窗口藏在托盘里时网页可能不再心跳，所以这时不用网页心跳判断。"""
    from agents import pid_alive
    alive = alive or pid_alive
    while True:
        sleep(check)
        if not alive(pid):
            log("圆桌窗口程序已退出，服务跟着退出")
            srv.shutdown()
            return


def auth_watcher(interval=600, sleep=time.sleep, once=False):
    """启动时和之后每 10 分钟，主动查一次 Claude / Codex 的登录状态（失效就在右上角提示“需要登录”）。"""
    while True:
        for agent in list(AGENTS.values()):
            try:
                agent.refresh_login()
            except Exception:
                pass
        if once:
            return
        sleep(interval)


_PROJECT_TITLES_LOCK = threading.Lock()


def sync_project_titles():
    """对已存在的项目尽力同步客户端显示名，按当前设置串行处理快速切换。"""
    with _PROJECT_TITLES_LOCK:
        for a in list(AGENTS.values()):
            sync = getattr(a, "sync_project_title", None)
            if not sync or a.PLUGIN or not a.cfg.get("register_project", True):
                continue
            folder = a.project_path()
            if folder and os.path.isdir(folder):
                try:
                    sync(folder)
                except Exception as exc:
                    log(f"同步 {a.key} 项目名称失败：{exc}")


def project_watcher():
    """DeepSeek：启动时还有没挂进桌面版项目的对话，就叫起后台小助手，等桌面版退出后挂进去。"""
    for agent in list(AGENTS.values()):
        if hasattr(agent, "projects"):
            try:
                pr = agent.projects()
                if pr._pending() and not pr.flush():
                    pr.start_waiter()
            except Exception:
                pass


def idle_watcher(srv, started, check=5.0, clock=time.time, sleep=time.sleep):
    """应用模式下：没有网页开着、也没有任务在跑，持续 EXIT_GRACE 秒后关服务。
    任务还在跑时不退，等它跑完（结果会保存，下次打开还能看到）。"""
    idle_since = None
    while True:
        sleep(check)
        now = clock()
        n = open_pages(now)
        ever = PAGES_EVER
        busy = bool(ORCH.running_jobs())
        if n or busy or not CFG.get("auto_exit", True):
            idle_since = None
            continue
        if not ever and now - started < FIRST_PAGE_WAIT:
            continue
        idle_since = idle_since or now
        if now - idle_since >= EXIT_GRACE:
            log("网页都已关闭，没有任务在跑，自动退出")
            srv.shutdown()
            return


class RequestError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def string_list(value, field):
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        raise RequestError(f"{field} 必须是字符串列表")
    return value


def inside(path, parent):
    try:
        return os.path.normcase(os.path.commonpath([path, parent])) == os.path.normcase(parent)
    except ValueError:  # 不同盘符
        return False


def safe_name(name: str) -> str:
    if not isinstance(name, str):
        raise RequestError("文件名必须是字符串")
    name = os.path.basename(name.replace("\\", "/"))
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    if re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³]", name.split(".")[0].rstrip(), re.I):
        raise RequestError("不能使用 Windows 保留文件名")
    return name[:150].rstrip(" .") or "file"


STATIC_TYPES = {".js": "application/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
                ".woff2": "font/woff2", ".woff": "font/woff", ".ttf": "font/ttf", ".png": "image/png",
                ".svg": "image/svg+xml", ".ico": "image/x-icon"}
PAGE_CSP = ("default-src 'self'; script-src 'self' 'nonce-{nonce}'; style-src 'self' 'unsafe-inline'; "
            "font-src 'self' data:; img-src data:; connect-src 'self'; object-src 'none'; frame-src 'none'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")


# 只对纯文本和常见位图调用系统默认程序。其他格式由用户在文件管理器中选择如何处理。
DIRECT_OPEN_EXTS = {".txt", ".log", ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"}


def output_roots():
    """所有对话共享的输出目录，以正式项目位置为准。"""
    roots = [WORKSPACE]
    for a in list(AGENTS.values()):
        d = a.cfg.get("project_dir")
        if not d and a.PROJECT_FOLDER:
            d = os.path.join(ROOT, a.PROJECT_FOLDER)
            if not os.path.isdir(d) and a.LEGACY_PROJECT_FOLDER:
                d = os.path.join(ROOT, a.LEGACY_PROJECT_FOLDER)
        if d and os.path.isdir(d):
            roots.append(d)
    return [os.path.realpath(r) for r in roots if r]


def _registered_tree_root(directory, job):
    if not isinstance(directory, str) or not os.path.isabs(directory):
        return None
    turn_dir = os.path.dirname(directory)
    job_dir = os.path.dirname(turn_dir)
    root = os.path.dirname(job_dir)
    if (os.path.normcase(os.path.basename(root)) == "worktrees"
            and os.path.basename(job_dir) in (job.id, job.id[:8])
            and re.fullmatch(r"t[0-9]+", os.path.basename(turn_dir))):
        return root
    return None


def _registered_dirs_locked(job):
    if job.deleted:
        return []
    dirs = [r.get("path") for r in job.kept_dirs if isinstance(r, dict)]
    if job.state == "running":
        dirs.extend(job._live_dirs)
    return dirs


def _private_worktree(path):
    for root in (os.path.join(ROOT, "worktrees"), os.path.join(WORKSPACE, ".roundtable", "worktrees")):
        if inside(path, root) or inside(path, os.path.realpath(root)):
            return True
    # 迁址前的目录，只有实际的结构化登记能证明它属于圆桌。其他工具也能有同名目录。
    if "worktrees" not in os.path.normcase(path).split(os.sep):
        return False
    with ORCH._get_lock():
        jobs = list(ORCH.jobs.values())
    for owner in jobs:
        with owner.lock:
            registered = _registered_dirs_locked(owner)
        for directory in registered:
            root = _registered_tree_root(directory, owner)
            if root and (inside(path, root) or inside(path, os.path.realpath(root))):
                return True
    return False


def _owns_worktree(path, job, registered):
    for directory in registered:
        base = _registered_tree_root(directory, job)
        if not base:
            continue
        parts = os.path.relpath(directory, base).split(os.sep)
        expected = os.path.join(os.path.realpath(base), *parts)
        # 登记目录后来被替换成指向另一棵树的联接时，原登记不跟随它转移。
        if os.path.normcase(os.path.realpath(directory)) == os.path.normcase(expected) and inside(path, expected):
            return True
    return False


def resolve_output_path(raw, conv=None):
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise RequestError("path 必须是路径字符串")
    if conv is not None and not isinstance(conv, str):
        raise RequestError("conv 必须是对话 ID")
    p = raw.strip().strip('"')
    if p.lower().startswith("file:///"):
        p = p[8:]
    if not os.path.isabs(p):
        p = os.path.join(WORKSPACE, p.lstrip("\\/"))
    p = os.path.abspath(p)
    raw_path = p
    p = os.path.realpath(raw_path)
    private = _private_worktree(raw_path) or (os.path.normcase(p) != os.path.normcase(raw_path) and _private_worktree(p))
    allowed = not private and any(inside(p, r) for r in output_roots())
    if not allowed and conv:
        with ORCH._get_lock():
            job = ORCH.jobs.get(conv)
        if job:
            with job.lock:
                registered = _registered_dirs_locked(job)
                sources = [] if job.deleted else list(job.attachment_sources or [])
            if private:
                allowed = _owns_worktree(p, job, registered)
            else:
                for source in sources:
                    if not isinstance(source, dict) or not isinstance(source.get("path"), str):
                        continue
                    origin, kind = source["path"], source.get("kind")
                    if kind == "file" and os.path.normcase(p) == os.path.normcase(origin) and not os.path.isdir(p):
                        allowed = True
                        break
                    if kind == "directory" and inside(p, origin) and os.path.isdir(origin):
                        allowed = True
                        break
    if not allowed:
        raise RequestError("这项内容没有本对话可用的文件来源。请切回原对话，或重新附加所需文件或目录。", 403)
    if not os.path.exists(p):
        raise RequestError(f"文件已不存在：{p}", 404)
    return p


IMAGE_EXTS = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
              ".webp": "image/webp", ".bmp": "image/bmp"}


def image_preview(path, limit=480):
    """图片缩略图，返回 {"data": "data:image/...;base64,...", "w", "h"}。有 Pillow 就缩到 limit 以内，没有就原样（限 8 MB）。"""
    mime = IMAGE_EXTS.get(os.path.splitext(path)[1].lower())
    if not mime or not os.path.isfile(path):
        raise RequestError("不是图片文件", 400)
    try:
        from PIL import Image
        with Image.open(path) as im:
            w, h = im.size
            im.thumbnail((limit, limit))
            if im.mode not in ("RGB", "RGBA", "L", "LA"):
                im = im.convert("RGBA")
            buf = io.BytesIO()
            im.save(buf, "PNG", optimize=True)
            return {"data": "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode(), "w": w, "h": h}
    except ImportError:
        pass
    except Exception as e:
        raise RequestError(f"读不了这张图片：{e}", 400)
    if os.path.getsize(path) > 8 * 1024 * 1024:
        raise RequestError("图片太大，没法预览（装 Pillow 后可以缩略显示）", 413)
    with open(path, "rb") as f:
        return {"data": f"data:{mime};base64," + base64.b64encode(f.read()).decode(), "w": None, "h": None}


def reveal_in_explorer(path):
    if os.name == "nt":
        if os.path.isdir(path):
            subprocess.Popen(["explorer.exe", path])
        else:
            subprocess.Popen(f'explorer.exe /select,"{path}"')
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(path)])


class H(BaseHTTPRequestHandler):
    timeout = 30

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        self._dispatch(self._get)

    def do_POST(self):
        self._dispatch(self._post)

    def _dispatch(self, handler):
        try:
            port = self.server.server_port
            hosts = self.headers.get_all("Host", [])
            if len(hosts) != 1 or hosts[0].lower() not in (f"localhost:{port}", f"127.0.0.1:{port}"):
                raise RequestError("无效 Host", 403)
            try:
                u = urlparse(self.path)
            except ValueError:
                raise RequestError("请求路径无效")
            if u.path.startswith("/api/"):
                tokens = self.headers.get_all("X-Roundtable-Token", [])
                if len(tokens) != 1 or not hmac.compare_digest(tokens[0].encode("latin-1"), TOKEN.encode("ascii")):
                    raise RequestError("无效令牌", 403)
            if self.command == "POST":
                origins = self.headers.get_all("Origin", [])
                if origins and (len(origins) != 1 or origins[0].lower() != "http://" + hosts[0].lower()):
                    raise RequestError("无效 Origin", 403)
                if len(self.headers.get_all("Content-Type", [])) != 1 or self.headers.get_content_type() != "application/json":
                    raise RequestError("需要 application/json", 403)
            lengths = self.headers.get_all("Content-Length", [])
            n = 0
            if self.headers.get("Transfer-Encoding") is not None:
                raise RequestError("不支持 Transfer-Encoding")
            if lengths or self.command == "POST":
                if len(lengths) != 1 or not re.fullmatch(r"[0-9]+", lengths[0]):
                    raise RequestError("Content-Length 必须是非负整数")
                digits = lengths[0].lstrip("0") or "0"
                limit = UPLOAD_LIMIT if u.path == "/api/upload" else JSON_LIMIT
                if len(digits) > len(str(limit)) or int(digits) > limit:
                    raise RequestError("请求体过大", 413)
                n = int(digits)
            if self.command == "POST":
                raw = self.rfile.read(n)
                if len(raw) != n:
                    raise RequestError("请求体不完整")
                try:
                    body = json.loads(raw)
                except (ValueError, RecursionError):
                    raise RequestError("JSON 格式无效")
                if not isinstance(body, dict):
                    raise RequestError("JSON 必须是对象")
                handler(u, body)
            else:
                handler(u)
        except RequestError as e:
            self._json({"error": str(e)}, e.status)
        except TimeoutError:
            self._json({"error": "请求超时"}, 408)
        except ConnectionError:
            self.close_connection = True
        except Exception:
            self._json({"error": "服务内部错误"}, 500)

    def _static(self, rel):
        """只读分发 static/ 下的文件（页面脚本、样式、离线依赖、字体）。不需要令牌，但严格限制在 static/ 目录内。"""
        base = os.path.realpath(os.path.join(ROOT, "static"))
        if not rel or "\x00" in rel or "\\" in rel or any(part in ("", ".", "..") for part in rel.split("/")):
            return self._json({"error": "not found"}, 404)
        path = os.path.realpath(os.path.join(base, *rel.split("/")))
        ext = os.path.splitext(path)[1].lower()
        if not inside(path, base) or not os.path.isfile(path) or ext not in STATIC_TYPES:
            return self._json({"error": "not found"}, 404)
        with open(path, "rb") as f:
            b = f.read()
        self.send_response(200)
        self.send_header("Content-Type", STATIC_TYPES[ext])
        self.send_header("Content-Length", str(len(b)))
        # 自己的页面代码每次都核对是否更新；第三方依赖和字体可以缓存
        self.send_header("Cache-Control", "public, max-age=604800" if "/vendor/" in path.replace("\\", "/") else "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(b)

    def _get(self, u):
        if u.path in ("/", "/index.html"):
            nonce = secrets.token_urlsafe(24)
            with open(os.path.join(ROOT, "static", "index.html"), "rb") as f:
                b = f.read().replace(b"__ROUNDTABLE_TOKEN__", TOKEN.encode("ascii"))
            b = b.replace(b"__ROUNDTABLE_NONCE__", nonce.encode("ascii"))
            b = b.replace(b"__ROUNDTABLE_ICON__", ICON_B64)
            b = b.replace(b"__ROUNDTABLE_LANG__", ui_language().encode("ascii"))
            self.send_response(200)
            self.send_header("Cache-Control", "no-store")
            # 脚本、样式、字体只允许来自本服务（全部离线内置在 static/ 下），不再连任何外网
            self.send_header("Content-Security-Policy", PAGE_CSP.format(nonce=nonce))
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif u.path.startswith("/static/"):
            self._static(u.path[len("/static/"):])
        elif u.path == "/api/agents":
            # 每次打开/刷新网页都会调这里：顺便检查各家的桌面应用有没有在后台开着
            procs = running_processes()
            self._json({"agents": [model_routes.status(a,procs) for a in list(AGENTS.values())], "workspace": WORKSPACE})
        elif u.path == "/api/accounts":
            # 设置页“账号与安装”：每家装没装、登录了没有（会实际查一次登录状态，最多等十几秒）
            self._json({"accounts": accounts_status()})
        elif u.path == "/api/plugins":
            self._json(plugins_status())
        elif u.path == "/api/guide/add-ai":
            english = ui_language() == "en"
            try:
                with open(ADD_AI_GUIDE_EN if english else ADD_AI_GUIDE, encoding="utf-8-sig") as f:
                    self._json({"text": f.read()})
            except OSError:
                self._json({"text": "", "error": "Missing docs/add-ai.md" if english else "找不到指南文件 docs\\接入新AI.md"})
        elif u.path == "/api/memory":
            self._json(ORCH.memory_state(limit=200000))
        elif u.path == "/api/templates":
            self._json({"templates": load_templates()})
        elif u.path == "/api/version":
            self._json(read_version())
        elif u.path == "/api/image":
            # 图片预览：返回 data: URL（页面的 CSP 只允许 data: 图片），能缩就缩小一点；只读工作区等允许打开的位置
            q = parse_qs(u.query)
            path = resolve_output_path((q.get("path") or [""])[0], (q.get("conv") or [None])[0])
            try:
                limit = max(64, min(4096, int((q.get("max") or ["480"])[0])))
            except ValueError:
                limit = 480
            self._json(image_preview(path, limit))
        elif u.path == "/api/files":
            files = []
            for dp, dns, fns in os.walk(WORKSPACE):
                dns[:] = [d for d in dns if not d.startswith(".") and d not in ("node_modules", "__pycache__")]
                for fn in fns:
                    p = os.path.join(dp, fn)
                    try:
                        size = os.path.getsize(p)
                    except OSError:
                        continue
                    files.append({"path": os.path.relpath(p, WORKSPACE).replace("\\", "/"),
                                  "size": size})
                    if len(files) >= 500:
                        break
                if len(files) >= 500:
                    break
            self._json({"files": sorted(files, key=lambda x: x["path"])})
        elif u.path == "/api/usage":
            # 账号剩余额度：Codex 走官方接口（不调模型），Claude 用最近一次调用带回的数据
            out = {}
            for k, a in list(AGENTS.items()):
                try:
                    out[k] = a.usage()
                except Exception as e:
                    out[k] = {"ok": False, "note": f"查询失败：{e}"}
            self._json({"usage": out})
        elif u.path == "/api/sessions":
            self._json({"sessions": SESSIONS.all()})
        elif u.path == "/api/settings":
            self._json({"settings": current_settings(), "app_mode": APP_MODE,
                        "options": {k: {"label": a.label, "models": a.models(), "settings": dict(a.SETTINGS)}
                                    for k, a in list(AGENTS.items())}})
        elif u.path == "/api/jobs":
            with ORCH._get_lock():
                jobs = list(ORCH.jobs.values())
            self._json({"jobs": [j.summary() for j in sorted(jobs, key=lambda j: -j.created)]})
        elif u.path.startswith("/api/job/") and u.path.endswith("/kept"):
            # 删除对话前列出来：各轮还留在磁盘上的工作目录（删除记录不会删它们）
            job = ORCH.jobs.get(u.path.split("/")[-2])
            if not job:
                return self._json({"error": "not found"}, 404)
            self._json(ORCH.kept_dirs(job))   # {kept, running, unknown}
        elif u.path.startswith("/api/job/"):
            job = ORCH.jobs.get(u.path.rsplit("/", 1)[-1])
            if not job:
                return self._json({"error": "not found"}, 404)
            values = parse_qs(u.query, keep_blank_values=True).get("since", ["0"])
            if len(values) != 1 or not re.fullmatch(r"[0-9]+", values[0]):
                raise RequestError("since 必须是非负整数")
            digits = values[0].lstrip("0") or "0"
            since = int(digits) if len(digits) <= 19 else sys.maxsize
            summary, events = job.snapshot(since)
            self._json({"job": summary, "events": events})
        else:
            self._json({"error": "not found"}, 404)

    def _post(self, u, body):
        if u.path == "/api/ping":
            page = body.get("page")
            if not isinstance(page, str) or not re.fullmatch(r"[0-9a-zA-Z_-]{8,64}", page):
                raise RequestError("page 无效")
            if body.get("bye") is True:
                page_gone(page)
            else:
                page_seen(page)
            self._json({"ok": True, "app_mode": APP_MODE})
        elif u.path == "/api/connection/check":
            self._json(test_connection(body))
        elif u.path == "/api/login":
            # 右上角“登录”：Claude / Codex 弹出命令行登录窗口（浏览器里完成），Gemini 打开 Antigravity
            agent = body.get("agent")
            if not isinstance(agent, str) or agent not in AGENTS:
                raise RequestError("agent 无效")
            if AGENTS[agent].connection_kind() in ("direct", "keyless", "provider", "api_key"):
                raise RequestError("请在模型与权限或本机工具中管理 API 登录。")
            try:
                note = AGENTS[agent].start_login()
            except Exception as e:
                return self._json({"error": f"打不开登录：{e}"}, 500)
            self._json({"ok": True, "note": note, "checkable": type(AGENTS[agent]).check_login is not Agent.check_login})
        elif u.path == "/api/logout":
            agent = body.get("agent")
            if not isinstance(agent, str) or agent not in AGENTS:
                raise RequestError("agent 无效")
            if AGENTS[agent].connection_kind() in ("direct", "keyless", "provider", "api_key"):
                raise RequestError("请在模型与权限或本机工具中管理 API 登录。")
            try:
                note = AGENTS[agent].logout()
            except Exception as e:
                return self._json({"error": f"退出登录失败：{e}"}, 500)
            self._json({"ok": True, "note": note})
        elif u.path == "/api/plugins/open":
            # 打开插件文件夹（没有就先建）；what = "examples" 打开随程序发布的样例文件夹
            what = body.get("what", "plugins")
            if what not in ("plugins", "examples"):
                raise RequestError("what 必须是 plugins 或 examples")
            folder = PLUGIN_REPORT.get("dir") if what == "plugins" else os.path.join(ROOT, "docs", "plugin-examples")
            try:
                os.makedirs(folder, exist_ok=True)
            except OSError as e:
                raise RequestError(f"建不了文件夹：{e}")
            reveal_in_explorer(folder)
            self._json({"ok": True, "path": folder})
        elif u.path == "/api/agent/install":
            agent = body.get("agent")
            if not isinstance(agent, str) or agent not in AGENTS:
                raise RequestError("agent 无效")
            self._json({"ok": True, "note": start_agent_install(AGENTS[agent])})
        elif u.path == "/api/auth/check":
            # 查一次登录状态；查不了的那家（Gemini）由用户确认“我已登录”后清掉提示
            agent = body.get("agent")
            if not isinstance(agent, str) or agent not in AGENTS:
                raise RequestError("agent 无效")
            ok = AGENTS[agent].refresh_login()
            if ok is None and body.get("confirm") is True:
                AUTH.clear(agent)
                ok = True
            # 后台登录进程的情况：结束了还没登上，网页就停下来提示“没登录成功，再点一次登录”，不会一直等
            self._json({"ok": ok, "auth": AUTH.get(agent), "login": AGENTS[agent].login_state()})
        elif u.path == "/api/shutdown":
            # 圆桌.exe 关窗口时调用：回复后在后台关服务（先取消正在跑的任务，再退出进程）
            self._json({"ok": True})
            log("窗口已关闭，服务退出")
            threading.Thread(target=self.server.shutdown, daemon=True).start()
        elif u.path == "/api/settings":
            settings, restart = apply_settings(body)
            self._json({"settings": settings, "restart": restart})
        elif u.path == "/api/upload":
            name = safe_name(body.get("name", "file"))
            encoded = body.get("data")
            if not isinstance(encoded, str):
                raise RequestError("data 必须是 Base64 字符串")
            try:
                data = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                raise RequestError("Base64 数据无效")
            if len(data) > UPLOAD_LIMIT:
                raise RequestError("文件过大", 413)
            base, ext = os.path.splitext(name)
            i = 0
            while True:
                suffix = f"_{i}" if i else ""
                tail = ext[:149 - len(suffix)]
                candidate = base[:150 - len(suffix) - len(tail)] + suffix + tail
                path = os.path.join(UPLOADS, candidate)
                try:
                    with open(path, "xb") as f:
                        f.write(data)
                    break
                except FileExistsError:
                    i += 1
            self._json({"path": os.path.relpath(path, WORKSPACE).replace("\\", "/")})
        elif u.path == "/api/pick":
            # 在本机弹出系统的选择窗口，返回真实路径；文件本身不经过浏览器
            kind = "folder" if body.get("kind") == "folder" else "file"
            try:
                r = subprocess.run([sys.executable, os.path.join(ROOT, "pick_path.py"), kind],
                                   capture_output=True, timeout=600,
                                   env=dict(os.environ, PYTHONIOENCODING="utf-8"))
                paths = json.loads(r.stdout.decode("utf-8") or "[]")
            except Exception as e:
                return self._json({"error": f"打不开选择窗口：{e}"}, 500)
            self._json({"paths": paths})
        elif u.path == "/api/file":
            # 对话里的文件芯片：左键打开 / 右键“打开所在位置、另存为”。只允许工作区、各智能体项目文件夹和对话里指定过的路径
            how = body.get("how")
            if how not in ("open", "reveal", "saveas"):
                raise RequestError("how 必须是 open / reveal / saveas")
            path = resolve_output_path(body.get("path"), body.get("conv"))
            if how == "open":
                if not os.path.isfile(path) or os.path.splitext(path)[1].lower() not in DIRECT_OPEN_EXTS:
                    reveal_in_explorer(path)
                    return self._json({"ok": True, "revealed": True,
                                       "note": "已在文件管理器中定位，可从那里选择如何打开"})
                os.startfile(path) if os.name == "nt" else subprocess.Popen(["xdg-open", path])
                self._json({"ok": True})
            elif how == "reveal":
                reveal_in_explorer(path)
                self._json({"ok": True})
            else:
                if not os.path.isfile(path):
                    raise RequestError("只能另存文件，不能另存文件夹")
                try:
                    r = subprocess.run([sys.executable, os.path.join(ROOT, "pick_path.py"), "save", os.path.basename(path)],
                                       capture_output=True, timeout=600, env=dict(os.environ, PYTHONIOENCODING="utf-8"))
                    dest = (json.loads(r.stdout.decode("utf-8") or "[]") or [None])[0]
                except Exception as e:
                    return self._json({"error": f"打不开保存窗口：{e}"}, 500)
                if not dest:
                    return self._json({"ok": False, "cancelled": True})
                if os.path.normcase(os.path.abspath(dest)) == os.path.normcase(path):
                    return self._json({"ok": True, "saved": dest})
                shutil.copy2(path, dest)
                self._json({"ok": True, "saved": dest})
        elif u.path == "/api/checkpath":
            raw_path = body.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip().strip('"'):
                raise RequestError("path 必须是非空路径字符串")
            p = os.path.abspath(raw_path.strip().strip('"'))
            if not os.path.exists(p):
                return self._json({"error": f"找不到这个路径：{raw_path}"}, 404)
            self._json({"path": p, "isdir": os.path.isdir(p)})
        elif u.path == "/api/run":
            mode = body.get("mode", "direct")
            targets = list(dict.fromkeys(string_list(body.get("targets", []), "targets")))
            if any(t not in AGENTS for t in targets):
                raise RequestError("targets 包含未知智能体")
            prompt = body.get("prompt")
            if not isinstance(prompt, str):
                raise RequestError("prompt 必须是字符串")
            prompt = prompt.strip()
            if mode not in MODES or not targets or not prompt:
                return self._json({"error": "需要模式、至少一个智能体和指令"}, 400)
            if mode == "workflow" and len(targets) < 2:
                return self._json({"error": "工作流至少需要两个成员"}, 400)
            if mode in ("review", "debate", "pipeline") and len(targets) < 2:
                return self._json({"error": "互审、辩论和流水线模式至少选两个智能体"}, 400)
            models = body.get("models", {})
            if not isinstance(models, dict) or any(k not in AGENTS for k in models):
                raise RequestError("models 包含未知智能体或格式错误")
            models = {k: models[k] for k in targets if k in models}
            sources = body.get("sources", {})
            if (not isinstance(sources, dict) or any(k not in targets or not isinstance(v, str) or
                    (v and not models.get(k)) for k, v in sources.items())):
                raise RequestError(provider_api.CHANGED)
            sources = {k:v for k,v in sources.items() if v}
            try:
                seats = {k:model_routes.resolve(AGENTS[k], sources.get(k), models.get(k)) for k in targets}
            except ValueError as exc:
                raise RequestError(str(exc)) from None
            if any(not isinstance(v,str) or v not in seats[k].models() for k, v in models.items()):
                raise RequestError("models 包含无效模型")
            write = body.get("write", False)
            if type(write) is not bool:
                raise RequestError("write 必须是布尔值")
            rounds = request_rounds(body)
            if mode == "debate":
                write = False   # 辩论一律只读（执行时也是只读），路径校验按只读来，可以带圆桌自己的源码目录
            if not write:
                body["isolate"] = False   # 独立 worktree 只在可写分工时有意义
            lead = body.get("lead", targets[0])
            if lead not in targets:
                raise RequestError("主持人或作者必须是所选成员")
            files = string_list(body.get("files", []), "files")
            for key in targets:
                seat = seats[key]
                if getattr(seat, "TEXT_ONLY", False) is True:
                    if write or files or body.get("paths"):
                        raise RequestError(provider_api.TEXT_ONLY)
                    if not seat.check_login():
                        raise RequestError(provider_api.KEY_REQUIRED)
            conv = body.get("conv")
            if conv is not None and not isinstance(conv, str):
                raise RequestError("conv 必须是对话 ID")
            roles = body.get("roles", {})
            if not isinstance(roles, dict) or any(k not in AGENTS or not isinstance(v, str) or len(v) > 200
                                                  for k, v in roles.items()):
                raise RequestError("roles 必须是 {智能体: 不超过 200 字的角色说明}")
            roles = {k: v.strip() for k, v in roles.items() if k in targets and v.strip()}
            opts = {"write": write, "lead": lead, "rounds": rounds, "models": models}
            if sources:
                opts["sources"] = sources
            revisions = body.get("api_revisions", {})
            if not isinstance(revisions, dict):
                raise RequestError(provider_api.CHANGED)
            opts["api_revisions"] = revisions
            opts.update(meeting_options(body, mode))
            if roles:
                opts["roles"] = roles
            if mode == "collab" and body.get("isolate") is True:
                opts["isolate"] = True   # 分工：每家独立 git worktree
                if "isolation_baseline" in body:
                    opts["isolation_baseline"] = body["isolation_baseline"]
            # 本机路径（文件或文件夹）：不上传，直接让智能体去读
            paths = []
            root = os.path.realpath(ROOT)
            workspace = os.path.realpath(WORKSPACE)
            for p in string_list(body.get("paths", []), "paths"):
                if not p or "\x00" in p:
                    raise RequestError("paths 包含无效路径")
                p = os.path.realpath(p)
                if not os.path.exists(p):
                    raise RequestError(f"路径不存在：{p}")
                if write and not inside(p, workspace) and (inside(p, root) or inside(root, p)):
                    raise RequestError(f"可写路径与圆桌程序目录重叠：{p}（只读模式下可以选）")
                paths.append(p)
            opts["paths"] = paths
            try:
                # conv 为空 = 新对话；否则在该对话里接着问
                job = ORCH.start(mode, prompt, targets, files, opts, conv or None)
            except IsolationBaselineRequired as e:
                return self._json({"error": str(e), "isolation_baseline": e.baseline}, 409)
            except ValueError as e:
                return self._json({"error": str(e)}, 409)
            self._json({"id": job.id, "turns": job.turns})
        elif u.path == "/api/usage/claude":
            # 用户点“查询”：一次最小的 Haiku 调用，换来最新的额度数据
            try:
                seat = AGENTS["claude"]
                if getattr(seat, "TEXT_ONLY", False) is True or seat.connection_kind() == "api_key":
                    return self._json({"usage": {"ok": False, "note": "API 用量和费用请在服务商后台查看。"}})
                self._json({"usage": seat.probe_usage()})
            except Exception as e:
                self._json({"error": f"查询失败：{e}"}, 500)
        elif u.path == "/api/sessions/reset":
            agent = body.get("agent", "")
            if not isinstance(agent, str) or agent not in AGENTS:
                return self._json({"error": "unknown agent"}, 400)
            model = body.get("model")
            SESSIONS.drop(f"{agent}|{model}" if model else agent)
            self._json({"ok": True})
        elif u.path == "/api/memory":
            text = body.get("text")
            if not isinstance(text, str) or len(text) > 200000:
                raise RequestError("text 必须是不超过 20 万字的文字")
            p = ORCH.memory_path()
            os.makedirs(os.path.dirname(p), exist_ok=True)
            tmp = p + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, p)
            self._json({"ok": True, "path": p})
        elif u.path == "/api/templates":
            self._json({"templates": merge_templates([body.get("template")])})
        elif u.path == "/api/templates/delete":
            name = body.get("name")
            if not isinstance(name, str):
                raise RequestError("name 必须是模板名")
            self._json({"templates": [t for t in save_templates([t for t in load_templates() if t["name"] != name])]})
        elif u.path == "/api/templates/export":
            names = body.get("names")
            items = [t for t in load_templates() if not names or t["name"] in names]
            if not items:
                raise RequestError("没有可导出的模板")
            d = os.path.join(WORKSPACE, "导出")
            os.makedirs(d, exist_ok=True)
            p = os.path.join(d, f"圆桌模板-{time.strftime('%Y%m%d-%H%M%S')}.json")
            with open(p, "w", encoding="utf-8") as f:
                json.dump({"roundtable_templates": 1, "templates": items}, f, ensure_ascii=False, indent=2)
            self._json({"ok": True, "path": p, "count": len(items)})
        elif u.path == "/api/templates/import":
            raw = body.get("data")
            try:
                data = json.loads(raw) if isinstance(raw, str) else raw
            except ValueError:
                raise RequestError("这不是有效的模板文件（JSON 格式不对）")
            items = data.get("templates") if isinstance(data, dict) else data
            if isinstance(data, dict) and "name" in data:
                items = [data]
            if not isinstance(items, list) or not items:
                raise RequestError("文件里没有模板")
            self._json({"ok": True, "count": len(items), "templates": merge_templates(items)})
        elif u.path == "/api/update/check":
            self._json({"current": read_version()["version"], "configured": False, "note": ONLINE_UPDATE_DISABLED})
        elif u.path == "/api/update/run":
            if ORCH.running_jobs():
                return self._json({"error": "还有任务在跑，等它们跑完再更新"}, 409)
            how = body.get("how")
            if how == "zip":
                try:
                    r = subprocess.run([sys.executable, os.path.join(ROOT, "pick_path.py"), "zip"],
                                       capture_output=True, timeout=600, env=dict(os.environ, PYTHONIOENCODING="utf-8"))
                    picked = (json.loads(r.stdout.decode("utf-8") or "[]") or [None])[0]
                except Exception as e:
                    return self._json({"error": f"打不开选择窗口：{e}"}, 500)
                if not picked:
                    return self._json({"ok": False, "cancelled": True})
                self._json({"ok": True, "note": start_update(picked)})
            elif how == "github":
                raise RequestError(ONLINE_UPDATE_DISABLED)
            else:
                raise RequestError("how 必须是 github 或 zip")
        elif re.fullmatch(r"/api/job/[0-9a-f]+/resolve-tie", u.path):
            jid = u.path.split("/")[3]
            action, decision_id = body.get("action"), body.get("decision_id")
            ref, constraints = body.get("ref", ""), body.get("constraints", "")
            scope = body.get("scope", "task")
            if action not in ("select", "pause", "revise") or not isinstance(decision_id, str) or not decision_id.strip():
                raise RequestError("请指定平票决定和操作")
            if not isinstance(ref, str) or not isinstance(constraints, str):
                raise RequestError("稿号与修订要求必须是文字")
            if scope not in ("task", "conversation", "workspace") or (scope != "task" and (action != "select" or not constraints.strip())):
                raise RequestError("请为后续选稿填写适用的条件或准则")
            if action == "select" and not ref.strip():
                raise RequestError("请选择要执行的代表稿")
            if action == "revise" and not constraints.strip():
                raise RequestError("请填写澄清点、新偏好或约束")
            if jid not in ORCH.jobs:
                return self._json({"error": "not found"}, 404)
            ok, note = ORCH.resolve_debate_tie(jid, action, ref=ref, constraints=constraints, decision_id=decision_id, scope=scope)
            self._json({"ok": True, "note": note} if ok else {"error": note}, 200 if ok else 409)
        elif re.fullmatch(r"/api/job/[0-9a-f]+/reassign", u.path):
            # 分工看板：把失败的任务卡改派给另一家
            card, key = body.get("card"), body.get("agent")
            if type(card) is not int or not isinstance(key, str):
                raise RequestError("card 必须是卡片编号，agent 必须是智能体名")
            try:
                job = ORCH.reassign(u.path.split("/")[3], card, key)
            except ValueError as e:
                return self._json({"error": str(e)}, 409 if "还在跑" in str(e) else 400)
            self._json({"job": job.summary()})
        elif re.fullmatch(r"/api/job/[0-9a-f]+/retry-summary", u.path):
            turn = body.get("turn")
            if type(turn) is not int or turn < 1:
                raise RequestError("turn 必须是当前轮次的正整数")
            try:
                job = ORCH.retry_summary(u.path.split("/")[3], turn)
            except ValueError as e:
                return self._json({"error": str(e)}, 404 if str(e) == "对话不存在" else 409)
            self._json({"job": job.summary()})
        elif re.fullmatch(r"/api/job/[0-9a-f]+/continue-step", u.path):
            try:
                job = ORCH.continue_step(u.path.split("/")[3], body.get("turn"), body.get("stamp"),
                                         selections=body.get("selections"), proposal=body.get("proposal"),
                                         substitute=body.get("substitute"))
            except ValueError as e:
                return self._json({"error": str(e)}, 409)
            self._json({"job": job.summary()})
        elif re.fullmatch(r"/api/job/[0-9a-f]+/resume-review", u.path):
            turn, round_no, event = body.get("turn"), body.get("round"), body.get("draft_event")
            if type(turn) is not int or turn < 1 or type(round_no) is not int or round_no < 1 or type(event) is not int or event < 0:
                raise RequestError("请指定互审轮次、审查轮数和原作者稿编号")
            try:
                job = ORCH.resume_review(u.path.split("/")[3], turn, round_no, event)
            except ValueError as e:
                return self._json({"error": str(e)}, 404 if str(e) == "对话不存在" else 409)
            self._json({"job": job.summary()})
        elif re.fullmatch(r"/api/job/[0-9a-f]+/retry-review", u.path):
            key, turn, event = body.get("agent"), body.get("turn"), body.get("event")
            if not isinstance(key, str) or type(turn) is not int or turn < 1 or type(event) is not int or event < 0:
                raise RequestError("请指定审查席位、轮次和原卡编号")
            try:
                job = ORCH.retry_review(u.path.split("/")[3], key, turn, event)
            except ValueError as e:
                return self._json({"error": str(e)}, 404 if str(e) == "对话不存在" else 409)
            self._json({"job": job.summary()})
        elif re.fullmatch(r"/api/job/[0-9a-f]+/retry", u.path):
            # 直接模式：只让失败的那一家再答一次
            key = body.get("agent")
            if not isinstance(key, str):
                raise RequestError("agent 必须是智能体名")
            try:
                job = ORCH.retry(u.path.split("/")[3], key)
            except ValueError as e:
                return self._json({"error": str(e)}, 409 if "还在跑" in str(e) else 400)
            self._json({"job": job.summary()})
        elif re.fullmatch(r"/api/job/[0-9a-f]+/meta", u.path):
            # 改标题 / 移入项目 / 移回临时对话
            if "title" in body and not isinstance(body["title"], str):
                raise RequestError("title 必须是字符串")
            if "pinned" in body and type(body["pinned"]) is not bool:
                raise RequestError("pinned 必须是布尔值")
            job = ORCH.update_meta(u.path.split("/")[3], body.get("title"), body.get("pinned"))
            self._json({"job": job.summary()} if job else {"error": "not found"}, 200 if job else 404)
        elif re.fullmatch(r"/api/job/[0-9a-f]+/delete", u.path):
            job_id = u.path.split("/")[3]
            try:
                result = ORCH.delete_with_result(job_id)  # 一次做完删除，顺带拿到删不掉的残留路径
            except DeleteFailed as exc:
                return self._json({"error": str(exc) or "无法保存删除结果"}, 500)
            if not result.deleted:
                return self._json({"error": "该对话已不存在"}, 404)
            # 记录已删；快照 / 归档有删不掉的（比如被占用），把路径交给页面，提示用户手动删
            self._json({"ok": True, "leftovers": result.leftovers} if result.leftovers else {"ok": True})
        elif u.path.startswith("/api/cancel/"):
            job_id = u.path.rsplit("/", 1)[-1]
            stopped = ORCH.cancel(job_id)
            self._json({"ok": True} if stopped else {"error": "该对话已不存在"}, 200 if stopped else 404)
        else:
            self._json({"error": "not found"}, 404)


class LocalHTTPServer(ThreadingHTTPServer):
    if os.name == "nt":
        allow_reuse_address = False

        def server_bind(self):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            super().server_bind()


class DataDirBusy(RuntimeError):
    """另一个圆桌进程正在使用同一个数据目录。"""


class PortBindError(OSError):
    """绑定端口失败（只在绑定这一步抛出，保留原始的 errno / winerror）。"""


_DATA_LOCK = None  # 数据目录锁：拿到后一直持有到进程退出（由系统收回），不中途释放

# 加锁时这些错误才表示“被别的进程锁着”；其他错误（磁盘、权限……）原样抛出，不冒充“数据目录被占”
_LOCK_BUSY_ERRNOS = {errno.EACCES, errno.EAGAIN, getattr(errno, "EWOULDBLOCK", errno.EAGAIN),
                     getattr(errno, "EDEADLOCK", errno.EAGAIN)}


def acquire_data_lock(data_dir):
    """对 data\\jobs.lock 加独占锁。同一数据目录只允许一个服务进程读写对话记录，
    避免第二个进程（哪怕用了别的端口）把正在运行的任务改成“已中断”。"""
    global _DATA_LOCK
    os.makedirs(data_dir, exist_ok=True)
    f = open(os.path.join(data_dir, "jobs.lock"), "a+b")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        f.close()
        if isinstance(e, BlockingIOError) or e.errno in _LOCK_BUSY_ERRNOS:
            raise DataDirBusy(f"数据目录正被另一个圆桌使用：{data_dir}") from e
        raise
    _DATA_LOCK = f
    return f


def release_data_lock():
    """启动中途失败时放开数据目录锁（正常运行时不调用，锁随进程退出由系统收回）。"""
    global _DATA_LOCK
    f, _DATA_LOCK = _DATA_LOCK, None
    if f:
        try:
            f.close()
        except OSError:
            pass


# ---------- 版本、数据迁移、更新 ----------
DATA_SCHEMA = 1   # data\ 里对话记录的格式版本；以后格式变了加一，并在 MIGRATIONS 里写怎么从旧格式改过来


def _migrate_noop(data_dir):
    return None


# MIGRATIONS[n] = 把格式 n 改成 n+1 的函数（参数是 data 目录）。现在只有 1 版，没有要迁移的。
MIGRATIONS: dict = {}


def read_version():
    try:
        with open(os.path.join(ROOT, "VERSION.json"), encoding="utf-8-sig") as f:
            v = json.load(f)
        return {"version": str(v.get("version") or "0.0.0"), "repo": str(v.get("repo") or "").strip()}
    except (OSError, ValueError):
        return {"version": "0.0.0", "repo": ""}


def migrate_data(data_dir, target=None):
    """启动时（加载对话记录之前）把 data 目录迁到当前格式。需要迁移时先把对话记录备份到 backups 目录。
    返回 (原格式, 现格式)。"""
    target = DATA_SCHEMA if target is None else target
    os.makedirs(data_dir, exist_ok=True)
    vf = os.path.join(data_dir, "version.json")
    try:
        with open(vf, encoding="utf-8") as f:
            cur = int(json.load(f).get("schema", 1))
    except (OSError, ValueError, TypeError, AttributeError):
        cur = 1   # 没有版本文件的都是第 1 版（加这个文件之前的记录）
    start = cur
    if cur < target:
        backup_dir = os.path.join(ROOT, "backups")
        os.makedirs(backup_dir, exist_ok=True)
        dest = os.path.join(backup_dir, f"迁移前备份-格式{cur}-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copytree(os.path.join(data_dir, "jobs"), os.path.join(dest, "jobs"), dirs_exist_ok=True) \
            if os.path.isdir(os.path.join(data_dir, "jobs")) else os.makedirs(dest, exist_ok=True)
        while cur < target:
            step = MIGRATIONS.get(cur)
            if step is None:
                raise RuntimeError(f"不知道怎么把对话记录从第 {cur} 版格式迁到第 {cur + 1} 版")
            step(data_dir)
            cur += 1
    if cur != start or not os.path.exists(vf):
        tmp = vf + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"schema": cur, "app_version": read_version()["version"]}, f)
        os.replace(tmp, vf)
    return start, cur


ONLINE_UPDATE_DISABLED = "在线更新尚未启用。请只选择来源和内容已核实的本地安装包。"


def _ver(s):
    return tuple(int(x) for x in re.findall(r"\d+", str(s))[:4]) or (0,)


# ---------- 工作流模板（哪几家、什么模式、主持、轮数、权限、角色、模型），存在 data\templates.json ----------
TEMPLATES_PATH = os.path.join(ROOT, "data", "templates.json")
ROLE_PRESETS = ["安全审查", "性能", "可维护性", "反方辩手", "产品 / 用户视角", "测试"]


def request_rounds(data):
    try:
        return configured_rounds(data)
    except ValueError:
        raise RequestError("轮数必须是正整数") from None


def clean_template(t):
    """校验并整理一个模板；不合法抛 RequestError。只保留认识的字段。"""
    if not isinstance(t, dict):
        raise RequestError("模板格式不对")
    name = t.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > 60:
        raise RequestError("模板要有名字（60 字以内）")
    mode = t.get("mode", "direct")
    if mode not in MODES:
        raise RequestError(f"模板“{name}”的模式无效")
    targets = [k for k in (t.get("targets") or []) if isinstance(k, str) and k in AGENTS]
    out = {"name": name.strip(), "mode": mode, "targets": list(dict.fromkeys(targets))}
    out.update(meeting_options(t, mode))
    if isinstance(t.get("lead"), str) and t["lead"] in AGENTS:
        out["lead"] = t["lead"]
    if "rounds" in t:
        out["rounds"] = browser_rounds(request_rounds(t))
    if type(t.get("write")) is bool:
        out["write"] = t["write"]
    roles = t.get("roles") or {}
    if isinstance(roles, dict):
        out["roles"] = {k: v.strip()[:200] for k, v in roles.items() if k in AGENTS and isinstance(v, str) and v.strip()}
    models = t.get("models") or {}
    if isinstance(models, dict):
        sources = t.get("sources") or {}
        if not isinstance(sources, dict):
            raise RequestError(provider_api.CHANGED)
        out["models"] = {}
        for k,v in models.items():
            if k not in AGENTS or not isinstance(v, str):
                continue
            try:
                seat = model_routes.resolve(AGENTS[k],sources.get(k),v)
            except ValueError as exc:
                raise RequestError(str(exc)) from None
            if v in seat.models():
                out["models"][k] = v
                if sources.get(k):
                    out.setdefault("sources",{})[k] = sources[k]
    return out


def load_templates():
    try:
        with open(TEMPLATES_PATH, encoding="utf-8") as f:
            items = json.load(f)
        return [t for t in items if isinstance(t, dict) and t.get("name")] if isinstance(items, list) else []
    except (OSError, ValueError):
        return []


def save_templates(items):
    os.makedirs(os.path.dirname(TEMPLATES_PATH), exist_ok=True)
    tmp = TEMPLATES_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
    os.replace(tmp, TEMPLATES_PATH)
    return items


def merge_templates(items):
    """先验证整批模板，再一次写盘；其中一个轮数无效时不留下半次导入。"""
    templates = {t["name"]: t for t in load_templates()}
    for item in items:
        t = clean_template(item)
        templates.pop(t["name"], None)
        templates[t["name"]] = t
    return save_templates(list(templates.values()))


INSTALLS: dict = {}   # 家 -> 正在跑的安装窗口进程


def accounts_status(timeout=20):
    """每家：装没装、登录状态（True / False / None = 查不了）、能不能退出登录、是不是正在安装。"""
    from concurrent.futures import ThreadPoolExecutor
    items = list(AGENTS.values())

    def one(a):
        installed = bool(a.find())
        logged = None
        if installed:
            try:
                logged = a.refresh_login(timeout)
            except Exception:
                logged = None
            auth = AUTH.get(a.key)
            if logged is None and auth and auth.get("bad"):
                logged = False
        p = INSTALLS.get(a.key)
        return {"key": a.key, "label": a.label, "short": a.short or a.label, "color": a.color,
                "connection": a.connection_kind() if hasattr(a, "connection_kind") else "",
                "installed": installed, "logged_in": logged,
                "logout": a.logout_kind() if installed else None,
                "can_login": bool(installed and (a.login_command() or type(a).start_login is not Agent.start_login)),
                "installing": bool(p is not None and p.poll() is None),
                "can_install": bool(a.INSTALLABLE), "plugin": a.PLUGIN,
                "note": "" if installed else a.note(None)}
    with ThreadPoolExecutor(max_workers=max(1, len(items))) as ex:
        return list(ex.map(one, items))


def start_agent_install(agent):
    """打开图形安装窗口，只装这一家（winget / npm），不碰运行环境和桌面图标。"""
    gui = os.path.join(ROOT, "setup_gui.ps1")
    if not agent.INSTALLABLE:
        raise RequestError(f"{agent.label} 是插件接入的，圆桌没法替你安装：{agent.note(None)}")
    if os.name != "nt" or not os.path.exists(gui):
        raise RequestError("这里没法自动安装：请运行 install.ps1 -Agents " + agent.install_key())
    old = INSTALLS.get(agent.key)
    if old is not None and old.poll() is None:
        return "安装窗口已经开着了 / Installer already open"
    args = ["powershell", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
            "-File", gui, "-Mode", "install", "-Agents", agent.install_key(), "-Auto", "-Lang", ui_language()]
    INSTALLS[agent.key] = subprocess.Popen(args, cwd=ROOT, creationflags=0x08000000, close_fds=True)
    return f"已打开安装窗口，正在安装 {agent.label}；装好后这里会自动显示 / Installing {agent.label}"


def plugins_status():
    """设置页“接入新 AI”：插件文件夹、加载了哪些、哪些出错（插件在启动时加载，改了要重启圆桌）。"""
    return {"dir": PLUGIN_REPORT.get("dir", ""), "loaded": list(PLUGIN_REPORT.get("loaded", [])),
            "errors": list(PLUGIN_REPORT.get("errors", []))}


def ui_language():
    return "en" if CFG.get("language") == "en" else "zh"


def start_update(zip_path):
    """打开图形更新界面（不弹命令行窗口；它会先关掉圆桌，更新完再打开）。返回说明。"""
    script = os.path.join(ROOT, "update.ps1")
    gui = os.path.join(ROOT, "setup_gui.ps1")
    if os.name != "nt" or not os.path.exists(script):
        raise RequestError("这里没法自动更新：请关掉圆桌后运行 update.ps1")
    if os.path.exists(gui):
        args = ["powershell", "-NoProfile", "-STA", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
                "-File", gui, "-Mode", "update", "-Auto", "-Lang", ui_language()]
        flags = 0x08000000   # CREATE_NO_WINDOW：不弹命令行窗口，更新窗口照常显示
    else:   # 老版本没有图形界面：退回命令行窗口
        args = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script, "-Yes"]
        flags = getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10)
    args += ["-Zip", zip_path]
    flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    for extra in (0x01000000, 0):   # 尽量脱离圆桌自己（它马上要被关掉）
        try:
            subprocess.Popen(args, cwd=ROOT, creationflags=flags | extra, close_fds=True)
            return "更新已开始：会打开一个更新窗口显示进度，圆桌会先关掉，更新完自动重新打开 / Update started"
        except OSError:
            continue
    raise RequestError("没能启动更新")


def open_server(port):
    global ORCH
    try:
        srv = LocalHTTPServer(("127.0.0.1", port), H)  # 先占端口：端口被占就直接失败，不碰对话记录
    except OSError as e:
        raise PortBindError(e.errno, e.strerror, None, getattr(e, "winerror", None)) from e
    locked = False
    try:
        acquire_data_lock(os.path.join(ROOT, "data"))  # 再锁数据目录，最后才加载 / 恢复对话记录
        locked = True
        migrate_data(os.path.join(ROOT, "data"))       # 更新后第一次启动：对话记录需要的话迁成新格式
        ORCH = Orchestrator(AGENTS, WORKSPACE, CFG, os.path.join(ROOT, "data", "jobs"), service_root=ROOT)
    except BaseException:
        if locked:
            release_data_lock()  # 这次拿到的锁要放掉，否则同一进程里重试会一直“数据目录被占”
        srv.server_close()
        raise
    return srv


LOG_PATH = os.path.join(ROOT, "data", "server.log")


def log(msg):
    """终端里直接打印；应用模式（pythonw，没有控制台）写到 data/server.log。"""
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        if sys.stdout is not None:
            print(msg, flush=True)
    except Exception:
        pass
    if not APP_MODE and sys.stdout is not None:
        return
    try:
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def alert(msg):
    """应用模式下没有控制台：出错时弹一个系统提示框，同时写日志。"""
    log(msg)
    if (APP_MODE and SERVER_PORT is None and sys.stderr is not None
            and os.environ.get("ROUNDTABLE_HOST_REPORTS_STARTUP") == "1"):
        print(msg, file=sys.stderr, flush=True)
        return
    if APP_MODE and os.name == "nt":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, msg, "圆桌", 0x10)
        except Exception:
            pass


def find_app_browser():
    """找一个能开“应用窗口”（--app）的浏览器：优先用系统默认浏览器（Chrome / Edge），其次另一个。"""
    if os.name != "nt":
        return None
    chrome = [os.path.expandvars(p) for p in (r"%ProgramFiles%\Google\Chrome\Application\chrome.exe",
                                              r"%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe",
                                              r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe")]
    edge = [os.path.expandvars(p) for p in (r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
                                            r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe")]
    prog = ""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\http\UserChoice") as k:
            prog = winreg.QueryValueEx(k, "ProgId")[0]
    except OSError:
        pass
    order = edge + chrome if prog.lower().startswith("msedge") else chrome + edge
    return next((p for p in order if os.path.isfile(p)), None)


def use_window():
    """这次是否用独立桌面窗口：桌面图标启动、设置是 window、并且装了 pywebview。"""
    return APP_MODE and CFG.get("browser", "window") == "window" and desktop.available()


def open_page(url):
    """按设置打开网页：app = 浏览器的应用窗口（没有地址栏和标签页），default = 默认浏览器新标签页。
    独立桌面窗口（window）不走这里，由 main() 在主线程里开。"""
    exe = find_app_browser() if CFG.get("browser") != "default" else None
    if exe:
        try:
            subprocess.Popen([exe, f"--app={url}"], creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
            return
        except OSError:
            pass
    webbrowser.open(url)


def already_running(port):
    """端口上是不是已经有一个圆桌在跑（是的话直接把它的页面打开就行）。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as r:
            return b"<title>\xe5\x9c\x86\xe6\xa1\x8c</title>" in r.read(4096)
    except Exception:
        return False


def show_existing(port):
    """再次双击图标：已有独立窗口就调到前面，否则再打开一次页面。"""
    if not desktop.focus_existing():
        open_page(f"http://127.0.0.1:{port}")


_CTRL_HANDLER = None


def install_console_close_handler():
    """终端窗口被直接点 × 关掉时（不是 Ctrl+C），也先取消正在跑的任务、结束各家的子进程。"""
    global _CTRL_HANDLER
    if os.name != "nt" or sys.stdout is None:
        return
    try:
        import ctypes
        from ctypes import wintypes

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
        def handler(event):
            if event in (2, 5, 6):  # 关闭窗口 / 注销 / 关机：系统只给几秒
                try:
                    ORCH.shutdown(timeout=3)
                except Exception:
                    pass
                return True
            return False  # Ctrl+C 等照常交给 Python（变成 KeyboardInterrupt）

        ctypes.windll.kernel32.SetConsoleCtrlHandler(handler, True)
        _CTRL_HANDLER = handler  # 留着引用，免得被回收
    except Exception:
        pass


def main():
    global APP_MODE, SERVER_PORT
    APP_MODE = "--app" in sys.argv
    port = int(CFG.get("port", 8765))
    try:
        srv = open_server(port)
    except DataDirBusy as e:
        if already_running(port):
            show_existing(port)  # 已经开着：把它的窗口调出来
            return
        alert(f"没有启动：{e}\n请先关掉已经在运行的圆桌窗口，再重新打开。")
        sys.exit(1)
    except PortBindError as e:
        if getattr(e, "winerror", None) == 10013:
            alert(f"没有启动：端口 {port} 被系统保留或没有权限使用（{e}）。\n"
                  "可以在设置里（或 config.json 里）换一个端口；查看被系统保留的端口段：\n"
                  "  netsh interface ipv4 show excludedportrange protocol=tcp")
        elif already_running(port):
            log(f"圆桌已经在运行：http://127.0.0.1:{port}")
            if "--no-browser" not in sys.argv:
                show_existing(port)
            return
        else:
            alert(f"没有启动：端口 {port} 已被别的程序占用（{e}）。\n可以在 config.json 里换一个端口。")
        sys.exit(1)
    except OSError as e:
        alert(f"没有启动：{e}")
        sys.exit(1)
    SERVER_PORT = srv.server_port
    url = f"http://127.0.0.1:{srv.server_port}"  # 用实际端口（config 里写 0 时由系统分配）
    window = use_window() and "--no-browser" not in sys.argv
    log(f"圆桌已启动：{url}\n工作区：{WORKSPACE}\n" +
        ("由圆桌窗口程序管理" if parent_pid_arg() else "关掉窗口就退出" if window
         else "关掉网页后会自动退出" if APP_MODE else "按 Ctrl+C 退出"))
    install_console_close_handler()
    threading.Thread(target=auth_watcher, daemon=True).start()
    threading.Thread(target=project_watcher, daemon=True).start()
    try:
        if window:
            # 独立桌面窗口：窗口要在主线程里跑，服务放到后台线程；窗口关掉就关服务
            serving = threading.Thread(target=srv.serve_forever, daemon=True)
            serving.start()
            try:
                desktop.run(url, lambda: len(ORCH.running_jobs()), srv.shutdown)
            except desktop.WindowFailed as e:
                # 窗口没打开（比如缺 WebView2）：改用浏览器窗口，关网页后自动退出
                log(f"独立窗口打不开（{e}），改用浏览器")
                window = False
                srv.shutdown()
                serving.join()
        if not window:
            parent = parent_pid_arg()
            if parent:
                threading.Thread(target=parent_watcher, args=(srv, parent), daemon=True).start()
            elif APP_MODE:
                threading.Thread(target=idle_watcher, args=(srv, time.time()), daemon=True).start()
            if "--no-browser" not in sys.argv:
                open_page(url)
            srv.serve_forever()
    except KeyboardInterrupt:
        pass
    except Exception as e:  # 窗口出错：记下来，后面照常收尾
        alert(f"圆桌窗口出错：{e}")
    finally:
        # 先取消正在跑的任务（结束各家的子进程、记成“服务关闭，已取消”），再关端口
        try:
            stopped = ORCH.shutdown(timeout=10)
            if stopped:
                log(f"已取消 {len(stopped)} 个正在跑的任务")
        finally:
            srv.server_close()


if __name__ == "__main__":
    main()
