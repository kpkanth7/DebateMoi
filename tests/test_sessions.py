import json
import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import agents
import graph
import sessions
import spending
from rate_limiter import RateLimiter
from results import WEB, reading, sample_state
from tests.test_regressions import OfflineTest, TOPIC, judge_reply, reply


class SessionTests(OfflineTest):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(sessions, "DB", str(self.tmp / "test.db")))
        os.environ["OPENAI_API_KEY"] = "test"
        self.code, self.owner = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.speaker = self.enterContext(patch.object(agents, "_get_debater_llm")).return_value
        self.speaker.invoke.side_effect = [reply(f"Argument {i}.") for i in range(6)]
        self.judge = self.enterContext(patch.object(agents, "_get_judge_llm")).return_value
        self.judge.invoke.side_effect = judge_reply

    def start(self):
        sessions.start(TOPIC, self.code, self.owner, "visitor")

    def step(self, revision):
        sessions.advance(self.code, self.owner, revision)

    def test_duplicate_starts_and_steps_never_rebill(self):
        self.start()
        self.start()
        self.assertEqual(RateLimiter().get_remaining("visitor"), 2)
        for revision in range(8):
            self.step(revision)
            self.step(revision)
        data = sessions.read(self.code)
        self.assertEqual(data["status"], "complete")
        self.assertEqual(len(data["turns"]), 6)
        self.assertEqual(data["scores"]["winner"], "Pro")
        self.assertTrue(data["completed"])
        self.assertEqual(self.speaker.invoke.call_count, 6)
        self.judge.invoke.assert_called_once()
        for private in ("run_id", "styles", "judge_first", self.code, self.owner):
            self.assertNotIn(private, json.dumps(data))

    def test_concurrent_advance_and_read_only_recovery(self):
        self.start()
        self.step(0)
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(self.step, [1]*4))
        self.assertEqual(len(sessions.read(self.code)["turns"]), 1)
        self.speaker.invoke.assert_called_once()
        with self.assertRaises(sessions.SessionError):
            sessions.cancel(self.code, self.code)
        with self.assertRaises(sessions.SessionError):
            sessions.advance(self.code, self.code, 2)
        with self.assertRaises(sessions.SessionError):
            sessions.read(self.owner)
        with self.assertRaises(sessions.SessionError):
            sessions.read(self.code, export=True)
        sessions.cancel(self.code, self.owner)
        self.step(2)
        self.assertEqual(sessions.read(self.code)["status"], "cancelled")
        self.speaker.invoke.assert_called_once()

    def test_stop_during_cutoff_blocks_repair(self):
        self.start()
        self.step(0)
        def cancel(messages, **options):
            sessions.cancel(self.code, self.owner)
            return reply("unfinished", "length")
        self.speaker.invoke.side_effect = cancel
        self.step(1)
        self.speaker.invoke.assert_called_once()
        self.assertEqual(sessions.read(self.code)["status"], "cancelled")

    def test_legacy_read_only_recovery(self):
        with sessions.opened() as (engine, db), db:
            code = graph.issue_recovery_code(db, "old")
            state = graph.get_initial_state(TOPIC)
            state["arguments_for"] = [dict(round=1, content="Saved.")]
            engine.update_state({"configurable":{"thread_id":"old"}}, state, as_node="pro_agent")
        self.assertEqual(sessions.read(code)["turns"][0]["text"], "Saved.")
        with self.assertRaises(sessions.SessionError):
            sessions.advance(code, self.owner, 0)

    def test_samples_match_the_print_record_without_quota(self):
        for name, data in json.loads((WEB / "samples.json").read_text()).items():
            record = reading(sample_state(name))
            self.assertEqual(record["scores"], data["scores"])
            self.assertEqual(record["turns"], data["turns"])
            self.assertTrue(all(q["target"] for q in record["scores"]["sources"]))
        self.speaker.invoke.assert_not_called()
        self.assertEqual(RateLimiter().get_remaining("visitor"), 3)
