import json
import os
import secrets
from contextlib import closing
from unittest.mock import patch

from fastapi.testclient import TestClient
from langchain_core.messages import HumanMessage, SystemMessage

import agents
import api
import debate
import graph
import providers
import sessions
import spending
from tests.test_regressions import OfflineTest, TOPIC, judge_reply, reply
from verdict import JUDGE_PROMPT

LINEUP = {
    "pro": ["analytical", "humanist", "skeptic"],
    "con": ["strategic", "practical", "analytical"],
}


def note_reply(messages, **kwargs):
    context = json.loads(messages[1].content)
    latest = context["latest"]
    index = sum(map(len, context["record"].values())) + int(latest is not None)
    side = "pro" if "You are PRO." in messages[0].content else "con"
    text = (f"The motion changes allocation in argument {index}. "
            f"Decision detail {index} bounds the claim and gives the other side a specific point to answer.")
    target = latest["turn"] if latest else None
    relation = "challenge" if target else None
    if side == "pro" and index == 2:
        target = context["record"][side][0]["turn"]
        relation = "build"
    if side == "pro" and index == 8:
        target = context["record"]["con"][0]["turn"]
    note = dict(takeaway=f"Argument {index} raises a limited allocation claim.", anchor=f"argument {index}",
                target=target, relation=relation)
    return reply(json.dumps(dict(speech=text, **note)))


