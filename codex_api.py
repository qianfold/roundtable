"""Endpoint-bound Windows credentials and a cancellable, text-only API worker."""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import sys
from urllib.parse import urlsplit

DEFAULTS = {"base_url": "https://api.openai.com/v1", "protocol": "responses", "model": ""}
MODES = ("auto", "desktop", "local", "direct")
TEXT_ONLY = "Codex API 直连只支持文本。请移除附件并关闭写入，或切换到本机 Codex。"
KEY_REQUIRED = "请在设置的“模型与权限”中为此 API 地址保存密钥。"
VAULT_ERROR = "无法访问 Windows 凭据管理器，请检查当前 Windows 用户的凭据服务。"
CHANGED = "Codex 接入设置已更改，请刷新页面后重新选择。"


def validate_settings(value):
    if not isinstance(value, dict) or set(value) - DEFAULTS.keys():
        raise ValueError("Codex API 配置格式错误")
    data = {**DEFAULTS, **value}
    if not all(isinstance(v, str) for v in data.values()) or data["protocol"] not in ("responses", "chat"):
        raise ValueError("Codex API 配置格式错误")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./:@+-]{0,159}", data["model"]):
        raise ValueError("请填写有效的 API 模型 ID")
    raw = data["base_url"].strip().rstrip("/")
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        port = parts.port
    except ValueError:
        raise ValueError("API 地址无效") from None
    if (len(raw) > 512 or not host or not raw.isascii() or re.search(r"[\x00-\x20\x7f\\?#%]",raw)
            or parts.username is not None or port == 0 or parts.netloc.endswith(":")
            or not re.fullmatch(r"[A-Za-z0-9._:-]+", host)
            or not re.fullmatch(r"[/a-zA-Z0-9._~-]*",parts.path)
            or any(p in (".", "..") for p in parts.path.split("/"))
            or parts.path.lower().endswith(("/responses", "/chat/completions"))):
        raise ValueError("请填写 API 基础地址，不要包含密钥、查询参数或完整请求路径。")
    if parts.scheme != "https" and not (parts.scheme=="http" and host in {"127.0.0.1","localhost","::1"}):
        raise ValueError("API 地址须使用 HTTPS，只有本机回环地址可以使用 HTTP。")
    data["base_url"] = parts.scheme + "://" + parts.netloc.lower() + parts.path
    return data


def _target(root, base_url):
    identity = os.path.normcase(os.path.realpath(root)) + "\n" + base_url
    return "Roundtable/Codex/" + hashlib.sha256(identity.encode("utf8")).hexdigest()


def get_key(root, base_url):
    import win32cred
    try:
        row = win32cred.CredRead(_target(root,base_url), win32cred.CRED_TYPE_GENERIC)
        if row.get("UserName") != base_url:
            return ""
        secret = row["CredentialBlob"].decode("utf8")
        if not re.fullmatch(r"[!-~]{1,2048}", secret):
            raise ValueError(VAULT_ERROR)
        return secret
    except Exception as error:
        if getattr(error, "winerror", None) == 1168:
            return ""
        raise ValueError(VAULT_ERROR) from None


def set_key(root, base_url, secret):
    import win32cred
    target = _target(root,base_url)
    try:
        if secret:
            win32cred.CredWrite({"TargetName":target, "Type":win32cred.CRED_TYPE_GENERIC,
                                 "UserName":base_url, "CredentialBlob":secret.encode("utf8"),
                                 "Persist":win32cred.CRED_PERSIST_LOCAL_MACHINE}, 0)
        else:
            win32cred.CredDelete(target,win32cred.CRED_TYPE_GENERIC)
    except Exception as error:
        if secret or getattr(error,"winerror",None)!=1168:
            raise ValueError(VAULT_ERROR) from None


def parse_reply(protocol, data):
    if not isinstance(data,dict) or data.get("error"):
        return ""
    if protocol == "chat":
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        if choice.get("finish_reason") != "stop" or msg.get("refusal") or msg.get("tool_calls"):
            return ""
        text = msg.get("content")
        return text.strip() if isinstance(text,str) else ""
    if data.get("status") != "completed" or data.get("incomplete_details"):
        return ""
    chunks = []
    for item in data.get("output") or []:
        if item.get("type") == "reasoning":
            continue
        if (item.get("type")!="message" or item.get("role")!="assistant"
                or item.get("status","completed") != "completed"):
            return ""
        for part in item.get("content") or []:
            if part.get("type")!="output_text" or not isinstance(part.get("text"),str):
                return ""
            chunks.append(part["text"])
    return "\n".join(chunks).strip()


def request_text(options, key, prompt, timeout):
    settings = validate_settings(options)
    url = urlsplit(settings["base_url"])
    path = url.path
    body = {"model":settings["model"], "stream":False}
    if settings["protocol"] == "chat":
        path += "/chat/completions"
        body["messages"] = [{"role":"user","content":prompt}]
    else:
        path += "/responses"
        body.update(input=prompt, store=False)
    # Never follow a redirect with an Authorization header. No tool or filesystem interface.
    factory = http.client.HTTPSConnection if url.scheme=="https" else http.client.HTTPConnection
    conn = factory(url.hostname, url.port, timeout=timeout)
    try:
        conn.request("POST",path,body=json.dumps(body,ensure_ascii=False).encode(),
                     headers={"Authorization":"Bearer "+key,"Content-Type":"application/json","Accept":"application/json"})
        with conn.getresponse() as response:
            if not 200 <= response.status < 300:
                return {"error":"http","status":response.status}
            limit = 16 * 1024 * 1024
            raw = response.read(limit+1)
            if len(raw)>limit:
                return {"error":"size"}
    finally:
        conn.close()
    try:
        data = json.loads(raw)
        text = parse_reply(settings["protocol"],data)
    except (ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError):
        text = ""
    if not text or key in text:
        return {"error":"incomplete"}
    usage = data.get("usage") or {}
    counts = {}
    if isinstance(usage,dict):
        for dest, other in (("input_tokens","prompt_tokens"),("output_tokens","completion_tokens")):
            n = usage.get(dest,usage.get(other))
            if type(n) is int and n >= 0:
                counts[dest]=n
    return {"text":text,"usage":counts}


def worker():
    # The parent passes credentials on stdin. Never echo request bodies, exception strings or HTTP error bodies.
    try:
        request = json.loads(sys.stdin.buffer.read())
        reply = request_text(**request)
    except TimeoutError:
        reply = {"error":"timeout"}
    except Exception:
        reply = {"error":"connection"}
    sys.stdout.buffer.write(json.dumps(reply,ensure_ascii=False).encode("utf8"))


if __name__ == "__main__":
    worker()
