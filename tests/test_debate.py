"""Offline checks for the complete debate, including deliberately biased synthetic judges."""

import json
from unittest.mock import patch

import agents
import debate
import graph
import providers
import spending
from tests.test_regressions import CONFIG, TOPIC, OfflineTest, assessment, judge_reply, reply
from verdict import WEIGHTS, assess, parse_verdict


def complete_state():
    state = graph.get_initial_state(TOPIC)
    for side, field in debate.FIELDS.items():
        state[field] = [dict(round=n, content=f"{side} claim {n}.", model="private-model")
                        for n in range(1, 4)]
    return state


class DebateQualityTests(OfflineTest):
    def setUp(self):
        super().setUp()
        self.graph, conn = graph.create_graph(":memory:")
        self.addCleanup(conn.close)
        self.speaker = self.enterContext(patch.object(agents, "_get_debater_llm")).return_value
        self.speaker.invoke.side_effect = [reply(f"Argument {n}.") for n in range(6)]
        self.judge = self.enterContext(patch.object(agents, "_get_judge_llm")).return_value
        self.judge.invoke.side_effect = judge_reply

    def test_all_ordered_pairings_except_previous_are_eligible(self):
        previous = list(debate.STYLES)[:2]
        with patch("debate.secrets.choice", side_effect=lambda choices: choices[0]) as pick:
            debate.draw()
            self.assertEqual(len(set(pick.call_args.args[0])), 56)
            debate.draw(previous)
            pairs = pick.call_args.args[0]
            self.assertEqual(len(set(pairs)), 54)
            for left, right in pairs:
                self.assertNotEqual(left, right)
                self.assertNotEqual({left, right}, set(previous))

    def test_equal_context_distinct_consistent_styles_and_full_private_judge_view(self):
        state = graph.get_initial_state(TOPIC)
        result = self.graph.invoke(state, CONFIG)
        calls = [call.args[0] for call in self.speaker.invoke.call_args_list]
        for i in range(3):
            left, right = calls[2*i:2*i+2]
            self.assertEqual(left[1].content, right[1].content)
            history = json.loads(left[1].content)["previous_rounds"]
            self.assertEqual([t["text"] for t in history], [f"Argument {n}." for n in range(2*i)])
            for side, messages in (("pro", left), ("con", right)):
                self.assertIn(debate.STYLES[state["styles"][side]], messages[0].content)
                self.assertEqual(sum(style in messages[0].content for style in debate.STYLES.values()), 1)
        self.assertEqual(result["arguments_for"][2]["reply_to"], "Con, round 2")
        self.assertEqual(result["arguments_against"][1]["reply_to"], "Pro, round 1")
        view = json.loads(self.judge.invoke.call_args.args[0][-1].content)
        self.assertEqual(set(view), {"motion", "questions", "positions", "turns"})
        self.assertEqual(list(view["turns"]), ["A1", "B1", "B2", "A2", "A3", "B3"])
        self.assertEqual(set(view["turns"].values()), {f"Argument {n}." for n in range(6)})
        for secret in (state["run_id"], providers.SPEAKER, *debate.STYLES.values()):
            self.assertNotIn(secret, str(self.judge.invoke.call_args))
        self.assertEqual(result["usage"]["requests"], 7)

    def test_one_shared_budgeted_plan_for_comparison(self):
        questions = ["Whose costs matter?", "Over what period?"]
        with patch.object(providers, "client") as client:
            client.return_value.invoke.return_value = reply("\n".join(["PRO Prefer rail.", "CON Prefer flying.", *questions]))
            result = self.graph.invoke(graph.get_initial_state("Is rail better than flying?"), CONFIG)
            client.assert_called_once_with("gpt-6-luna")
        self.assertEqual(result["questions"], questions)
        for call in self.speaker.invoke.call_args_list + self.judge.invoke.call_args_list:
            self.assertEqual(json.loads(call.args[0][1].content)["questions"], questions)
        for i, call in enumerate(self.speaker.invoke.call_args_list):
            self.assertIn("Prefer flying." if i % 2 else "Prefer rail.", call.args[0][-1].content)
        self.assertEqual(result["usage"]["requests"], 8)
        self.assertEqual(spending.attempts(result["run_id"])[0]["role"], "planner")

    def test_failed_optional_plan_preserves_motion_and_charge(self):
        topic = "Which is better for commuters?"
        with patch.object(providers, "client") as client:
            client.return_value.invoke.side_effect = TimeoutError("unknown billing")
            result = self.graph.invoke(graph.get_initial_state(topic), CONFIG)
            client.return_value.invoke.assert_called_once()
        self.assertEqual(result["topic"], topic)
        self.assertFalse(result["questions"])
        self.assertEqual(result["usage"]["uncertain"], 1)
        self.assertEqual(result["winner"], "Pro")

    def test_unfinished_turn_gets_one_complete_replacement(self):
        self.speaker.invoke.side_effect = [reply("The central issue is access, because", "length"),
                                          reply("Access matters when fares price people out."),
                                          *[reply(f"Reply {n}.") for n in range(5)]]
        result = self.graph.invoke(graph.get_initial_state(TOPIC), CONFIG)
        draft = "The central issue is access"
        self.assertIn(draft, str(self.speaker.invoke.call_args_list[1]))
        self.assertNotIn(draft, str(result))
        self.assertNotIn(draft, str(self.judge.invoke.call_args))
        self.assertEqual(result["usage"]["requests"], 8)

    def test_cutoff_even_with_normal_finish_and_no_em_dashes(self):
        for text, outcome in (("Because the main issue is", "unfinished"), ("Wait...", "unfinished"),
                              ("This — matters.", "em_dash"), ("Is it fair?”", "ok"), ("完整。", "ok")):
            self.assertEqual(providers.validate(reply(text), False, {})[0], outcome)

    def test_rewrite_ends_with_the_same_explicit_opposing_position(self):
        state = graph.get_initial_state("Are evening hours better than Sunday opening?")
        state["positions"] = {"pro": "Prefer evenings.", "con": "Prefer Sunday opening."}
        self.speaker.invoke.side_effect = [reply("Unfinished", "length"), reply("Prefer Sunday opening.")]
        agents.con_agent_node(state)
        for call in self.speaker.invoke.call_args_list:
            self.assertIn("Prefer Sunday opening.", call.args[0][-1].content)

    def test_judge_prose_resolves_private_turn_labels(self):
        view = debate.judge_view(complete_state(), "con")
        scores = assess(assessment(view, reasoning="A1 and B’s reply."), view)
        self.assertEqual(scores["reasoning"], "Con in round 1 and Pro’s reply.")

    def test_invalid_plan_never_reaches_either_side(self):
        with patch.object(providers, "client") as client:
            client.return_value.invoke.return_value = reply("Private invalid plan.")
            result = self.graph.invoke(graph.get_initial_state("Is rail better than flying?"), CONFIG)
            client.return_value.invoke.assert_called_once()
        self.assertEqual(result["questions"], [])
        self.assertNotIn("Private invalid plan", str(self.speaker.invoke.call_args_list))
        self.assertNotIn("Private invalid plan", str(self.judge.invoke.call_args))

    def test_no_budget_for_judge_still_keeps_the_complete_transcript(self):
        reserve = spending.reserve
        def block_judge(run_id, role, *args):
            if role == "judge":
                raise spending.BudgetBlocked("No funds")
            return reserve(run_id, role, *args)
        with patch.object(spending, "reserve", side_effect=block_judge):
            result = self.graph.invoke(graph.get_initial_state(TOPIC), CONFIG)
        self.judge.invoke.assert_not_called()
        self.assertEqual(result["judge_scores"], "{}")
        self.assertEqual(result["usage"]["requests"], 6)
        self.assertEqual(len(result["arguments_against"]), 3)

    def test_judge_timeout_preserves_complete_neutral_transcript(self):
        self.judge.invoke.side_effect = TimeoutError("private")
        result = self.graph.invoke(graph.get_initial_state(TOPIC), CONFIG)
        self.assertEqual(len(result["arguments_against"]), 3)
        self.assertFalse(result["winner"])
        self.assertEqual(result["judge_scores"], "{}")
        self.assertEqual(result["usage"]["uncertain"], 1)
        self.judge.invoke.assert_called_once()

    def test_fabricated_or_misattributed_quotes_are_rejected(self):
        view = debate.judge_view(complete_state())
        good = {"turn": "A1", "quote": view["turns"]["A1"]}
        for bad in ({"turn": "B1", "quote": "Invented."}, {"turn": "B9", "quote": "Absent."},
                    {"turn": "B1", "quote": good["quote"]}, {"turn": "B1", "quote": "."}, {"turn": "B1", "quote": "clai"}, good):
            self.assertIsNone(assess(assessment(view, citations=[good, bad]), view))

    def test_weighted_result_and_exact_draw(self):
        self.assertEqual(sum(WEIGHTS.values()), 100)
        view = debate.judge_view(complete_state(), "pro")
        equal = dict.fromkeys(WEIGHTS, 5)
        draw = assess(assessment(view, a_scores=equal, b_scores=equal), view)
        self.assertEqual((draw["winner"], draw["pro_total"], draw["con_total"]), ("Draw", 50, 50))
        self.assertEqual(parse_verdict(json.dumps(draw)), draw)
        self.assertIsNone(parse_verdict(json.dumps(dict(draw, winner="Pro"))))
        result = assess(assessment(view, a_scores=dict(equal, logic=6), b_scores=dict(equal, rhetoric=6)), view)
        self.assertEqual((result["winner"], result["pro_total"], result["con_total"]), ("Pro", 52.5, 51.5))

    def test_mirrored_order_preserves_content_and_detects_first_label_bias(self):
        state = complete_state()
        consistent, biased = [], []
        for first in ("pro", "con"):
            view = debate.judge_view(state, first)
            score = assess(assessment(view), view)
            consistent.append(score["winner"])
            self.assertTrue(any("Pro, round 1" in m and "pro claim 1." in m for m in score["key_moments"]))
            prefers_a = assessment(view, a_scores=dict.fromkeys(WEIGHTS, 9), b_scores=dict.fromkeys(WEIGHTS, 5))
            biased.append(assess(prefers_a, view)["winner"])
        self.assertEqual(consistent, ["Pro", "Pro"])
        self.assertEqual(biased, ["Pro", "Con"])
