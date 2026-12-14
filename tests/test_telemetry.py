import os
from unittest.mock import Mock, patch

from langsmith import utils

import agents
import graph
import providers
import telemetry
from tests.test_regressions import OfflineTest, reply, judge_reply


class TraceTests(OfflineTest):
    def setUp(self):
        super().setUp()
        os.environ.update(LANGCHAIN_TRACING_V2="true", LANGCHAIN_API_KEY="private-key")
        telemetry._client.cache_clear()
        self.addCleanup(telemetry._client.cache_clear)

    def test_ambient_tracing_suppressed_for_entire_graph(self):
        state = graph.get_initial_state("private-topic", 1)
        debate, conn = graph.create_graph(":memory:")
        self.addCleanup(conn.close)
        with patch.object(agents, "_get_debater_llm") as speaker, patch.object(
            agents, "_get_judge_llm"
        ) as judge, patch("langsmith.Client.create_run") as send:
            speaker.return_value.invoke.return_value = reply("private-argument.")
            judge.return_value.invoke.side_effect = judge_reply
            with telemetry.debate_session(state["run_id"]):
                self.assertFalse(utils.tracing_is_enabled())
                list(debate.stream(state, {"configurable": {"thread_id": "private-id"}}))
            send.assert_not_called()

    def test_future_local_fields_are_excluded_even_in_nested_usage(self):
        exported = telemetry._public_attempt(dict(role="pro", prompt="private", usage=dict(input=12, debug="private")))
        self.assertNotIn("private", str(exported))
        self.assertEqual(exported["usage"]["input"], 12)

    def test_outage_cannot_replace_original_failure(self):
        os.environ["DEBATE_TRACE_METRICS"] = "true"
        llm = Mock()
        llm.invoke.side_effect = TimeoutError("private-provider-error")
        with patch.object(telemetry, "_client", side_effect=RuntimeError("private-export-error")):
            with self.assertLogs(level="WARNING") as logs, self.assertRaises(TimeoutError):
                with telemetry.debate_session("private-id"):
                    providers.request(llm, [], "private-id", "pro", 1, providers.SPEAKER)
        self.assertNotIn("private", str(logs.output))
