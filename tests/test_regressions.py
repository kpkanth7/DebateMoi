"""Offline regression tests with synthetic providers and isolated SQLite files."""

import hashlib
import json
import os
import socket
import sqlite3
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import streamlit as st
from streamlit.testing.v1 import AppTest

import rate_limiter
from rate_limiter import Admission, RateLimiter
from pdf_export import generate_debate_pdf
from verdict import WEIGHTS, CATEGORIES, UNAVAILABLE, parse_verdict

import agents
import graph
import spending

APP = Path(__file__).resolve().parents[1] / "app.py"
TOPIC = "Should cities make buses free?"
CONFIG = {"configurable": {"thread_id": "test-run"}}


def verdict(**changes):
    categories = ("logic", "evidence", "rhetoric", "rebuttal", "originality")
    return json.dumps({
        "winner": "Pro",
        "reasoning": "Pro addressed access in round two.",
        "pro_scores": dict.fromkeys(categories, 8),
        "con_scores": dict.fromkeys(categories, 7),
        "pro_total": 40,
        "con_total": 35,
        "key_moments": ["Round two compared fares with frequency."],
        "deciding_factor": "Access to jobs.",
        **changes,
    })


def assessment(view, **changes):
    """Synthetic judge always prefers the argument for the motion, regardless of order."""
    result = {
        "reasoning": "Pro addressed access in round two.",
        "deciding_factor": "Access to jobs.",
        "citations": [{"turn": turn, "quote": view["turns"][turn].split(". ")[0][:240]} for turn in ("A1", "B1")],
    }
    for label, side in view["positions"].items():
        result[label.lower() + "_scores"] = dict.fromkeys(WEIGHTS, 8 if side == "pro" else 7)
    return json.dumps({**result, **changes})


def judge_reply(messages, **changes):
    return reply(assessment(json.loads(messages[-1].content), **changes))


class VerdictTests(unittest.TestCase):
    def test_totals_are_derived_from_scores_even_for_fenced_legacy_json(self):
        raw = verdict(pro_total="<b>500</b>", con_total=-1)
        scores = parse_verdict(f"```json\n{raw}\n```")
        self.assertEqual((scores["pro_total"], scores["con_total"]), (40, 35))

    def test_boundaries_and_con_win_without_model_totals(self):
        data = json.loads(verdict(winner="Con"))
        del data["pro_total"], data["con_total"]
        data["pro_scores"] = dict.fromkeys(CATEGORIES, 1)
        data["con_scores"] = dict.fromkeys(CATEGORIES, 10)
        scores = parse_verdict(json.dumps(data))
        self.assertEqual((scores["pro_total"], scores["con_total"]), (5, 50))
        self.assertEqual(scores["winner"], "Con")

    def test_tied_totals_keep_the_judges_tiebreak(self):
        raw = verdict(winner="Con", con_scores=dict.fromkeys(CATEGORIES, 8))
        self.assertEqual(parse_verdict(raw)["winner"], "Con")

    def test_rejects_inconsistent_winner_and_malformed_fields(self):
        for changes in (
            {"winner": "Con"}, {"winner": "<b>Pro</b>"}, {"winner": None},
            {"reasoning": "  "}, {"reasoning": "x" * 6001}, {"reasoning": "\ud800"},
            {"deciding_factor": []}, {"key_moments": "text"}, {"key_moments": []},
            {"key_moments": ["valid", {}]}, {"key_moments": ["x"] * 11},
            {"pro_scores": []}, {"con_scores": {"logic": 7}},
            {"con_scores": dict.fromkeys([*CATEGORIES, "extra"], 7)},
        ):
            with self.subTest(fields=list(changes)):
                self.assertIsNone(parse_verdict(verdict(**changes)))

    def test_scores_require_actual_integers_in_range(self):
        for value in (True, False, 0, 11, 8.0, "8", None, "1; color:red"):
            with self.subTest(score=value):
                scores = dict.fromkeys(CATEGORIES, 7)
                scores["logic"] = value
                self.assertIsNone(parse_verdict(verdict(con_scores=scores)))

    def test_rejects_non_objects_and_duplicate_fields(self):
        duplicate = '{"winner":"Con",' + verdict()[1:]
        for raw in (None, [], "[]", "null", "1", "{", duplicate):
            with self.subTest(raw=raw):
                self.assertIsNone(parse_verdict(raw))

    def test_pdf_revalidates_saved_scores_and_ignores_stale_winner(self):
        state = {"winner": "Con", "reasoning": "stale", "judge_scores": verdict(pro_total=999)}
        with patch("pdf_export.DebatePDF.cover_page") as cover, patch("pdf_export._render_verdict") as render:
            generate_debate_pdf(state)
            self.assertEqual(cover.call_args.kwargs["winner"], "Pro")
            self.assertEqual(render.call_args.args[1]["pro_total"], 40)
            state["judge_scores"] = verdict(pro_scores={})
            generate_debate_pdf(state)
            self.assertEqual(cover.call_args.kwargs["winner"], "")
            self.assertIsNone(render.call_args.args[1])


