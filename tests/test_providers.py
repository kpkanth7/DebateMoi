"""Exercise the installed SDK on a mock HTTP transport. No keys or network needed."""

import json
import os
from unittest.mock import Mock, patch

import httpx
import requests
from langchain_core.messages import HumanMessage, SystemMessage

import agents
import graph
import providers
import spending
import telemetry
from tests.test_regressions import OfflineTest, reply, assessment

VIEW = dict(positions={"A": "pro", "B": "con"}, turns={"A1": "One.", "B1": "Two."})
MESSAGES = [SystemMessage(content="policy"), HumanMessage(content="private-topic")]


class WireTests(OfflineTest):
    def setUp(self):
        super().setUp()
        os.environ.update(OPENAI_API_KEY="test-openai", DEEPSEEK_API_KEY="test-deepseek")
        self.sent = []
        self.http = self.enterContext(httpx.Client(transport=httpx.MockTransport(self.respond)))

    def respond(self, request):
        body = json.loads(request.content)
        self.sent.append((request.url, body))
        model = body["model"]
        if model == providers.JUDGE:
            view = json.loads(body["messages"][-1]["content"])
            content = assessment(view)
        elif body.get("response_format"):
            content = json.dumps(dict(speech="A valid turn with a specific claim.", takeaway="A specific claim",
                                      anchor="specific claim", target=None, relation=None))
        else:
            content = "A valid turn."
        message = dict(role="assistant", content=content)
        return httpx.Response(200, json=dict(
            id="test", object="chat.completion", created=1, model=model,
            choices=[dict(index=0, message=message, finish_reason="stop")],
            usage=dict(prompt_tokens=100, completion_tokens=40, total_tokens=140,
                       prompt_tokens_details=dict(cached_tokens=20, cache_write_tokens=30),
                       completion_tokens_details=dict(reasoning_tokens=12)),
        ))

    def send(self, model):
        llm = providers.client(model, http_client=self.http)
        role = "judge" if model == providers.JUDGE else "pro"
        messages = [HumanMessage(content=json.dumps(VIEW))] if role == "judge" else MESSAGES
        result, tokens = providers.request(llm, messages, "run", role, 1, model, view=VIEW)
        self.assertTrue(result)
        self.assertEqual(tokens, 40)
        self.assertEqual(len(self.sent), 1)
        url, body = self.sent[0]
        self.assertEqual(body["model"], model)
        self.assertTrue(url.path.endswith("/chat/completions"))
        return url.host, body

    def test_luna_wire_and_cache_breakdown(self):
        host, body = self.send("gpt-6-luna")
        self.assertEqual(host, "api.openai.com")
        self.assertEqual(body["max_completion_tokens"], 600)
        self.assertNotIn("max_tokens", body)
        self.assertEqual(body["reasoning_effort"], "none")
        self.assertFalse(body["store"])
        record, = spending.attempts("run")
        self.assertEqual(record["usage"], dict(input=100, output=40, cached=20, writes=30, reasoning=12))
        self.assertEqual(record["charged"], 50*100 + 20*10 + 30*125 + 40*500)

    def test_flash_wire(self):
        host, body = self.send("deepseek-flash")
        self.assertEqual(host, "api.deepseek.com")
        self.assertEqual(body["max_tokens"], 600)
        self.assertNotIn("max_completion_tokens", body)
        self.assertEqual(body["thinking"], {"type": "disabled"})
        self.assertNotIn("reasoning_effort", body)

    def test_terra_wire(self):
        host, body = self.send("gpt-6.1-terra")
        self.assertEqual(host, "api.openai.com")
        self.assertEqual(body["max_completion_tokens"], 4096)
        self.assertEqual(body["reasoning_effort"], "low")
        self.assertFalse(body["store"])
        schema = body["response_format"]["json_schema"]
        self.assertTrue(schema["strict"])
        self.assertFalse(schema["schema"]["additionalProperties"])
        self.assertIn("citations", schema["schema"]["required"])

    def test_custom_speech_and_note_use_one_structured_request(self):
        for model in providers.SPEAKERS:
            with self.subTest(model=model):
                self.sent.clear()
                llm = providers.client(model, http_client=self.http)
                result, tokens = providers.request(llm, MESSAGES, model, "pro", 1, model, record=True)
                self.assertEqual((result[0], result[1]["anchor"], tokens),
                                 ("A valid turn with a specific claim.", "specific claim", 40))
                self.assertEqual(len(self.sent), 1)
                _, body = self.sent[0]
                self.assertEqual(body["response_format"], providers.speech_format(model))
                self.assertEqual(len(spending.attempts(model)), 1)

    def test_custom_truncated_structured_speech_uses_existing_single_retry(self):
        def truncate_once(request):
            payload = self.respond(request).json()
            if len(self.sent) == 1:
                payload["choices"][0]["message"]["content"] = '{"speech":"A complete'
                payload["choices"][0]["finish_reason"] = "length"
            return httpx.Response(200, json=payload)

        with httpx.Client(transport=httpx.MockTransport(truncate_once)) as http:
            llm = providers.client(providers.SPEAKER, http_client=http)
            value, _ = providers.request(llm, MESSAGES, "run", "pro", 1, providers.SPEAKER, record=True)
        self.assertEqual(value[0], "A valid turn with a specific claim.")
        self.assertEqual([x["outcome"] for x in spending.attempts("run")], ["truncated", "ok"])

    def test_complete_graph_with_real_clients_and_only_one_sanitized_trace(self):
        os.environ.update(LANGCHAIN_TRACING_V2="true", LANGCHAIN_API_KEY="private-key",
                          DEBATE_TRACE_METRICS="true")
        telemetry._client.cache_clear()
        self.addCleanup(telemetry._client.cache_clear)
        bodies = []
        def capture(session, request, **kwargs):
            if request.method == "POST":
                bodies.append(json.loads(request.body))
            response = requests.Response()
            response.status_code = 200
            response._content = b"{}"
            response.request = request
            return response

        debate, conn = graph.create_graph(":memory:")
        self.addCleanup(conn.close)
        state = graph.get_initial_state("private-topic", speaker_model="deepseek-flash")
        config = {"configurable": {"thread_id": "private-thread"}}
        real_client = providers.client
        with patch.object(requests.Session, "send", capture), patch.object(
            providers, "client", side_effect=lambda model: real_client(model, http_client=self.http)
        ), telemetry.debate_session(state["run_id"]):
            list(debate.stream(state, config, stream_mode="updates"))
            result = debate.get_state(config).values
        self.assertEqual(result["winner"], "Pro")
        self.assertEqual(result["total_tokens"], 7 * 140)
        self.assertEqual([b["model"] for _, b in self.sent], ["deepseek-flash"] * 6 + [providers.JUDGE])
        self.assertEqual(len(bodies), 1)
        self.assertEqual(len(bodies[0]["outputs"]["attempts"]), 7)
        for secret in ("private", "A valid turn", state["run_id"], "Pro addressed"):
            self.assertNotIn(secret, str(bodies))

    def test_wire_refusal_does_not_trigger_a_second_call(self):
        def refuse(request):
            payload = self.respond(request).json()
            payload["choices"][0]["message"] = dict(role="assistant", content=None, refusal="private-refusal")
            return httpx.Response(200, json=payload)
        with httpx.Client(transport=httpx.MockTransport(refuse)) as http:
            llm = providers.client(providers.JUDGE, http_client=http)
            value, _ = providers.request(llm, [HumanMessage(content=json.dumps(VIEW))], "run", "judge", 3, providers.JUDGE, view=VIEW)
        self.assertIsNone(value)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(spending.attempts("run")[0]["outcome"], "refused")

    def test_no_hidden_sdk_retry(self):
        attempts = []
        def fail(request):
            attempts.append(1)
            return httpx.Response(503, json={"error": {"message": "busy"}})
        with httpx.Client(transport=httpx.MockTransport(fail)) as http:
            llm = providers.client(providers.SPEAKER, http_client=http)
            with self.assertRaises(Exception):
                providers.request(llm, MESSAGES, "run", "pro", 1, providers.SPEAKER)
        self.assertEqual(attempts, [1])
        self.assertEqual(spending.summary("run")["uncertain"], 1)


