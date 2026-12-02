"""Очередь отправки: письмо не теряется при сбое почты."""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import unittest
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote

_TMP = support.subdir("outbox")
os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.domain import LineStatus, RfqLine, ValidationError  # noqa: E402
from kpbot.web import app, pipeline, settings, store  # noqa: E402


def csrf(client: TestClient, url: str) -> str:
    page = client.get(url)
    marker = 'name="csrf_token" value="'
    start = page.text.index(marker) + len(marker)
    return page.text[start : page.text.index('"', start)]


class OutboxTest(unittest.TestCase):
    def test_enqueue_and_mark_sent(self) -> None:
        before = store.outbox_stats()["pending"]
        message_id = store.enqueue_message(
            rfq_id="a" * 32, to_addr="client@example.ru", subject="Re: Заявка", body="текст", error="нет связи"
        )
        self.assertGreater(message_id, 0)
        self.assertEqual(store.outbox_stats()["pending"], before + 1)

        pending = [item for item in store.pending_messages(100) if item["id"] == message_id]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["to_addr"], "client@example.ru")
        self.assertEqual(pending[0]["attempts"], 1)

        store.mark_sent(message_id)
        self.assertFalse([item for item in store.pending_messages(100) if item["id"] == message_id])
        self.assertEqual(store.outbox_stats()["pending"], before)

    def test_failed_attempt_increases_counter(self) -> None:
        message_id = store.enqueue_message(
            rfq_id="b" * 32, to_addr="x@y.ru", subject="s", body="b", error="таймаут"
        )
        store.mark_attempt_failed(message_id, "снова таймаут")
        item = [i for i in store.pending_messages(100) if i["id"] == message_id][0]
        self.assertEqual(item["attempts"], 2)
        self.assertIn("таймаут", item["last_error"])
        store.mark_sent(message_id)

    def test_after_five_attempts_message_is_cancelled(self) -> None:
        before = store.outbox_stats()["pending"]
        message_id = store.enqueue_message(
            rfq_id="c" * 32, to_addr="z@z.ru", subject="s", body="b"
        )
        for _ in range(3):
            store.mark_attempt_failed(message_id, "ошибка")
        self.assertTrue(
            [i for i in store.pending_messages(100) if i["id"] == message_id],
            "после трёх повторов письмо ещё в очереди",
        )
        store.mark_attempt_failed(message_id, "последняя ошибка")
        self.assertFalse([i for i in store.pending_messages(100) if i["id"] == message_id])
        with store._connect() as conn:
            row = conn.execute(
                "SELECT attempts, cancelled_at, last_error FROM outbox WHERE id = ?",
                (message_id,),
            ).fetchone()
        self.assertEqual(row["attempts"], 5)
        self.assertIsNotNone(row["cancelled_at"], "пятая попытка должна снимать письмо")
        self.assertIn("5 попыток", row["last_error"])
        self.assertEqual(store.outbox_stats()["pending"], before)

    def test_startup_retires_old_dead_letters(self) -> None:
        """База, где «зомби» уже накопились, чистится при следующем старте."""
        import uuid

        from kpbot import store as store_module
        from kpbot.store import Store

        db = support.subdir("outbox") / f"dead-{uuid.uuid4().hex[:8]}.sqlite3"
        first = Store(db)
        with first._connect() as conn, conn:
            conn.execute(
                "INSERT INTO outbox(rfq_id, to_addr, subject, body, attempts,"
                " last_error, created_at) VALUES (?, ?, ?, ?, 5, ?, ?)",
                (
                    "f" * 32,
                    "dead@example.ru",
                    "КП",
                    "текст",
                    "таймаут",
                    "2026-12-01T00:00:00+00:00",
                ),
            )
        store_module._INITIALIZED.discard(str(db.resolve()))
        fresh = Store(db)
        with fresh._connect() as conn:
            row = conn.execute(
                "SELECT cancelled_at, last_error FROM outbox WHERE rfq_id = ?",
                ("f" * 32,),
            ).fetchone()
        self.assertIsNotNone(row["cancelled_at"])
        self.assertIn("снято", row["last_error"])
        self.assertEqual(fresh.outbox_stats()["pending"], 0)