def reply(content, finish="stop"):
    return SimpleNamespace(content=content, response_metadata={"finish_reason": finish},
                           usage_metadata={"input_tokens": 25, "output_tokens": 10})


class OfflineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(rate_limiter, "_DB_PATH", self.tmp / "limits.db"))
        self.enterContext(patch.object(rate_limiter, "_LEGACY_DB_PATH", self.tmp / "legacy.db"))
        self.enterContext(patch("dotenv.load_dotenv"))
        # Keep inherited tracing settings and credentials out of the test run.
        prefixes = ("DEBATE_TRACE_", "DEBATE_STORAGE", "COSMOSDB_", "LANGCHAIN_", "LANGSMITH_",
                    "OPENAI_", "DEEPSEEK_")
        clean = {k: v for k, v in os.environ.items() if not k.startswith(prefixes)}
        self.enterContext(patch.dict(os.environ, clean, clear=True))
        for owner, name in ((socket.socket, "connect"), (socket.socket, "connect_ex"),
                            (socket, "getaddrinfo")):
            blocked = self.enterContext(patch.object(
                owner, name, side_effect=AssertionError("Offline test")
            ))
            self.addCleanup(blocked.assert_not_called)


class DebateTests(OfflineTest):
    def setUp(self):
        super().setUp()
        os.environ["OPENAI_API_KEY"] = "offline-placeholder"
        self.db = str(self.tmp / "debates.db")
        self.speaker = self.enterContext(patch.object(agents, "_get_debater_llm")).return_value
        self.judge = self.enterContext(patch.object(agents, "_get_judge_llm")).return_value
        self.speaker.invoke.side_effect = [
            reply(content=f"{side} turn {n}.")
            for n in range(1, 4) for side in ("Pro", "Con")
        ]
        self.judge.invoke.side_effect = judge_reply

    def open_graph(self):
        debate, conn = graph.create_graph(self.db)
        self.addCleanup(conn.close)
        return debate

    def test_three_rounds_reach_judge_and_survive_reopen(self):
        debate, conn = graph.create_graph(self.db)
        try:
            result = debate.invoke(graph.get_initial_state(TOPIC), CONFIG)
        finally:
            conn.close()

        self.assertEqual(self.speaker.invoke.call_count, 6)
        self.judge.invoke.assert_called_once()
        transcript = self.judge.invoke.call_args.args[0][-1].content
        self.assertIn(TOPIC, transcript)
        for key, side in (("arguments_for", "Pro"), ("arguments_against", "Con")):
            turns = result[key]
            self.assertEqual([t["round"] for t in turns], [1, 2, 3])
            for turn in turns:
                self.assertEqual(turn["content"], f"{side} turn {turn['round']}.")
                self.assertIn(turn["content"], transcript)
        self.assertEqual(result["winner"], "Pro")
        self.assertEqual(result["total_tokens"], 7 * 35)
        self.assertEqual(result["usage"]["requests"], 7)
        reopened = self.open_graph()
        saved = reopened.get_state(CONFIG)
        self.assertFalse(saved.next)
        for key in ("topic", "arguments_for", "arguments_against", "winner", "judge_scores"):
            self.assertEqual(saved.values[key], result[key])
        other = {"configurable": {"thread_id": "another-run"}}
        self.assertFalse(reopened.get_state(other).values)

    def test_zero_allowance_blocks_before_first_call(self):
        with patch("spending.DAY_LIMIT", 0), self.assertRaises(spending.BudgetBlocked):
            self.open_graph().invoke(graph.get_initial_state(TOPIC), CONFIG)
        self.speaker.invoke.assert_not_called()
        self.judge.invoke.assert_not_called()

    def test_interruption_preserves_completed_turn_without_a_verdict(self):
        self.speaker.invoke.side_effect = [
            reply(content="Opening."),
            TimeoutError("synthetic timeout"),
        ]
        debate = self.open_graph()
        with self.assertRaises(TimeoutError):
            debate.invoke(graph.get_initial_state(TOPIC), CONFIG)
        saved = debate.get_state(CONFIG)
        self.assertEqual(saved.values["arguments_for"][0]["content"], "Opening.")
        self.assertFalse(saved.values["winner"])
        self.assertEqual(saved.next, ("con_agent",))
        self.judge.invoke.assert_not_called()

    def test_malformed_json_does_not_select_either_side(self):
        self.judge.invoke.side_effect = lambda messages: reply("{broken")
        result = self.open_graph().invoke(graph.get_initial_state(TOPIC), CONFIG)
        self.assertFalse(result["winner"])

    def test_out_of_range_score_cannot_produce_a_winner(self):
        self.judge.invoke.side_effect = lambda messages: judge_reply(messages, a_scores=dict.fromkeys(WEIGHTS, 99))
        result = self.open_graph().invoke(graph.get_initial_state(TOPIC), CONFIG)
        self.assertFalse(result["winner"])

    def app(self):
        # Redirect both stores, including graph creation during automatic recovery.
        self.enterContext(patch.object(graph, "create_graph", partial(graph.create_graph, self.db)))
        st.cache_resource.clear()
        self.addCleanup(st.cache_resource.clear)
        app = AppTest.from_file(APP, default_timeout=10).run()
        self.assertFalse(app.exception)
        return app

    def start(self, app, topic):
        app.text_area[0].set_value(topic)
        app.button(key="start_debate").click().run()
        self.assertFalse(app.exception)

    def save_fixture(self, state=None):
        debate, conn = graph.create_graph(self.db)
        with closing(conn):
            tid = str(uuid.uuid4())
            config = {"configurable": {"thread_id": tid}}
            if state is None:
                debate.invoke(graph.get_initial_state(TOPIC), config)
            else:
                debate.update_state(config, state, as_node="judge")
            with conn:
                return graph.issue_recovery_code(conn, tid)

    def restore(self, app, code):
        app.text_input(key="recovery_input").set_value(code)
        next(b for b in app.button if b.label == "Open saved debate").click().run()
        self.assertFalse(app.exception)
        self.assertEqual(app.text_input(key="recovery_input").value, "")

    def test_closed_global_budget_does_not_use_visitor_start(self):
        app = self.app()
        with patch.object(spending, "MONTH_LIMIT", 0):
            self.start(app, TOPIC)
        self.assertTrue(any("monthly" in w.value for w in app.warning))
        self.speaker.invoke.assert_not_called()
        with closing(sqlite3.connect(rate_limiter._DB_PATH)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM starts").fetchone()[0], 0)

    def test_public_debate_uses_luna_even_with_backup_key(self):
        os.environ["DEEPSEEK_API_KEY"] = "offline"
        app = self.app()
        self.assertFalse(app.selectbox)
        self.start(app, TOPIC)
        state = app.session_state["debate_state"]
        self.assertEqual([c["model"] for c in spending.attempts(state["run_id"])],
                         ["gpt-6-luna"] * 6 + ["gpt-6.1-terra"])
        reader = AppTest.from_file(APP, default_timeout=10).run()
        self.restore(reader, app.session_state["recovery_code"])
        self.assertEqual(reader.session_state["debate_state"]["styles"], state["styles"])

    def test_invalid_topics_never_call_providers(self):
        app = self.app()
        for topic in ("   ", "x" * 201):
            self.start(app, topic)
            self.assertTrue(app.error)
        self.speaker.invoke.assert_not_called()
        self.judge.invoke.assert_not_called()

    def test_completed_debate_generates_pdf_without_rebilling_on_rerun(self):
        app = self.app()
        self.start(app, "x" * 200)
        self.assertFalse(app.error)
        self.assertTrue(app.session_state["debate_complete"])
        self.assertTrue(app.session_state["pdf_bytes"].startswith(b"%PDF-"))
        self.assertTrue(app.get("download_button"))
        app.run()
        self.assertFalse(app.exception)
        self.assertTrue(app.get("download_button"))
        self.assertEqual(self.speaker.invoke.call_count, 6)
        self.judge.invoke.assert_called_once()

    def test_pdf_failure_preserves_verdict(self):
        app = self.app()
        with self.assertLogs(level="ERROR"), patch(
            "pdf_export.generate_debate_pdf", side_effect=ValueError("synthetic PDF error")
        ):
            self.start(app, TOPIC)
        self.assertTrue(app.warning)
        self.assertIsNone(app.session_state["pdf_bytes"])
        self.assertTrue(app.session_state["debate_complete"])
        self.assertEqual(app.session_state["debate_state"]["winner"], "Pro")

    def test_speaker_markup_is_escaped(self):
        self.speaker.invoke.side_effect = None
        self.speaker.invoke.return_value = reply(content="<b>untrusted speaker</b>.")
        app = self.app()
        self.start(app, TOPIC)
        self.assertTrue(app.session_state["debate_complete"])
        rendered = "\n".join(m.value for m in app.markdown if m.proto.allow_html)
        self.assertIn("&lt;b&gt;untrusted speaker&lt;/b&gt;", rendered)
        self.assertNotIn("<b>untrusted speaker</b>.", rendered)

    def test_exhausted_start_quota_still_allows_recovery_and_download(self):
        code = self.save_fixture()
        app = self.app()
        with patch.object(RateLimiter, "get_remaining", return_value=0):
            self.restore(app, code)
        self.assertFalse(app.exception)
        self.assertTrue(app.button(key="start_debate").disabled)
        self.assertTrue(app.session_state["debate_complete"])
        self.assertTrue(app.get("download_button"))
        self.assertEqual(self.speaker.invoke.call_count, 6)
        self.judge.invoke.assert_called_once()

    def test_quota_initialization_failure_blocks_starts_but_allows_saved_exports(self):
        code = self.save_fixture()
        with self.assertLogs(level="ERROR"), patch.object(
            rate_limiter, "_DB_PATH", self.tmp / "missing" / "limits.db"
        ):
            app = self.app()
            self.assertTrue(app.warning)
            self.assertTrue(app.button(key="start_debate").disabled)
            self.restore(app, code)
        self.assertFalse(app.exception)
        self.assertTrue(app.get("download_button"))
        self.assertEqual(self.speaker.invoke.call_count, 6)
        self.judge.invoke.assert_called_once()

    def test_duplicate_start_cannot_call_providers(self):
        app = self.app()
        sid = app.session_state["thread_id"]
        self.assertIs(RateLimiter().reserve_start("original", sid), Admission.ALLOWED)
        self.start(app, TOPIC)
        self.assertTrue(app.info)
        self.speaker.invoke.assert_not_called()
        self.judge.invoke.assert_not_called()
        self.assertIsNone(app.session_state["recovery_code"])
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM debate_access").fetchone()[0], 0)

    def test_private_code_opens_only_its_transcript_in_an_independent_session(self):
        owner = self.app()
        self.start(owner, TOPIC)
        code = owner.session_state["recovery_code"]
        thread_id = owner.session_state["thread_id"]
        self.assertEqual(uuid.UUID(thread_id).version, 4)
        self.assertRegex(code, r"^[A-Za-z0-9_-]{43}$")
        self.assertIn(code, [block.value for block in owner.code])
        self.assertNotIn(code, str(self.speaker.invoke.call_args_list))
        self.assertNotIn(code, str(self.judge.invoke.call_args_list))
        digest = hashlib.sha256(code.encode()).digest()
        with closing(sqlite3.connect(self.db)) as db:
            rows = db.execute("SELECT code_hash, thread_id FROM debate_access").fetchall()
            self.assertEqual(rows, [(digest, thread_id)])
            self.assertNotIn(code, "\n".join(db.iterdump()))

        reader = AppTest.from_file(APP, default_timeout=10).run()
        self.assertIsNone(reader.session_state["debate_state"])
        wrong = ("a" if code[0] != "a" else "b") + code[1:]
        errors = set()
        for invalid in (thread_id, digest.hex(), wrong, "", "<b>invalid</b>"):
            self.restore(reader, invalid)
            self.assertIsNone(reader.session_state["debate_state"])
            self.assertFalse(reader.get("download_button"))
            errors.add(reader.session_state["recovery_error"])
        self.assertEqual(len(errors), 1)
        self.assertNotIn(None, errors)

        self.restore(reader, code)
        self.assertEqual(reader.text_area[0].value, TOPIC)
        self.assertTrue(reader.text_area[0].disabled)
        self.assertTrue(reader.button(key="start_debate").disabled)
        self.assertTrue(reader.get("download_button"))
        self.assertIsNone(reader.session_state["recovery_code"])
        self.assertFalse(reader.code)
        self.assertEqual(self.speaker.invoke.call_count, 6)
        self.judge.invoke.assert_called_once()

    def test_draw_is_neutral_on_screen_and_after_recovery(self):
        self.judge.invoke.side_effect = lambda messages: judge_reply(
            messages, a_scores=dict.fromkeys(WEIGHTS, 7), b_scores=dict.fromkeys(WEIGHTS, 7))
        app = self.app()
        self.start(app, TOPIC)
        self.assertEqual(app.session_state["debate_state"]["winner"], "Draw")
        self.assertTrue(app.session_state["pdf_bytes"].startswith(b"%PDF-"))
        self.assertFalse(app.session_state["celebrate"])
        code = app.session_state["recovery_code"]
        self.restore(app, code)
        rendered = "\n".join(m.value for m in app.markdown)
        self.assertIn("DRAW", rendered)
        self.assertNotIn("AGENT WINS", rendered)
        self.assertIn("Intellectual Honesty (10%)", rendered)
        self.judge.invoke.assert_called_once()

    def test_new_debate_clears_credentials_and_export_without_overwriting_previous_run(self):
        app = self.app()
        self.start(app, TOPIC)
        first_styles = set(app.session_state["debate_state"]["styles"].values())
        original = app.session_state["recovery_code"]
        first_id = app.session_state["thread_id"]
        app.button(key="new_debate").click().run()
        self.assertFalse(app.exception)
        self.assertNotEqual(app.session_state["thread_id"], first_id)
        self.assertIsNone(app.session_state["recovery_code"])
        self.assertFalse(app.code)
        self.assertEqual(app.text_area[0].value, "")
        self.assertFalse(app.button(key="start_debate").disabled)
        self.assertFalse(app.get("download_button"))
        self.assertIsNone(app.session_state["pdf_bytes"])
        self.assertFalse(app.session_state["debate_events"])

        self.speaker.invoke.side_effect = None
        self.speaker.invoke.return_value = reply(content="Another argument.")
        self.start(app, "Should libraries open on Sundays?")
        second = app.session_state["recovery_code"]
        self.assertNotEqual(first_styles, set(app.session_state["debate_state"]["styles"].values()))
        self.assertNotEqual(original, second)
        self.restore(app, original)
        self.assertEqual(app.session_state["debate_state"]["topic"], TOPIC)
        self.restore(app, second)
        self.assertEqual(app.session_state["debate_state"]["topic"], "Should libraries open on Sundays?")
        self.assertEqual(self.judge.invoke.call_count, 2)

    def test_old_short_id_is_denied_without_deleting_checkpoint(self):
        legacy = {"configurable": {"thread_id": "deadbeef"}}
        debate = self.open_graph()
        debate.invoke(graph.get_initial_state(TOPIC), legacy)
        app = self.app()
        self.restore(app, "deadbeef")
        self.assertTrue(app.session_state["recovery_error"])
        self.assertIsNone(app.session_state["debate_state"])
        self.assertFalse(app.get("download_button"))
        self.assertEqual(debate.get_state(legacy).values["topic"], TOPIC)

    def test_partial_recovery_is_read_only_and_never_runs_the_missing_turn(self):
        self.speaker.invoke.side_effect = [
            reply(content="First opening."), TimeoutError("synthetic interruption")
        ]
        owner = self.app()
        with self.assertLogs(level="ERROR"):
            self.start(owner, TOPIC)
        reader = AppTest.from_file(APP, default_timeout=10).run()
        self.restore(reader, owner.session_state["recovery_code"])
        self.assertTrue(reader.session_state["recovered"])
        self.assertEqual(reader.session_state["debate_events"][0]["content"], "First opening.")
        self.assertEqual(reader.session_state["debate_state"]["usage"]["uncertain"], 1)
        self.assertEqual(reader.session_state["debate_state"]["usage"]["requests"], 2)
        self.assertFalse(reader.session_state["debate_complete"])
        self.assertTrue(reader.button(key="start_debate").disabled)
        self.assertFalse(reader.get("download_button"))
        self.assertEqual(self.speaker.invoke.call_count, 2)
        self.judge.invoke.assert_not_called()

    def test_failed_graph_setup_does_not_consume_quota(self):
        app = self.app()
        with self.assertLogs(level="ERROR"), patch.object(
            graph, "create_graph", side_effect=sqlite3.OperationalError("setup failed")
        ):
            self.start(app, TOPIC)
        self.assertTrue(app.error)
        self.speaker.invoke.assert_not_called()
        with closing(sqlite3.connect(rate_limiter._DB_PATH)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM limits").fetchone()[0], 0)

    def test_failed_recovery_write_cannot_charge_quota_or_start_providers(self):
        self.open_graph()
        app = self.app()
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("""
                CREATE TRIGGER fail BEFORE INSERT ON debate_access
                BEGIN SELECT RAISE(ABORT, 'synthetic storage failure'); END
            """)
        with self.assertLogs(level="ERROR"):
            self.start(app, TOPIC)
        self.assertTrue(app.error)
        self.assertIsNone(app.session_state["recovery_code"])
        self.speaker.invoke.assert_not_called()
        self.judge.invoke.assert_not_called()
        with closing(sqlite3.connect(rate_limiter._DB_PATH)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM starts").fetchone()[0], 0)

    def test_retry_after_provider_timeout_does_not_repeat_paid_work(self):
        app = self.app()
        self.speaker.invoke.side_effect = TimeoutError("synthetic timeout")
        with self.assertLogs(level="ERROR"):
            self.start(app, TOPIC)
        self.assertTrue(app.error)
        app.run()
        self.assertTrue(app.button(key="start_debate").disabled)
        self.speaker.invoke.assert_called_once()
        self.judge.invoke.assert_not_called()

    def test_write_failure_after_sidebar_check_blocks_providers(self):
        app = self.app()
        with closing(sqlite3.connect(rate_limiter._DB_PATH)) as db:
            db.execute("CREATE TRIGGER fail BEFORE INSERT ON starts BEGIN SELECT RAISE(ABORT, 'full'); END")
        with self.assertLogs("rate_limiter", level="ERROR"):
            self.start(app, TOPIC)
        self.assertTrue(app.error)
        self.speaker.invoke.assert_not_called()
        self.judge.invoke.assert_not_called()
        with closing(sqlite3.connect(rate_limiter._DB_PATH)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM limits").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM starts").fetchone()[0], 0)

    def test_switching_away_from_saved_debate_removes_old_download(self):
        code = self.save_fixture()
        app = self.app()
        self.restore(app, code)
        self.assertTrue(app.get("download_button"))
        self.restore(app, "unused")
        self.assertFalse(app.exception)
        self.assertFalse(app.get("download_button"))

    def test_all_judge_text_is_visible_and_escaped(self):
        self.speaker.invoke.side_effect = [reply(f"<b>{word}</b>.") for word in ("first", "second") * 3]
        self.judge.invoke.side_effect = lambda messages: judge_reply(
            messages, reasoning="First line\n\n<b>reason</b>", deciding_factor="<b>factor</b>")
        app = self.app()
        self.start(app, TOPIC)
        self.assertTrue(app.session_state["debate_complete"])
        rendered = "\n".join(m.value for m in app.markdown if m.proto.allow_html)
        for field in ("reason", "factor", "first", "second"):
            self.assertIn(f"&lt;b&gt;{field}&lt;/b&gt;", rendered)
            self.assertNotIn(f"<b>{field}</b>", rendered)

    def test_invalid_verdict_preserves_exportable_transcript_without_declaring_winner(self):
        self.judge.invoke.side_effect = lambda messages: judge_reply(messages, citations=[], reasoning="rejected text")
        app = self.app()
        self.start(app, TOPIC)
        self.assertTrue(app.session_state["debate_complete"])
        self.assertTrue(app.session_state["pdf_bytes"].startswith(b"%PDF-"))
        self.assertIn(UNAVAILABLE, [warning.value for warning in app.warning])
        self.assertFalse(app.session_state["debate_state"]["winner"])
        self.assertNotIn("rejected text", str(app.session_state["debate_state"]))
        self.assertFalse(any("AGENT WINS" in m.value for m in app.markdown))
        self.assertEqual(self.judge.invoke.call_count, 2)

    def test_restore_rejects_unvalidated_saved_scores(self):
        state = graph.get_initial_state(TOPIC)
        state.update(
            arguments_for=[{"round": 1, "content": "Saved opening"}],
            winner="Con", reasoning="<b>stale</b>", judge_scores=verdict(con_scores={}),
        )
        code = self.save_fixture(state)
        app = self.app()
        self.restore(app, code)
        self.assertFalse(app.exception)
        rendered = "\n".join(m.value for m in app.markdown if m.proto.allow_html)
        self.assertNotIn(code, rendered)
        self.assertNotIn("<b>stale</b>", rendered)
        self.assertNotIn("AGENT WINS", rendered)
        self.assertIn(UNAVAILABLE, [warning.value for warning in app.warning])


class QuotaTests(OfflineTest):
    def test_many_workers_enforce_one_allowance_and_preserve_it_on_reopen(self):
        workers = [RateLimiter() for _ in range(8)]

        def submit(i):
            return workers[i % len(workers)].reserve_start("visitor", str(i))

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(submit, range(100)))
        self.assertEqual(results.count(Admission.ALLOWED), 3)
        self.assertEqual(results.count(Admission.LIMIT_REACHED), 97)
        reopened = RateLimiter()
        self.assertEqual(reopened.get_remaining("visitor"), 0)
        self.assertIs(reopened.reserve_start("visitor", "next"), Admission.LIMIT_REACHED)
        self.assertIs(reopened.reserve_start("other", "next"), Admission.ALLOWED)

    def test_concurrent_replays_charge_once_even_after_restart(self):
        limiter = RateLimiter()
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: limiter.reserve_start("visitor", "same"), range(24)))
        self.assertEqual(results.count(Admission.ALLOWED), 1)
        self.assertEqual(results.count(Admission.DUPLICATE), 23)
        reopened = RateLimiter()
        self.assertIs(reopened.reserve_start("other", "same"), Admission.DUPLICATE)
        self.assertEqual(reopened.get_remaining("visitor"), 2)
        self.assertEqual(reopened.get_remaining("other"), 3)

    def test_new_utc_day_resets_allowance_without_replaying_yesterday(self):
        limiter = RateLimiter()
        with patch.object(limiter, "_today", return_value="2026-12-07") as today:
            for i in range(3):
                self.assertIs(limiter.reserve_start("visitor", str(i)), Admission.ALLOWED)
            self.assertIs(limiter.reserve_start("visitor", "next"), Admission.LIMIT_REACHED)
            today.return_value = "2026-12-08"
            self.assertEqual(limiter.get_remaining("visitor"), 3)
            self.assertIs(limiter.reserve_start("visitor", "0"), Admission.DUPLICATE)
            self.assertIs(limiter.reserve_start("visitor", "next"), Admission.ALLOWED)

    def test_unavailable_storage_blocks_paid_work(self):
        limiter = RateLimiter()
        with patch.object(rate_limiter, "_DB_PATH", self.tmp / "missing" / "limits.db"):
            with self.assertLogs("rate_limiter", level="ERROR"):
                self.assertIs(limiter.reserve_start("visitor", "run"), Admission.UNAVAILABLE)

    def test_imports_active_legacy_counts_once_without_changing_old_file(self):
        with closing(sqlite3.connect(rate_limiter._LEGACY_DB_PATH)) as old, old:
            old.execute("CREATE TABLE limits (identifier TEXT, date TEXT, count INTEGER)")
            old.execute("INSERT INTO limits VALUES (?, ?, ?)", ("visitor", RateLimiter._today(), 2))
        before = rate_limiter._LEGACY_DB_PATH.read_bytes()
        limiter = RateLimiter()
        self.assertEqual(limiter.get_remaining("visitor"), 1)
        self.assertIs(limiter.reserve_start("visitor", "last"), Admission.ALLOWED)
        self.assertEqual(RateLimiter().get_remaining("visitor"), 0)
        self.assertEqual(rate_limiter._LEGACY_DB_PATH.read_bytes(), before)

    def test_failed_legacy_import_retries_instead_of_resetting_quota(self):
        with closing(sqlite3.connect(rate_limiter._LEGACY_DB_PATH)) as old, old:
            old.execute("CREATE TABLE limits (identifier TEXT, date TEXT, count INTEGER)")
            old.execute("INSERT INTO limits VALUES (?, ?, NULL)", ("visitor", RateLimiter._today()))
        with self.assertRaises(sqlite3.IntegrityError):
            RateLimiter()
        with closing(sqlite3.connect(rate_limiter._LEGACY_DB_PATH)) as old, old:
            old.execute("UPDATE limits SET count=3")
        self.assertEqual(RateLimiter().get_remaining("visitor"), 0)
