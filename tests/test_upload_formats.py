"""Загрузка письма файлом: кодировки, пустой файл, расширения.

Ручной путь — основной, пока IMAP не подключён, поэтому он проверяется
отдельно от разбора: файл приходит из формы, а не из почтового ящика.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import re
import unittest

os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")
os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_ENV", "dev")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.web import app  # noqa: E402

CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


class ManualUploadTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        response = self.client.post("/ui/login", data={"password": "test-pass"})
        self.assertEqual(response.status_code, 303)
        page = self.client.get("/ui")
        match = CSRF_RE.search(page.text)
        self.assertIsNotNone(match, "нет CSRF-токена на странице заявок")
        self.csrf = match.group(1)

    def upload(self, name: str, content: bytes):
        return self.client.post(
            "/ui/upload",
            data={"csrf_token": self.csrf},
            files={"file": (name, content, "text/plain")},
        )

    def test_txt_windows_1251_without_charset_is_read(self) -> None:
        # Старые выгрузки из 1С и Word часто приходят в cp1251 без charset.
        text = "Уголок 50х50 — 10 шт\nКабель ВВГнг 3х2,5 — 5 м\n"
        response = self.upload("Заявка.txt", text.encode("cp1251"))
        self.assertEqual(response.status_code, 303, response.text[:200])
        card = self.client.get(response.headers["location"])
        self.assertEqual(card.status_code, 200)
        self.assertIn("Расчёт", card.text)
        self.assertIn("Уголок", card.text)

    def test_txt_utf8_without_charset_is_read(self) -> None:
        text = "Труба ППР 25 — 3 м\n"
        response = self.upload("zayavka.txt", text.encode("utf-8"))
        self.assertEqual(response.status_code, 303, response.text[:200])
        card = self.client.get(response.headers["location"])
        self.assertIn("Расчёт", card.text)

    def test_zero_size_file_is_a_message_not_500(self) -> None:
        response = self.upload("empty.txt", b"")
        # B-071: отказ уходит редиректом на GET, текст — на странице.
        self.assertEqual(response.status_code, 303, response.text[:200])
        page = self.client.get(response.headers["location"])
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("Traceback", page.text)
        self.assertTrue(
            "файл" in page.text.lower() or "письм" in page.text.lower(),
            "нет понятного сообщения о пустом файле",
        )

    def test_wrong_extension_is_rejected_with_message(self) -> None:
        response = self.upload("scan.pdf", b"%PDF-1.7")
        self.assertEqual(response.status_code, 303)
        page = self.client.get(response.headers["location"])
        self.assertIn("только .eml и .txt", page.text)

    def test_file_without_positions_is_not_an_rfq(self) -> None:
        response = self.upload("hello.txt", "Здравствуйте! Пришлите, пожалуйста, прайс.".encode("utf-8"))
        self.assertEqual(response.status_code, 303)
        page = self.client.get(response.headers["location"])
        self.assertIn("не найдено ни одной позиции", page.text)


if __name__ == "__main__":
    unittest.main()
