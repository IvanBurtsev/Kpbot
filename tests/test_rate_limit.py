"""Rate limit: логин, загрузка письма и API отвечают 429 при превышении.

Дрилл ТЗ §10 требует проверить не только «ключ не открывает чужое», но и то,
что перебор/шум упирается в лимит. Лимитер живёт в памяти процесса; тест
временно уменьшает окно и возвращает настройку обратно.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import re
import unittest

os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")
os.environ.setdefault("KPBOT_ENV", "dev")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.web import app, limiter, settings  # noqa: E402


class RateLimitTest(unittest.TestCase):
    def setUp(self) -> None:
        self._per_minute = limiter.per_minute
        limiter._hits.clear()

    def tearDown(self) -> None:
        limiter.per_minute = self._per_minute
        limiter._hits.clear()

    def test_login_is_limited(self) -> None:
        limiter.per_minute = 2
        client = TestClient(app, follow_redirects=False)
        codes = [
            client.post("/ui/login", data={"email": "nobody@example.ru", "password": "bad"}).status_code
            for _ in range(3)
        ]
        self.assertEqual(codes[:2], [401, 401], codes)
        self.assertEqual(codes[2], 429, codes)

    def test_api_is_limited_per_tenant(self) -> None:
        limiter.per_minute = 1
        client = TestClient(app, follow_redirects=False)
        headers = {"X-API-Key": settings.api_key}
        payload = {
            "sender": "limit@example.ru",
            "subject": "Лимит API",
            "text": "уголок 50х50 — 1 шт",
            "message_id": "rate-limit-1@example.ru",
        }
        first = client.post("/api/v1/rfqs", json=payload, headers=headers)
        second = client.post("/api/v1/rfqs", json=payload, headers=headers)
        self.assertIn(first.status_code, (200, 201), first.text)
        self.assertEqual(second.status_code, 429, second.text)

    def test_upload_is_limited(self) -> None:
        limiter.per_minute = 1
        client = TestClient(app, follow_redirects=False)
        client.post("/ui/login", data={"password": settings.ui_password})
        page = client.get("/ui")
        self.assertEqual(page.status_code, 200)
        match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
        self.assertIsNotNone(match, "на странице нет CSRF-токена")
        token = match.group(1)
        files = {"file": ("limit.txt", "уголок 50х50 — 1 шт".encode("utf-8"), "text/plain")}
        first = client.post("/ui/upload", data={"csrf_token": token}, files=files)
        second = client.post("/ui/upload", data={"csrf_token": token}, files=files)
        self.assertEqual(second.status_code, 429, second.text)
        self.assertIn(first.status_code, (303, 422), first.text)


if __name__ == "__main__":
    unittest.main()