class OutboxDedupeTest(unittest.TestCase):
    """Очередь: одно письмо на заявку и снятие с отправки."""

    def setUp(self) -> None:
        self.rfq_id = "d" * 32

    def tearDown(self) -> None:
        for item in store.pending_messages(100):
            if item["rfq_id"] == self.rfq_id:
                store.cancel_message(item["id"], "уборка теста")

    def test_repeat_enqueue_updates_one_letter(self) -> None:
        """Три нажатия «Отправить» при сбое — одно письмо, а не три копии."""
        first = store.enqueue_message(
            rfq_id=self.rfq_id, to_addr="old@example.ru", subject="КП", body="первый", error="нет связи"
        )
        for attempt in range(2):
            again = store.enqueue_message(
                rfq_id=self.rfq_id,
                to_addr="new@example.ru",
                subject="КП во вложении",
                body=f"попытка {attempt}",
                error="снова нет связи",
            )
            self.assertEqual(again, first, "повтор создал новую строку очереди")
        pending = [item for item in store.pending_messages(100) if item["rfq_id"] == self.rfq_id]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["to_addr"], "new@example.ru")
        self.assertEqual(pending[0]["body"], "попытка 1")
        self.assertEqual(pending[0]["attempts"], 1, "ручная попытка должна давать новый шанс")

    def test_cancelled_letter_leaves_queue(self) -> None:
        message_id = store.enqueue_message(
            rfq_id=self.rfq_id, to_addr="a@b.ru", subject="КП", body="текст"
        )
        before = store.outbox_stats()
        store.cancel_message(message_id, "заявка отклонена")
        self.assertFalse(
            [item for item in store.pending_messages(100) if item["id"] == message_id]
        )
        after = store.outbox_stats()
        self.assertEqual(after["pending"], before["pending"] - 1)
        self.assertEqual(after["cancelled"], before["cancelled"] + 1)

    def test_copies_from_old_version_are_cancelled_on_start(self) -> None:
        """В боевой базе могли остаться копии письма: при старте остаётся одна."""
        import uuid

        from kpbot import store as store_module
        from kpbot.store import Store

        db = support.subdir("outbox") / f"dup-{uuid.uuid4().hex[:8]}.sqlite3"
        first = Store(db)
        with first._connect() as conn, conn:
            for _ in range(3):
                conn.execute(
                    "INSERT INTO outbox(rfq_id, to_addr, subject, body, attempts, last_error,"
                    " created_at) VALUES (?, ?, ?, ?, 1, '', '2026-11-29T00:00:00+00:00')",
                    ("e" * 32, "a@b.ru", "КП", "текст"),
                )
        store_module._INITIALIZED.discard(str(db.resolve()))
        fresh = Store(db)
        pending = [item for item in fresh.pending_messages(100) if item["rfq_id"] == "e" * 32]
        self.assertEqual(len(pending), 1, "старые копии письма остались в очереди")
        self.assertEqual(fresh.outbox_stats()["cancelled"], 2)


class _FakeMailer:
    """Почта, которая только записывает, кому бы ушло письмо."""

    from_addr = "robot@example.ru"

    def __init__(self) -> None:
        self.sent: list[str] = []

    def send(self, message, *, to: str) -> None:
        self.sent.append(to)