class OutputTests(OfflineTest):
    def test_visible_words_include_headings_and_non_latin_text(self):
        for count in (249, 250, 251):
            for text in ("**Heading** " + "can't re-enter " * ((count-1)//2) + ("yes" if count % 2 == 0 else ""),
                         "漢" * count, "слово " * count):
                metrics = {}
                status, _ = providers.validate(reply(text + "."), False, metrics)
                self.assertEqual(metrics["words"], count)
                self.assertEqual(status, "ok" if count <= 250 else "too_long")

    def test_repair_bills_both_attempts_and_keeps_only_valid_content(self):
        state = graph.get_initial_state("motion")
        with patch.object(agents, "_get_debater_llm") as factory:
            factory.return_value.invoke.side_effect = [reply("private " * 251), reply("Valid replacement.")]
            result = agents.pro_agent_node(state)
        self.assertNotIn("private", str(result))
        self.assertEqual(result["total_tokens"], 70)
        records = spending.attempts(state["run_id"])
        self.assertEqual([r["outcome"] for r in records], ["too_long", "ok"])
        self.assertNotIn("private", str(records))
        self.assertIn("under 120", factory.return_value.invoke.call_args.args[0][0].content)

    def test_failed_repair_never_enters_checkpoint_or_judge(self):
        state = graph.get_initial_state("motion")
        debate, conn = graph.create_graph(":memory:")
        self.addCleanup(conn.close)
        config = {"configurable": {"thread_id": "test"}}
        with patch.object(agents, "_get_debater_llm") as speaker, patch.object(agents, "_get_judge_llm") as judge:
            speaker.return_value.invoke.side_effect = [reply("unfinished", "length"), reply(" ")]
            with self.assertRaises(providers.InvalidTurn):
                debate.invoke(state, config)
            judge.assert_not_called()
        self.assertFalse(debate.get_state(config).values["arguments_for"])
        self.assertEqual([c["outcome"] for c in spending.attempts(state["run_id"])], ["truncated", "empty"])

    def test_refusal_and_unknown_finish_never_retry(self):
        refused = reply("refused")
        refused.additional_kwargs = {"refusal": "private"}
        for i, response in enumerate((refused, reply("filtered", "content_filter"), reply("text", None))):
            llm = Mock()
            llm.invoke.return_value = response
            with self.assertRaises(providers.InvalidTurn):
                providers.request(llm, MESSAGES, str(i), "pro", 1, providers.SPEAKER)
            llm.invoke.assert_called_once()
            spending.release(str(i))

    def test_missing_usage_retains_full_reservation(self):
        response = reply("Valid text.")
        response.usage_metadata = {"output_tokens": 10}
        llm = Mock()
        llm.invoke.return_value = response
        _, tokens = providers.request(llm, MESSAGES, "run", "pro", 1, providers.SPEAKER)
        self.assertIsNone(tokens)
        summary = spending.summary("run")
        self.assertEqual(summary["uncertain"], 1)
        self.assertEqual(summary["charged"], spending.upper_cost(
            providers.SPEAKER, providers.input_bound(MESSAGES, False), providers.SPEAKER_LIMIT))

    def test_malformed_usage_is_never_a_discount(self):
        for inp, out, cached in ((-1, 0, 0), (10, True, 0), (10, 1, 11)):
            response = reply("text")
            response.usage_metadata = dict(input_tokens=inp, output_tokens=out, input_token_details={"cache_read": cached})
            self.assertIsNone(providers.usage_of(response))

    def test_documented_model_versions_are_recognized(self):
        self.assertTrue(providers.matches_model("deepseek-flash", "DeepSeek-V4.1-Flash-1017"))
        self.assertTrue(providers.matches_model(providers.JUDGE, providers.JUDGE + "-2026-10-01"))
        self.assertFalse(providers.matches_model(providers.JUDGE, providers.SPEAKER))

    def test_unexpected_model_stops_with_full_hold(self):
        response = reply("text")
        response.response_metadata["model_name"] = "private-unpriced-model"
        llm = Mock()
        llm.invoke.return_value = response
        with self.assertRaises(spending.BudgetBlocked):
            providers.request(llm, MESSAGES, "run", "pro", 1, providers.SPEAKER)
        self.assertEqual(spending.summary("run")["uncertain"], 1)
        self.assertNotIn("private", str(spending.attempts("run")))
