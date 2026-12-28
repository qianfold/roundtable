"""Provider-specific text APIs with per-installation Windows credentials."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import sys
from urllib.parse import urlsplit

PROVIDERS = {
    "claude": ("Claude", "https://api.anthropic.com", ("messages", "messages-key", "chat", "responses")),
    "codex": ("Codex", "https://api.openai.com/v1", ("responses", "chat")),
    "gemini": ("Gemini", "https://generativelanguage.googleapis.com/v1beta", ("generate", "chat", "responses")),
    "deepseek": ("DeepSeek", "https://api.deepseek.com", ("chat", "responses")),
}
MODES = ("auto", "desktop", "local", "direct")
TEXT_ONLY = "API 直连只支持文本。请移除附件并关闭写入，或切换到本机接法。"
KEY_REQUIRED = "请在设置的“模型与权限”中为此 API 地址保存密钥。"
VAULT_ERROR = "无法访问 Windows 凭据管理器，请检查当前 Windows 用户的凭据服务。"
CHANGED = "接入设置已更改，请刷新页面后重新选择。"
BUSY = "有成员仍在工作，请等本轮结束再切换接法。"
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
LIMIT = 16 * 1024 * 1024


def defaults(provider):
    _, base, protocols = PROVIDERS[provider]
    return {"base_url": base, "protocol": protocols[0], "model": ""}


def validate_settings(value, provider="codex"):
    if provider not in PROVIDERS or not isinstance(value, dict) or set(value) - {"base_url", "protocol", "model", "keyless"}:
        raise ValueError("API 配置格式错误")
    data = {**defaults(provider), **value}
    keyless = data.pop("keyless", False)
    if type(keyless) is not bool or not all(isinstance(v, str) for v in data.values()):
        raise ValueError("API 配置格式错误")
    if data["protocol"] not in PROVIDERS[provider][2]:
        raise ValueError("所选接口协议与服务商不匹配。")
    model_pattern = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}" if data["protocol"] == "generate" else r"[A-Za-z0-9][A-Za-z0-9_./:@+-]{0,159}"
    if not re.fullmatch(model_pattern, data["model"]):
        raise ValueError("请填写有效的 API 模型 ID")
    raw = data["base_url"].strip().rstrip("/")
    try:
        parts = urlsplit(raw)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ValueError("API 地址无效") from None
    if (len(raw) > 512 or not host or not raw.isascii() or re.search(r"[\x00-\x20\x7f\\?#%]", raw)
            or parts.username is not None or port == 0 or parts.netloc.endswith(":")
            or not re.fullmatch(r"[A-Za-z0-9._:-]+", host)
            or (":" in host and parts.netloc.lower() != f"[{host}]" + (f":{port}" if port else ""))
            or not re.fullmatch(r"[/a-zA-Z0-9._~-]*", parts.path)
            or any(p in (".", "..") for p in parts.path.split("/"))
            or parts.path.lower().endswith(("/responses", "/chat/completions", "/messages"))):
        raise ValueError("请填写 API 基础地址，不要包含密钥、查询参数或完整请求路径。")
    if parts.scheme != "https" and not (parts.scheme == "http" and host in LOOPBACK):
        raise ValueError("API 地址须使用 HTTPS，只有本机回环地址可以使用 HTTP。")
    if keyless:
        if host not in LOOPBACK:
            raise ValueError("免密仅适用于本机回环地址。")
        data["keyless"] = True
    # The Anthropic SDK appends /v1/messages itself.
    path = parts.path.removesuffix("/v1") if data["protocol"].startswith("messages") else parts.path
    data["base_url"] = parts.scheme + "://" + parts.netloc.lower() + path
    return data


def _target(root, base_url, provider="codex", profile=""):
    identity = os.path.normcase(os.path.realpath(root)) + "\n" + base_url
    if profile:
        identity += "\n" + profile
    return "Roundtable/" + PROVIDERS[provider][0] + "/" + hashlib.sha256(identity.encode("utf8")).hexdigest()


def get_key(root, base_url, provider="codex", profile=""):
    import win32cred
    try:
        row = win32cred.CredRead(_target(root, base_url, provider, profile), win32cred.CRED_TYPE_GENERIC)
        if row.get("UserName") != base_url:
            return ""
        # CredWrite takes Unicode and CredRead returns UTF-16LE bytes on Windows.
        blob = row["CredentialBlob"]
        secret = blob.decode("utf-16-le") if isinstance(blob, bytes) else blob
        if not re.fullmatch(r"[!-~]{1,1280}", secret):
            raise ValueError(VAULT_ERROR)
        return secret
    except Exception as error:
        if getattr(error, "winerror", None) == 1168:
            return ""
        raise ValueError(VAULT_ERROR) from None


def set_key(root, base_url, secret, provider="codex", profile=""):
    import win32cred
    target = _target(root, base_url, provider, profile)
    try:
        if secret:
            win32cred.CredWrite({"TargetName": target, "Type": win32cred.CRED_TYPE_GENERIC,
                                 "UserName": base_url, "CredentialBlob": secret,
                                 "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE}, 0)
        else:
            win32cred.CredDelete(target, win32cred.CRED_TYPE_GENERIC)
    except Exception as error:
        if secret or getattr(error, "winerror", None) != 1168:
            raise ValueError(VAULT_ERROR) from None


def parse_reply(protocol, data):
    if not isinstance(data, dict) or data.get("error"):
        return ""
    if protocol == "generate":
        candidate = (data.get("candidates") or [{}])[0]
        content = candidate.get("content") or {}
        if (candidate.get("finishReason") != "STOP" or content.get("role", "model") != "model"
                or (data.get("promptFeedback") or {}).get("blockReason")):
            return ""
        parts = content.get("parts") or []
        if any(not isinstance(part.get("text"), str) for part in parts):
            return ""
        return "".join(part["text"] for part in parts if not part.get("thought")).strip()
    if protocol == "chat":
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        if (choice.get("finish_reason") != "stop" or msg.get("refusal") or msg.get("tool_calls")
                or msg.get("function_call") or msg.get("role", "assistant") != "assistant"):
            return ""
        text = msg.get("content")
        return text.strip() if isinstance(text, str) else ""
    if data.get("status") != "completed" or data.get("incomplete_details"):
        return ""
    chunks = []
    for item in data.get("output") or []:
        if item.get("type") == "reasoning":
            continue
        if (item.get("type") != "message" or item.get("role") != "assistant"
                or item.get("status", "completed") != "completed"):
            return ""
        for part in item.get("content") or []:
            if part.get("type") != "output_text" or not isinstance(part.get("text"), str):
                return ""
            chunks.append(part["text"])
    return "\n".join(chunks).strip()


def _reply(text, key, usage):
    if not text or (key and key in text):
        return {"error": "incomplete"}
    counts = {}
    if isinstance(usage, dict):
        for name, alt, gemini in (("input_tokens", "prompt_tokens", "promptTokenCount"),
                                  ("output_tokens", "completion_tokens", "candidatesTokenCount")):
            n = usage.get(name, usage.get(alt, usage.get(gemini)))
            if type(n) is int and n >= 0:
                counts[name] = n
    return {"text": text, "usage": counts}


def _messages(settings, key, prompt, timeout):
    try:
        import anthropic
    except ImportError:
        return {"error": "sdk"}

    def guard(request):
        if settings.get("keyless"):
            request.headers.pop("x-api-key", None)
            request.headers.pop("authorization", None)
        elif settings["protocol"] == "messages-key":
            request.headers.pop("authorization", None)
            request.headers["x-api-key"] = key

    transport = anthropic.DefaultHttpxClient(follow_redirects=False, trust_env=False,
                                             event_hooks={"request": [guard]})
    try:
        with anthropic.Anthropic(api_key=key or "local", base_url=settings["base_url"],
                                 http_client=transport, max_retries=0, timeout=timeout) as client:
            reply = client.messages.create(model=settings["model"], max_tokens=8192,
                                           messages=[{"role": "user", "content": prompt}])
            if reply.stop_reason not in ("end_turn", "stop_sequence") or reply.role != "assistant":
                return {"error": "incomplete"}
            if any(b.type not in ("text", "thinking", "redacted_thinking") for b in reply.content):
                return {"error": "incomplete"}
            text = "\n".join(b.text for b in reply.content if b.type == "text").strip()
            return _reply(text, key, {"input_tokens": reply.usage.input_tokens,
                                      "output_tokens": reply.usage.output_tokens})
    except anthropic.APIStatusError as exc:
        return {"error": "http", "status": exc.status_code}
    except anthropic.APITimeoutError:
        return {"error": "timeout"}
    except anthropic.APIError:
        return {"error": "connection"}


def request_text(options, key, prompt, timeout, provider="codex"):
    settings = validate_settings(options, provider)
    if settings.get("keyless"):
        key = ""
    elif not re.fullmatch(r"[!-~]{1,1280}", key):
        return {"error": "credential"}
    if settings["protocol"].startswith("messages"):
        return _messages(settings, key, prompt, timeout)
    url = urlsplit(settings["base_url"])
    path = url.path
    body = {"model": settings["model"], "stream": False}
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if key:
        if settings["protocol"] == "generate":
            headers["x-goog-api-key"] = key
        else:
            headers["Authorization"] = "Bearer " + key
    if settings["protocol"] == "generate":
        path += "/models/" + settings["model"] + ":generateContent"
        body = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
    elif settings["protocol"] == "chat":
        path += "/chat/completions"
        body["messages"] = [{"role": "user", "content": prompt}]
    else:
        path += "/responses"
        body.update(input=prompt, store=False)
    # No redirects, inherited proxy, local tools or filesystem API.
    factory = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    conn = factory(url.hostname, url.port, timeout=timeout)
    try:
        conn.request("POST", path, body=json.dumps(body, ensure_ascii=False).encode(), headers=headers)
        with conn.getresponse() as response:
            if not 200 <= response.status < 300:
                return {"error": "http", "status": response.status}
            raw = response.read(LIMIT + 1)
            if len(raw) > LIMIT:
                return {"error": "size"}
    finally:
        conn.close()
    try:
        data = json.loads(raw)
        text = parse_reply(settings["protocol"], data)
    except (ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError):
        return {"error": "incomplete"}
    return _reply(text, key, (data.get("usage") or data.get("usageMetadata")) if text else None)


def worker():
    # Credentials arrive on stdin. Never echo provider errors or request bodies.
    try:
        request = json.loads(sys.stdin.buffer.read())
        # The parent supplies its package directories, without cwd, PYTHONPATH or startup hooks.
        paths = request.pop("sdk_paths", ())
        if paths and request.get("provider") == "claude":
            sys.path[:] = [p for p in sys.path if p not in paths] + list(dict.fromkeys(paths))
        reply = request_text(**request)
    except TimeoutError:
        reply = {"error": "timeout"}
    except Exception:
        reply = {"error": "connection"}
    sys.stdout.buffer.write(json.dumps(reply, ensure_ascii=False).encode("utf8"))


if __name__ == "__main__":
    worker()
