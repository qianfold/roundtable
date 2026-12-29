"""Resolve per-meeting model sources without changing the machine's login."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import uuid

import agents
import provider_api as api

BAD_PROFILE = "请为每个来源填写不同的名称和有效的模型 ID。"
CHANGED = api.CHANGED


def provider(key):
    return "gemini" if key == "antigravity" else key


def fingerprint(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=True).encode()).hexdigest()[:32]


def _name(value):
    return (isinstance(value, str) and 0 < len(value.strip()) <= 64
            and value.isprintable() and not any(c in value for c in "<>"))


def _options(row, key, model):
    if not isinstance(row, dict) or not isinstance(model, str) or model not in row.get("models", ()):
        raise ValueError(CHANGED)
    return api.validate_settings(dict(base_url=row.get("base_url"), protocol=row.get("protocol"),
                                      keyless=row.get("keyless", False), model=model), key)


def _profile(row, key):
    fields = {"name", "base_url", "protocol", "models", "keyless", "id", "revision", "secret"}
    if not isinstance(row, dict) or set(row) - fields or not _name(row.get("name")):
        raise ValueError(BAD_PROFILE)
    models = row.get("models")
    if (not isinstance(models, list) or not 1 <= len(models) <= 64
            or not all(isinstance(m, str) for m in models) or len(set(models)) != len(models)):
        raise ValueError(BAD_PROFILE)
    for m in models:
        options = _options(row, key, m)
    options.pop("model")
    return dict(options, name=row["name"].strip(), models=models.copy())


def profiles(cfg, key):
    raw = cfg.get(key + "_profiles")
    if not isinstance(raw, list):
        return []
    result = []
    for row in raw[:24]:
        try:
            data = _profile(row, key)
            if all(isinstance(row.get(k), str) and re.fullmatch("[0-9a-f]{32}", row[k]) for k in ("id","revision")):
                result.append(dict(data, id=row["id"], revision=row["revision"]))
        except (ValueError, TypeError):
            continue
    return result


def _read_key(root, key, row):
    try:
        return api.get_key(root, row["base_url"], key, row["id"])
    except (ValueError, ImportError):
        raise ValueError(api.VAULT_ERROR) from None


def _secret(root, key, row, data, old):
    secret = row.get("secret", "")
    if not isinstance(secret, str) or (secret and not re.fullmatch(r"[!-~]{1,1280}", secret)):
        raise ValueError("API 密钥格式无效")
    if data.get("keyless"):
        if secret:
            raise ValueError("免密连接不能提交密钥。")
        return "", ""
    saved = ""
    if old and old["base_url"] == data["base_url"] and not old.get("keyless"):
        saved = _read_key(root, key, old)
    if not secret and not saved:
        raise ValueError(api.KEY_REQUIRED)
    return saved, secret


def prepare_profiles(root, key, previous, rows):
    """Validate a whole seat before making any credential changes. Never accept client-generated IDs."""
    if not isinstance(rows, list) or len(rows) > 24:
        raise ValueError(BAD_PROFILE)
    todo = {p["id"]:p for p in previous}
    names, result, changes, retired = set(), [], [], []
    for row in rows:
        data = _profile(row, key)
        ident = row.get("id", "")
        if not isinstance(ident, str) or (ident and ident not in todo):
            raise ValueError(CHANGED)
        # A moved or keyless source still consumes its ID. Retire its old key separately.
        old = todo.pop(ident, None)
        if old and row.get("revision") != old["revision"]:
            raise ValueError(CHANGED)
        if data["name"].casefold() in names:
            raise ValueError(BAD_PROFILE)
        names.add(data["name"].casefold())
        if old and dict(data, id=ident, revision=old["revision"]) == old and not row.get("secret"):
            result.append(old)
            continue
        saved, secret = _secret(root, key, row, data, old)
        ident = ident or uuid.uuid4().hex
        if secret:
            changes.append((key, data["base_url"], saved, secret, ident))
        if old and (old["base_url"] != data["base_url"] or data.get("keyless")):
            retired.append(old)
        result.append(dict(data, id=ident, revision=uuid.uuid4().hex))
    for old in [*retired, *todo.values()]:
        if not old.get("keyless"):
            secret = _read_key(root, key, old)
            if secret:
                changes.append((key, old["base_url"], secret, "", old["id"]))
    return result, changes


def test_profile(root, key, previous, row, model):
    data = _profile(row, key)
    ident = row.get("id")
    old = next((p for p in previous if p["id"] == ident), None)
    if ident and (not old or old["revision"] != row.get("revision")):
        raise ValueError(CHANGED)
    saved, secret = _secret(root, key, row, data, old)
    return _options(data, key, model), secret or saved


def harness_groups(home, profile):
    """Only allow model metadata. The launcher resolves credentials inside Harness."""
    path = Path(home, "profiles", profile, "cordis.patch.yml")
    try:
        if not path.is_file() or path.stat().st_size > 1024 * 1024:
            return {}
        import yaml

        class Loader(yaml.BaseLoader):
            def compose_node(self, parent, index):
                if self.check_event(yaml.AliasEvent):
                    raise ValueError("alias")
                return super().compose_node(parent, index)

        # BaseLoader treats 'off' as a string and does not construct Python objects.
        patches = yaml.load(path.read_text(encoding="utf-8-sig"), Loader=Loader)
        if not isinstance(patches, list):
            return {}
        providers = {}
        for entry in patches:
            if not isinstance(entry, dict) or entry.get("id") != "llm-pi-ai":
                continue
            if entry.get("disabled") == "true":
                providers.clear()
                continue
            config = entry.get("config")
            if isinstance(config, dict) and isinstance(config.get("providers"), dict):
                providers.update(config["providers"])
    except (OSError, ImportError, ValueError, RecursionError):
        return {}
    except Exception as exc:
        if isinstance(exc, yaml.YAMLError):
            return {}
        raise
    groups = {}
    for name, meta in providers.items():
        if (not _name(name) or name in ("deepseek-account","deepseek-official") or not isinstance(meta,dict)
                or meta.get("disabled") == "true" or not isinstance(meta.get("models"), list)):
            continue
        families = {}
        for row in meta["models"][:128]:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                continue
            model = row["id"]
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,199}",model):
                continue
            efforts = row.get("reasoningEfforts")
            levels = [e for e in ("off","minimal","low","medium","high","xhigh","max","ultra")
                      if isinstance(efforts, (dict,list)) and e in efforts]
            label = row["name"] if _name(row.get("name")) else model
            base = "dsh-" + fingerprint([name,model])
            families[base] = dict(base=base,label=label,levels=levels,sep="@",word="思考",
                                  default="high" if "high" in levels else (levels or [""])[0], model_id=model)
        if families:
            # Address changes must invalidate stale pages. Do not export credentials or URLs.
            identity = [name,meta.get("api"),meta.get("apiKeyEnv"),meta.get("baseURL"),meta.get("baseUrl"),meta.get("base_url"),families]
            groups[name] = (fingerprint(identity), list(families.values()))
    return groups


class HarnessSource(agents.DeepSeekAgent):
    def __init__(self, cfg, name, source, group):
        super().__init__(cfg)
        self.source_name = name
        self.source = source
        self.connection_id, self.families = group
        self.by_base = {f["base"]:f for f in self.families}

    def models(self):
        return [f["base"] + ("@" + lv if lv else "") for f in self.families for lv in (f["levels"] or [""])]

    def default_model(self):
        first = self.families[0]
        return first["base"] + ("@" + first["default"] if first["default"] else "")

    def status(self, procs=None):
        status = agents.Agent.status(self,procs)
        status.update(families=self.families, auth=None)
        return status

    def running(self, procs, windows=None):
        return True, ""

    def connection_kind(self):
        return "provider"

    def uses_desktop_account(self):
        return False

    def check_login(self, timeout=30):
        return None

    def display_model(self, model):
        base, _, effort = model.partition("@")
        return self.by_base[base]["label"] + ("@" + effort if effort else "")

    def session_name(self, model):
        return agents.Agent.session_name(self, self.source_name + " · " + self.display_model(model).partition("@")[0])

    def session_key(self, model):
        return super().session_key(model) + "|" + self.connection_id

    def _model_lines(self, model, effort):
        row = self.by_base.get(model)
        if not row or (effort and effort not in row["levels"]):
            raise agents.AgentError(CHANGED)
        return ["- id: agent-default-model", "  config:",
                "    provider: " + json.dumps(self.source_name),
                "    model: " + json.dumps(row["model_id"])]


def codex_groups(main):
    """Use the provider/model pair only. Never import unrelated CLI permissions from a profile."""
    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib
        except ImportError:
            return {}
    try:
        path = agents.CodexAgent._home() / "config.toml"
        if path.stat().st_size > 2*1024*1024:
            return {}
        cfg = tomllib.loads(path.read_text("utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return {}
    providers = cfg.get("model_providers", {})
    profiles = cfg.get("profiles", {})
    if not isinstance(providers,dict) or not isinstance(profiles,dict):
        return {}
    choices = {}
    for p in profiles.values():
        if not isinstance(p,dict):
            continue
        name, model, effort = p.get("model_provider"), p.get("model"), p.get("model_reasoning_effort","")
        if (not isinstance(name,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}",name)
                or not isinstance(model,str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:+-]{0,159}",model)
                or not isinstance(effort,str) or effort not in ("","none","minimal","low","medium","high","xhigh","max")
                or (name!="openai" and not isinstance(providers.get(name),dict))):
            continue
        key = "codex-" + fingerprint(name)
        meta = providers.get(name) or {}
        if not isinstance(meta,dict):
            continue
        label = meta.get("name") if _name(meta.get("name")) else name
        if key not in choices:
            choices[key] = CodexSource(main.cfg, key, name, label, meta.get("base_url") or cfg.get("openai_base_url"))
        choices[key].add_model(model,effort)
    return choices


class CodexSource(agents.CodexAgent):
    def __init__(self, cfg, source, provider_name, label, url):
        super().__init__(dict(cfg, persistent_app_server=False), "local")
        self.source, self.source_name = source, label
        self.provider_override = provider_name
        self.connection_id = fingerprint([provider_name,url])
        self.available_models = {}

    def add_model(self, model, effort):
        base = "codex-" + fingerprint([self.provider_override, model])
        family = self.available_models.setdefault(base,dict(base=base,label=model,model_id=model,
                                                           levels=[],default=effort,sep="@"))
        if effort and effort not in family["levels"]:
            family["levels"].append(effort)

    def connection_kind(self):
        return "provider"

    def _families(self):
        return list(self.available_models.values())

    def default_model(self):
        return self.models()[0]

    def display_model(self, model):
        base, _, effort = model.partition("@")
        return self.available_models[base]["model_id"] + ("@"+effort if effort else "")

    def session_key(self, model):
        return super().session_key(model) + "|" + self.connection_id

    def _ask(self, prompt, workspace, write, timeout, handle, model, key):
        if model not in self.models():
            raise agents.AgentError(CHANGED)
        return super()._ask(prompt, workspace, write, timeout, handle, self.display_model(model), key)


def _home(cfg):
    return Path(cfg.get("dsh_home") or os.environ.get("DSH_HOME") or Path.home()/".dsh")


def _harness(seat, source):
    for name, group in harness_groups(_home(seat.cfg),"headless").items():
        if source == "dsh-" + fingerprint(name):
            routed = HarnessSource(seat.cfg, name, source, group)
            routed.app_config = seat.app_config
            return routed
    raise ValueError(CHANGED)


def _direct(main, key, options, source, name, revision, ident=""):
    seat = agents.make_seat({key+"_backend":"direct",key+"_api":options},key)
    if seat.error:
        raise ValueError(CHANGED)
    seat.profile_id, seat.source, seat.source_name = ident, source, name
    seat.connection_id = revision
    return seat


def _native(main, key):
    cfg = main.app_config
    mode = cfg.get(key+"_native_backend", "cli" if key == "gemini" else "auto")
    if mode not in (("cli",) if key == "gemini" else ("desktop","auto","local")):
        mode = "cli" if key == "gemini" else "auto"
    seat = agents.make_seat(dict(cfg, **{key+"_backend":mode}), key)
    seat.source = "native"
    return seat


def resolve(main, source, model=None):
    """Resolve a client selection strictly against the server's per-seat allowlist."""
    if not source:
        return main
    key = provider(main.key)
    if key not in api.PROVIDERS or not isinstance(source,str) or main.PLUGIN:
        raise ValueError(CHANGED)
    cfg = main.app_config
    if source == "native" and getattr(main,"TEXT_ONLY",False) is True:
        seat = _native(main,key)
    elif source == "saved" and getattr(main,"TEXT_ONLY",False) is not True and cfg.get(key+"_api"):
        options = cfg[key+"_api"]
        seat = _direct(main,key,options,source,"",fingerprint([options,cfg.get(key+"_api_revision")]))
    elif source.startswith("codex-") and key == "codex":
        seat = codex_groups(main).get(source)
        if not seat:
            raise ValueError(CHANGED)
        seat.app_config = cfg
    elif source.startswith("dsh-") and key == "deepseek":
        seat = _harness(main, source)
    else:
        row = next((r for r in profiles(cfg,key) if "api-"+r["id"] == source), None)
        if not row:
            raise ValueError(CHANGED)
        seat = _direct(main,key,_options(row,key,model),source,row["name"],row["revision"],row["id"])
    if model is not None and model not in seat.models():
        raise ValueError(CHANGED)
    return seat


