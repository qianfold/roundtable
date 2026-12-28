"""Only synthetic provider settings, test vaults and loopback traffic."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import agents
import model_routes as routes
import provider_api
from orchestrator import Orchestrator



def profile(name, url="http://127.0.0.1:8100/v1", secret="test-secret"):
    return dict(name=name, base_url=url, protocol="responses", models=["shared", "other/demo"], secret=secret)


class Profiles(unittest.TestCase):
    def test_codex_sources_use_the_explicit_model_provider(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ,{"CODEX_HOME":d}):
            path=Path(d)/"config.toml"
            path.write_text("""model = "official"
[model_providers.lab]
name = "Lab"
base_url = "http://127.0.0.1:8900/v1"
env_key = "TEST_ONLY_KEY"
[profiles.private]
model_provider = "lab"
model = "team/model"
model_reasoning_effort = "medium"
[profiles.second]
model_provider = "lab"
model = "official"
""",encoding="utf8")
            seat=agents.make_seat({"agents":{"codex":{"path":"fixture.exe"}}},"codex")
            status=routes.status(seat,[])
            self.assertNotIn("TEST_ONLY_KEY",json.dumps(status))
            self.assertNotIn("8900",json.dumps(status))
            alt=next(g for g in status["sources"] if g["name"]=="Lab")
            self.assertEqual(len(alt["models"]),2)
            target=routes.resolve(seat,alt["source"],alt["models"][0])
            self.assertNotEqual(target.session_key(alt["models"][1]),seat.session_key("official"))
            self.assertEqual(target.provider_override,"lab")
            with patch.object(target,"_ask_app_server",return_value="ok") as run:
                self.assertEqual(target.ask("hello",d,False,5,agents.RunHandle(),model=alt["models"][0]),"ok")
                self.assertEqual(run.call_args.args[5],"team/model@medium")
            path.write_text("model = 'official'",encoding="utf8")
            with self.assertRaises(ValueError):
                routes.resolve(seat,alt["source"],alt["models"][0])

    def test_scope_same_url_different_key_and_no_secret_in_config(self):
        for key in provider_api.PROVIDERS:
            with self.subTest(key=key), patch.object(provider_api,"get_key",return_value=""):
                rows, changes = routes.prepare_profiles(".", key, [], [profile("one"),profile("two",secret="other-secret")])
                self.assertEqual(len(rows),2)
                self.assertNotIn("secret",json.dumps(rows))
                self.assertNotEqual(rows[0]["id"],rows[1]["id"])
                self.assertEqual(len(changes),2)
                targets = {provider_api._target(".", p["base_url"], key, p["id"]) for p in rows}
                self.assertEqual(len(targets),2)
                self.assertNotIn(provider_api._target(".", rows[0]["base_url"],key),targets)
                self.assertEqual({c[3] for c in changes},{"test-secret","other-secret"})
                with self.assertRaises(ValueError):
                    routes.prepare_profiles(".",key,rows,[dict(rows[0],base_url="https://example.invalid/v1")])
                with self.assertRaises(ValueError):
                    routes.prepare_profiles(".",key,rows,[dict(rows[0],id="fake")])
                with self.assertRaises(ValueError):
                    routes.prepare_profiles(".",key,rows,[rows[0], rows[0]])

    def test_no_ambient_credentials_or_secrets(self):
        for bad in [dict(profile("x"),name=""),dict(profile("x"),api_key="never"),
                    dict(profile("x"),models=["danger\nline"]),dict(profile("x"),models=[]),
                    dict(profile("x"),models=["a","a"]),dict(profile("x"),secret=""),
                    dict(profile("x"),keyless=True),dict(profile("x"),secret="\nsecret")]:
            with self.subTest(fields=list(bad)), self.assertRaises(ValueError):
                routes.prepare_profiles(".", "codex", [], [bad])

    def test_harness_group_exact_model_and_isolation(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"profiles"/"headless"/"cordis.patch.yml"
            path.parent.mkdir(parents=True)
            path.write_text("""- id: llm-pi-ai
  config:
    providers:
      ds:
        api: openai-responses
        baseURL: http://127.0.0.1:8000/v1
        apiKey: not-a-real-key
        models:
        - id: deepseek/deepseek-v4.1-flash
          name: ds4.1
          reasoningEfforts: {off: null, low: low, medium: medium, high: high, max: max}
      other:
        models:
        - id: deepseek/deepseek-v4.1-flash
          name: ds4.1
""",encoding="utf8")
            cfg={"language":"en","agents":{"deepseek":{"dsh_home":d,"use_desktop_login":True}}}
            agent=agents.make_seat(cfg,"deepseek")
            with patch.object(agents.DeepSeekAgent,"find",return_value="test.exe"):
                status=routes.status(agent,[])
                self.assertEqual({g["project_name"] for g in status["sources"]},{"Roundtable – DeepSeek"})
                cfg["agents"]["deepseek"]["project_name"]="客户自定义名称"
                self.assertEqual({g["project_name"] for g in routes.status(agent,[])["sources"]},{"客户自定义名称"})
                cfg["agents"]["deepseek"].pop("project_name")
                cfg["language"]="zh"
                self.assertEqual({g["project_name"] for g in routes.status(agent,[])["sources"]},{"圆桌 – DeepSeek"})
            self.assertNotIn("not-a-real-key",json.dumps(status))
            self.assertNotIn("127.0.0.1",json.dumps(status))
            sources={r["name"]:r for r in status["sources"] if r["source"].startswith("dsh-")}
            self.assertEqual(set(sources),{"ds","other"})
            ds=sources["ds"]
            family=ds["families"][0]
            self.assertEqual(family["label"],"ds4.1")
            self.assertEqual(family["levels"],["off","low","medium","high","max"])
            selected=family["base"]+"@medium"
            seat=routes.resolve(agent,ds["source"],selected)
            self.assertTrue(seat.running([])[0])
            self.assertFalse(seat.uses_desktop_account())
            self.assertNotEqual(seat.session_key(selected),agent.session_key("deepseek-flash@medium"))
            alt=sources["other"]
            self.assertNotEqual(seat.session_key(selected),routes.resolve(agent,alt["source"],alt["models"][0]).session_key(alt["models"][0]))
            with patch.object(seat,"_run_events",return_value="ok") as run, patch.object(seat,"find",return_value="test.exe"), \
                    patch.object(seat,"_paths",return_value=("test.exe","cli")), patch.object(seat,"execution_dir",return_value=d):
                def inspect(args,*rest):
                    import yaml
                    data=yaml.safe_load(Path(args[args.index("--patch")+1]).read_text("utf8"))
                    self.assertEqual(data[0]["config"],dict(provider="ds",model="deepseek/deepseek-v4.1-flash",reasoningEffort="medium"))
                    self.assertNotIn("deepseek-account",[r.get("id") for r in data])
                    return "ok"
                run.side_effect=inspect
                self.assertEqual(seat.ask("test",d,False,5,agents.RunHandle(),model=selected),"ok")
            path.write_text("[]", encoding="utf8")
            with self.assertRaises(ValueError):
                routes.resolve(agent,ds["source"],selected)

    def test_malformed_harness_metadata_fails_closed(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d,"profiles","headless","cordis.patch.yml")
            p.parent.mkdir(parents=True)
            for text in ["not: [", "!!python/object:bad {}", "a: &x [*x]", "- id: llm-pi-ai\n  config: {providers: []}"]:
                p.write_text(text,encoding="utf8")
                self.assertEqual(routes.harness_groups(Path(d),"headless"),{})


if __name__=="__main__":
    unittest.main()
