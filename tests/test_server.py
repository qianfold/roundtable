"""运行方式：python workspace/tests/test_server.py"""
import base64
import concurrent.futures
import http.client
import importlib.util
import json
import os
import re
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch


ROOT = Path(os.environ.get("ROUNDTABLE_AGENTS_DIR") or Path(__file__).resolve().parents[1])
sys.path.append(str(Path(__file__).resolve().parents[1]))   # 本检出根目录（sandbox_tmp 在这里）
import sandbox_tmp  # noqa: E402,F401  （Windows 沙箱下让 tempfile 建的临时目录可写）


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # 独立的配置、作业和上传目录，避免加载或恢复真实会话。
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        site = Path(temp.name)
        source = Path(os.environ.get("ROUNDTABLE_SOURCE_DIR", ROOT))
        shutil.copy(source / "server.py", site)
        (site / "static").mkdir()
        shutil.copy(source / "static/index.html", site / "static")
        sys.path.insert(0, str(ROOT))
        cls.addClassCleanup(sys.path.remove, str(ROOT))
        spec = importlib.util.spec_from_file_location("server_under_test", site / "server.py")
        cls.app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.app)
        cls.httpd = cls.app.open_server(0)
        # 测试结束时手动放掉数据目录锁（真实运行时由进程退出收回），临时目录才能删掉
        cls.addClassCleanup(lambda: cls.app._DATA_LOCK and cls.app._DATA_LOCK.close())
        cls.addClassCleanup(cls.httpd.server_close)
        thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(cls.httpd.shutdown)

    def request(self, path, body=None, headers=None, token=True):
        h = {"X-Roundtable-Token": self.app.TOKEN} if token else {}
        if body is not None:
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port,
                                          timeout=40 if path=="/api/connection/check" else 5)
        try:
            conn.request("GET" if body is None else "POST", path,
                         None if body is None else json.dumps(body).encode(), h)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, json.loads(raw) if resp.getheader("Content-Type").startswith("application/json") else raw
        finally:
            conn.close()

    def test_duplicate_start_preserves_running_record(self):
        job = self.saved_job()
        job.state = "running"
        job.save()
        record = Path(job.store_dir) / (job.id + ".json")
        before = record.read_bytes()
        with self.assertRaises(OSError):
            with self.app.open_server(self.httpd.server_port):
                self.fail("duplicate listener started")
        self.assertEqual(record.read_bytes(), before)
        self.assertIs(self.app.ORCH.jobs[job.id], job)

    def test_answer_timeout_defaults_to_unlimited_and_roundtrips(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(self.app.CFG), \
                patch.object(self.app, "CFG_PATH", str(Path(d) / "config.json")):
            self.assertEqual(self.app.load_cfg()["timeout"], 0)
            self.app.CFG.pop("timeout", None)
            self.assertEqual(self.request("/api/settings")[1]["settings"]["timeout"], 0)
            for value in (900, 0, 60, 7200):
                code, response = self.request("/api/settings", {"timeout": value})
                self.assertEqual(code, 200, response)
                self.assertEqual(response["settings"]["timeout"], value)
                self.assertEqual(self.app.load_cfg()["timeout"], value)
                self.assertEqual(self.app.ORCH.cfg["timeout"], value)
            for invalid in (False, 1, 59, -1, None):
                self.assertEqual(self.request("/api/settings", {"timeout": invalid})[0], 400)

    def test_token_and_index(self):
        self.assertEqual(self.request("/api/jobs", token=False)[0], 403)
        code, page = self.request("/", token=False)
        self.assertEqual(code, 200)
        self.assertIn(self.app.TOKEN.encode(), page)
        self.assertNotIn(b"__ROUNDTABLE_TOKEN__", page)

    def test_switch_ui_language_updates_project_title_without_renaming_directories(self):
        app = self.app
        agent = app.AGENTS["codex"]
        previous = app.ui_language()
        fired = threading.Event()
        with tempfile.TemporaryDirectory() as d, patch.dict(agent.cfg, {"project_dir": d}), \
                patch.object(app, "sync_project_titles", fired.set):
            try:
                for lang, name in (("en", "Roundtable – Codex"), ("zh", "圆桌 – Codex")):
                    code, _ = self.request("/api/settings", {"language": lang})
                    self.assertEqual(code, 200)
                    self.assertTrue(fired.wait(2))
                    fired.clear()
                    self.assertEqual((agent.project_name(), agent.project_path()), (name, d))
                    self.assertEqual(list(Path(d).iterdir()), [])
            finally:
                app.apply_settings({"language": previous})

    def test_codex_settings_are_local_and_switch_without_leaking_keys(self):
        import provider_api
        app=self.app
        before=Path(app.CFG_PATH).read_bytes()
        old=app.AGENTS["codex"]
        self.addCleanup(Path(app.CFG_PATH).write_bytes,before)
        saved={}
        def put(root,url,key,provider):
            saved[url]=key
        options={"base_url":"https://gateway.invalid/v1","protocol":"chat","model":"custom/name"}
        key="fixture-secret-789"
        body=dict(codex_backend="direct",codex_api=options,codex_key=key)
        with patch.dict(app.CFG,app.CFG), patch.dict(app.AGENTS,app.AGENTS), patch.dict(app.MODEL_FIELD,app.MODEL_FIELD), \
                patch.object(provider_api,"get_key",side_effect=lambda root,url,provider:saved.get(url,"")), \
                patch.object(provider_api,"set_key",side_effect=put):
            for bad in [dict(codex_backend="bad"),dict(body,codex_api=dict(options,base_url="http://example.com/v1")),
                        dict(body,codex_api=dict(options,api_key=key)),dict(body,codex_key="key\nbad")]:
                code,response=self.request("/api/settings",bad)
                self.assertEqual(code,400)
                self.assertNotIn(key,json.dumps(response))
            self.assertFalse(saved)
            code,response=self.request("/api/settings",body)
            self.assertEqual(code,200,response)
            self.assertTrue(response["settings"]["codex_has_key"])
            self.assertNotIn(key,json.dumps(response))
            self.assertEqual(saved[options["base_url"]],key)
            self.assertNotIn(key,Path(app.CFG_PATH).read_text("utf8"))
            self.assertIsNot(old,app.ORCH.agents["codex"])
            self.assertTrue(app.ORCH.agents["codex"].TEXT_ONLY)
            self.assertNotIn(key,json.dumps(self.request("/api/settings")[1]))
            self.assertEqual(self.request("/api/run",dict(mode="direct",targets=["codex"],prompt="demo",write=True))[0],400)
            changed=dict(options,base_url="https://elsewhere.invalid/v1")
            self.assertEqual(self.request("/api/settings",dict(codex_backend="direct",codex_api=changed))[0],400)
            revision = response["settings"]["codex_revision"]
            self.assertTrue(revision)
            for stale in [{"forget_codex_key":True},
                          {"forget_codex_key":True,"codex_api":options,"codex_revision":"old"},
                          {"codex_api":options,"codex_revision":"old","codex_key":"stale"}]:
                self.assertEqual(self.request("/api/settings",stale)[0],400)
                self.assertEqual(saved[options["base_url"]],key)
            self.assertEqual(self.request("/api/settings",dict(forget_codex_key=True,codex_api=options,codex_revision=revision))[0],200)
            self.assertFalse(saved[options["base_url"]])
            self.assertEqual(self.request("/api/settings",{"codex_backend":"local"})[0],200)
            self.assertEqual(app.ORCH.agents["codex"].backend,"local")

    def test_four_providers_probe_join_meeting_and_restore_native_tools(self):
        import provider_api
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        app=self.app
        path=Path(app.CFG_PATH)
        original=path.read_bytes()
        self.addCleanup(path.write_bytes,original)
        saved={}
        calls=[]
        keys={key:"fixture-secret-"+key for key in provider_api.PROVIDERS}
        class Backend(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                raw=self.rfile.read(int(self.headers["Content-Length"]))
                body=json.loads(raw)
                if self.path=="/v1/messages":
                    provider="claude"
                    response=dict(id="msg_test",type="message",role="assistant",model="test-id",stop_reason="end_turn",
                                  content=[dict(type="text",text="claude OK")],usage={"input_tokens":2,"output_tokens":1})
                elif self.path=="/responses":
                    provider="codex"
                    response=dict(status="completed",output=[dict(type="message",role="assistant",
                                  content=[dict(type="output_text",text="codex OK")])])
                elif self.path=="/models/test-id:generateContent":
                    provider="gemini"
                    response=dict(candidates=[dict(finishReason="STOP",content={"role":"model","parts":[{"text":"gemini OK"}]})])
                elif self.path=="/chat/completions":
                    provider="deepseek"
                    response=dict(choices=[dict(finish_reason="stop",message={"role":"assistant","content":"deepseek OK"})])
                else:
                    self.send_error(404)
                    return
                valid=(self.headers.get("x-goog-api-key")==keys[provider] if provider=="gemini" else
                       self.headers.get("Authorization")=="Bearer "+keys[provider])
                calls.append((provider,valid,body))
                out=json.dumps(response).encode()
                self.send_response(200 if valid else 401)
                self.send_header("Content-Type","application/json")
                self.send_header("Content-Length",str(len(out)))
                self.end_headers()
                self.wfile.write(out)
        api=ThreadingHTTPServer(("127.0.0.1",0),Backend)
        self.addCleanup(api.server_close)
        thread=threading.Thread(target=api.serve_forever,daemon=True)
        thread.start()
        self.addCleanup(api.shutdown)
        base=f"http://127.0.0.1:{api.server_port}"
        def put(root,url,secret,key):
            saved[key,url]=secret
        with patch.dict(app.CFG,app.CFG),patch.dict(app.AGENTS,app.AGENTS),patch.dict(app.MODEL_FIELD,app.MODEL_FIELD), \
                patch.object(provider_api,"get_key",side_effect=lambda root,url,key:saved.get((key,url),"")), \
                patch.object(provider_api,"set_key",side_effect=put):
            change={}
            for key in keys:
                options=dict(provider_api.defaults(key),base_url=base,model="test-id")
                change[key+"_backend"]="direct"
                change[key+"_api"]=options
                change[key+"_key"]=keys[key]
                probe=dict(provider=key,options=options,secret=keys[key])
                self.assertEqual(self.request("/api/connection/check",probe), (200,{"ok":True}))
                self.assertIn("Reply with exactly OK.",json.dumps(calls[-1][2]))
            self.assertFalse(saved)
            self.assertEqual(original,path.read_bytes())
            code,response=self.request("/api/settings",change)
            self.assertEqual(code,200,response)
            self.assertEqual(len(saved),4)
            revisions={k:response["settings"][k+"_revision"] for k in keys}
            self.assertEqual(len(set(revisions.values())),4)
            self.assertTrue(all(app.AGENTS[k].TEXT_ONLY for k in keys))
            payload=dict(mode="direct",targets=list(keys),prompt="hello four",models={k:"test-id" for k in keys})
            self.assertEqual(self.request("/api/run",payload)[0],409)
            self.assertEqual(len(calls),4)
            code,result=self.request("/api/run",dict(payload,api_revisions=revisions))
            self.assertEqual(code,200,result)
            job=app.ORCH.jobs[result["id"]]
            job._thread.join(45)
            self.assertEqual(job.state,"done",job.events[-1])
            answers={e["agent"]:e["text"] for e in job.events if e["kind"]=="output"}
            self.assertEqual(answers,{k:k+" OK" for k in keys})
            self.assertEqual(len(calls),8)
            self.assertTrue(all(valid for _,valid,_ in calls))
            public=json.dumps([response,self.request("/api/settings")[1],job.events,job.opts])+path.read_text("utf-8-sig")
            for key in keys:
                self.assertNotIn(keys[key],public)
                self.assertEqual(self.request("/api/logout",{"agent":key})[0],400)
            self.assertEqual(self.request("/api/settings",dict(gemini_backend="antigravity"))[0],200)
            self.assertIn("antigravity",app.ORCH.agents)
            self.assertNotIn("gemini",app.ORCH.agents)
            native=dict(claude_backend="auto",codex_backend="local",gemini_backend="cli",deepseek_backend="desktop")
            self.assertEqual(self.request("/api/settings",native)[0],200)
            self.assertNotIn("antigravity",app.ORCH.agents)
            self.assertTrue(all(not getattr(app.AGENTS[k],"TEXT_ONLY",False) for k in keys))
            self.assertEqual(len(saved),4)

    def test_named_api_sources_dispatch_all_four_without_changing_login(self):
        import provider_api
        from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
        app = self.app
        path = Path(app.CFG_PATH)
        self.addCleanup(path.write_bytes, path.read_bytes())
        saved, calls = {}, []
        class Reply(BaseHTTPRequestHandler):
            def log_message(self,*args): pass
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                calls.append((self.path,self.headers.get("Authorization"),body["model"]))
                data={"status":"completed","output":[{"type":"message","role":"assistant",
                      "content":[{"type":"output_text","text":"received"}]}]}
                self.send_response(200)
                self.send_header("Content-Type","application/json")
                self.end_headers()
                self.wfile.write(json.dumps(data).encode())
        httpd=ThreadingHTTPServer(("127.0.0.1",0),Reply)
        self.addCleanup(httpd.server_close)
        threading.Thread(target=httpd.serve_forever,daemon=True).start()
        self.addCleanup(httpd.shutdown)
        base="http://127.0.0.1:%s/v1" % httpd.server_port
        def get(root,url,key,profile=""):
            return saved.get((url,key,profile),"")
        def put(root,url,secret,key,profile=""):
            if secret: saved[url,key,profile]=secret
            else: saved.pop((url,key,profile),None)
        with patch.dict(app.CFG,app.CFG),patch.dict(app.AGENTS,app.AGENTS),patch.dict(app.MODEL_FIELD,app.MODEL_FIELD), \
                patch.object(provider_api,"get_key",side_effect=get),patch.object(provider_api,"set_key",side_effect=put):
            app.apply_settings(dict(gemini_backend="cli"))
            originals=dict(app.AGENTS)
            settings=app.current_settings()
            change={}
            keys=list(provider_api.PROVIDERS)
            for k in keys:
                change[k+"_profiles"]=[dict(name=g,base_url=base,protocol="responses",models=["shared","other/demo"],
                    secret="fake-"+k+"-"+g) for g in ("one","two")]
                change[k+"_profiles_revision"]=settings[k+"_profiles_revision"]
            probe=dict(provider="claude",profile=change["claude_profiles"][1],model="other/demo")
            self.assertEqual(self.request("/api/connection/check",probe),(200,{"ok":True}))
            self.assertFalse(saved)
            self.assertEqual(calls.pop(),("/v1/responses","Bearer fake-claude-two","other/demo"))
            busy = self.saved_job()
            busy.targets, busy.state = ["codex"], "running"
            self.assertEqual(self.request("/api/settings",change),(400,{"error":provider_api.BUSY}))
            self.assertFalse(saved)
            busy.state = "done"
            code,response=self.request("/api/settings",change)
            self.assertEqual(code,200,response)
            self.assertEqual(len(saved),8)
            self.assertEqual(self.request("/api/settings",change)[0],400)
            settings=response["settings"]
            for k in keys: self.assertIs(app.AGENTS[k],originals[k])
            code,catalog=self.request("/api/agents")
            self.assertEqual(code,200)
            by_key={item["key"]:item for item in catalog["agents"]}
            self.assertNotIn("fake-",json.dumps([response,catalog])+path.read_text("utf-8-sig"))
            def payload(index):
                groups={k:next(g for g in by_key[k]["sources"] if g["name"]==("one","two")[index]) for k in keys}
                return dict(mode="direct",targets=keys,prompt="Routing test",models={k:"shared" for k in keys},
                    sources={k:g["source"] for k,g in groups.items()},api_revisions={k:g["revision"] for k,g in groups.items()})
            first=payload(0)
            for extra in [dict(write=True),dict(paths=["test.txt"]),dict(files=["x"]),
                          dict(sources=dict(first["sources"],codex=first["sources"]["claude"])),
                          dict(models=dict(first["models"],deepseek="not-listed")),dict(api_revisions={})]:
                self.assertIn(self.request("/api/run",dict(first,**extra))[0],(400,409))
            self.assertFalse(calls)
            for i in range(2):
                opts=payload(i)
                code,result=self.request("/api/run",opts)
                self.assertEqual(code,200,result)
                job=app.ORCH.jobs[result["id"]]
                job._thread.join(25)
                self.assertEqual(job.state,"done",job.events[-1])
                self.assertEqual(sorted(calls),sorted([("/v1/responses","Bearer fake-"+k+"-"+("one","two")[i],"shared") for k in keys]))
                self.assertNotIn("fake-",json.dumps([job.opts,job.events]))
                self.assertEqual([(k,v["model"]) for k,v in job.opts["direct_api"].items()],[(k,"shared") for k in keys])
                calls.clear()
            row1,row2=settings["codex_profiles"]
            def edit(rows):
                return {"codex_profiles":rows,"codex_profiles_revision":settings["codex_profiles_revision"]}
            self.assertEqual(self.request("/api/settings",edit([dict(row1,base_url=base+"/alt"),row2]))[0],400)
            self.assertEqual(len(saved),8)
            with patch.object(app,"save_cfg",side_effect=OSError("disk unavailable")):
                with self.assertRaises(OSError):
                    app.apply_settings(edit([dict(row1,secret="new"),row2]))
            self.assertEqual(saved[base,"codex",row1["id"]],"fake-codex-one")
            self.assertEqual(self.request("/api/settings",edit([dict(row2,secret="updated")]))[0],200)
            self.assertEqual(len(saved),7)
            self.assertNotIn((base,"codex",row1["id"]),saved)
            self.assertEqual(saved[base,"codex",row2["id"]],"updated")
            self.assertEqual(self.request("/api/run",first)[0],400)
            self.assertEqual(self.request("/api/run",opts)[0],409)
            with self.assertRaises(app.AgentError):
                app.ORCH.ask(job,"codex","retry","retry")
            self.assertFalse(calls)

    def test_multi_seat_credential_failure_is_atomic(self):
        import provider_api
        app=self.app
        before=Path(app.CFG_PATH).read_bytes()
        saved={"claude":"previous"}
        def fail(root,url,secret,key):
            if key=="codex":
                raise ValueError("fixture-private-error")
            saved[key]=secret
        body={}
        for k in ["claude","codex"]:
            body.update({k+"_backend":"direct",k+"_api":dict(provider_api.defaults(k),model="test"),
                         k+"_key":"replace-secret"})
        with patch.object(provider_api,"get_key",side_effect=lambda root,url,key:saved.get(key,"")), \
                patch.object(provider_api,"set_key",side_effect=fail):
            code,res=self.request("/api/settings",body)
            self.assertEqual(code,400)
            self.assertNotIn("fixture-private",json.dumps(res))
            self.assertEqual(saved,{"claude":"previous"})
            self.assertEqual(before,Path(app.CFG_PATH).read_bytes())

    def test_english_add_ai_guide(self):
        app=self.app
        with tempfile.TemporaryDirectory() as temp, patch.dict(app.CFG,{"language":"en"}):
            p=Path(temp)/"add-ai.md"
            p.write_text("Guide in English",encoding="utf8")
            with patch.object(app,"ADD_AI_GUIDE_EN",str(p),create=True):
                self.assertEqual(self.request("/api/guide/add-ai")[1]["text"],"Guide in English")

    def test_plugins_and_add_ai_guide(self):
        self.assertEqual(self.request("/api/plugins", token=False)[0], 403)
        code, r = self.request("/api/plugins")
        self.assertEqual(code, 200)
        self.assertEqual(set(r), {"dir", "loaded", "errors"})
        guide = Path(self.app.ROOT) / "docs" / "接入新AI.md"
        code, g = self.request("/api/guide/add-ai")
        self.assertEqual(code, 200)
        if guide.exists():
            self.assertEqual(g["text"], guide.read_text(encoding="utf-8-sig"))
        else:                              # 测试用的临时目录里没有 docs：说明找不到，不报 500
            self.assertEqual(g["text"], "")
            self.assertIn("接入新AI.md", g["error"])
        self.assertEqual(self.request("/api/plugins/open", {"what": "../x"})[0], 400)
        # 插件接入的没法一键安装
        fake = type("Fake", (self.app.Agent,), {"key": "fakeplug", "label": "Fake", "INSTALLABLE": False,
                                                 "find": lambda s: None, "note": lambda s, e: "自己装"})({})
        with self.assertRaises(self.app.RequestError):
            self.app.start_agent_install(fake)

    def test_token_appears_once(self):
        """圆桌.exe 用正则从页面里读令牌：页面里只能有一处“请求头名, 令牌”的写法，且就是真令牌。"""
        import re
        _, page = self.request("/", token=False)
        found = re.findall(rb'"X-Roundtable-Token", "([^"]+)"', page)
        self.assertEqual(found, [self.app.TOKEN.encode()])

    def test_each_page_has_a_fresh_script_nonce(self):
        nonces = set()
        for path in ("/", "/index.html"):
            conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=5)
            try:
                conn.request("GET", path)
                resp = conn.getresponse()
                policy = resp.getheader("Content-Security-Policy")
                nonce, = re.findall(r"script-src 'self' 'nonce-([\w-]+)'(?=;)", policy)
                self.assertIn(f'<script nonce="{nonce}">'.encode(), resp.read())
                nonces.add(nonce)
            finally:
                conn.close()
        self.assertEqual(len(nonces), 2)

    def test_static_files(self):
        site = Path(self.app.ROOT)
        (site / "static" / "vendor").mkdir(exist_ok=True)
        (site / "static" / "vendor" / "x.js").write_text("ok()", encoding="utf-8")
        (site / "secret.py").write_text("no", encoding="utf-8")
        code, body = self.request("/static/vendor/x.js", token=False)
        self.assertEqual((code, body), (200, b"ok()"))
        for bad in ("/static/../server.py", "/static/..%2Fsecret.py", "/static/vendor/../../secret.py",
                    "/static/", "/static/index.html", "/static/vendor/missing.js", "/static//x.js"):
            with self.subTest(bad=bad):
                self.assertEqual(self.request(bad, token=False)[0], 404)
        self.assertEqual(self.request("/static/vendor/x.js", headers={"Host": "example.invalid"}, token=False)[0], 403)

    def test_host(self):
        for path in ("/", "/api/jobs"):
            self.assertEqual(self.request(path, headers={"Host": "example.invalid"})[0], 403)

    def test_post_headers(self):
        for header in ({"Content-Type": "text/plain"}, {"Origin": "http://example.invalid"}):
            self.assertEqual(self.request("/api/run", {}, header)[0], 403)

    def test_length(self):
        for endpoint, limit in (("run", self.app.JSON_LIMIT), ("upload", self.app.UPLOAD_LIMIT)):
            self.assertEqual(self.request("/api/" + endpoint, {}, {"Content-Length": str(limit + 1)})[0], 413)
        self.assertEqual(self.request("/api/run", {}, {"Content-Length": "-1"})[0], 400)

    def test_duplicate_reviewer(self):
        body = dict(mode="review", targets=["claude", "claude"], prompt="review")
        self.assertEqual(self.request("/api/run", body)[0], 400)

    def test_advanced_mode_and_templates_validate_options(self):
        body = dict(prompt="task", mode="workflow", targets=["claude", "codex"], blind=True,
                    verify=True, strategy="rigorous", approve_plan=True, budget_minutes=5)
        with patch.object(self.app.ORCH, "start") as start:
            start.return_value.id, start.return_value.turns = "abc", 1
            self.assertEqual(self.request("/api/run", body)[0], 200)
            saved = self.app.clean_template(dict(body, name="sample"))
            for key in ("blind", "verify", "strategy", "approve_plan", "budget_minutes"):
                self.assertEqual(start.call_args.args[4][key], body[key])
                self.assertEqual(saved[key], body[key])
            for bad in ({"targets": ["claude"]}, {"strategy": "other"}, {"blind": "false"},
                        {"budget_minutes": -1}, {"budget_minutes": True}, {"approve_plan": 1}):
                self.assertEqual(self.request("/api/run", dict(body, **bad))[0], 400)
            self.assertEqual(start.call_count, 1)

    def test_unselected_model_is_not_dispatched(self):
        body = dict(prompt="task", targets=["claude"], models={"codex": "stale-model"})
        with patch.object(self.app.ORCH, "start") as start:
            start.return_value.id, start.return_value.turns = "abc", 1
            self.assertEqual(self.request("/api/run", body)[0], 200)
            self.assertEqual(start.call_args.args[4]["models"], {})

    def saved_job(self):
        from orchestrator import Job
        engine = self.app.ORCH
        job = Job("direct", "fixture", [], [], {}, engine.store_dir)
        engine.jobs[job.id] = job
        self.addCleanup(engine.jobs.pop, job.id, None)
        job.save()
        self.assertTrue((Path(engine.store_dir) / (job.id + ".json")).is_file())
        return job

    def test_only_retry_summary_requires_current_turn(self):
        job = self.saved_job()
        job.turns = 1
        endpoint = f"/api/job/{job.id}/retry-summary"
        self.assertEqual(self.request("/api/job/abc/retry-summary", {"turn": 1})[0], 404)
        self.assertEqual(self.request(endpoint, {"turn": job.turns + 1})[0], 409)
        self.assertEqual(self.request(endpoint, {"turn": job.turns})[0], 409)
        with patch.object(self.app.ORCH, "retry_summary", return_value=job) as retry:
            for body in ({}, {"turn": True}, {"turn": 0}, {"turn": "1"}):
                self.assertEqual(self.request(endpoint, body)[0], 400)
            retry.assert_not_called()
            status, result = self.request(endpoint, {"turn": 1})
            self.assertEqual((status, result["job"]["id"]), (200, job.id))
            retry.assert_called_once_with(job.id, 1)

    def test_tie_decision_is_in_detail_only_and_post_is_explicit(self):
        job = self.saved_job()
        job.mode, job.state = "debate", "needs_input"
        decision = {"decision_id": "first", "status": "waiting", "representatives": ["A"],
                    "candidates": [{"ref": "A", "text": "第一行\n第二行"}]}
        job.opts["tie_decision"] = decision
        self.assertEqual(self.request(f"/api/job/{job.id}")[1]["job"]["tie_decision"], decision)
        listed = next(j for j in self.request("/api/jobs")[1]["jobs"] if j["id"] == job.id)
        self.assertNotIn("tie_decision", listed)
        endpoint = f"/api/job/{job.id}/resolve-tie"
        with patch.object(self.app.ORCH, "resolve_debate_tie", return_value=(True, "ok")) as resolve:
            for body in ({"action": "select", "ref": "A"}, {"action": "select", "decision_id": "first"},
                         {"action": "revise", "decision_id": "first", "constraints": " "},
                         {"action": "pause", "decision_id": []}, {"action": [], "decision_id": "first"}):
                self.assertEqual(self.request(endpoint, body)[0], 400)
            valid = {"action": "select", "ref": "A", "decision_id": "first"}
            self.assertEqual(self.request(endpoint, valid, token=False)[0], 403)
            self.assertEqual(self.request("/api/job/999/resolve-tie", valid)[0], 404)
            resolve.assert_not_called()
            self.assertEqual(self.request(endpoint, valid)[0], 200)
            resolve.assert_called_once_with(job.id, "select", ref="A", constraints="", decision_id="first", scope="task")
            resolve.return_value = False, "该平票已有决定"
            self.assertEqual(self.request(endpoint, valid), (409, {"error": "该平票已有决定"}))

    def test_real_tie_decision_survives_pause_reload_and_selection(self):
        from orchestrator import Job
        import debate_tie_flow

        job = self.saved_job()
        job.mode, job.targets = "debate", ["claude", "codex", "antigravity", "deepseek"]
        engine = self.app.ORCH
        a, b = "T1-R1-claude", "T1-R1-codex"
        drafts = {a: "执行甲稿\n保留第 2 条。", b: "执行乙稿\n保留第 2 条。"}
        replies = {seat: f"表决：同意 {a}、{b}\n首选：{a if i < 2 else b}\n立场：不变"
                   for i, seat in enumerate(job.targets)}
        with patch.object(engine, "parallel", return_value={}):
            state, note = debate_tie_flow.adjudicate(engine, job, "T1-R1", drafts, {a: 2, b: 2},
                                                     replies, {a: "claude", b: "codex"}, drafts)
            self.assertTrue(job.finish(state, "info", note))
            path = f"/api/job/{job.id}"
            get = lambda: self.request(path)[1]["job"]["tie_decision"]
            pending = get()
            self.assertEqual(pending["status"], "waiting")
            self.assertNotIn("frozen", pending)
            self.assertEqual(set(pending["representatives"]), {a, b})
            self.assertEqual(len(pending["comparison"]), 5)
            self.assertEqual(set(pending["preferred_reasons"]), set(job.targets))
            action = {"decision_id": pending["decision_id"], "action": "pause"}
            self.assertEqual(self.request(path + "/resolve-tie", action)[0], 200)
            record = Path(job.store_dir) / (job.id + ".json")
            engine.jobs[job.id] = Job.load(record, job.store_dir)
            self.assertEqual(get()["status"], "paused")
            action.update(action="select", ref=b, scope="conversation", constraints="本对话只要在线方案已获认可，就优先保持在线。")
            self.assertEqual(self.request(path + "/resolve-tie", action)[0], 200)
            engine.jobs[job.id] = Job.load(record, job.store_dir)
            final = get()
            self.assertEqual((final["status"], final["selected"]), ("selected", b))
            self.assertEqual(final["selection_scope"], "conversation")
            self.assertEqual(final["selection_note"], action["constraints"])
            self.assertIn(action["constraints"], engine._tie_user_texts(engine.jobs[job.id]))
            self.assertEqual(self.request(path + "/resolve-tie", action)[0], 200)
            self.assertEqual(self.request(path + "/resolve-tie", dict(action, scope="workspace"))[0], 409)
            self.assertEqual({c["ref"]: c["text"] for c in final["candidates"]}, drafts)
            action["ref"] = a
            self.assertEqual(self.request(path + "/resolve-tie", action)[0], 409)

    def test_workspace_and_actual_agent_project_remain_public(self):
        from types import SimpleNamespace
        app = self.app
        with tempfile.TemporaryDirectory() as tmp:
            agent = SimpleNamespace(cfg={}, PROJECT_FOLDER="current", LEGACY_PROJECT_FOLDER="legacy")
            current, legacy, custom = [Path(tmp, d) for d in ("current", "legacy", "custom")]
            with patch.object(app, "ROOT", tmp), patch.dict(app.AGENTS, {"fixture":agent}, clear=True):
                for project in (legacy, current, custom):
                    project.mkdir()
                    if project == custom:
                        agent.cfg["project_dir"] = str(custom)
                    item = project / "report.txt"
                    item.write_text("fixture", encoding="utf-8")
                    self.assertEqual(app.resolve_output_path(str(item)), str(item.resolve()))
                    self.assertIn(os.path.realpath(app.WORKSPACE), app.output_roots())
                self.assertNotIn(str(current), app.output_roots())
                self.assertNotIn(str(legacy), app.output_roots())

    def test_file_actions_follow_each_conversation_selection_after_resume_and_restart(self):
        from orchestrator import Job
        from urllib.parse import urlencode
        from PIL import Image
        app = self.app
        engine = app.ORCH
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "selected"
            folder.mkdir()
            exact, sibling, child = Path(tmp) / "one.png", Path(tmp) / "two.png", folder / "child.png"
            for p in (exact, sibling, child):
                Image.new("RGB", (3, 2)).save(p)
            def send(paths, conv=None):
                with patch.object(engine, "_run", side_effect=lambda j: j.finish("done", "info", "fixture")):
                    status, data = self.request("/api/run", {"mode":"direct", "targets":["codex"], "prompt":"fixture",
                                                             "paths":list(map(str, paths)), "conv":conv})
                    self.assertEqual(status, 200, data)
                    engine.jobs[data["id"]]._thread.join(5)
                    return data["id"]
            a, b = send([exact]), send([sibling])
            self.addCleanup(engine.jobs.pop, a, None)
            self.addCleanup(engine.jobs.pop, b, None)
            send([folder], a)
            send([], a)
            statefile = Path(engine.store_dir, a + ".json")
            engine.jobs[a] = Job.load(statefile, engine.store_dir)
            def actions(conv, path, expected):
                base = {"path":str(path), "conv":conv}
                for how in ("open", "reveal", "saveas"):
                    code, reply = self.request("/api/file", {**base, "how":how})
                    self.assertEqual(code, expected, (how, reply))
                    if expected == 403:
                        self.assertIn("重新附加", reply["error"])
                code, reply = self.request("/api/image?" + urlencode(base))
                self.assertEqual(code, expected, reply)
            with patch.object(app.os, "startfile", create=True) as opened, \
                    patch.object(app, "reveal_in_explorer") as revealed, \
                    patch.object(app.subprocess, "run") as picker, patch.object(app.shutil, "copy2") as copied:
                picker.return_value.stdout = json.dumps([str(Path(tmp, "out.png"))]).encode()
                actions(a, exact, 200)
                actions(a, child, 200)
                actions(b, sibling, 200)
                actions(a, sibling, 403)
                actions(b, exact, 403)
                actions(b, child, 403)
                self.assertEqual((opened.call_count, revealed.call_count, copied.call_count), (3, 3, 3))
                legacy = json.loads(statefile.read_text(encoding="utf-8"))
                legacy.pop("attachment_sources", None)
                legacy["opts"]["paths"] = [str(exact)]
                legacy["events"].append({"kind":"output", "text":str(child)})
                statefile.write_text(json.dumps(legacy), encoding="utf-8")
                engine.jobs[a] = Job.load(statefile, engine.store_dir)
                actions(a, exact, 200)
                actions(a, child, 403)
                exact.unlink()
                exact.mkdir()
                actions(a, exact, 403)

    def test_explicit_attachment_in_other_tools_worktrees(self):
        a, b = self.saved_job(), self.saved_job()
        app = self.app
        with tempfile.TemporaryDirectory() as tmp:
            # 即使目录层次与本会的隔离分工相似，也要核对实际取得工作树的根。
            external = Path(tmp, "third-party", "worktrees", a.id, "t1", "member", "result.txt")
            external.parent.mkdir(parents=True)
            external.write_text("external", encoding="utf8")
            private = Path(tmp, "previous-install", "worktrees", a.id, "t1", "member")
            private.mkdir(parents=True)
            app.ORCH._track_worktree(a, str(private))
            self.assertEqual(self.request("/api/file", {"path": str(external), "conv": b.id, "how": "reveal"})[0], 403)
            b.record_attachment_paths([str(external)])
            with patch.object(app, "reveal_in_explorer"):
                self.assertEqual(self.request("/api/file", {"path": str(external), "conv": b.id, "how": "reveal"})[0], 200)
            self.assertEqual(self.request("/api/file", {"path": str(external), "conv": a.id, "how": "reveal"})[0], 403)

    def test_only_registered_worktrees_supply_images_and_files(self):
        from orchestrator import Job
        from urllib.parse import urlencode
        from PIL import Image
        app = self.app
        a, b = self.saved_job(), self.saved_job()
        with tempfile.TemporaryDirectory() as old_workspace, patch.object(app, "reveal_in_explorer"):
            roots = (Path(app.ROOT, "worktrees", a.id), Path(app.WORKSPACE, ".roundtable", "worktrees", a.id[:8]),
                     Path(old_workspace, ".roundtable", "worktrees", a.id[:8]), Path(old_workspace, "worktrees", a.id))
            for root in roots:
                work = root / "t1" / "member"
                work.mkdir(parents=True)
                Image.new("RGB", (2, 2)).save(work / "file.png")
                app.ORCH._track_worktree(a, str(work))
            b.board = [{"dirs":[str(roots[0] / "t1" / "member")]}]
            # 选择工作树上层的普通目录，不能把别场工作树也变为公共内容。
            b.record_attachment_paths([str(Path(old_workspace))])
            for restart in (False, True):
                if restart:
                    a = Job.load(Path(a.store_dir, a.id + ".json"), a.store_dir)
                    app.ORCH.jobs[a.id] = a
                for root in roots:
                    image = str(root / "t1" / "member" / "file.png")
                    for job, expected in ((a, 200), (b, 403)):
                        params = {"path":image, "conv":job.id}
                        self.assertEqual(self.request("/api/image?" + urlencode(params))[0], expected)
                        with patch.object(app.os, "startfile", create=True), patch.object(app.subprocess, "run") as picker:
                            picker.return_value.stdout = b"[]"
                            for how in ("open", "reveal", "saveas"):
                                self.assertEqual(self.request("/api/file", {**params, "how":how})[0], expected)

    def test_delete_http_persistence(self):
        job = self.saved_job()
        url = f"/api/job/{job.id}/delete"
        engine = self.app.ORCH
        store = Path(engine.store_dir)
        # 临时站点里用普通文件占住目录路径，让删除和写删除标记均无法提交。
        backup = store.with_name("jobs-before-delete")
        store.rename(backup)
        try:
            store.touch()
            code, body = self.request(url, {})
            self.assertEqual(code, 500)
            self.assertTrue(body["error"].strip())
            self.assertIs(engine.jobs[job.id], job)
            self.assertFalse(job.deleted)
            self.assertFalse(job.handle.cancelled)
        finally:
            store.unlink(missing_ok=True)
            backup.rename(store)
        self.assertEqual(self.request(url, {}), (200, {"ok": True}))
        self.assertTrue(job.handle.cancelled)
        reopened = self.app.Orchestrator({}, engine.workspace, {}, engine.store_dir)
        self.assertNotIn(job.id, reopened.jobs)
        self.assertEqual(self.request(url, {})[0], 404)

    def test_delete_http_reports_leftovers(self):
        """记录已删、归档被占用：200 + leftovers（删不掉的路径），由用户手动删。"""
        import orchestrator
        job = self.saved_job()
        engine = self.app.ORCH
        job.turns = 1
        engine._save_round_doc(job, 0, "a", "x")
        url = f"/api/job/{job.id}/delete"
        with patch.object(orchestrator.shutil, "rmtree", lambda *a, **k: None):
            code, body = self.request(url, {})
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(len(body["leftovers"]), 1)
        self.assertIn(job.id, body["leftovers"][0])

    def test_cancel_http_contract(self):
        job = self.saved_job()
        url = f"/api/cancel/{job.id}"
        job.state = "done"
        self.assertEqual(self.request(url, {}), (200, {"ok": True}))
        self.assertFalse(job.handle.cancelled)
        self.assertEqual((job.state, job.events), ("done", []))
        job.state = "running"
        self.assertEqual(self.request(url, {}), (200, {"ok": True}))
        self.assertTrue(job.handle.cancelled)
        self.assertEqual(self.request("/api/cancel/absent", {})[0], 404)

    def test_data_dir_lock_is_exclusive(self):
        """同一数据目录只允许一个服务进程：别的进程拿不到锁，本进程退出后才释放。"""
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            probe = (
                "import os,sys\n"
                "f=open(os.path.join(sys.argv[1],'jobs.lock'),'a+b')\n"
                "try:\n"
                "    import msvcrt; f.seek(0); msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)\n"
                "except ImportError:\n"
                "    import fcntl; fcntl.flock(f.fileno(), fcntl.LOCK_EX|fcntl.LOCK_NB)\n"
                "except OSError:\n"
                "    sys.exit(3)\n"
                "sys.exit(0)\n"
            )
            old = self.app._DATA_LOCK
            try:
                f = self.app.acquire_data_lock(d)
                r = subprocess.run([sys.executable, "-c", probe, d])
                self.assertEqual(r.returncode, 3)          # 别的进程：忙
                f.close()                                    # 模拟进程退出、系统收回
                r = subprocess.run([sys.executable, "-c", probe, d])
                self.assertEqual(r.returncode, 0)
            finally:
                self.app._DATA_LOCK = old

    def test_init_failure_releases_data_lock(self):
        """锁拿到后 Orchestrator 初始化失败：锁要放掉，同一进程能再启动。"""
        old_lock, old_orch = self.app._DATA_LOCK, self.app.ORCH
        with tempfile.TemporaryDirectory() as d, patch.object(self.app, "ROOT", d):
            self.app._DATA_LOCK = None
            try:
                with patch.object(self.app, "Orchestrator", side_effect=RuntimeError("boom")):
                    with self.assertRaises(RuntimeError):
                        self.app.open_server(0)
                self.assertIsNone(self.app._DATA_LOCK)
                srv = self.app.open_server(0)
                srv.server_close()
                self.app.release_data_lock()
            finally:
                self.app._DATA_LOCK, self.app.ORCH = old_lock, old_orch

    def test_lock_io_error_is_not_reported_as_busy(self):
        import errno
        with tempfile.TemporaryDirectory() as d:
            old = self.app._DATA_LOCK
            try:
                target = "msvcrt.locking" if os.name == "nt" else "fcntl.flock"
                with patch(target, side_effect=OSError(errno.EIO, "io")):
                    with self.assertRaises(OSError) as cm:
                        self.app.acquire_data_lock(d)
                self.assertNotIsInstance(cm.exception, self.app.DataDirBusy)
            finally:
                if self.app._DATA_LOCK is not old:
                    self.app.release_data_lock()
                self.app._DATA_LOCK = old

    def test_concurrent_uploads(self):
        def upload(data):
            code, result = self.request("/api/upload", dict(name="sample.txt", data=base64.b64encode(data).decode()))
            self.assertEqual(code, 200)
            path = Path(self.app.WORKSPACE, result["path"])
            self.assertEqual(path.read_bytes(), data)
            return path
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            first, second = pool.map(upload, [b"first", b"second"])
        self.assertNotEqual(first, second)

    def test_invalid_upload(self):
        for name, data in (("valid.txt", "!!"), ("aux.txt", "QQ=="), ("COM1", "")):
            self.assertEqual(self.request("/api/upload", dict(name=name, data=data))[0], 400)

    def test_write_overlap(self):
        body = dict(mode="direct", prompt="task", targets=["claude"], write=True)
        root = Path(self.app.ROOT)
        with patch.object(self.app.ORCH, "start") as start:
            for path in (root, root.parent, root / "static/index.html"):
                self.assertEqual(self.request("/api/run", dict(body, paths=[str(path)]))[0], 400)
            start.assert_not_called()
            start.return_value.id, start.return_value.turns = "test", 1
            self.assertEqual(self.request("/api/run", dict(body, paths=[self.app.WORKSPACE]))[0], 200)

    def test_input_types(self):
        body = dict(mode="direct", prompt="task", targets=["claude"])
        cases = (("mode", []), ("targets", "claude"), ("paths", [False]),
                 ("write", "false"), ("rounds", True), ("rounds", 0), ("rounds", -1),
                 ("rounds", 1.5), ("rounds", "3.5"), ("rounds", "abc"), ("rounds", None),
                 ("models", {"claude": "unknown-model"}), ("files", 1))
        for field, invalid in cases:
            with self.subTest(field=field, invalid=invalid):
                self.assertEqual(self.request("/api/run", {**body, field: invalid})[0], 400)
        self.assertEqual(self.request("/api/job/abc/meta", {"title": 3})[0], 400)
        with patch.dict(self.app.ORCH.jobs, {"abc": object()}):
            self.assertEqual(self.request("/api/job/abc?since=-1")[0], 400)

    def test_rounds_preserve_custom_values_through_run_and_template(self):
        for mode in ("review", "debate"):
            body = dict(mode=mode, prompt="复核", targets=["claude", "codex"])
            for wire, expected in ((12, 12), ("9007199254740993", 9007199254740993)):
                with self.subTest(mode=mode, rounds=wire), patch.object(self.app.ORCH, "start") as start:
                    start.return_value.id, start.return_value.turns = "example", 1
                    self.assertEqual(self.request("/api/run", dict(body, rounds=wire))[0], 200)
                    self.assertEqual(start.call_args.args[4]["rounds"], expected)
                    template = dict(body, name="自定义轮数", rounds=wire)
                    clean = self.app.clean_template(template)
                    self.assertEqual(clean["rounds"], wire)
                    self.assertEqual(self.app.clean_template(clean)["rounds"], wire)

    def test_custom_round_template_import_is_atomic(self):
        before = self.app.load_templates()
        good = {"name": "长辩论", "mode": "debate", "rounds": "9007199254740993"}
        bad = {"name": "轮数无效", "mode": "review", "rounds": 0}
        with patch.object(self.app, "TEMPLATES_PATH", str(Path(self.app.WORKSPACE) / "rounds-templates.json")):
            self.app.save_templates(before)
            self.assertEqual(self.request("/api/templates/import", {"data": [good, bad]})[0], 400)
            self.assertEqual(self.app.load_templates(), before)
            self.assertEqual(self.request("/api/templates/import", {"data": [good]})[0], 200)
            self.assertEqual(self.app.load_templates()[-1]["rounds"], good["rounds"])

    def test_user_decision_requires_an_actionable_final_line(self):
        from orchestrator import user_decision_question
        self.assertEqual(user_decision_question("普通分析\n需要用户决定：报告按个人还是小组署名？"), "报告按个人还是小组署名？")
        self.assertEqual(user_decision_question("  需要用户决定：报告按个人还是小组署名？"), "报告按个人还是小组署名？")
        for text in ("需要用户决定：", "需要用户决定：无", "> 需要用户决定：选择哪项？",
                     "需要用户决定：无需用户决定，按既定方案执行。", "    需要用户决定：只是代码？",
                     "需要用户决定：选择哪项？\n这只是引用", "```text\n需要用户决定：示例？"):
            with self.subTest(text=text):
                self.assertFalse(user_decision_question(text))

    def test_decision_is_preserved_when_reopening_and_replying(self):
        from orchestrator import Job
        job = self.saved_job()
        job.mode = "review"
        job.targets = ["claude", "codex"]
        job.turn_prompt = "制定新的配送计划"
        job.files = ["uploads/配送清单.csv"]
        selected = self.app.WORKSPACE
        job.opts = {"lead": "codex", "rounds": 14, "write": True, "paths": [selected]}
        job.emit("user", "user", job.turn_prompt + f"\n📎 `{job.files[0]}`\n📁 `{selected}`")
        state, msg = self.app.ORCH._needs_user_decision(job, [("codex", "优先时效还是费用？")])
        job.finish(state, "info", msg)
        loaded = Job.load(str(Path(job.store_dir, job.id + ".json")), job.store_dir)
        self.assertEqual(loaded.state, "needs_input")
        settings = loaded.summary()["decision_settings"]
        self.assertEqual((settings["mode"], settings["rounds"], settings["lead"]), ("review", 14, "codex"))
        self.assertNotIn("write", settings)
        with patch.object(self.app.ORCH, "_run"):
            resumed = self.app.ORCH.start("review", "优先时效", job.targets, [], {"rounds": 14}, job.id)
            resumed._thread.join(2)
        prompt = self.app.ORCH._task_text(resumed)
        for part in ("制定新的配送计划", "优先时效还是费用？", "优先时效", "uploads/配送清单.csv", selected):
            self.assertIn(part, prompt)
        self.assertNotIn("write", resumed.opts)
        self.assertEqual(resumed.opts["paths"], [selected])
        resumed.finish(state, "info", msg)
        with patch.object(self.app.ORCH, "_run"):
            writable = self.app.ORCH.start("review", "按此执行", job.targets, [], {"rounds": 14, "write": True}, job.id)
            writable._thread.join(2)
        self.assertFalse(writable.opts.get("paths"))

    def test_literal_path(self):
        raw = "%ROUNDTABLE_PATH_TEST%/missing"
        with patch.dict(os.environ, {"ROUNDTABLE_PATH_TEST": self.app.ROOT}):
            code, result = self.request("/api/checkpath", {"path": raw})
        self.assertEqual(code, 404)
        self.assertEqual(result["error"], f"找不到这个路径：{raw}")

    def test_isolated_run_requires_exact_root_and_pins_the_displayed_commit(self):
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "仓库"
            repo.mkdir()
            def git(*args):
                return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True).stdout.decode().strip()
            git("init", "-q")
            git("config", "user.name", "test")
            git("config", "user.email", "test@example.invalid")
            git("commit", "--allow-empty", "-qm", "base")
            sub = repo / "材料"
            sub.mkdir()
            (sub / "未提交.txt").write_text("dirty", encoding="utf8")
            body = dict(mode="collab", prompt="核对", targets=["codex"], write=True, isolate=True, paths=[str(sub)])
            engine = self.app.ORCH
            with patch.object(engine, "_run") as dispatch:
                self.assertNotEqual(self.request("/api/run", body)[0], 200)
                body["paths"] = [str(repo)]
                code, first = self.request("/api/run", body)
                self.assertEqual(code, 409)
                proposed = first["isolation_baseline"]
                self.assertEqual(proposed["head"], git("rev-parse", "HEAD"))
                self.assertTrue(any("材料" in s for s in proposed["changes"]))
                self.assertFalse(git("for-each-ref", "refs/roundtable"))
                dispatch.assert_not_called()
                body["isolation_baseline"] = {"repo": proposed["repo"], "head": proposed["head"]}
                code, started = self.request("/api/run", body)
                self.assertEqual(code, 200, started)
                job = engine.jobs[started["id"]]
                # The mocked worker never finishes this job. Do not block later connection changes.
                self.addCleanup(engine.jobs.pop, job.id, None)
                job._thread.join(2)
                # 用户已同意 A；拆分任务期间源仓库转到 B，工作树仍使用 A。
                git("commit", "--allow-empty", "-qm", "later")
                iso = engine._worktrees_setup(job, ["codex"])
                self.assertIsNotNone(iso)
                self.assertEqual(iso["base"], proposed["head"])
                self.assertEqual(Path(iso["root"]), Path(self.app.ROOT, "worktrees", job.id, "t1"))
                self.assertNotEqual(git("rev-parse", "HEAD"), iso["base"])
                self.assertEqual(git("-C", iso["wt"]["codex"], "rev-parse", "HEAD"), iso["base"])
                self.assertFalse((Path(iso["wt"]["codex"]) / "材料").exists())
                stale_code, stale = self.request("/api/run", body)
                self.assertEqual(stale_code, 409)
                self.assertEqual(stale["isolation_baseline"]["head"], git("rev-parse", "HEAD"))

    def waiting_ballot(self):
        job = self.saved_job()
        job.mode, job.turns = "debate", 1
        job.targets = ["claude", "codex", "deepseek"]
        job.opts["pending_ballot"] = {
            "ref": "T1-R2-claude", "draft": "先用匿名样本开展试点，再决定是否扩围。",
            "agreed": ["claude", "deepseek"], "missing": ["codex"],
        }
        job.emit("user", "user", "比较实施方案", "辩论")
        job.finish("needs_input", "info", "待你决定\n是否采纳现有表决稿？")
        return job

    def test_user_accepts_persisted_ballot_once_without_model_dispatch(self):
        from concurrent.futures import ThreadPoolExecutor
        from orchestrator import Job
        job = self.waiting_ballot()
        path = Path(job.store_dir, job.id + ".json")
        prior_events = list(job.events)
        ballot = job.opts["pending_ballot"]
        self.app.ORCH.jobs[job.id] = Job.load(path, job.store_dir)
        body = dict(conv=job.id, mode="debate", targets=job.targets, prompt="采纳现有表决稿")
        with patch.object(self.app.ORCH, "_run") as dispatch, ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(self.request, "/api/run", body) for _ in range(2)]
            for result in results:
                self.assertEqual(result.result(timeout=5), (200, {"id": job.id, "turns": 2}))
            dispatch.assert_not_called()
        loaded = Job.load(path, job.store_dir)
        self.assertEqual((loaded.state, loaded.turns, loaded.turn_prompt), ("done", 2, body["prompt"]))
        self.assertEqual(loaded.events[:-2], prior_events)
        user, end = loaded.events[-2:]
        self.assertEqual((user["agent"], user["kind"], user["text"]), ("user", "user", body["prompt"]))
        self.assertEqual((end["agent"], end["kind"]), ("system", "info"))
        for value in (ballot["ref"], ballot["draft"], "用户", "未投票"):
            self.assertIn(value, end["text"])
        self.assertIn(self.app.ORCH.name("codex"), end["text"])
        self.assertNotIn("全员同意", end["text"])
        self.assertNotIn("pending_ballot", loaded.opts)

    def test_conditional_acceptance_new_material_or_other_decision_dispatches(self):
        cases = [
            ("采纳现有表决稿，但缩小试点范围", {}, "debate", True),
            ("采纳现有表决稿", {"files": ["uploads/补充材料.txt"]}, "debate", True),
            ("采纳现有表决稿", {"paths": [self.app.WORKSPACE]}, "debate", True),
            ("采纳现有表决稿", {}, "review", True),
            ("采纳现有表决稿", {}, "debate", False),
        ]
        for prompt, extra, mode, valid_ballot in cases:
            with self.subTest(prompt=prompt, extra=extra, mode=mode, valid_ballot=valid_ballot):
                job = self.waiting_ballot()
                ballot = job.opts["pending_ballot"]
                if not valid_ballot:
                    job.opts.pop("pending_ballot")
                body = dict(conv=job.id, mode=mode, targets=job.targets, prompt=prompt, **extra)
                with patch.object(self.app.ORCH, "_run") as dispatch:
                    self.assertEqual(self.request("/api/run", body)[0], 200)
                    job._thread.join(2)
                    dispatch.assert_called_once_with(job)
                self.assertEqual(job.state, "running")
                self.assertNotIn("pending_ballot", job.opts)
                if valid_ballot:
                    task = self.app.ORCH._task_text(job)
                    self.assertIn(ballot["ref"], task)
                    self.assertIn(ballot["draft"], task)

    def test_file_enumeration(self):
        names = ["missing"] + [str(i) for i in range(550)]
        def size(path):
            if Path(path).name == "missing":
                raise OSError()
            return 1
        with patch.object(os, "walk", return_value=[(self.app.WORKSPACE, [], names)]), \
                patch.object(os.path, "getsize", side_effect=size) as getsize:
            code, result = self.request("/api/files")
        self.assertEqual(code, 200)
        self.assertEqual(len(result["files"]), 500)
        self.assertEqual(getsize.call_count, 501)


if __name__ == "__main__":
    unittest.main()
