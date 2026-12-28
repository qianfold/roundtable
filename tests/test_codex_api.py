"""Local-only Codex connection tests with an in-memory vault and a loopback API."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agents
from orchestrator import Orchestrator


class NativeLogin(unittest.TestCase):
    def login(self, output, code=0, mode="auto"):
        agent = agents.build_agents({"codex_backend":mode, "agents":{"codex":{"path":"fixture.exe"}}})["codex"]
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([],code,b"",output)) as runner:
            status = agent.refresh_login()
        if agent.connection_kind() == "provider":
            runner.assert_not_called()
        else:
            self.assertEqual(runner.call_args.args[0][-2:], ["login","status"])
        return agent,status

    def test_saved_api_key_without_desktop(self):
        for output in [b"API key configured - fixture***hidden\nAuthentication is checked when you send a request.",
                       b"Logged in using an API key - fixture***hidden"]:
            with self.subTest(message=output[:7]):
                seat,logged = self.login(output)
                self.assertTrue(logged)
                self.assertTrue(seat.running([])[0])
                self.assertEqual(seat.connection_kind(), "api_key")
                self.assertNotIn("fixture***hidden",json.dumps(seat.status([])))
                self.assertIsNone(seat.logout_command())
                with patch.object(seat, "_refresh_usage", side_effect=AssertionError("subscription usage")):
                    self.assertFalse(seat.usage()["ok"])

    def test_desktop_and_local_are_explicit(self):
        seat,_ = self.login(b"API key configured", mode="desktop")
        self.assertFalse(seat.running([])[0])
        seat,_ = self.login(b"Logged in using ChatGPT", mode="local")
        self.assertTrue(seat.running([])[0])
        seat,_ = self.login(b"Logged in using ChatGPT")
        self.assertFalse(seat.running([])[0])
        self.assertTrue(seat.running([r"c:\apps\openai.codex_example\app.exe"])[0])

    def test_provider_without_openai_account_and_configured_model(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{"CODEX_HOME":d}):
            Path(d,"config.toml").write_text('model_provider = "gateway"\nmodel = "private-model"\n'
                'model_reasoning_effort = "high"\n[model_providers.gateway]\nenv_key = "FIXTURE_KEY"\n', encoding="utf8")
            seat,logged=self.login(b"Not logged in",1)
            self.assertIsNone(logged)
            self.assertTrue(seat.running([])[0])
            self.assertEqual(seat.connection_kind(),"provider")
            self.assertIsNone(seat.login_command())
            self.assertIn("private-model@high",seat.models())
            self.assertEqual(seat.default_model(),"private-model@high")
            self.assertIsNone(agents.AUTH.get("codex"))

    def test_nested_profile_cannot_override_primary_provider(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{"CODEX_HOME":d}):
            Path(d,"config.toml").write_text('[profiles.backup]\nmodel_provider = "other"\n',encoding="utf8")
            seat,logged=self.login(b"Not logged in",1)
            self.assertFalse(logged)
            self.assertFalse(seat.running([])[0])

    def test_npm_launcher_uses_bundled_native_executable(self):
        with tempfile.TemporaryDirectory() as d:
            shim = Path(d, "codex.cmd")
            shim.touch()
            exe = Path(d, "node_modules/@openai/codex/node_modules/@openai/codex-win32-x64/vendor/x86_64-pc-windows-msvc/codex/codex.exe")
            exe.parent.mkdir(parents=True)
            exe.touch()
            with patch("agents.shutil.which", side_effect=lambda name: str(shim) if name == "codex" else None):
                self.assertEqual(agents.CodexAgent({}).find(), str(exe))

    def test_native_api_auth_failure_does_not_offer_browser_sign_in(self):
        seat,_ = self.login(b"API key configured")
        failure = agents.AgentError("401 Unauthorized, key=fixture-not-for-history")
        with tempfile.TemporaryDirectory() as d, patch.object(seat, "_ask_app_server", side_effect=failure):
            with self.assertRaises(agents.AgentError) as caught:
                seat.ask("hi", d, False, 3, agents.RunHandle(),model="test",
                         sessions=agents.ConversationSessions({},lambda:None))
            self.assertNotIn("fixture-not-for-history", str(caught.exception))
            self.assertIsNone(agents.AUTH.get("codex"))


class CredentialBinding(unittest.TestCase):
    def test_vault_is_bound_to_installation_and_base(self):
        import provider_api
        rows = {}
        def read(target, kind):
            if target not in rows:
                error = OSError("not found")
                error.winerror = 1168
                raise error
            return rows[target]
        def write(row, flags):
            self.assertIsInstance(row["CredentialBlob"], str)
            rows[row["TargetName"]] = dict(row, CredentialBlob=row["CredentialBlob"].encode("utf-16-le"))
        vault = SimpleNamespace(CRED_TYPE_GENERIC=1, CRED_PERSIST_LOCAL_MACHINE=2,
            CredRead=read, CredWrite=write,
            CredDelete=lambda target, kind: rows.pop(target))
        with patch.dict(sys.modules, {"win32cred":vault}), tempfile.TemporaryDirectory() as d:
            url = "https://example.invalid/v1"
            provider_api.set_key(d, url, "fixture")
            self.assertEqual(provider_api.get_key(d, url), "fixture")
            self.assertFalse(provider_api.get_key(d, url + "/other"))
            self.assertFalse(provider_api.get_key(Path(d, "copy"), url))
            row = next(iter(rows.values()))
            row["CredentialBlob"] = b"\xff"
            with self.assertRaisesRegex(ValueError, provider_api.VAULT_ERROR):
                provider_api.get_key(d, url)
            provider_api.set_key(d, url, "")
            self.assertFalse(provider_api.get_key(d, url))


class DirectConnection(unittest.TestCase):
    def setUp(self):
        import provider_api
        self.api=provider_api
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.calls=[]
        self.headers=[]
        self.response={"status":"completed","output":[{"type":"message","role":"assistant",
            "content":[{"type":"output_text","text":"received"}]}],"usage":{"input_tokens":9,"output_tokens":2}}
        self.status=200
        self.wait=threading.Event()
        self.start=threading.Event()
        self.wait.set()
        case=self
        class Service(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                data=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                case.calls.append((self.path,self.headers.get("Authorization"),data))
                case.headers.append({k.lower():v for k,v in self.headers.items()})
                case.start.set()
                case.wait.wait(10)
                body=json.dumps(case.response).encode()
                self.send_response(case.status)
                if case.status==307:
                    self.send_header("Location","/never")
                self.send_header("Content-Length",str(len(body)))
                try:
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:pass
        httpd=ThreadingHTTPServer(("127.0.0.1",0),Service)
        self.addCleanup(httpd.server_close)
        thread=threading.Thread(target=httpd.serve_forever,kwargs={"poll_interval":.03},daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)
        self.addCleanup(self.wait.set)
        self.base=f"http://127.0.0.1:{httpd.server_port}/v1"
        self.options={"base_url":self.base,"model":"provider/demo-model","protocol":"responses"}
        self.secret="fixture-private-key"
        mock=patch.object(provider_api,"get_key",return_value=self.secret)
        self.vault=mock.start()
        self.addCleanup(mock.stop)
        self.addCleanup(agents.AUTH.clear,"codex")

    def seat(self):
        return agents.build_agents({"codex_backend":"direct","codex_api":self.options})["codex"]

    def ask(self,seat=None,write=False,timeout=8,handle=None):
        return (seat or self.seat()).ask("hello",str(self.root),write,timeout,handle or agents.RunHandle(),
                         sessions=agents.ConversationSessions({},lambda:None))

    def test_responses_without_cli(self):
        with patch("agents.shutil.which",return_value=None):
            seat=self.seat()
            self.assertEqual(seat.models(),["provider/demo-model"])
            self.assertTrue(seat.status([])["available"])
            self.assertIsNone(seat.login_command())
            self.assertIsNone(seat.logout_command())
            self.assertEqual(self.ask(seat),"received")
        path,header,body=self.calls[0]
        self.assertEqual((path,header),("/v1/responses","Bearer "+self.secret))
        self.assertEqual(body["model"],self.options["model"])
        self.assertFalse(body["store"])
        self.assertIn("hello",body["input"])
        self.assertNotIn(self.secret,json.dumps(body))

    def test_chat_completions(self):
        self.options["protocol"]="chat"
        self.response={"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"reply"}}]}
        self.assertEqual(self.ask(),"reply")
        self.assertEqual(self.calls[0][0],"/v1/chat/completions")
        self.assertIn("hello",self.calls[0][2]["messages"][-1]["content"])
        self.response["choices"][0]["finish_reason"]="length"
        with self.assertRaises(agents.AgentError):self.ask()

    def test_stale_window_cannot_send_to_a_different_connection(self):
        old = self.seat()
        current = self.seat()
        engine=Orchestrator({"codex":current},str(self.root),{"timeout":8},str(self.root/"jobs"))
        for revision in ["", old.status([])["connection_id"]]:
            with self.assertRaises(ValueError):
                engine.start("direct","private",["codex"],[],{"api_revisions":{"codex":revision}})
        self.assertFalse(self.calls)

    def test_incomplete_and_blank_responses_fail(self):
        for value in [{"status":"incomplete","output":self.response["output"]},
                      {"status":"completed","output":[]},{"status":"failed","error":{"message":self.secret}}]:
            self.response=value
            with self.assertRaises(agents.AgentError) as caught:self.ask()
            self.assertNotIn(self.secret,str(caught.exception))

    def test_no_redirects_or_error_body_leaks(self):
        self.response={"error":{"message":self.secret}}
        for status in [307,401,429,500]:
            self.status=status
            with self.assertRaises(agents.AgentError) as caught:self.ask()
            self.assertNotIn(self.secret,str(caught.exception))
        self.assertEqual(len(self.calls),4)

    def test_cancel_reaps_blocking_client(self):
        self.wait.clear()
        handle=agents.RunHandle()
        failures=[]
        def work():
            try:self.ask(timeout=None,handle=handle)
            except Exception as e:failures.append(e)
        t=threading.Thread(target=work,daemon=True)
        t.start()
        self.assertTrue(self.start.wait(8))
        handle.cancel()
        t.join(5)
        self.assertFalse(t.is_alive())
        self.assertIsInstance(failures[0],agents.AgentCancelled)
        self.assertFalse(handle.procs)

    def test_timeout_and_missing_key(self):
        self.vault.return_value=""
        with self.assertRaises(agents.AgentError):self.ask()
        self.assertFalse(self.calls)
        self.vault.return_value=self.secret
        self.wait.clear()
        with self.assertRaises(agents.AgentTimeout):self.ask(timeout=1)

    def test_secret_never_leaves_approved_base(self):
        for url in ["http://example.com/v1","https://user:pass@example.org/v1","https://x.test/v1?token=q",
                    "https://x.test/#x","https://x.test/../v1","https://x.test/v1/responses","file:///tmp"]:
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.api.validate_settings(dict(self.options,base_url=url))
        self.assertEqual(self.api.validate_settings(dict(self.options,base_url=self.base+"/")),self.options)

    def test_no_local_tool_claims_or_unintended_history(self):
        seat=self.seat()
        with self.assertRaises(agents.AgentError):self.ask(seat,write=True)
        engine=Orchestrator({"codex":seat},str(self.root),{"timeout":8},str(self.root/"jobs"))
        (self.root/"共享记忆.md").write_text("private workspace memory",encoding="utf8")
        for files,options in [(["draft.md"],{}),([],{"paths":[str(self.root)]}),([],{"write":True})]:
            with self.assertRaises(ValueError):
                engine.start("direct","question",["codex"],files,options)
        job=engine.start("direct","one",["codex"],[],{})
        job._thread.join(10)
        self.assertEqual(job.state,"done",job.events[-1])
        job=engine.start("direct","two",["codex"],[],{},conv_id=job.id)
        job._thread.join(10)
        self.assertEqual(job.state,"done")
        self.assertEqual(len(self.calls),2)
        text=self.calls[-1][2]["input"]
        self.assertIn("one",text)
        self.assertIn("two",text)
        self.assertNotIn("private workspace memory",text)
        self.assertNotIn(str(self.root),text)
        self.assertNotIn(self.secret,json.dumps(job.events))


if __name__=="__main__":
    unittest.main()