class _RetryRulesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.mailer = _FakeMailer()
        self.rfq = pipeline.process_text(
            "уголок 50х50 — 10 шт", sender="retry@example.ru", subject="Повтор"
        )
        self.rfq_id = self.rfq.rfq_id
        self.to_addr = f"{self.rfq_id[:8]}@example.ru"
        # Очередь общая на прогон: строки других тестов не должны попадать в счёт.
        for item in store.pending_messages(100):
            store.cancel_message(item["id"], "очередь другого теста")

    def tearDown(self) -> None:
        store.cancel_pending_messages(self.rfq_id, "уборка теста")

    def _retry(self):
        from kpbot.cli import _retry_one

        return _retry_one(store, self.mailer, 50)

    def test_sends_approved_request_with_attachments(self) -> None:
        """Одобренная заявка с собранным DOCX уходит при повторе."""
        pipeline.approve(self.rfq_id, actor="test")
        store.enqueue_message(rfq_id=self.rfq_id, to_addr=self.to_addr, subject="КП", body="текст")
        sent, failed, cancelled = self._retry()
        self.assertEqual((sent, failed, cancelled), (1, 0, 0), "письмо не ушло")
        self.assertEqual(self.mailer.sent, [self.to_addr])
        self.assertEqual(store.get_rfq(self.rfq_id)["status"], "sent")

    def test_rejected_request_is_not_sent(self) -> None:
        """Строка осталась в очереди, а заявку отклонили — письмо снимается."""
        pipeline.approve(self.rfq_id, actor="test")
        pipeline.reject(self.rfq_id, actor="test", reason="клиент отказался")
        store.enqueue_message(rfq_id=self.rfq_id, to_addr=self.to_addr, subject="КП", body="текст")
        sent, failed, cancelled = self._retry()
        self.assertEqual(sent, 0)
        self.assertEqual(cancelled, 1)
        self.assertEqual(self.mailer.sent, [])
        self.assertEqual(
            [item for item in store.pending_messages(100) if item["rfq_id"] == self.rfq_id], []
        )

    def test_letter_without_attachments_is_not_sent(self) -> None:
        """КП не собралось — письмо «во вложении» без вложения не уходит."""
        pipeline.approve(self.rfq_id, actor="test")
        store.enqueue_message(rfq_id=self.rfq_id, to_addr=self.to_addr, subject="КП", body="текст")
        out_dir = settings.out_dir
        for path in out_dir.glob(f"{self.rfq_id}.*"):
            path.unlink()
        sent, failed, cancelled = self._retry()
        self.assertEqual(sent, 0)
        self.assertEqual(cancelled, 1)
        self.assertEqual(self.mailer.sent, [])

    def test_edit_cancels_queued_letter(self) -> None:
        """Правка строк после сбоя делает письмо в очереди неактуальным."""
        pipeline.approve(self.rfq_id, actor="test")
        store.enqueue_message(rfq_id=self.rfq_id, to_addr=self.to_addr, subject="КП", body="старый текст")
        rfq = store.get_rfq(self.rfq_id)
        lines = [
            RfqLine(
                idx=row["idx"], raw_text=row["raw_text"],
                qty=Decimal(row["qty"]) if row["qty"] else None,
                unit=row["unit"], matched_sku=row["matched_sku"],
                matched_name=row["matched_name"], match_score=float(row["score"] or 0),
                status=LineStatus(row["status"]), note=row["note"],
            )
            for row in rfq["lines"]
        ]
        pipeline.apply_edits(self.rfq_id, lines, actor="test", note="правка после сбоя")
        self.assertEqual(
            [item for item in store.pending_messages(100) if item["rfq_id"] == self.rfq_id], []
        )
        self.assertGreater(store.outbox_stats()["cancelled"], 0)