def status(main, procs):
    info = main.status(procs)
    key = provider(main.key)
    if key not in api.PROVIDERS or main.PLUGIN:
        return info
    cfg = main.app_config
    groups = []
    def add(seat, source, name="", models=None, disabled=False):
        result = seat.status(procs) if seat is not main else info
        group = {k:result[k] for k in ("models","default_model","families","available","running","running_note",
                                        "note","connection","text_only","project_name","auth") if k in result}
        group.update(source=source, name=name, revision=getattr(seat,"connection_id",""))
        if isinstance(seat,agents.CodexAgent) and not source.startswith("codex-") and group["connection"]=="provider":
            provider_name = seat._config("model_provider")
            if _name(provider_name):
                group["name"] = provider_name
        if key=="deepseek" and not group.get("text_only") and group["connection"]=="unknown":
            group["needs_consent"]=True
        if models:
            group["models"] = models
        if disabled:
            group.update(available=False,running=False,desktop_only=True)
        if source and source != "native":
            group["auth"] = None
        groups.append(group)

    direct = getattr(main,"TEXT_ONLY",False) is True
    if direct:
        add(_native(main,key),"native")
    else:
        add(main,"")
    if key == "codex":
        for source, candidate in codex_groups(main).items():
            candidate.app_config = cfg
            add(candidate,source,candidate.source_name)
    if key == "deepseek":
        home = _home(main.cfg)
        for mode in ("headless","desktop"):
            for name,group in harness_groups(home,mode).items():
                source = "dsh-" + fingerprint(name)
                if any(r["source"] == source for r in groups):
                    continue
                candidate = HarnessSource(main.cfg, name, source, group)
                candidate.app_config = cfg
                add(candidate, source, name, disabled=mode=="desktop")
    if direct:
        add(main,"")
    elif cfg.get(key+"_api"):
        try:
            add(resolve(main,"saved"),"saved")
        except ValueError:
            pass
    for row in profiles(cfg,key):
        source = "api-"+row["id"]
        target = _direct(main,key,_options(row,key,row["models"][0]),source,row["name"],row["revision"],row["id"])
        add(target,source,row["name"],row["models"])
    if len(groups)>1:
        info["sources"] = groups
    return info
