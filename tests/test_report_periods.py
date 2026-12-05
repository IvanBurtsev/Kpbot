"""Отчёт пилота: периоды 1/7/30/365, пустой период, сверка с /ui/stats.

Раньше отчёт проверялся на заглушке Store: числа были «правильные» по форме,
но границы периодов и сходимость с базой никто не сверял.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import re
import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")
os.environ.setdefault("KPBOT_ENV", "dev")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.config import Settings  # noqa: E402
from kpbot.pipeline import Pipeline  # noqa: E402
from kpbot.report import build_pilot_report  # noqa: E402
from kpbot.store import Store  # noqa: E402
from kpbot.web import app, store as main_store  # noqa: E402

_TMP = support.subdir("report-periods")


def make_store() -> tuple[Store, Pipeline]:
    path = _TMP / f"report-{os.urandom(4).hex()}.sqlite3"
    store = Store(path)
    store.init_schema()
    pipeline = Pipeline(
        store,
        Settings(data_dir=_TMP, api_key="k", ui_password="p", session_secret="s", pdf_enabled=False),
    )
    pipeline.ensure_price_list()
    return store, pipeline


def add_rfq(store: Store, pipeline: Pipeline, days_ago: float, subject: str) -> str:
    result = pipeline.process_text(
        "уголок 50х50 — 10 шт", sender="period@example.ru", subject=subject
    )
    created = (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()
    with sqlite3.connect(store.db_path) as conn:
        conn.execute("UPDATE rfqs SET created_at = ? WHERE id = ?", (created, result.rfq_id))
    return result.rfq_id


class ReportPeriodsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.store, cls.pipeline = make_store()
        cls.now_id = add_rfq(cls.store, cls.pipeline, 0.1, "Свежая")
        add_rfq(cls.store, cls.pipeline, 3, "Три дня")
        add_rfq(cls.store, cls.pipeline, 29, "Двадцать девять")
        add_rfq(cls.store, cls.pipeline, 100, "Сто дней")
        add_rfq(cls.store, cls.pipeline, 400, "Четыреста")

    def test_period_boundaries(self) -> None:
        expected = {1: 1, 7: 2, 30: 3, 365: 4, 3650: 5}
        for days, count in expected.items():
            with self.subTest(days=days):
                self.assertEqual(self.store.report(days)["rfqs"], count)

    def test_total_matches_quotes(self) -> None:
        with sqlite3.connect(self.store.db_path) as conn:
            expected = conn.execute(
                "SELECT COALESCE(SUM(CAST(total AS REAL)), 0) FROM quotes"
            ).fetchone()[0]
        actual = self.store.report(3650)["total_sum"]
        self.assertAlmostEqual(float(actual), float(expected), places=2)

    def test_empty_period(self) -> None:
        empty, _ = make_store()
        report = empty.report(1)
        self.assertEqual(report["rfqs"], 0)
        self.assertEqual(report["quotes"], 0)
        html = build_pilot_report(empty, days=1, company="ООО Пусто")
        self.assertIn("<b>0</b>", html)
        self.assertNotIn("Traceback", html)
        self.assertNotIn("None", html)

    def test_statuses_are_russian_in_page(self) -> None:
        html = build_pilot_report(self.store, days=3650, company="ООО Тест")
        self.assertIn("КП готово", html)
        for raw in ("draft_ready", "human_review", "priced", "received"):
            self.assertNotIn(raw, html)

    def test_report_is_printable_without_interface(self) -> None:
        html = build_pilot_report(self.store, days=30, company="ООО Тест")
        self.assertNotIn('class="topbar"', html)
        self.assertNotIn("Выйти", html)
        self.assertIn("@media print", html)
        self.assertIn("МСК", html)

    def test_manager_sees_unassigned_unmatched_lines(self) -> None:
        """B-100: отчёт считал свободные заявки, а «что уточнить» — только свои.

        Менеджер видел «заявок 1», но пустой список строк: свободная заявка
        видна ему в очереди, значит её строки должны быть и в отчёте.
        """
        own_store, own_pipeline = make_store()
        own_pipeline.process_text(
            "невидаль-порошок — 5 шт", sender="free@example.ru", subject="Свободная"
        )
        rows = own_store.unmatched_report(30, assignee="manager-1")
        self.assertTrue(any("невидаль" in row["text"] for row in rows))
        strict = own_store.unmatched_report(30, assignee="manager-1", include_unassigned=False)
        self.assertEqual(strict, [])
        html = build_pilot_report(own_store, days=30, company="ООО Тест", assignee="manager-1")
        self.assertIn("невидаль-порошок", html)


class StatsAndReportAgreeTest(unittest.TestCase):
    """Сводка на /ui/stats и /ui/report считают одно и то же."""

    def setUp(self) -> None:
        # Своя заявка, чтобы страницы считали не только чужие данные прогона.
        from kpbot.web import pipeline

        pipeline.process_text("уголок 50х50 — 3 шт", sender="agree@example.ru", subject="Сверка")
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": "test-pass"})

    def _stats_count(self) -> int:
        page = self.client.get("/ui/stats")
        match = re.search(r"Заявок за 30 дней</div>\s*<div class=\"value\">(\d+)<", page.text)
        self.assertIsNotNone(match, "на /ui/stats нет числа заявок")
        return int(match.group(1))

    def _report_count(self) -> int:
        page = self.client.get("/ui/report?days=30")
        self.assertEqual(page.status_code, 200, page.text[:200])
        match = re.search(r"Заявок обработано</td><td class=\"num\">(\d+)<", page.text)
        if match is None:
            start = page.text.find('class="grid"')
            self.fail(f"в отчёте нет числа заявок: {page.text[start:start + 500]}")
        return int(match.group(1))

    def test_stats_equal_report(self) -> None:
        self.assertEqual(self._stats_count(), self._report_count())
        self.assertEqual(self._stats_count(), main_store.report(30)["rfqs"])


if __name__ == "__main__":
    unittest.main()
