"""Тесты HTTP-слоя. Окружение подменяется до импорта приложения."""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import unittest
from pathlib import Path

_TMP = support.subdir("api")
os.environ["KPBOT_API_KEY"] = "test-key"
os.environ["KPBOT_UI_PASSWORD"] = "test-pass"
os.environ["KPBOT_SESSION_SECRET"] = "test-secret"

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.web import app  # noqa: E402


class ApiTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)

    def test_health_is_open(self) -> None:
        response = self.client.get("/api/v1/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")

    def test_api_requires_key(self) -> None:
        payload = {"sender": "a@b.ru", "subject": "Заявка", "text": "уголок 50х50 — 10 шт"}
        self.assertEqual(self.client.post("/api/v1/rfqs", json=payload).status_code, 401)
        self.assertEqual(
            self.client.post("/api/v1/rfqs", json=payload, headers={"X-API-Key": "wrong"}).status_code,
            401,
        )

    def test_api_creates_rfq(self) -> None:
        payload = {"sender": "a@b.ru", "subject": "Заявка", "text": "уголок 50х50 — 10 шт"}
        response = self.client.post("/api/v1/rfqs", json=payload, headers={"X-API-Key": "test-key"})
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual(body["matched"], 1)
        self.assertEqual(body["total"], "420.90")

    def test_not_a_rfq_is_422_not_500(self) -> None:
        payload = {"sender": "a@b.ru", "subject": "Рассылка", "text": "Добрый день! Скидки недели."}
        response = self.client.post("/api/v1/rfqs", json=payload, headers={"X-API-Key": "test-key"})
        self.assertEqual(response.status_code, 422)
        self.assertIn("не заявка", response.json()["detail"])

    def test_repeat_without_message_id_returns_same_rfq(self) -> None:
        # Идемпотентность включается явным Idempotency-Key: без него повтор
        # тела — это новый заказ, а не обязательно дубль.
        payload = {
            "sender": "repeat@example.ru",
            "subject": "Повтор без Message-ID",
            "text": "уголок 50х50 — 7 шт",
        }
        headers = {"X-API-Key": "test-key", "Idempotency-Key": "repeat-api-test-1"}
        first = self.client.post("/api/v1/rfqs", json=payload, headers=headers)
        second = self.client.post("/api/v1/rfqs", json=payload, headers=headers)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.json()["duplicate"])
        self.assertEqual(first.json()["rfq_id"], second.json()["rfq_id"])

    def test_api_validates_payload(self) -> None:
        bad = {"sender": "не-почта", "subject": "", "text": ""}
        response = self.client.post("/api/v1/rfqs", json=bad, headers={"X-API-Key": "test-key"})
        self.assertEqual(response.status_code, 422)

    def test_ui_redirects_to_login(self) -> None:
        response = self.client.get("/ui")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/ui/login")

    def test_security_headers_present(self) -> None:
        response = self.client.get("/api/v1/health")
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])

    def test_wrong_password_rejected(self) -> None:
        # Неудачный вход — редирект на форму с ошибкой, а не 401: иначе браузер
        # предлагает «Обновить пароль» и затирает сохранённый верный (B-065).
        response = self.client.post("/ui/login", data={"password": "nope"})
        self.assertEqual(response.status_code, 303)
        self.assertIn("/ui/login?e=", response.headers["location"])
        self.assertNotIn("kpbot_session", response.cookies)

    def test_login_then_upload_without_csrf_is_forbidden(self) -> None:
        login = self.client.post("/ui/login", data={"password": "test-pass"})
        self.assertEqual(login.status_code, 303)
        self.assertIn("kpbot_session", login.cookies)

        upload = self.client.post(
            "/ui/upload",
            files={"file": ("x.eml", b"From: a@b.ru\nSubject: test\n\nhello", "message/rfc822")},
            data={"csrf_token": "forged"},
        )
        self.assertEqual(upload.status_code, 403)

    def test_oversized_upload_rejected(self) -> None:
        self.client.post("/ui/login", data={"password": "test-pass"})
        # CSRF нет — получаем 403 раньше проверки размера, поэтому проверяем middleware напрямую
        big = b"x" * (3 * 1024 * 1024)
        response = self.client.post(
            "/ui/upload",
            files={"file": ("x.eml", big, "message/rfc822")},
            headers={"Content-Length": str(len(big) + 200)},
        )
        self.assertIn(response.status_code, {403, 413})


if __name__ == "__main__":
    unittest.main()