class ApiTests(OfflineTest):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(sessions, "DB", str(self.tmp / "api.db")))
        os.environ["OPENAI_API_KEY"] = "offline"
        self.enterContext(patch.object(api, "load_dotenv"))
        self.client = self.enterContext(TestClient(api.app, headers={"X-DebateMoi":"1"}))
        self.keys = dict(code=secrets.token_urlsafe(32), owner=secrets.token_urlsafe(32))
        self.speaker = self.enterContext(patch.object(agents, "_get_debater_llm")).return_value
        self.speaker.invoke.side_effect = [reply(f"Argument {n}.") for n in range(6)]
        self.judge = self.enterContext(patch.object(agents, "_get_judge_llm")).return_value
        self.judge.invoke.side_effect = judge_reply

    def post(self, action, **body):
        return self.client.post("/api/"+action, json=body)

    def test_end_to_end_recovery_and_both_exports(self):
        start = self.post("start", topic=TOPIC, **self.keys)
        self.assertEqual(start.status_code, 200)
        for revision in range(8):
            data = self.post("advance", revision=revision, **self.keys).json()
        self.assertEqual(data["status"], "complete")
        saved = self.post("read", code=self.keys["code"])
        self.assertEqual(saved.json(), data)
        self.assertEqual(saved.headers["cache-control"], "no-store")
        for kind in ("brief", "full"):
            pdf = self.post("export", code=self.keys["code"], kind=kind)
            self.assertTrue(pdf.content.startswith(b"%PDF-"))
            self.assertNotIn(self.keys["code"].encode(), pdf.content)
        self.assertEqual(self.speaker.invoke.call_count, 6)
        self.judge.invoke.assert_called_once()
        turns = sorted(data["turns"], key=lambda turn: turn["sequence"])
        self.assertEqual([turn["side"] for turn in turns], ["pro", "con"] * 3)
        self.assertTrue(all("speaker" not in turn for turn in turns))
        self.assertEqual(len(set(sessions.read(self.keys["code"], export=True)["styles"].values())), 2)
        for i, call in enumerate(self.speaker.invoke.call_args_list):
            history = json.loads(call.args[0][1].content)
            self.assertEqual(history["latest"]["turn"] if history["latest"] else None,
                             turns[i-1]["id"] if i else None)
            self.assertEqual(sum(map(len, history["record"].values())), max(i-1, 0))
            self.assertTrue(all(name not in str(call.args[0]) for name in debate.PERSONAS.values()))

    def test_capabilities_cross_origin_and_path_traversal(self):
        self.post("start", topic=TOPIC, **self.keys)
        for action in ("advance", "cancel"):
            self.assertEqual(self.post(action, code=self.keys["code"], revision=0).status_code, 404)
        self.assertEqual(self.post("read", code=self.keys["owner"]).status_code, 404)
        self.assertEqual(self.post("export", kind="full", code=self.keys["owner"]).status_code, 404)
        self.assertEqual(self.client.post("/api/start", json={}, headers={"origin":"https://evil.example"}).status_code, 403)
        self.assertEqual(self.client.get("/%2e%2e/.env").status_code, 404)
        self.assertEqual(self.client.get("/database.db").status_code, 404)
        self.speaker.invoke.assert_not_called()

    def test_samples_work_without_keys_or_quota(self):
        os.environ.pop("OPENAI_API_KEY")
        self.assertFalse(self.client.get("/api/allowance").json()["available"])
        self.assertEqual(self.client.get("/").status_code, 200)
        for name in self.client.get("/samples.json").json():
            self.assertEqual(self.post("export", sample=name, kind="brief").status_code, 200)
        self.speaker.invoke.assert_not_called()

    def test_azure_ingress_requires_the_platform_host_and_https(self):
        host = "debatemoi.test.eastus2.azurecontainerapps.io"
        payload = dict(topic=TOPIC, **self.keys)
        self.enterContext(patch.dict(os.environ, {
            "CONTAINER_APP_NAME": "debatemoi",
            "CONTAINER_APP_ENV_DNS_SUFFIX": "test.eastus2.azurecontainerapps.io",
        }))
        self.assertEqual(self.client.get("/").status_code, 403)
        self.assertEqual(self.client.get("/", headers={"host": host}).status_code, 403)
        headers = {"host": host, "x-forwarded-proto": "https",
                   "x-forwarded-for": "203.0.113.1, 198.51.100.5", "origin": f"https://{host}"}
        self.assertFalse(self.client.get("/api/allowance", headers=headers).json()["custom_available"])
        self.assertEqual(self.client.post("/api/start", json={**payload, "lineup":LINEUP}, headers=headers).status_code, 403)
        self.assertEqual(self.client.post("/api/start", json=payload, headers=headers).status_code, 200)
        headers["x-forwarded-for"] = "203.0.113.2, 198.51.100.5"
        self.assertEqual(self.client.get("/api/allowance", headers=headers).json()["remaining"], 2)
        headers["origin"] = "https://wrong.example"
        self.assertEqual(self.client.post("/api/read", json={"code": self.keys["code"]}, headers=headers).status_code, 403)

    def test_custom_keeps_topic_and_rebuttal_order_across_recovery(self):
        topic = "Should a neighborhood garden allocate plots by lottery?"
        self.speaker.invoke.side_effect = note_reply
        start = self.post("start", topic=topic, lineup=LINEUP, **self.keys)
        self.assertEqual(start.status_code, 200, start.text)
        self.assertTrue(self.client.get("/api/allowance").json()["custom_available"])
        swapped = {**LINEUP, "pro": list(reversed(LINEUP["pro"]))}
        self.assertEqual(self.post("start", topic=topic, lineup=swapped, **self.keys).status_code, 409)
        self.assertEqual(self.post("start", topic=topic, lineup=LINEUP, **self.keys).json(), start.json())
        self.assertEqual(self.client.get("/api/allowance").json()["remaining"], 2)

        first = self.post("advance", revision=0, **self.keys).json()
        self.assertEqual(first["current_turn"],
                         dict(side="pro", round=1, phase="opening", speaker="Maya Chen"))
        for revision in range(1, 6):
            response = self.post("advance", revision=revision, **self.keys)
            self.assertEqual(response.status_code, 200, response.text)
        paused = response.json()
        self.assertEqual(paused["current_turn"]["round"], 3)
        with TestClient(api.app, headers={"X-DebateMoi": "1"}) as reopened:
            recovery = dict(code=self.keys["code"])
            self.assertEqual(reopened.post("/api/read", json=recovery).json(), paused)
            self.assertEqual(reopened.post("/api/advance", json={**recovery, "revision":6}).status_code, 404)
            self.assertEqual(reopened.post("/api/advance", json={**self.keys, "revision":5}).json(), paused)
            self.assertEqual(self.speaker.invoke.call_count, 5)
            for revision in range(6, 12):
                response = reopened.post("/api/advance", json={**self.keys, "revision":revision})
                self.assertEqual(response.status_code, 200, response.text)
            final = response.json()
            self.assertEqual((final["topic"], final["status"], final["usage"]["requests"]), (topic, "complete", 11))
            self.assertEqual(len(final["turns"]), 10)
            for side, team in LINEUP.items():
                turns = [turn for turn in final["turns"] if turn["side"] == side]
                self.assertEqual([turn["phase"] for turn in turns], ["opening", "rebuttal", "rebuttal", "rebuttal", "closing"])
                self.assertEqual(turns[0]["speaker"], debate.PERSONAS[team[0]])
                self.assertEqual({turn["speaker"] for turn in turns[1:4]}, {debate.PERSONAS[id] for id in team})
                self.assertTrue(all(turn["reply"] for turn in turns[1:]))
            for kind in ("brief", "full"):
                pdf = reopened.post("/api/export", json={**recovery, "kind":kind})
                self.assertTrue(pdf.content.startswith(b"%PDF-"), pdf.text if pdf.status_code != 200 else "")
        for call in self.speaker.invoke.call_args_list:
            self.assertEqual(json.loads(call.args[0][1].content)["motion"], topic)
        turns = sorted(final["turns"], key=lambda turn: turn["sequence"])
        self.assertEqual([turn["id"] for turn in turns],
                         [f"{side}-{rnd}" for rnd in range(1, 6) for side in ("pro", "con")])
        self.assertEqual([(turns[i]["reply"], turns[i]["relation"]) for i in (2, 3)],
                         [("pro-1", "build"), ("pro-2", "challenge")])
        self.assertEqual((turns[8]["reply"], turns[8]["relation"]), ("con-1", "challenge"))
        for index, call in enumerate(self.speaker.invoke.call_args_list[1:], 1):
            context = json.loads(call.args[0][1].content)
            self.assertEqual(context["latest"]["turn"], turns[index-1]["id"])
            self.assertEqual(context["latest"]["text"], turns[index-1]["text"])
            for older in turns[:index-1]:
                self.assertNotIn(older["text"], call.args[0][1].content)
            self.assertNotIn("Maya Chen", call.args[0][1].content)
        judge = json.loads(self.judge.invoke.call_args.args[0][-1].content)
        self.assertEqual(judge["motion"], topic)
        self.assertEqual(len(judge["turns"]), 10)
        self.assertEqual(len(set(judge["speaker_slots"].values())), 6)
        self.assertNotIn("Maya Chen", str(judge))
        self.assertEqual(list(judge["turns"].values()), [turn["text"] for turn in turns])
        self.assertNotIn("takeaway", judge)

    def test_bad_note_keeps_speech_without_retry_or_fabricated_reference(self):
        turn = "The motion turns on whether the promised access can be delivered."
        self.speaker.invoke.side_effect = [
            reply(json.dumps({"speech":turn, "takeaway": ["invalid type"]})),
            reply("Access can be delivered only if there is a schedule to support it."),
            reply(json.dumps({
                "speech":turn,
                "takeaway":"An unrelated claim", "anchor":"not in the speech", "target":"pro-5", "relation":"challenge"
            })),
        ]
        self.assertEqual(self.post("start", topic=TOPIC, lineup=LINEUP, **self.keys).status_code, 200)
        for revision in range(4):
            result = self.post("advance", revision=revision, **self.keys).json()
        self.assertEqual(self.speaker.invoke.call_count, 3)
        self.assertTrue(all(not speech["reply"] for speech in result["turns"]))
        context = json.loads(self.speaker.invoke.call_args.args[0][1].content)
        self.assertTrue(turn.startswith(context["record"]["pro"][0]["excerpt"]))
        self.assertNotIn(turn, json.dumps(context))

    def test_custom_rejects_invalid_lineups_without_admission(self):
        for lineup in (
            None, {"pro":LINEUP["pro"], "con":["skeptic"]},
            {"pro":["skeptic", "skeptic"], "con":["analytical", "practical"]},
            {"pro":["invalid"], "con":["analytical"]},
        ):
            self.assertEqual(self.post("start", topic=TOPIC, lineup=lineup, **self.keys).status_code, 400)
        self.assertEqual(self.client.get("/api/allowance").json()["remaining"], 3)
        self.speaker.invoke.assert_not_called()

    def test_custom_schedule_covers_each_team_size(self):
        for size in (1, 2, 3):
            lineup = {side:team[:size] for side, team in LINEUP.items()}
            self.assertTrue(debate.valid_lineup(lineup))
            for side, order in debate.speaking_order(lineup).items():
                roster = lineup[side]
                self.assertEqual((len(order), order[0]), (5, roster[0]))
                self.assertEqual(set(order[1:size+1]), set(roster))

    def test_saved_alternating_checkpoint_still_pins_only_the_latest_opponent(self):
        state = graph.get_initial_state(TOPIC, lineup=LINEUP)
        state["lead_order"] = ["pro", "con", "pro", "con", "pro"]
        state["current_round"] = 2
        state["arguments_for"] = [dict(round=1, content="Open access keeps the garden available to newcomers.")]
        state["arguments_against"] = [dict(round=1, content="Continuous stewardship needs more than one season.")]
        context = debate.speaker_context(state, "con")
        self.assertEqual(context["latest"]["turn"], "pro-1")
        self.assertEqual(context["record"]["con"][0]["turn"], "con-1")
        self.assertNotIn(state["arguments_against"][0]["content"], json.dumps(context))

    def test_custom_preflight_and_closing_reserve_guard_spending(self):
        speaker_cost = spending.upper_cost(providers.SPEAKER, providers.MAX_INPUT, providers.SPEAKER_LIMIT)
        judge_cost = spending.upper_cost(providers.JUDGE, providers.MAX_INPUT, providers.JUDGE_LIMIT)
        with patch.object(spending, "DAY_LIMIT", 9 * speaker_cost + judge_cost):
            self.assertEqual(self.post("start", topic=TOPIC, lineup=LINEUP, **self.keys).status_code, 429)
            self.assertEqual(self.client.get("/api/allowance").json()["remaining"], 3)
            self.speaker.invoke.assert_not_called()
        self.assertEqual(self.post("start", topic=TOPIC, lineup=LINEUP, **self.keys).status_code, 200)
        self.post("advance", revision=0, **self.keys)
        opened = self.post("advance", revision=1, **self.keys).json()
        with closing(spending._connect()) as db:
            held, = db.execute("SELECT judge_hold FROM active_debates").fetchone()
        self.assertEqual(held, judge_cost + 2 * speaker_cost)
        with patch.object(spending, "DAY_LIMIT", held + opened["usage"]["charged"]):
            result = self.post("advance", revision=2, **self.keys).json()
        self.assertEqual((result["status"], len(result["turns"]), result["usage"]["requests"]),
                         ("interrupted", 1, 1))
        self.speaker.invoke.assert_called_once()
        self.judge.invoke.assert_not_called()

    def test_full_custom_judge_request_fits_with_maximum_escaped_speeches(self):
        text = "word " + '"' * 1096 + "."
        self.assertEqual(len(json.dumps(text).encode()), providers.RECORD_SPEECH_BYTES)
        self.assertEqual(providers.validate(reply(text), False, {},
                                            speech_byte_limit=providers.RECORD_SPEECH_BYTES)[0], "ok")
        self.assertEqual(providers.validate(reply('"' + text), False, {},
                                            speech_byte_limit=providers.RECORD_SPEECH_BYTES)[0], "too_long")
        state = graph.get_initial_state("🌱" * 200, lineup=LINEUP)
        state["questions"] = ["🌿" * 199 + "?", "🌳" * 199 + "?"]
        for field in debate.FIELDS.values():
            state[field] = [dict(round=n, content=text) for n in range(1, 6)]
        view = debate.judge_view(state)
        msgs = [SystemMessage(content=JUDGE_PROMPT), HumanMessage(content=json.dumps(view, ensure_ascii=False))]
        self.assertLess(providers.input_bound(msgs, judge=True), providers.MAX_INPUT)
