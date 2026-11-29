"""Повторы: обрывки строк от модели и повторно пришедшее письмо.

Гонка по Message-ID проверяется отдельно: два одновременных запроса успевают
увидеть «письма ещё нет» и оба идут на запись. UNIQUE INDEX не даёт создать
дубль, но второй запрос раньше получал 500 «внутренняя ошибка» вместо карточки.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import shutil
import sqlite3
import threading
import unittest
import uuid
from unittest.mock import patch

from kpbot.config import BASE_DIR, Settings
from kpbot.pipeline import Pipeline
from kpbot.store import Store

TMP = support.subdir("dedupe")


def _eml(tag: str) -> bytes:
    """Минимальное письмо-заявка с уникальным Message-ID."""
    message_id = f"<dedupe-{uuid.uuid4().hex}@example.ru>"
    body = "Уголок монтажный 50х50 мм стальной — 10 шт"
    return (
        f"From: Клиент <client@example.ru>\r\n"
        f"Subject: Заявка {tag}\r\n"
        f"Message-ID: {message_id}\r\n"
        f"Date: Fri, 20 Nov 2026 16:30:00 +0000\r\n"
        f"Content-Type: text/plain; charset=utf-8\r\n"
        f"\r\n{body}\r\n"
    ).encode("utf-8")



class DedupeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        shutil.rmtree(TMP, ignore_errors=True)
        TMP.mkdir(parents=True)
        cls.settings = Settings(
            data_dir=TMP,
            api_key="test-key",
            ui_password="test-pass",
            session_secret="test-secret",
            pdf_enabled=False,
            llm_enabled=False,
        )
        cls.store = Store(cls.settings.db_path)
        cls.pipeline = Pipeline(cls.store, cls.settings)
        cls.pipeline.ensure_price_list()

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(TMP, ignore_errors=True)

    def test_fragment_of_matched_line_is_dropped(self) -> None:
        """Обрывок без артикула удаляется только при том же количестве."""
        from decimal import Decimal

        from kpbot.domain import LineStatus, RfqLine

        full = RfqLine(idx=1, raw_text="Шпаклевка финишная 25 кг", qty=Decimal("10"), unit="меш",
                        matched_sku="MT-007", status=LineStatus.OK)
        same_qty = RfqLine(idx=2, raw_text="Шпаклевка финишная", qty=Decimal("10"), unit="меш",
                           status=LineStatus.NO_MATCH)
        other_qty = RfqLine(idx=3, raw_text="Шпаклевка финишная", qty=Decimal("5"), unit="меш",
                            status=LineStatus.NO_MATCH)
        result = self.pipeline._drop_subsets_of_matched([full, same_qty, other_qty])
        texts = [line.raw_text for line in result]
        self.assertIn("Шпаклевка финишная 25 кг", texts)
        # остался только обрывок с другим количеством: он несёт новую информацию
        self.assertEqual(len([line for line in result if line.raw_text == "Шпаклевка финишная"]), 1)

    def test_two_different_items_are_kept(self) -> None:
        lines, _, _ = self.pipeline.analyze(
            "1. Уголок монтажный 50х50 мм стальной — 10 шт\n"
            "2. Цемент М500 50 кг — 5 меш\n"
        )
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(line.matched_sku for line in lines))

    def test_unknown_item_is_kept_for_human(self) -> None:
        lines, _, _ = self.pipeline.analyze("1. подрозетник скрытой установки — 10 шт\n")
        self.assertEqual(len(lines), 1)
        self.assertIsNone(lines[0].matched_sku)


class MessageDedupeRaceTest(unittest.TestCase):
    """Повторное письмо: карточка та же, страницы 500 нет."""

    def setUp(self) -> None:
        self.dir = support.subdir("dedupe-race") / uuid.uuid4().hex[:8]
        self.dir.mkdir(parents=True)
        self.settings = Settings(
            data_dir=self.dir,
            api_key="test-key",
            ui_password="test-pass",
            session_secret="test-secret",
            pdf_enabled=False,
            llm_enabled=False,
            telegram_enabled=False,
            max_enabled=False,
            smtp_enabled=False,
        )
        self.store = Store(self.settings.db_path)
        self.pipeline = Pipeline(self.store, self.settings)
        self.pipeline.ensure_price_list()

    def tearDown(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_unique_violation_becomes_duplicate(self) -> None:
        """Гонку имитируем точно: проверка не увидела заявку, запись упала на UNIQUE."""
        raw = _eml("одно и то же письмо")
        first = self.pipeline.process_eml_bytes(raw)
        self.assertFalse(first.duplicate)
        with patch.object(
            self.store, "find_rfq_by_message", side_effect=[None, first.rfq_id]
        ), patch.object(
            self.store, "save_rfq", side_effect=sqlite3.IntegrityError("UNIQUE constraint failed")
        ):
            second = self.pipeline.process_eml_bytes(raw)
        self.assertTrue(second.duplicate)
        self.assertEqual(second.rfq_id, first.rfq_id)
        self.assertEqual(
            sum(1 for row in self.store.list_rfqs(10) if row["id"] == first.rfq_id), 1
        )

    def test_parallel_uploads_store_one_rfq(self) -> None:
        """Настоящая гонка: несколько потоков шлют одно письмо одновременно."""
        raw = _eml("гонка")
        results: list[object] = []
        errors: list[BaseException] = []
        start = threading.Barrier(4)

        def run() -> None:
            start.wait(timeout=10)
            try:
                results.append(self.pipeline.process_eml_bytes(raw, actor="test"))
            except BaseException as exc:  # noqa: BLE001 - тест должен показать любую ошибку
                errors.append(exc)

        threads = [threading.Thread(target=run) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(errors, [], f"гонка дала исключение: {errors}")
        self.assertEqual(len(results), 4)
        self.assertEqual(len({result.rfq_id for result in results}), 1, "создано больше одной заявки")
        self.assertEqual(len([r for r in results if r.duplicate]), 3)


if __name__ == "__main__":
    unittest.main()
