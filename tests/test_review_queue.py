"""Очередь «не разобралось»: построчный список и «запомнить» с первого раза.

Критерий P0.2: менеджер проходит очередь без программиста, а явное «запомнить»
влияет на следующий разбор — то же письмо приходит уже разобранным.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import re
import unittest

os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")
os.environ.setdefault("KPBOT_PDF_ENABLED", "false")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.web import app, pipeline, store  # noqa: E402


def _csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    return match.group(1) if match else ""


class ReviewQueueTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        response = self.client.post("/ui/login", data={"password": "test-pass"})
        self.assertEqual(response.status_code, 303)
        pipeline.ensure_price_list()

    def _create(self, text: str) -> str:
        return pipeline.process_text(
            text, sender="client@example.ru", subject="Заявка"
        ).rfq_id

    def test_unmatched_line_is_remembered_and_next_email_parses_itself(self) -> None:
        rfq_id = self._create("чудо-клей — 5 шт")
        rfq = store.get_rfq(rfq_id)
        self.assertIsNotNone(rfq)
        line = next((row for row in rfq["lines"] if row["status"] != "ok"), None)
        self.assertIsNotNone(line, "неизвестная строка должна попасть в очередь")
        self.assertIn(line["status"], ("ambiguous", "no_match", "invalid"))

        page = self.client.get("/ui/review")
        self.assertEqual(page.status_code, 200)
        self.assertIn("чудо-клей", page.text)
        self.assertIn("Запомнить", page.text)

        response = self.client.post(
            f"/ui/review/{rfq_id}/{line['idx']}/remember",
            data={
                "csrf_token": _csrf(page.text),
                "sku": "KR-001",
                "qty": "5",
                "status": "",
            },
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("/ui/review", response.headers.get("location", ""))

        updated = next(
            row for row in store.get_rfq(rfq_id)["lines"] if row["idx"] == line["idx"]
        )
        self.assertEqual(updated["status"], "ok")
        self.assertEqual(updated["matched_sku"], "KR-001")

        key = pipeline.learn_key(line["raw_text"])
        self.assertTrue(key)
        pairs = {pair["key"]: pair for pair in store.learned_pairs()}
        self.assertIn(key, pairs)
        self.assertTrue(pairs[key]["active"], "явное «запомнить» включает пару сразу")

        second_id = self._create("чудо-клей — 5 шт")
        second = store.get_rfq(second_id)["lines"][0]
        self.assertEqual(second["status"], "ok")
        self.assertEqual(second["matched_sku"], "KR-001")

    def test_remember_without_price_item_does_not_change_line(self) -> None:
        rfq_id = self._create("чудо-клей — 5 шт")
        line = next(
            row for row in store.get_rfq(rfq_id)["lines"] if row["status"] != "ok"
        )
        page = self.client.get("/ui/review")
        response = self.client.post(
            f"/ui/review/{rfq_id}/{line['idx']}/remember",
            data={
                "csrf_token": _csrf(page.text),
                "sku": "НЕТ-ТАКОГО-АРТИКУЛА",
                "qty": "5",
                "status": "",
            },
        )
        self.assertEqual(response.status_code, 303)
        unchanged = next(
            row for row in store.get_rfq(rfq_id)["lines"] if row["idx"] == line["idx"]
        )
        self.assertEqual(unchanged["status"], line["status"])
        self.assertNotEqual(unchanged["matched_sku"], "НЕТ-ТАКОГО-АРТИКУЛА")
