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


class ReviewGuardsTest(unittest.TestCase):
    """Отказы очереди: красные, с причиной, без ложного «сохранено».

    Дефекты, найденные аудитом 05.12: любая ошибка «Запомнить» рисовалась
    зелёной плашкой успеха; «Запомнить» из старой вкладки било в другую строку
    и воскрешало отклонённую заявку; единица измерения заменялась молча; больше
    200 строк очереди было недостижимо, а подпись «из M» считала все статусы.
    """

    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": "test-pass"})
        pipeline.ensure_price_list()

    def _create(self, text: str) -> str:
        return pipeline.process_text(
            text, sender="client@example.ru", subject="Заявка"
        ).rfq_id

    def _queue(self, url: str = "/ui/review") -> str:
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        return page.text

    def _remember(self, rfq_id: str, idx: int, page: str, **data):
        payload = {
            "csrf_token": _csrf(page),
            "status": "",
            "sku": "KR-001",
            "qty": "5",
            **data,
        }
        return self.client.post(
            f"/ui/review/{rfq_id}/{idx}/remember", data=payload
        )

    def _message(self, response) -> tuple[str, str]:
        location = response.headers.get("location", "")
        page = self.client.get(location).text
        match = re.search(r'<p class="(ok|error)">([^<]*)</p>', page)
        return (match.group(1), match.group(2).strip()) if match else ("", "")

    def _first_queued(self, rfq_id: str) -> dict:
        return next(
            row for row in store.get_rfq(rfq_id)["lines"] if row["status"] != "ok"
        )

    def test_errors_are_red_not_green(self) -> None:
        rfq_id = self._create("алый-клей — 5 шт")
        line = self._first_queued(rfq_id)
        page = self._queue()
        response = self._remember(rfq_id, line["idx"], page, sku="", qty="5")
        kind, message = self._message(response)
        self.assertEqual(kind, "error", message)
        self.assertIn("позици", message)

    def test_unknown_filter_is_explained_not_silently_dropped(self) -> None:
        page = self._queue("/ui/review?status=zzz")
        self.assertIn("неизвестный фильтр", page)
        self.assertIn("Проверка разбора", page)

    def test_queue_paginates_past_two_hundred(self) -> None:
        from kpbot.domain import LineStatus, RfqLine

        rfq_id = self._create("уголок 50х50 — 1 шт")
        rows = [
            RfqLine(
                idx=index,
                raw_text=f"позиция {index} — 1 шт",
                qty=None,
                unit="шт",
                matched_sku=None,
                match_score=0.0,
                matched_name="",
                status=LineStatus.NO_MATCH,
                note="не найдено",
            )
            for index in range(1, 206)
        ]
        try:
            store.replace_lines(rfq_id, rows)
            first = self._queue()
            self.assertIn("позиция 50 — 1 шт", first)
            self.assertNotIn("позиция 51 — 1 шт", first)
            self.assertGreaterEqual(len(re.findall(r'/remember"', first)), 50)
            self.assertRegex(first, r"Показаны 1–50 из \d+")
            self.assertIn("старее", first)
            second = self._queue("/ui/review?offset=50")
            self.assertIn("позиция 51 — 1 шт", second)
            self.assertIn("позиция 100 — 1 шт", second)
            self.assertNotIn("позиция 101 — 1 шт", second)
            self.assertRegex(second, r"Показаны 51–100 из \d+")
            self.assertIn("новее", second)
            last = self._queue("/ui/review?offset=200")
            self.assertIn("позиция 201 — 1 шт", last)
            self.assertIn("позиция 205 — 1 шт", last)
            # Страница за концом очереди показывает последнюю, а не пустоту.
            beyond = self._queue("/ui/review?offset=1000")
            self.assertIn("позиция 201 — 1 шт", beyond)
        finally:
            store.delete_rfq(rfq_id)

    def test_unit_mismatch_is_refused(self) -> None:
        rfq_id = self._create("синий-уголок — 5 м")
        with store._connect() as conn, conn:
            conn.execute(
                "UPDATE rfq_lines SET status='ambiguous', unit='м', qty='5' WHERE rfq_id=?",
                (rfq_id,),
            )
        page = self._queue()
        response = self._remember(rfq_id, 1, page, sku="KR-001", qty="5")
        kind, message = self._message(response)
        self.assertEqual(kind, "error", message)
        self.assertIn("единица", message.lower())
        line = next(row for row in store.get_rfq(rfq_id)["lines"] if row["idx"] == 1)
        self.assertEqual(line["unit"], "м")
        self.assertNotEqual(line["status"], "ok")

    def test_rejected_request_is_not_resurrected(self) -> None:
        rfq_id = self._create("серый-клей — 5 шт")
        line = self._first_queued(rfq_id)
        store.set_status(rfq_id, "rejected")
        page = self._queue()
        response = self._remember(
            rfq_id, line["idx"], page, qty="5", raw_text=line["raw_text"]
        )
        kind, message = self._message(response)
        self.assertEqual(kind, "error", message)
        self.assertEqual(store.get_rfq(rfq_id)["status"], "rejected")

    def test_sent_request_is_refused_with_reason(self) -> None:
        rfq_id = self._create("белый-клей — 5 шт")
        line = self._first_queued(rfq_id)
        store.set_status(rfq_id, "sent", force=True)
        page = self._queue()
        response = self._remember(
            rfq_id, line["idx"], page, qty="5", raw_text=line["raw_text"]
        )
        kind, message = self._message(response)
        self.assertEqual(kind, "error", message)
        self.assertIn("отправлена", message)

    def test_already_resolved_line_is_not_relearned(self) -> None:
        rfq_id = self._create("уголок 50х50 — 5 шт")
        line = store.get_rfq(rfq_id)["lines"][0]
        self.assertEqual(line["status"], "ok")
        page = self._queue()
        response = self._remember(
            rfq_id, line["idx"], page, qty="5", raw_text=line["raw_text"]
        )
        kind, message = self._message(response)
        self.assertEqual(kind, "error", message)
        self.assertIn("уже разобрана", message)

    def test_stale_page_does_not_hit_another_line(self) -> None:
        rfq_id = self._create("зелёный-клей — 5 шт")
        line = self._first_queued(rfq_id)
        page = self._queue()
        with store._connect() as conn, conn:
            conn.execute(
                "UPDATE rfq_lines SET raw_text='совсем другая строка — 3 шт' WHERE rfq_id=? AND idx=?",
                (rfq_id, line["idx"]),
            )
        response = self._remember(
            rfq_id, line["idx"], page, qty="3", raw_text=line["raw_text"]
        )
        kind, message = self._message(response)
        self.assertEqual(kind, "error", message)
        self.assertIn("устарел", message)
        after = next(row for row in store.get_rfq(rfq_id)["lines"] if row["idx"] == line["idx"])
        self.assertNotEqual(after["status"], "ok")

    def test_editing_approved_request_says_it_returns_to_work(self) -> None:
        rfq_id = self._create("уголок 50х50 — 2 шт\nдиво-герметик — 4 шт")
        page = self.client.get(f"/ui/rfq/{rfq_id}").text
        response = self.client.post(
            f"/ui/rfq/{rfq_id}/approve", data={"csrf_token": _csrf(page)}
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(store.get_rfq(rfq_id)["status"], "approved")
        line = self._first_queued(rfq_id)
        ok_sku = next(
            row["matched_sku"]
            for row in store.get_rfq(rfq_id)["lines"]
            if row["status"] == "ok"
        )
        other = next(
            item
            for item in store.price_items()
            if item.sku != ok_sku and item.unit == line["unit"]
        )
        queue = self._queue()
        response = self._remember(
            rfq_id, line["idx"], queue, sku=other.sku, qty="4", raw_text=line["raw_text"]
        )
        kind, message = self._message(response)
        self.assertEqual(kind, "ok", message)
        self.assertIn("в работу", message)
        self.assertNotEqual(store.get_rfq(rfq_id)["status"], "approved")

    def test_learned_match_without_qty_stays_in_queue(self) -> None:
        from kpbot.domain import LineStatus, RfqLine

        key = pipeline.learn_key("невидаль-порошок — 5 шт")
        self.assertTrue(key)
        store.learn_match(key, "KR-001", activate=True)
        line = RfqLine(
            idx=1,
            raw_text="невидаль-порошок — 5 шт",
            qty=None,
            unit="шт",
            matched_sku=None,
            match_score=0.0,
            matched_name="",
            status=LineStatus.INVALID,
            note="нет количества",
        )
        result = pipeline._apply_learned([line], pipeline.price_index())
        self.assertIsNot(result[0].status, LineStatus.OK, "правило не должно прятать строку без количества")
        self.assertIn("количества", result[0].note)
