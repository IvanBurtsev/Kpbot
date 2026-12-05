"""Отчёт пилота, раунд 2: согласование числительных и закрытые дефекты раунда 1.

Каждый тест соответствует пункту docs/HISTORY.md.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import unittest

os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.render import plural_ru  # noqa: E402
from kpbot.report import build_pilot_report  # noqa: E402
from kpbot.web import app, pipeline, settings, store  # noqa: E402


class FakeStore:
    """Заглушка Store: отчёту нужны только две его сводки."""

    def __init__(self, *, rfqs: int = 1, statuses: dict | None = None) -> None:
        self.rfqs = rfqs
        self.statuses = statuses if statuses is not None else {"draft_ready": rfqs}

    def report(self, days: int = 30, *, assignee=None, include_unassigned: bool = True) -> dict:
        return {
            "days": days,
            "rfqs": self.rfqs,
            "quotes": self.rfqs,
            "total_sum": 420.9,
            "lines": 2,
            "auto_lines": 2,
            "auto_share": 100.0,
            "llm_cost": 0.0,
            "statuses": dict(self.statuses),
            "median_seconds": 4.5,
            "median_wait_seconds": 0.0,
        }

    def unmatched_report(self, days: int = 30, limit: int = 10, *, assignee=None) -> list[dict]:
        return []


def report_html(**kwargs) -> str:
    days = kwargs.pop("days", 1)
    return build_pilot_report(FakeStore(**kwargs), days=days, company="ООО Тест")


class ReportR3Test(unittest.TestCase):
    def test_period_plural_forms(self) -> None:
        # В отчёте печаталось «период: 1 дней» — ошибка в документе для клиента.
        cases = {
            1: "1 день", 2: "2 дня", 3: "3 дня", 4: "4 дня", 5: "5 дней",
            11: "11 дней", 12: "12 дней", 14: "14 дней", 21: "21 день",
            22: "22 дня", 30: "30 дней", 111: "111 дней", 365: "365 дней",
        }
        for number, expected in cases.items():
            self.assertEqual(plural_ru(number, "день", "дня", "дней"), expected, number)

    def test_period_one_day_in_page(self) -> None:
        html = report_html(days=1)
        self.assertIn("период: 1 день", html)
        self.assertNotIn("1 дней", html)

    def test_period_eleven_days_in_page(self) -> None:
        html = report_html(days=11)
        self.assertIn("период: 11 дней", html)

    def test_rfqs_plural_in_tile(self) -> None:
        # «1 заявок обработано» → «заявка обработана».
        one = report_html(rfqs=1).replace("\n", "")
        self.assertIn("заявка обработана", one)
        self.assertNotIn("1 заявок", one)
        self.assertIn("<b>1</b><span>заявка обработана</span>", one)
        self.assertIn("заявки обработаны", report_html(rfqs=3))
        self.assertIn("заявок обработано", report_html(rfqs=6))

    def test_unknown_status_is_shown_not_dropped(self) -> None:
        html = report_html(statuses={"sent": 1, "legacy_state": 2})
        self.assertIn("КП отправлено", html)
        self.assertIn("legacy_state", html)

    def test_report_keeps_round1_guarantees(self) -> None:
        pipeline.process_text("уголок 50х50 — 2 шт", sender="client@example.ru", subject="Заявка")
        client = TestClient(app, follow_redirects=False)
        client.post("/ui/login", data={"password": settings.ui_password})
        response = client.get("/ui/report?days=30")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("cache-control"), "no-store")
        self.assertIn("МСК", response.text)
        self.assertNotIn("UTC", response.text)
        self.assertNotIn("draft_ready", response.text)
        self.assertNotIn("human_review", response.text)
        self.assertIn('href="/ui"', response.text)  # ссылка назад
        self.assertIn("viewport", response.text)
        self.assertNotIn("None", response.text)

    def test_footer_does_not_point_to_nowhere(self) -> None:
        # Подвал стоит в самом низу, а говорил «ниже приведены фрагменты строк»:
        # указатель вёл туда, где ничего нет.
        html = report_html(rfqs=2)
        self.assertNotIn("ниже приведены", html)
        self.assertIn("только фрагменты строк", html)

    def test_report_does_not_write_to_store(self) -> None:
        before = store.stats()
        report_html(rfqs=2)
        self.assertEqual(store.stats(), before)

    def test_period_toolbar_offers_choices(self) -> None:
        """B-103: период переключался только через адрес `?days=`."""
        html = report_html(rfqs=2, days=30)
        for option in (7, 30, 90, 365):
            self.assertIn(f'href="/ui/report?days={option}"', html)
        self.assertIn('class="current"', html)

    def test_print_hides_screen_only(self) -> None:
        """B-102: правило `.screen-only` стояло после `@media print` и перебивало
        `display:none` — ссылка «в интерфейс» печаталась в документе клиента."""
        html = report_html(rfqs=1)
        base = html.index(".screen-only {")
        print_rule = html.index("@media print {")
        self.assertLess(base, print_rule, "печатное правило должно идти после базового")

    def test_long_unmatched_text_wraps(self) -> None:
        """B-101: строка в 300 знаков растягивала отчёт по горизонтали."""
        html = report_html(rfqs=1)
        self.assertIn("overflow-wrap: anywhere", html)


if __name__ == "__main__":
    unittest.main()
