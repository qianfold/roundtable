"""Account, native tool and API routing for the four built-in seats. No live accounts."""
from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import agents
import test_codex_api as fixture
from orchestrator import Orchestrator


class NativeModes(unittest.TestCase):
    def test_account_sign_in_and_existing_tools(self):
        with patch.dict(os.environ, {}, clear=True), patch("agents.shutil.which", return_value="mock.exe"):
            cfg = {"gemini_backend":"cli", "agents":{k:{"path":"mock.exe"} for k in ("claude","codex","gemini","deepseek")}}
            seats = agents.build_agents(cfg)
            self.assertEqual(seats["claude"].login_command()[-2:], ["auth","login"])
            self.assertEqual(seats["codex"].login_command()[-1], "login")
            self.assertIn("--approval-mode", seats["gemini"].login_command())
            self.assertFalse(seats["claude"].running([])[0])
            self.assertTrue(seats["claude"].running([r"c:\app\claude.exe"])[0])
            with patch("agents.subprocess.Popen") as start:
                self.assertIn("DeepSeek", seats["deepseek"].start_login())
                self.assertTrue(start.called)
            cfg.update(claude_backend="local", codex_backend="local")
            local = agents.build_agents(cfg)
            self.assertTrue(local["claude"].running([])[0])
            self.assertTrue(local["codex"].running([])[0])
            self.assertTrue(local["gemini"].running([])[0])
            self.assertIn("antigravity", agents.build_agents(dict(cfg,gemini_backend="antigravity")))

    def test_environment_keys_do_not_require_a_window(self):
        variables={"ANTHROPIC_API_KEY":"fake-a","GEMINI_API_KEY":"fake-g","DEEPSEEK_API_KEY":"fake-d"}
        with patch.dict(os.environ,variables):
            seats=agents.build_agents({"gemini_backend":"cli"})
            for key in ("claude","gemini","deepseek"):
                seat=seats[key]
                with self.subTest(seat=key):
                    self.assertTrue(seat.running([])[0])
                    self.assertEqual(seat.connection_kind(),"api_key")
                    self.assertIsNone(seat.login_command())
                    self.assertIsNone(seat.logout_kind())
                    self.assertNotIn("fake-",json.dumps(seat.status([])))
            forced=agents.build_agents({"claude_backend":"desktop","deepseek_backend":"desktop"})
            self.assertFalse(forced["claude"].running([])[0])
            self.assertFalse(forced["deepseek"].running([],windows=set())[0])

    def test_keys_do_not_sign_out_oauth_accounts(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{"GEMINI_API_KEY":"fixture"}):
            p=Path(d,"dummy.json")
            p.write_text("fixture",encoding="utf8")
            with patch.object(agents.GeminiCliAgent,"creds_file",return_value=str(p)):
                seat=agents.GeminiCliAgent({})
                self.assertIsNone(seat.logout_kind())
                with self.assertRaises(agents.AgentError):
                    seat.logout()
                self.assertTrue(p.exists())

    def test_detect_cli_api_auth_without_echoing_profile(self):
        raw=b'{"loggedIn":true,"authMethod":"api_key","email":"fixture@example.invalid"}'
        seat=agents.ClaudeAgent({"path":"claude.exe"})
        with patch("agents.subprocess.run", return_value=subprocess.CompletedProcess([],0,raw,b"")):
            self.assertTrue(seat.refresh_login())
            self.assertEqual(seat.connection_kind(),"api_key")
            self.assertTrue(seat.running([])[0])
            self.assertNotIn("example.invalid", json.dumps(seat.status([])))


