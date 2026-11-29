"""Контракт API: JSON на успех и на ошибку, идемпотентность, чтение и одобрение."""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import unittest
import uuid

os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")
os.environ.setdefault("KPBOT_ENV", "dev")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.web import app, settings  # noqa: E402

KEY = {"X-API-Key": settings.api_key}


def payload(message_id: str) -> dict:
    return {
        "sender": "api-client@example.ru",
        "subject": "Заявка из API",
        "text": "уголок 50х50 — 10 шт",
        "message_id": message_id,
    }


class ApiContractTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.message_id = f"contract-{uuid.uuid4().hex[:10]}@example.ru"

    def test_full_lifecycle_and_idempotency(self) -> None:
        first = self.client.post("/api/v1/rfqs", json=payload(self.message_id), headers=KEY)
        self.assertEqual(first.status_code, 201, first.text)
        body = first.json()
        self.assertEqual(body["duplicate"], False)
        self.assertEqual(body["matched"], 1)
        rfq_id = body["rfq_id"]

        # Повтор с тем же Message-ID не создаёт вторую заявку.
        again = self.client.post("/api/v1/rfqs", json=payload(self.message_id), headers=KEY)
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()["rfq_id"], rfq_id)
        self.assertTrue(again.json()["duplicate"])

        read = self.client.get(f"/api/v1/rfqs/{rfq_id}", headers=KEY)
        self.assertEqual(read.status_code, 200, read.text)
        self.assertEqual(read.json()["rfq"]["id"], rfq_id)
        self.assertIn("total", read.json()["quote"])

        approved = self.client.post(f"/api/v1/rfqs/{rfq_id}/approve", headers=KEY)
        self.assertEqual(approved.status_code, 200, approved.text)
        self.assertEqual(approved.json()["status"], "approved")
        repeated = self.client.post(f"/api/v1/rfqs/{rfq_id}/approve", headers=KEY)
        self.assertIn(repeated.status_code, (200, 409), repeated.text)
        self.assertTrue(repeated.headers["content-type"].startswith("application/json"))

    def test_unknown_rfq_is_json_404(self) -> None:
        response = self.client.get(f"/api/v1/rfqs/{'0' * 32}", headers=KEY)
        self.assertEqual(response.status_code, 404)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        self.assertIn("не найдена", response.json()["detail"])
        self.assertNotIn("Traceback", response.text)

    def test_bad_payload_is_json_422_without_stack(self) -> None:
        response = self.client.post(
            "/api/v1/rfqs",
            json={"sender": "не-почта", "subject": "", "text": "", "лишнее": 1},
            headers=KEY,
        )
        self.assertEqual(response.status_code, 422)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        body = response.json()
        self.assertIn("detail", body)
        self.assertNotIn("Traceback", response.text)

    def test_cookie_session_is_not_api_auth(self) -> None:
        self.client.post("/ui/login", data={"password": settings.ui_password})
        response = self.client.get("/api/v1/stats")
        self.assertEqual(response.status_code, 401)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))

    def test_stats_contract(self) -> None:
        response = self.client.get("/api/v1/stats", headers=KEY)
        self.assertEqual(response.status_code, 200)
        for key in ("rfqs", "quotes", "price_items", "decisions"):
            self.assertIn(key, response.json(), key)

    def test_unknown_tenant_is_rejected(self) -> None:
        response = self.client.get(
            "/api/v1/stats", headers={**KEY, "X-Tenant": "no-such-tenant"}
        )
        self.assertEqual(response.status_code, 401)
        self.assertIn("detail", response.json())
        response = self.client.post(
            "/api/v1/rfqs", json=payload(self.message_id), headers={**KEY, "X-Tenant": "no-such"}
        )
        self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()
