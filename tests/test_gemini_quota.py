import json
import sqlite3
import sys
import tempfile
import unittest
import uuid
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agents


class GeminiQuota(unittest.TestCase):
    """The native SQLite error step is absent from both exported transcripts."""

    prompt = "[Roundtable request " + "a" * 32 + "]\n请审查本轮作者稿"
    reset = "2030-01-15T09:21:20Z"
    error = (b'RESOURCE_EXHAUSTED (code 429): Individual quota reached. Resets in 55m11s. '
             b'{"reason":"QUOTA_EXHAUSTED","metadata":{"quotaResetTimeStamp":"2030-01-15T09:21:20Z"}}')

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.native = self.home / ".gemini" / "antigravity" / "conversations"
        self.native.mkdir(parents=True)
        self.sid = str(uuid.uuid4())
        self.log = self.home / "transcript_full.jsonl"
        self.agent = agents.AntigravityAgent({})
        self.request = {"step_index": 395, "source": "SYSTEM", "type": "SYSTEM_MESSAGE",
                        "status": "DONE", "created_at": "2030-01-15T08:26:08Z",
                        "content": "<SYSTEM_MESSAGE>\n[Message] timestamp=2030-01-15T08:26:07Z "
                                   "sender=system priority=MESSAGE_PRIORITY_HIGH content=" + self.prompt +
                                   "\n</SYSTEM_MESSAGE>"}
        self.previous = {"step_index": 394, "source": "MODEL", "type": "PLANNER_RESPONSE",
                         "status": "DONE", "content": "上一轮审查"}
        self.rows = [self.previous, self.request]

    def make_db(self, *, sid=None, idx=396, kind=17, payload=None):
        with closing(sqlite3.connect(self.native / ((sid or self.sid) + ".db"))) as db, db:
            db.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER, "
                       "metadata BLOB, step_payload BLOB)")
            db.execute("INSERT INTO steps VALUES (?, ?, 3, ?, ?)", (idx, kind,
                       bytes.fromhex("0a0b08a288bb870710ccb2f03a"), self.error if payload is None else payload))

    def wait(self, *, after=1, expected=True):
        self.log.write_text("".join(json.dumps(r) + "\n" for r in self.rows), encoding="utf8")
        with mock.patch.object(Path, "home", return_value=self.home), \
             mock.patch.object(self.agent, "stable_seconds", return_value=0), \
             mock.patch.object(agents.time, "sleep", side_effect=AssertionError("still waiting")):
            return self.agent._wait_transcript(self.sid, None, None, after=after, path=self.log,
                                               expected_prompt=self.prompt if expected else None)

    def test_unlimited_followup_surfaces_original_reset_timestamp(self):
        self.make_db()
        with self.assertRaises(agents.AgentError) as caught:
            self.wait()
        self.assertEqual(type(caught.exception).__name__, "GeminiQuotaExhausted")
        self.assertEqual(caught.exception.reset_at, datetime.fromisoformat(self.reset.replace("Z", "+00:00")).timestamp())
        self.assertIn("429", str(caught.exception))

    def test_new_conversation_exposes_quota_without_followup_marker(self):
        self.make_db(idx=1)
        self.rows = [{"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                      "status": "DONE", "content": "<USER_REQUEST>\nfirst\n</USER_REQUEST>"}]
        with self.assertRaises(agents.AgentError) as caught:
            self.wait(after=0, expected=False)
        self.assertEqual(type(caught.exception).__name__, "GeminiQuotaExhausted")

    def test_new_conversation_does_not_accept_second_request_quota(self):
        self.make_db(idx=2)
        self.rows = [{"step_index": n, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                      "status": "DONE", "content": "input" + str(n)} for n in (0, 1)]
        with self.assertRaisesRegex(AssertionError, "still waiting"):
            self.wait(after=0, expected=False)

    def test_explicit_quota_response_does_not_resend_or_open_new_session(self):
        response = json.dumps({"error": {"reason": "QUOTA_EXHAUSTED", "code": 429,
                                         "metadata": {"quotaResetTimeStamp": self.reset}}})
        with mock.patch.object(self.agent, "_hub", return_value={"httpPort": 1234}), \
             mock.patch.object(self.agent, "_ls", return_value="language_server"), \
             mock.patch.object(self.agent, "_steps", return_value=[]), \
             mock.patch.object(self.agent, "_project_id", return_value=None), \
             mock.patch.object(agents, "_store") as store, \
             mock.patch.object(agents, "_run", return_value=(response, "")) as run:
            store.return_value.get.return_value = self.sid
            with self.assertRaises(agents.AgentError) as caught:
                self.agent._dispatch("input", None, None, "mock", "key")
        self.assertEqual(type(caught.exception).__name__, "GeminiQuotaExhausted")
        self.assertEqual(caught.exception.reset_at, datetime.fromisoformat(self.reset.replace("Z", "+00:00")).timestamp())
        self.assertEqual([c.args[0][2] for c in run.call_args_list], ["send-message"])

    def test_does_not_apply_another_conversation_or_another_turn_error(self):
        self.make_db(sid=str(uuid.uuid4()))
        self.make_db(idx=390)
        with self.assertRaisesRegex(AssertionError, "still waiting"):
            self.wait()
        with closing(sqlite3.connect(self.native / (self.sid + ".db"))) as db, db:
            db.execute("UPDATE steps SET idx=398")
        self.rows += [dict(self.request, step_index=397, content=self.request["content"].replace(self.prompt, "下一轮"))]
        with self.assertRaisesRegex(AssertionError, "still waiting"):
            self.wait()

    def test_does_not_accept_quota_text_from_model_or_missing_request(self):
        self.make_db(kind=15)
        with self.assertRaisesRegex(AssertionError, "still waiting"):
            self.wait()
        with closing(sqlite3.connect(self.native / (self.sid + ".db"))) as db, db:
            db.execute("UPDATE steps SET step_type=17")
        self.rows[-1] = dict(self.request, content=self.request["content"].replace(self.prompt, "另一条请求"))
        with self.assertRaisesRegex(AssertionError, "still waiting"):
            self.wait()

    def test_finished_reply_wins(self):
        self.make_db(idx=397)
        self.rows.append(dict(self.previous, step_index=396, content="本轮完整回复"))
        self.assertEqual(self.wait(), "本轮完整回复")

    def test_duration_only_is_anchored_to_the_native_error_step(self):
        self.make_db(payload=b"RESOURCE_EXHAUSTED (code 429): Individual quota reached. Resets in 55m11s.")
        with self.assertRaises(agents.AgentError) as caught:
            self.wait()
        self.assertEqual(int(caught.exception.reset_at), int(datetime.fromisoformat("2030-01-15T09:21:21+00:00").timestamp()))


if __name__ == "__main__":
    unittest.main()