class ApproveOnceTest(unittest.TestCase):
    """Одновременные одобрения: одна запись в журнале и один черновик."""

    def test_parallel_approve_has_one_effect(self) -> None:
        import threading

        rfq = pipeline.process_text(
            "уголок 50х50 — 10 шт", sender="race-approve@example.ru", subject="Одобрение"
        )
        results: list[str] = []
        errors: list[BaseException] = []
        start = threading.Barrier(4)

        def run() -> None:
            start.wait(timeout=10)
            try:
                pipeline.approve(rfq.rfq_id, actor="test")
                results.append("ok")
            except ValidationError as exc:
                results.append(str(exc))
            except BaseException as exc:  # noqa: BLE001 - тест должен показать любую ошибку
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(errors, [], f"гонка дала исключение: {errors}")
        self.assertEqual(results.count("ok"), 1, f"одобрений прошло: {results}")
        decisions = [row["action"] for row in store.decisions(rfq.rfq_id)]
        self.assertEqual(decisions.count("approved"), 1, decisions)
        drafts = [a for a in store.artifacts(rfq.rfq_id) if a["kind"] == "reply_eml"]
        self.assertEqual(len(drafts), 1, f"черновиков: {len(drafts)}")


class SendFailureTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": settings.ui_password})
        self.rfq = pipeline.process_text("уголок 50х50 — 10 шт", sender="client@example.ru", subject="Заявка")
        # отправка разрешена только после одобрения (см. README)
        pipeline.approve(self.rfq.rfq_id, actor="test")

    def test_send_without_approval_is_refused(self) -> None:
        rfq = pipeline.process_text(
            "уголок 50х50 — 10 шт", sender="second@example.ru", subject="Заявка"
        )
        token = csrf(self.client, f"/ui/rfq/{rfq.rfq_id}")
        response = self.client.post(
            f"/ui/rfq/{rfq.rfq_id}/send",
            data={"csrf_token": token, "to": "client@example.ru", "body": "КП"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("одобрите", unquote(response.headers["location"]).lower())
        self.assertEqual(store.get_rfq(rfq.rfq_id)["status"], "draft_ready")

    def test_failed_send_lands_in_outbox(self) -> None:
        original_enabled = settings.smtp_enabled
        settings.smtp_enabled = False
        pending_before = store.outbox_stats()["pending"]
        try:
            token = csrf(self.client, f"/ui/rfq/{self.rfq.rfq_id}")
            response = self.client.post(
                f"/ui/rfq/{self.rfq.rfq_id}/send",
                data={"csrf_token": token, "to": "client@example.ru", "body": "КП во вложении"},
            )
        finally:
            settings.smtp_enabled = original_enabled
        self.assertEqual(response.status_code, 303)
        self.assertIn("очеред", unquote(response.headers["location"]).lower())
        self.assertGreater(store.outbox_stats()["pending"], pending_before)

    def test_repeat_click_keeps_one_queued_letter(self) -> None:
        """Двойной клик при недоступной почте — одно письмо в очереди."""
        original_enabled = settings.smtp_enabled
        settings.smtp_enabled = False
        try:
            token = csrf(self.client, f"/ui/rfq/{self.rfq.rfq_id}")
            for _ in range(3):
                response = self.client.post(
                    f"/ui/rfq/{self.rfq.rfq_id}/send",
                    data={"csrf_token": token, "to": "client@example.ru", "body": "КП во вложении"},
                )
                self.assertEqual(response.status_code, 303)
        finally:
            settings.smtp_enabled = original_enabled
        queued = [item for item in store.pending_messages(100) if item["rfq_id"] == self.rfq.rfq_id]
        self.assertEqual(len(queued), 1, "клиент получил бы несколько одинаковых писем")

    def test_double_send_after_success_is_refused(self) -> None:
        """Успешная отправка только что — повтор не отправляет второе письмо."""
        store.log(self.rfq.rfq_id, "sent", "test", "кому client@example.ru, вложений 1")
        token = csrf(self.client, f"/ui/rfq/{self.rfq.rfq_id}")
        response = self.client.post(
            f"/ui/rfq/{self.rfq.rfq_id}/send",
            data={"csrf_token": token, "to": "client@example.ru", "body": "КП"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("только что отправлено", unquote(response.headers["location"]))


if __name__ == "__main__":
    unittest.main()
