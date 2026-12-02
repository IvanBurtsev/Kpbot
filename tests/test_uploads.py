"""Загрузки: чужой формат и слишком большой файл не должны доходить до парсера.

Дефект: проверялось только расширение. «Прайс.xlsx», внутри которого exe или
архив, доходил до разбора и падал технической ошибкой; битый .csv тоже.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import io
import os
import re
import unittest

os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")
os.environ.setdefault("KPBOT_PDF_ENABLED", "false")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.uploads import check_upload  # noqa: E402
from kpbot.web import app, settings  # noqa: E402

LIMIT = settings.max_upload_bytes


def _csrf(client: TestClient, url: str) -> str:
    page = client.get(url).text
    match = re.search(r'name="csrf_token" value="([^"]+)"', page)
    return match.group(1) if match else ""


class CheckUploadTest(unittest.TestCase):
    def test_xlsx_requires_zip_container(self) -> None:
        kind, problem = check_upload(
            "price.xlsx", b"PK\x03\x04rest", allowed=("xlsx", "csv"), limit=LIMIT
        )
        self.assertEqual((kind, problem), ("xlsx", ""))
        kind, problem = check_upload(
            "price.xlsx", b"MZ\x90\x00", allowed=("xlsx", "csv"), limit=LIMIT
        )
        self.assertEqual(kind, "")
        self.assertIn("программу или PDF", problem)

    def test_csv_must_be_text(self) -> None:
        kind, problem = check_upload(
            "price.csv", "код;название;цена\n1;уголок;100\n".encode("utf-8"),
            allowed=("xlsx", "csv"), limit=LIMIT,
        )
        self.assertEqual((kind, problem), ("csv", ""))
        kind, problem = check_upload(
            "price.csv", b"\x00\x01\x02\x03", allowed=("xlsx", "csv"), limit=LIMIT
        )
        self.assertEqual(kind, "")
        self.assertIn("двоичные", problem)
        kind, problem = check_upload(
            "price.csv", b"PK\x03\x04", allowed=("xlsx", "csv"), limit=LIMIT
        )
        self.assertIn("архив", problem)

    def test_wrong_extension_is_refused(self) -> None:
        kind, problem = check_upload(
            "price.pdf", b"%PDF-1.7", allowed=("xlsx", "csv"), limit=LIMIT
        )
        self.assertEqual(kind, "")
        self.assertIn(".xlsx", problem)
        self.assertIn(".csv", problem)

    def test_too_big_is_refused(self) -> None:
        raw = b"PK\x03\x04" + b"0" * (LIMIT + 1)
        kind, problem = check_upload(
            "price.xlsx", raw, allowed=("xlsx", "csv"), limit=LIMIT
        )
        self.assertEqual(kind, "")
        self.assertIn("больше", problem)

    def test_empty_file_is_refused(self) -> None:
        kind, problem = check_upload("price.csv", b"", allowed=("xlsx", "csv"), limit=LIMIT)
        self.assertEqual(kind, "")
        self.assertIn("пустой", problem)

    def test_eml_must_be_text(self) -> None:
        kind, problem = check_upload(
            "letter.eml", b"From: a@b.ru\nSubject: test\n\n\xd1\x83\xd0\xb3\xd0\xbe\xd0\xbb\xd0\xbe\xd0\xba 3\n",
            allowed=("eml", "txt"), limit=LIMIT,
        )
        self.assertEqual((kind, problem), ("eml", ""))


class UploadRouteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": settings.ui_password})

    def test_exe_renamed_to_xlsx_is_refused(self) -> None:
        token = _csrf(self.client, "/ui/prices")
        response = self.client.post(
            "/ui/prices/upload",
            data={"csrf_token": token},
            files={"file": ("price.xlsx", io.BytesIO(b"MZ\x90\x00" + b"\x00" * 64), "application/vnd.ms-excel")},
        )
        self.assertEqual(response.status_code, 303)
        location = response.headers.get("location", "")
        self.assertIn("error=", location)

    def test_binary_eml_is_refused(self) -> None:
        token = _csrf(self.client, "/ui")
        response = self.client.post(
            "/ui/upload",
            data={"csrf_token": token},
            files={"file": ("letter.eml", io.BytesIO(b"\x00\x01binary"), "message/rfc822")},
        )
        self.assertEqual(response.status_code, 303)
        page = self.client.get(response.headers["location"])
        self.assertIn("двоичные", page.text)

    def test_upload_forms_have_pick_and_submit_buttons(self) -> None:
        """Кнопка отправки ждёт файл, а «Выбрать файл» открывает диалог."""
        prices = self.client.get("/ui/prices").text
        self.assertIn("data-file-open", prices)
        self.assertIn("data-file-submit", prices)
        self.assertIn("novalidate", prices)


class SetupMailCheckTest(unittest.TestCase):
    """Провал проверки почты не должен оставлять «Готово — все шаги пройдены»."""

    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": settings.ui_password})
        from kpbot.web import store

        self.store = store
        self.saved = store.get_settings()

    def tearDown(self) -> None:
        keys = (
            "mail_check_at",
            "mail_check_imap",
            "mail_check_imap_error",
            "mail_check_smtp",
            "mail_check_smtp_error",
        )
        self.store.set_settings({key: self.saved.get(key, "") for key in keys})

    def test_failed_imap_check_is_shown_on_page(self) -> None:
        self.store.set_settings(
            {
                "mail_check_at": "2026-12-01T15:00:00+03:00",
                "mail_check_imap": "fail",
                "mail_check_imap_error": "приём: ошибка входа в почту: Invalid login or password",
                "mail_check_smtp": "ok",
                "mail_check_smtp_error": "",
            }
        )
        page = self.client.get("/ui/setup").text
        self.assertIn("приём не работает", page)
        self.assertIn("Invalid login", page)
        self.assertNotIn("можно принимать заявки", page)

    def test_done_is_false_when_check_failed(self) -> None:
        from unittest import mock

        from kpbot import web

        ready = {
            "mail_ready": True,
            "imap_ready": True,
            "smtp_ready": True,
            "imap_user": "box@example.ru",
            "imap_host": "imap.example.ru",
            "imap_port": 993,
            "imap_folder": "INBOX",
            "imap_credential": "пароль приложения",
            "smtp_host": "smtp.example.ru",
            "smtp_port": 2525,
            "smtp_user": "box@example.ru",
            "smtp_from": "box@example.ru",
            "check_at": "2026-12-01T15:00:00+03:00",
            "check_imap": "fail",
            "check_imap_error": "приём: Invalid login or password",
            "check_smtp": "ok",
            "check_smtp_error": "",
        }
        with mock.patch.object(web, "mail_state", return_value=dict(ready)):
            state = web.setup_state()
        self.assertFalse(state["done"])
        self.assertTrue(state["check_failed"])


if __name__ == "__main__":
    unittest.main()
