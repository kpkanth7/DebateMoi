"""Run with python -m tests.cosmos_integration PATH_TO_EMULATOR_CERT."""

import base64
import json
import os
import secrets
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from unittest.mock import Mock, patch

from azure.core.exceptions import ServiceResponseError
from azure.cosmos import CosmosClient, PartitionKey
from fastapi.testclient import TestClient
from langchain_azure_cosmosdb import CosmosDBSaverSync
import requests

import agents
import api
from cosmos_storage import CHECKPOINTS, OPERATIONS, RECOVERY_TTL, CosmosStore
import providers
import sessions
import spending
import storage
from tests.test_regressions import TOPIC, judge_reply, reply
from tests.test_api import LINEUP, note_reply

ENDPOINT = "https://localhost:18081"
# The loopback-only emulator does not validate the key. This value is synthetic.
EMULATOR_KEY = base64.b64encode(bytes(64)).decode()
CERT = ""


class CosmosIntegration(unittest.TestCase):
    def make_client(self):
        return CosmosClient(
            ENDPOINT, credential=EMULATOR_KEY, connection_verify=CERT,
            enable_endpoint_discovery=False, retry_total=0,
        )

    def setUp(self):
        send = requests.Session.send

        def only_emulator(session, request, **kwargs):
            target = urlsplit(request.url)
            if (target.scheme, target.hostname, target.port) != ("https", "localhost", 18081):
                raise AssertionError("Integration tests can only contact the local emulator.")
            # The Cosmos SDK disables verification for localhost by default.
            kwargs["verify"] = CERT
            return send(session, request, **kwargs)

        self.enterContext(patch.object(requests.Session, "send", only_emulator))
        self.enterContext(patch.dict(os.environ, {
            "DEBATE_STORAGE": "cosmos", "COSMOSDB_ENDPOINT": ENDPOINT,
            "OPENAI_API_KEY": "synthetic", "DEBATE_TRACE_METRICS": "false",
        }, clear=True))
        self.enterContext(patch.object(api, "load_dotenv"))
        self.enterContext(patch.object(sessions, "opened", side_effect=AssertionError("SQLite fallback")))
        self.enterContext(patch.object(spending, "_connect", side_effect=AssertionError("SQLite fallback")))

        self.database = "integration-" + secrets.token_hex(8)
        os.environ["COSMOSDB_DATABASE"] = self.database
        bootstrap = self.make_client()
        self.addCleanup(bootstrap.close)
        db = bootstrap.create_database(self.database)
        self.addCleanup(bootstrap.delete_database, self.database)
        db.create_container(OPERATIONS, partition_key=PartitionKey(path="/partition"), default_ttl=-1)
        db.create_container(CHECKPOINTS, partition_key=PartitionKey(path="/partition_key"), default_ttl=-1)
        self.production_connect = CosmosStore.connect
        self.connect = self.enterContext(patch.object(CosmosStore, "connect", side_effect=self.open_store))
        self.addCleanup(storage.close)

    def open_store(self, endpoint, database):
        self.assertEqual((endpoint, database), (ENDPOINT, self.database))

        def open_saver(*args, cosmos_client_kwargs, **kwargs):
            options = {**cosmos_client_kwargs, "connection_verify": CERT, "enable_endpoint_discovery": False}
            return CosmosDBSaverSync(*args, **kwargs, key=EMULATOR_KEY, cosmos_client_kwargs=options)

        with (
            patch("cosmos_storage.ManagedIdentityCredential"),
            patch("cosmos_storage.CosmosClient", side_effect=lambda *args, **kwargs: self.make_client()),
            patch("cosmos_storage.CosmosDBSaverSync", side_effect=open_saver),
        ):
            return self.production_connect(endpoint, database)

    def followup_store(self):
        store = self.open_store(ENDPOINT, self.database)
        self.addCleanup(store.close)
        return store

    def test_custom_recovers_latest_speech_and_never_resubmits_a_checkpoint(self):
        app = "debate"
        suffix = "local-test.azurecontainerapps.io"
        host = f"{app}.{suffix}"
        self.enterContext(patch.dict(os.environ, {
            "CONTAINER_APP_NAME": app, "CONTAINER_APP_ENV_DNS_SUFFIX": suffix,
        }))
        speaker = self.enterContext(patch.object(agents, "_get_debater_llm")).return_value
        speaker.invoke.side_effect = note_reply
        judge = self.enterContext(patch.object(agents, "_get_judge_llm")).return_value
        judge.invoke.side_effect = judge_reply
        keys = dict(code=secrets.token_urlsafe(32), owner=secrets.token_urlsafe(32))
        payload = dict(topic=TOPIC, lineup=LINEUP, **keys)
        headers = {
            "X-DebateMoi": "1", "Host": host, "Origin": f"https://{host}",
            "X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.1",
        }
        with TestClient(api.app, headers=headers) as browser:
            self.assertTrue(browser.get("/api/allowance").json()["custom_available"])
            with patch.object(spending, "DAY_LIMIT", spending.USD // 10):
                self.assertEqual(browser.post("/api/start", json=payload).status_code, 429)
                self.assertEqual(browser.get("/api/allowance").json()["remaining"], 3)
            speaker.invoke.assert_not_called()
            self.assertEqual(browser.post("/api/start", json=payload).status_code, 200)
            for revision in range(4):
                response = browser.post("/api/advance", json={**keys, "revision":revision})
                self.assertEqual(response.status_code, 200, response.text)
            paused = response.json()
            self.assertEqual((paused["revision"], paused["usage"]["requests"]), (4, 3))
            lease, = storage.cosmos()._read("leases")["runs"].values()
            expected = spending.upper_cost(providers.JUDGE, providers.MAX_INPUT, providers.JUDGE_LIMIT)
            expected += 2 * spending.upper_cost(providers.SPEAKER, providers.MAX_INPUT, providers.SPEAKER_LIMIT)
            self.assertEqual(lease["judge_hold"], expected)
        with TestClient(api.app, headers=headers) as browser:
            recovery = dict(code=keys["code"])
            self.assertEqual(browser.post("/api/read", json=recovery).json(), paused)
            self.assertEqual(browser.post("/api/advance", json={**keys, "revision":3}).json(), paused)
            self.assertEqual(speaker.invoke.call_count, 3)
            for revision in range(4, 12):
                response = browser.post("/api/advance", json={**keys, "revision":revision})
                self.assertEqual(response.status_code, 200, response.text)
            final = response.json()
            self.assertEqual((final["status"], len(final["turns"]), final["usage"]["requests"]), ("complete", 10, 11))
            self.assertEqual(storage.cosmos()._read("leases")["runs"], {})
        resumed = json.loads(speaker.invoke.call_args_list[3].args[0][1].content)
        self.assertEqual(resumed["latest"]["turn"], "pro-2")
        self.assertEqual(len(resumed["record"]["con"]), 1)
        self.assertEqual(speaker.invoke.call_count, 10)
        judge.invoke.assert_called_once()

    def test_api_recovers_across_restart_and_rejects_duplicate_step(self):
        code, owner = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        keys = dict(code=code, owner=owner)
        speaker = self.enterContext(patch.object(agents, "_get_debater_llm")).return_value
        speaker.invoke.side_effect = [reply(f"Argument {index}.") for index in range(6)]
        judge = self.enterContext(patch.object(agents, "_get_judge_llm")).return_value
        judge.invoke.side_effect = judge_reply
        headers = {"X-DebateMoi": "1"}
        with TestClient(api.app, headers=headers) as browser:
            self.assertEqual(browser.post("/api/start", json=dict(topic=TOPIC, **keys)).status_code, 200)
            self.assertEqual(browser.post("/api/advance", json=dict(revision=0, **keys)).status_code, 200)
            with ThreadPoolExecutor(max_workers=4) as workers:
                results = list(workers.map(
                    lambda _: browser.post("/api/advance", json=dict(revision=1, **keys)),
                    range(4),
                ))
            self.assertTrue(all(result.status_code == 200 for result in results),
                            [result.text for result in results])
            saved = browser.post("/api/read", json=dict(code=code)).json()
            self.assertEqual((saved["revision"], len(saved["turns"]), saved["usage"]["requests"]), (2, 1, 1))
            speaker.invoke.assert_called_once()
        with TestClient(api.app, headers=headers) as browser:
            self.assertEqual(browser.post("/api/read", json=dict(code=code)).json(), saved)
            self.assertEqual(browser.get("/api/allowance").json()["remaining"], 2)
            self.assertEqual(browser.post("/api/advance", json=dict(code=code, owner=code, revision=2)).status_code, 404)
            for revision in range(2, 8):
                response = browser.post("/api/advance", json=dict(revision=revision, **keys))
                self.assertEqual(response.status_code, 200, response.text)
            finished = response.json()
            self.assertEqual((finished["status"], len(finished["turns"]), finished["usage"]["requests"]),
                             ("complete", 6, 7))
            self.assertEqual(finished["scores"]["winner"], "Pro")
            backend = storage.cosmos()
            key = sessions.digest(code).hex()
            run = backend.read_run(key)
            deadline = run["started"] + RECOVERY_TTL
            self.assertEqual(finished["expires_at"], datetime.fromtimestamp(deadline, timezone.utc).isoformat())
            checkpoint_docs = list(backend.saver.container.query_items(
                query="SELECT * FROM c WHERE c.thread_id = @id",
                parameters=[{"name": "@id", "value": run["tid"]}],
                enable_cross_partition_query=True,
            ))
            self.assertTrue(any("checkpoint" in item for item in checkpoint_docs))
            self.assertTrue(any("channel" in item for item in checkpoint_docs))
            for item in [run, *checkpoint_docs]:
                self.assertAlmostEqual(item["_ts"] + item["ttl"], deadline, delta=2)
            pdf = browser.post("/api/export", json=dict(code=code, kind="brief"))
            self.assertTrue(pdf.content.startswith(b"%PDF-"), pdf.content[:200])
            self.assertNotIn("expires_at", sessions.read(code, export=True))

            # A recovery mapping written before expiry fields existed still opens.
            legacy_code = secrets.token_urlsafe(32)
            legacy_key = sessions.digest(legacy_code).hex()
            legacy = {k: v for k, v in run.items() if not k.startswith("_") and k not in ("ttl", "expires_at")}
            legacy["id"] = "run:" + legacy_key
            backend.container.create_item(legacy)
            with patch.object(sessions, "time", Mock(time=lambda: deadline)):
                for action, body in (
                    ("read", dict(code=code)), ("export", dict(code=code, kind="full")),
                    ("advance", dict(revision=8, **keys)), ("cancel", keys),
                ):
                    self.assertEqual(browser.post(f"/api/{action}", json=body).status_code, 404)
                old = browser.post("/api/read", json=dict(code=legacy_code)).json()
                self.assertEqual((old["status"], old["turns"]), ("complete", finished["turns"]))
                self.assertNotIn("expires_at", old)
        self.assertEqual(self.connect.call_count, 2)
        self.assertEqual(speaker.invoke.call_count, 6)
        judge.invoke.assert_called_once()

    def test_visitor_counter_and_run_admission_commit_together(self):
        primary, secondary = storage.cosmos(), self.followup_store()
        codes = [secrets.token_urlsafe(32) for _ in range(5)]
        owner = secrets.token_urlsafe(32)

        def admit(index):
            backend = primary if index % 2 == 0 else secondary
            key = sessions.digest(codes[index]).hex()
            return backend.admit(key, dict(tid=key, owner=sessions.digest(owner).hex(), started=time.time()), "visitor")

        with ThreadPoolExecutor(max_workers=5) as workers:
            outcomes = [admission.name for admission in workers.map(admit, range(5))]
        self.assertEqual(outcomes.count("ALLOWED"), 3)
        self.assertEqual(outcomes.count("LIMIT_REACHED"), 2)
        self.assertEqual(secondary.get_remaining("visitor"), 0)
        for index, outcome in enumerate(outcomes):
            key = sessions.digest(codes[index]).hex()
            self.assertEqual(secondary.read_run(key) is not None, outcome == "ALLOWED")
        self.assertEqual(admit(outcomes.index("ALLOWED")).name, "DUPLICATE")
        self.assertEqual(secondary.get_remaining("visitor"), 0)

    def test_atomic_budget_and_duplicate_calls_across_clients(self):
        stores = [storage.cosmos(), self.followup_store()]
        now = lambda: datetime(2027, 1, 11, tzinfo=timezone.utc)

        def launch(index):
            store = stores[index % 2]
            try:
                return store.reserve(now, "same-run", "pro", index // 2, 1,
                                     providers.SPEAKER, spending.DAY_LIMIT // 3, 0)
            except spending.BudgetBlocked:
                return None

        with ThreadPoolExecutor(max_workers=8) as workers:
            accepted = [call for call in workers.map(launch, range(8)) if call is not None]
        self.assertEqual(len(set(accepted)), 3)
        self.assertEqual(len(accepted), 3)
        calls = stores[1].attempts("same-run")
        self.assertEqual(len(calls), 3)
        self.assertEqual(sum(call["charged"] for call in calls), spending.DAY_LIMIT - 1)
        with self.assertRaisesRegex(spending.BudgetBlocked, "daily"):
            stores[1].reserve(now, "same-run", "pro", 10, 1, providers.SPEAKER, 2, 0)

    def test_week_month_and_settlement_follow_dispatch_date(self):
        store = storage.cosmos()
        now = datetime(2027, 1, 11, tzinfo=timezone.utc)

        def reserve(day, run, charge):
            return store.reserve(lambda: now + timedelta(days=day), run, "pro", 1, 1,
                                 providers.SPEAKER, charge, 0)

        first = reserve(0, "first", spending.DAY_LIMIT)
        reserve(1, "second", spending.DAY_LIMIT)
        with self.assertRaisesRegex(spending.BudgetBlocked, "weekly"):
            reserve(2, "edge", 1)
        store.settle(first, "ok", spending.DAY_LIMIT - 1, {})
        reserve(2, "edge", 1)
        reserve(7, "third", spending.DAY_LIMIT)
        reserve(8, "fourth", spending.DAY_LIMIT)
        with self.assertRaisesRegex(spending.BudgetBlocked, "monthly"):
            reserve(14, "next-week", 1)
        reserve(21, "next-month", spending.DAY_LIMIT)

    def test_ambiguous_reservation_stays_charged_and_blocks_dispatch(self):
        store = storage.cosmos()
        submit = store.container.execute_item_batch

        def lost_ack(*args, **kwargs):
            submit(*args, **kwargs)
            raise ServiceResponseError("Synthetic response loss after commit")

        speaker = Mock()
        args = (speaker, [], "timeout", "pro", 1, providers.SPEAKER)
        with patch.object(store.container, "execute_item_batch", side_effect=lost_ack):
            with self.assertRaises(storage.StorageUnavailable):
                providers.request(*args)
        speaker.invoke.assert_not_called()
        storage.close()
        with self.assertRaisesRegex(spending.BudgetBlocked, "already submitted"):
            providers.request(*args)
        speaker.invoke.assert_not_called()
        call, = spending.attempts("timeout")
        self.assertEqual(call["outcome"], "pending")
        self.assertGreater(call["charged"], 0)

    def test_judge_headroom_and_expired_slot_preserve_budget(self):
        store = storage.cosmos()
        now = datetime(2027, 1, 11, tzinfo=timezone.utc)
        unit = spending.DAY_LIMIT // 10
        store.reserve(lambda: now, "first", "pro", 1, 1, providers.SPEAKER, unit, 7 * unit)
        with self.assertRaisesRegex(spending.BudgetBlocked, "daily"):
            store.reserve(lambda: now, "second", "pro", 1, 1, providers.SPEAKER, 2 * unit + 1, 0)
        store.reserve(lambda: now, "second", "pro", 1, 1, providers.SPEAKER, 2 * unit, 0)
        with self.assertRaisesRegex(spending.BudgetBlocked, "busy"):
            store.reserve(lambda: now, "third", "pro", 1, 1, providers.SPEAKER, 1, 0)
        later = lambda: now + timedelta(minutes=6)
        with self.assertRaisesRegex(spending.BudgetBlocked, "daily"):
            store.reserve(later, "third", "pro", 1, 1, providers.SPEAKER, 7 * unit + 1, 0)
        store.reserve(later, "third", "pro", 1, 1, providers.SPEAKER, 7 * unit, 0)
        self.assertEqual(store.attempts("first")[0]["charged"], unit)

    def test_expired_working_step_is_read_only_after_restart(self):
        code, owner = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        sessions.start(TOPIC, code, owner, "visitor")
        sessions.advance(code, owner, 0)
        storage.cosmos().mutate_run(
            sessions.digest(code).hex(),
            lambda row: dict(status="working", updated=time.time() - 301),
        )
        storage.close()
        with patch.object(agents, "_get_debater_llm") as speaker:
            saved = sessions.read(code)
            self.assertEqual((saved["status"], saved["revision"]), ("interrupted", 1))
            sessions.advance(code, owner, 1)
            speaker.assert_not_called()

    def test_unavailable_storage_keeps_samples_available(self):
        self.connect.side_effect = ServiceResponseError("Synthetic storage outage")
        with TestClient(api.app, headers={"X-DebateMoi": "1"}) as browser:
            self.assertFalse(browser.get("/api/allowance").json()["available"])
            keys = dict(code=secrets.token_urlsafe(32), owner=secrets.token_urlsafe(32))
            self.assertEqual(browser.post("/api/start", json=dict(topic=TOPIC, **keys)).status_code, 503)
            self.assertEqual(browser.post("/api/export", json=dict(sample="bus", kind="brief")).status_code, 200)


if __name__ == "__main__":
    if len(sys.argv) < 2 or not Path(sys.argv[1]).is_file():
        raise SystemExit("Pass the local Cosmos emulator's TLS certificate as the first argument.")
    CERT = sys.argv.pop(1)
    unittest.main()
