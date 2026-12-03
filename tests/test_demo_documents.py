"""Плашка «ДЕМО»: пока реквизиты поставщика не заполнены, КП не выглядит настоящим.

Владелец 03.12: реквизитов компании нет, поэтому реальным клиентам КП не
отправляем, а демо-документ должен быть явно помечен — и в PDF, и в письме.
Проверяем оба состояния: заглушки из конфигурации и заполненные реквизиты.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import re
import unittest
from email import message_from_bytes
from unittest import mock

os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")
os.environ.setdefault("KPBOT_PDF_ENABLED", "false")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.web import app, mailer, pipeline, settings, store  # noqa: E402

REAL_COMPANY = {
    "company_name": "ООО «Настоящая»",
    "company_inn": "7712345678",
    "company_kpp": "771201001",
}


def csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    return match.group(1) if match else ""


def unquote_location(response) -> str:
    from urllib.parse import unquote

    return unquote(response.headers.get("location", ""))


def subject_of(message) -> str:
    """Тема письма как её увидит человек: кириллица в заголовке закодирована."""
    from email.header import decode_header, make_header

    return str(make_header(decode_header(str(message["Subject"]))))


class DemoDocumentsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": "test-pass"})
        pipeline.ensure_price_list()
        # Трогаем только реквизиты: остальные настройки (номер КП, ставка)
        # принадлежат другим тестам и общему прогону.
        self._company = {
            key: value
            for key, value in store.get_settings().items()
            if key.startswith("company_")
        }
        with store._connect() as conn, conn:
            conn.execute("DELETE FROM app_settings WHERE k LIKE 'company_%'")

    def tearDown(self) -> None:
        with store._connect() as conn, conn:
            conn.execute("DELETE FROM app_settings WHERE k LIKE 'company_%'")
            conn.executemany(
                "INSERT OR REPLACE INTO app_settings(k, v) VALUES (?, ?)",
                list(self._company.items()),
            )

    def _create(self) -> str:
        return pipeline.process_text(
            "уголок 50х50 — 10 шт", sender="client@example.ru", subject="Заявка"
        ).rfq_id

    def _artifact(self, rfq_id: str, kind: str) -> bytes:
        row = next(item for item in store.artifacts(rfq_id) if item["kind"] == kind)
        from pathlib import Path

        return Path(row["path"]).read_bytes()

    # ---------- заглушки: документы помечены ----------

    def test_kp_html_has_demo_plate(self) -> None:
        rfq_id = self._create()
        html = self._artifact(rfq_id, "kp_html").decode("utf-8")
        self.assertIn("ДЕМО-ДОКУМЕНТ", html)
        self.assertIn("не для отправки клиенту", html)

    def test_kp_docx_has_demo_plate(self) -> None:
        from docx import Document

        rfq_id = self._create()
        path = next(
            item["path"] for item in store.artifacts(rfq_id) if item["kind"] == "kp_docx"
        )
        text = "\n".join(paragraph.text for paragraph in Document(path).paragraphs)
        self.assertIn("ДЕМО", text)
        self.assertIn("реквизиты поставщика не заполнены", text)

    def test_card_warns_and_marks_demo(self) -> None:
        rfq_id = self._create()
        page = self.client.get(f"/ui/rfq/{rfq_id}").text
        self.assertIn("ДЕМО", page)
        self.assertIn("Реквизиты поставщика не заполнены", page)

    def test_approved_draft_is_marked_in_outbox(self) -> None:
        rfq_id = self._create()
        html = self.client.get(f"/ui/rfq/{rfq_id}").text
        response = self.client.post(
            f"/ui/rfq/{rfq_id}/approve", data={"csrf_token": csrf(html)}
        )
        self.assertEqual(response.status_code, 303, response.text)
        raw = self._artifact(rfq_id, "reply_eml")
        message = message_from_bytes(raw)
        self.assertIn("[ДЕМО]", subject_of(message))
        body = message.get_payload(decode=True).decode("utf-8", "replace")
        self.assertIn("ДЕМО", body)

    def test_sent_letter_is_marked_in_subject_and_body(self) -> None:
        rfq_id = self._create()
        html = self.client.get(f"/ui/rfq/{rfq_id}").text
        self.client.post(f"/ui/rfq/{rfq_id}/approve", data={"csrf_token": csrf(html)})
        html = self.client.get(f"/ui/rfq/{rfq_id}").text
        sent: list = []
        with mock.patch.object(mailer, "enabled", True), mock.patch.object(
            mailer, "host", "smtp.example.ru"
        ), mock.patch.object(mailer, "send", side_effect=lambda message, to: sent.append(message)):
            response = self.client.post(
                f"/ui/rfq/{rfq_id}/send",
                data={"csrf_token": csrf(html), "to": "client@example.ru", "body": "КП во вложении"},
            )
        self.assertEqual(response.status_code, 303, response.text)
        self.assertTrue(sent, "письмо не собиралось")
        self.assertIn("[ДЕМО]", subject_of(sent[0]))
        body = sent[0].get_body(preferencelist=("plain",)).get_content()
        self.assertIn("ДЕМО", body)

    # ---------- настоящие реквизиты: плашки нет ----------

    def test_real_company_has_no_demo_plate(self) -> None:
        store.set_settings(REAL_COMPANY)
        rfq_id = self._create()
        html = self._artifact(rfq_id, "kp_html").decode("utf-8")
        self.assertNotIn("ДЕМО", html)
        page = self.client.get(f"/ui/rfq/{rfq_id}").text
        self.assertNotIn("Реквизиты поставщика не заполнены", page)

        response = self.client.post(
            f"/ui/rfq/{rfq_id}/approve", data={"csrf_token": csrf(page)}
        )
        self.assertEqual(response.status_code, 303)
        message = message_from_bytes(self._artifact(rfq_id, "reply_eml"))
        self.assertNotIn("[ДЕМО]", subject_of(message))

    def test_partial_requisites_are_still_demo(self) -> None:
        """Заполнили название, но ИНН остался заглушкой — документ всё ещё демо."""
        store.set_settings({"company_name": "ООО «Настоящая»"})
        rfq_id = self._create()
        html = self._artifact(rfq_id, "kp_html").decode("utf-8")
        self.assertIn("ДЕМО-ДОКУМЕНТ", html)


if __name__ == "__main__":
    unittest.main()
