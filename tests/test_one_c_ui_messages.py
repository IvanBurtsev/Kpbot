"""Кнопки 1С в прайсе: выключенная и недоступная база говорят человеку что делать."""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import re
import unittest

os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")
os.environ.setdefault("KPBOT_ENV", "dev")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.web import app, settings  # noqa: E402

CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


class OneCButtonsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": settings.ui_password})
        page = self.client.get("/ui/prices")
        match = CSRF_RE.search(page.text)
        self.assertIsNotNone(match, "на странице прайса нет CSRF-токена")
        self.csrf = match.group(1)
        self.old_url = settings.one_c_base_url

    def tearDown(self) -> None:
        settings.one_c_base_url = self.old_url

    def test_disabled_base_url_is_explained(self) -> None:
        settings.one_c_base_url = ""
        for action in ("/ui/prices/from-1c", "/ui/prices/stock-1c"):
            with self.subTest(action=action):
                response = self.client.post(action, data={"csrf_token": self.csrf})
                self.assertEqual(response.status_code, 303, action)
                page = self.client.get(response.headers["location"])
                self.assertEqual(page.status_code, 200)
                self.assertIn("1С не настроена", page.text)
                self.assertIn("KPBOT_ONE_C", page.text)

    def test_unreachable_base_url_is_explained(self) -> None:
        settings.one_c_base_url = "http://127.0.0.1:9/odata"
        for action in ("/ui/prices/from-1c", "/ui/prices/stock-1c"):
            with self.subTest(action=action):
                response = self.client.post(action, data={"csrf_token": self.csrf})
                self.assertEqual(response.status_code, 303, action)
                page = self.client.get(response.headers["location"])
                self.assertEqual(page.status_code, 200)
                self.assertIn("1С недоступна", page.text)
                self.assertIn("KPBOT_ONE_C_BASE_URL", page.text)
                self.assertNotIn("WinError", page.text)
                self.assertNotIn("Traceback", page.text)
                self.assertNotIn("Внутренняя ошибка", page.text)


if __name__ == "__main__":
    unittest.main()
