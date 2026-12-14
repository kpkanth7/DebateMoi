import os
import secrets
from unittest.mock import patch

from fastapi.testclient import TestClient

import agents
import api
import sessions
from tests.test_regressions import OfflineTest, TOPIC, judge_reply, reply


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
        self.assertEqual(self.client.post("/api/start", json=payload, headers=headers).status_code, 200)
        headers["x-forwarded-for"] = "203.0.113.2, 198.51.100.5"
        self.assertEqual(self.client.get("/api/allowance", headers=headers).json()["remaining"], 2)
        headers["origin"] = "https://wrong.example"
        self.assertEqual(self.client.post("/api/read", json={"code": self.keys["code"]}, headers=headers).status_code, 403)