class ProviderRequests(unittest.TestCase):
    setUp=fixture.DirectConnection.setUp
    ask=fixture.DirectConnection.ask

    def seat(self, key="deepseek", protocol="chat", **changes):
        options=dict(self.options, protocol=protocol,model="test-id",**changes)
        cfg={key+"_backend":"direct",key+"_api":options}
        return agents.build_agents(cfg)[key]

    def test_deepseek_chat(self):
        self.response={"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"done","reasoning_content":"hidden"}}]}
        seat=self.seat()
        self.assertEqual(self.ask(seat),"done")
        self.assertEqual(self.calls[0][:2],("/v1/chat/completions","Bearer "+self.secret))
        self.assertFalse(self.calls[0][2]["stream"])

    def test_anthropic_messages(self):
        self.response={"id":"msg_test","type":"message","role":"assistant","model":"test-id","stop_reason":"end_turn",
            "content":[{"type":"text","text":"Claude OK"}],"usage":{"input_tokens":4,"output_tokens":3}}
        self.base=self.base.removesuffix("/v1")
        self.options["base_url"]=self.base
        seat=self.seat("claude","messages")
        self.assertEqual(self.ask(seat,timeout=25),"Claude OK")
        self.assertEqual(self.calls[0][:2],("/v1/messages", "Bearer "+self.secret))
        self.assertIn("anthropic-version",self.headers[0])
        self.assertEqual(self.ask(self.seat("claude","messages-key"),timeout=25),"Claude OK")
        self.assertEqual(self.headers[1]["x-api-key"],self.secret)
        self.assertIsNone(self.calls[1][1])
        self.response["stop_reason"]="max_tokens"
        with self.assertRaises(agents.AgentError):self.ask(seat,timeout=25)
        self.status=307
        with self.assertRaises(agents.AgentError):self.ask(seat,timeout=25)
        self.assertEqual(len(self.calls),4)

    def test_google_generate_content(self):
        self.response={"candidates":[{"finishReason":"STOP","content":{"role":"model",
            "parts":[{"thought":True,"text":"hidden"},{"text":"Gemini OK"}]}}],
            "usageMetadata":{"promptTokenCount":3,"candidatesTokenCount":1}}
        self.options["base_url"]=self.base.replace("/v1","/v1beta")
        seat=self.seat("gemini","generate")
        self.assertEqual(self.ask(seat),"Gemini OK")
        self.assertEqual(self.calls[0][:2],("/v1beta/models/test-id:generateContent",None))
        self.assertEqual(self.headers[0]["x-goog-api-key"],self.secret)
        self.assertTrue(self.calls[0][2]["contents"][0]["parts"][0]["text"])
        self.response["candidates"][0]["finishReason"]="SAFETY"
        with self.assertRaises(agents.AgentError):self.ask(seat)

    def test_direct_seats_keep_their_identity_and_can_share_a_meeting(self):
        self.response={"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"done"}}]}
        seats={k:self.seat(k,"chat") for k in ("gemini","deepseek","codex")}
        engine=Orchestrator(seats,str(self.root),{"timeout":10},str(self.root/"jobs"))
        job=engine.start("direct","hello",list(seats),[],{})
        job._thread.join(15)
        self.assertEqual(job.state,"done",job.events[-1])
        self.assertEqual(len(self.calls),3)
        self.assertEqual({e["agent"] for e in job.events if e["kind"]=="output"},set(seats))
        self.assertNotIn(self.secret,json.dumps(job.events))
        for k in seats:
            self.assertEqual(seats[k].key,k)
            self.assertTrue(seats[k].status([])["text_only"])
            with self.assertRaises(ValueError):
                engine.start("direct","hello",[k],["external.txt"],{})

    def test_explicit_keyless_local_endpoint(self):
        self.response={"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":"local"}}]}
        self.vault.side_effect=AssertionError("must not retrieve a saved key")
        self.assertEqual(self.ask(self.seat(keyless=True)),"local")
        self.assertIsNone(self.calls[0][1])
        for url in ["https://example.org/v1","http://localhost.external/v1"]:
            with self.assertRaises(ValueError):
                self.api.validate_settings(dict(self.options,base_url=url,keyless=True))

    def test_incompatible_protocols_and_full_urls_are_rejected(self):
        for provider,protocol in [("claude","responses"),("gemini","messages"),("deepseek","generate"),("codex","messages")]:
            with self.assertRaises(ValueError):
                self.api.validate_settings(dict(self.options,protocol=protocol),provider)
        for suffix in ["/messages","/chat/completions","/responses","/models/a:generateContent"]:
            with self.assertRaises(ValueError):
                self.api.validate_settings(dict(self.options,base_url=self.base+suffix))


if __name__=="__main__":
    unittest.main()
