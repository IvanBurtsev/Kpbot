"""Страница «Заявки»: поиск, права менеджера, сводка, пагинация, форматы.

Регрессии аудита 29.11.2026:
  * поиск по кириллице не зависел от регистра (SQLite LIKE знает только латиницу);
  * «%» и «_» в поиске — символы, а не маски;
  * сводка менеджера считалась по всей компании, а не по его очереди;
  * страницы ошибок показывали чужие заявки;
  * суммы выводились как «8064.20» вместо «8 064,20»;
  * пагинация без второго ключа сортировки могла повторять строки.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import re
import unittest
import uuid
from pathlib import Path

from fastapi.testclient import TestClient

from kpbot.domain import RfqLine
from kpbot.store import Store
from kpbot.web import app, pipeline, settings, store

CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')
STATS_RFQS_RE = re.compile(r"Заявок за \d+ дней</div>\s*<div class=\"value\">(\d+)<")
TOTAL_CELL_RE = re.compile(r'data-label="Итого, ₽" class="num">([^<]*)<')


def _csrf(client: TestClient, path: str = "/ui") -> str:
    page = client.get(path)
    assert page.status_code == 200, page.status_code
    match = CSRF_RE.search(page.text)
    assert match, f"csrf не найден на {path}"
    return match.group(1)


def _make_rfq(subject: str, sender: str = "client@example.ru") -> str:
    return pipeline.process_text(
        "уголок 50х50 — 10 шт", sender=sender, subject=subject
    ).rfq_id


class InboxPageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        suffix = uuid.uuid4().hex[:8]
        cls.manager = store.create_user(
            email=f"inbox-manager-{suffix}@example.ru",
            password="manager-pass-1",
            role="manager",
            name="Тестовый Менеджер",
        )
        cls.other = store.create_user(
            email=f"inbox-other-{suffix}@example.ru",
            password="manager-pass-2",
            role="manager",
            name="Другой Менеджер",
        )
        cls.own_id = _make_rfq("Заявка альфа")
        cls.free_id = _make_rfq("заявка бета")
        cls.foreign_id = _make_rfq("Материалы чужие")
        cls.percent_id = _make_rfq("Скидка 100% на всё")
        store.set_assignee(cls.own_id, cls.manager.id)
        store.set_assignee(cls.foreign_id, cls.other.id)

    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        response = self.client.post(
            "/ui/login",
            data={"email": self.manager.email, "password": "manager-pass-1"},
        )
        self.assertEqual(response.status_code, 303, "вход менеджера не удался")

    # ---------- поиск ----------

    def test_status_filter_has_no_duplicate_labels(self) -> None:
        page = self.client.get("/ui")
        select = re.search(r'<select name="status">(.*?)</select>', page.text, re.S)
        self.assertIsNotNone(select)
        labels = re.findall(r"<option value=\"[^\"]*\"[^>]*>([^<]+)</option>", select.group(1))
        self.assertGreater(len(labels), 3)
        self.assertEqual(len(labels), len(set(labels)), labels)
        self.assertEqual(labels.count("нужна проверка"), 0, "старый ярлык вернулся")

    def test_inbox_rows_are_not_duplicated(self) -> None:
        page = self.client.get("/ui")
        ids = re.findall(r"/ui/rfq/([0-9a-f]{32})", page.text)
        self.assertGreater(len(ids), 0)
        self.assertEqual(len(ids), len(set(ids)), "одна заявка показана дважды")

    def test_search_ignores_cyrillic_case(self) -> None:
        for query in ("заявка", "ЗАЯВКА", "ЗаЯвКа"):
            page = self.client.get("/ui", params={"q": query})
            self.assertEqual(page.status_code, 200)
            self.assertIn("Заявка альфа", page.text, query)
            self.assertIn("заявка бета", page.text, query)

    def test_search_by_sender(self) -> None:
        page = self.client.get("/ui", params={"q": "CLIENT@EXAMPLE"})
        self.assertIn("Заявка альфа", page.text)

    def test_percent_in_search_is_literal(self) -> None:
        page = self.client.get("/ui", params={"q": "100%"})
        self.assertIn("Скидка 100%", page.text)
        self.assertNotIn("Заявка альфа", page.text)
        # «%» без числа не должен превращаться в «показать всё».
        bare = self.client.get("/ui", params={"q": "%"})
        self.assertIn("Скидка 100%", bare.text)
        self.assertNotIn("Заявка альфа", bare.text)

    # ---------- права ----------

    def test_manager_does_not_see_foreign_rfq(self) -> None:
        page = self.client.get("/ui")
        self.assertIn("Заявка альфа", page.text)
        self.assertIn("заявка бета", page.text)
        self.assertNotIn(self.foreign_id, page.text)
        self.assertNotIn("Материалы чужие", page.text)

    def test_foreign_card_is_forbidden_and_does_not_leak_list(self) -> None:
        page = self.client.get(f"/ui/rfq/{self.foreign_id}")
        self.assertEqual(page.status_code, 403)
        self.assertNotIn("Материалы чужие", page.text)

    def test_unknown_rfq_page_does_not_leak_foreign_rows(self) -> None:
        page = self.client.get(f"/ui/rfq/{'0' * 32}")
        self.assertEqual(page.status_code, 404)
        self.assertNotIn("Материалы чужие", page.text)

    def test_malformed_rfq_id_is_a_page_not_json(self) -> None:
        page = self.client.get("/ui/rfq/not-an-id")
        self.assertEqual(page.status_code, 404)
        self.assertIn("заявка не найдена", page.text)
        self.assertIn("Заявки", page.text)
        self.assertNotIn('"detail"', page.text)

    def test_unknown_ui_path_is_a_page_not_json(self) -> None:
        page = self.client.get("/ui/no-such-page")
        self.assertEqual(page.status_code, 404)
        self.assertIn("страница не найдена", page.text)
        self.assertNotIn('"detail"', page.text)

    def test_missing_pdf_is_a_page_not_json(self) -> None:
        page = self.client.get(f"/ui/rfq/{self.own_id}/kp.pdf")
        self.assertEqual(page.status_code, 404)
        self.assertIn("PDF не сформирован", page.text)
        self.assertNotIn('"detail"', page.text)

    def test_own_assignment_is_shown_as_you(self) -> None:
        page = self.client.get("/ui")
        self.assertRegex(page.text, r"<b>вы</b>")

    # ---------- сводка ----------

    def test_manager_summary_matches_his_queue(self) -> None:
        page = self.client.get("/ui")
        shown = int(STATS_RFQS_RE.search(page.text).group(1))
        expected = store.report(30, assignee=self.manager.id)["rfqs"]
        self.assertEqual(shown, expected)
        self.assertLess(shown, store.report(30)["rfqs"], "сводка считает чужие заявки")

    def test_summary_survives_error_page(self) -> None:
        token = _csrf(self.client)
        response = self.client.post(
            "/ui/upload",
            data={"csrf_token": token},
            files={"file": ("virus.zip", b"PK\x03\x04", "application/zip")},
        )
        # B-071: отказ — редирект на GET, чтобы F5 не просил повторную отправку.
        self.assertEqual(response.status_code, 303)
        page = self.client.get(response.headers["location"])
        self.assertEqual(page.status_code, 200)
        self.assertIn("Заявок за 30 дней", page.text)

    # ---------- ошибки и фильтры ----------

    def test_upload_error_page_hides_foreign_rows(self) -> None:
        token = _csrf(self.client)
        response = self.client.post(
            "/ui/upload",
            data={"csrf_token": token},
            files={"file": ("virus.zip", b"PK\x03\x04", "application/zip")},
        )
        self.assertEqual(response.status_code, 303)
        page = self.client.get(response.headers["location"])
        self.assertEqual(page.status_code, 200)
        self.assertIn("Заявка альфа", page.text)
        self.assertNotIn(self.foreign_id, page.text)
        self.assertNotIn("Материалы чужие", page.text)

    def test_txt_upload_with_cyrillic_works(self) -> None:
        """Текстовый файл: кириллица декодируется, имя сохраняет регистр."""
        token = _csrf(self.client)
        body = "Уголок монтажный 50х50 мм стальной — 10 шт".encode("utf-8")
        response = self.client.post(
            "/ui/upload",
            data={"csrf_token": token},
            files={"file": ("Заявка.txt", body, "text/plain")},
        )
        self.assertEqual(response.status_code, 303)
        rfq_id = (response.headers["location"].split("?")[0]).rsplit("/", 1)[-1]
        card = self.client.get(f"/ui/rfq/{rfq_id}")
        self.assertEqual(card.status_code, 200)
        self.assertIn("Заявка.txt", card.text)
        self.assertIn("загрузка с компьютера", card.text)
        self.assertNotIn("\ufffd", card.text)

    def test_upload_without_file_is_a_page_not_json(self) -> None:
        """Форма без файла: подсказка по-русски, а не JSON `{"detail": ...}`."""
        token = _csrf(self.client)
        response = self.client.post("/ui/upload", data={"csrf_token": token})
        self.assertEqual(response.status_code, 303)
        page = self.client.get(response.headers["location"])
        self.assertEqual(page.status_code, 200)
        self.assertIn("text/html", page.headers["content-type"])
        self.assertIn("выберите файл", page.text)
        self.assertNotIn('"detail"', page.text)

    def test_form_validation_error_is_a_page_not_json(self) -> None:
        """Битый параметр маршрута не должен показывать браузеру JSON FastAPI."""
        token = _csrf(self.client)
        response = self.client.post(
            f"/ui/rfq/{self.own_id}/lines/not-a-number/update",
            data={"csrf_token": token, "qty": "1"},
        )
        self.assertEqual(response.status_code, 422)
        self.assertIn("text/html", response.headers["content-type"])
        self.assertIn("неверные данные запроса", response.text)
        self.assertNotIn('"detail"', response.text)

    def test_unknown_status_filter_is_reported(self) -> None:
        page = self.client.get("/ui", params={"status": "zzz"})
        self.assertEqual(page.status_code, 200)
        self.assertIn("неизвестный фильтр", page.text)
        self.assertIn("Заявка альфа", page.text, "фильтр не сброшен — список пуст")

    def test_status_filter_accepts_known_statuses(self) -> None:
        page = self.client.get("/ui", params={"status": "issues"})
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("неизвестный фильтр", page.text)
        empty = self.client.get("/ui", params={"status": "sent"})
        self.assertEqual(empty.status_code, 200)

    def test_out_of_range_page_explains_itself(self) -> None:
        page = self.client.get("/ui", params={"page": 999})
        self.assertEqual(page.status_code, 200)
        self.assertIn("На странице 999 заявок нет", page.text)
        self.assertNotIn("Пока пусто", page.text)

    # ---------- формат ----------

    def test_totals_are_russian_formatted(self) -> None:
        page = self.client.get("/ui")
        cells = [value.strip() for value in TOTAL_CELL_RE.findall(page.text)]
        self.assertTrue(cells, "в таблице нет колонки «Итого»")
        for cell in cells:
            self.assertNotRegex(cell, r"^\d+\.\d+$", f"сумма в формате базы: {cell}")
        self.assertTrue(any("," in cell for cell in cells), cells)

    def test_upload_limit_comes_from_settings(self) -> None:
        page = self.client.get("/ui")
        limit = f"{settings.max_upload_bytes / (1024 * 1024):g}"
        self.assertIn(f"до {limit} МБ", page.text)


class StoreSearchAndReportTest(unittest.TestCase):
    """Проверки хранилища без HTTP: нормализация поиска и границы сводки."""

    def _store(self, name: str) -> Store:
        path = support.subdir("inbox-store") / f"{name}-{uuid.uuid4().hex[:6]}.sqlite3"
        return Store(path)

    @staticmethod
    def _add(store_: Store, index: int, subject: str, assignee: str | None = None) -> str:
        rfq_id = f"{index:032x}"
        store_.save_rfq(
            rfq_id=rfq_id,
            message_id=f"msg-{index}-{uuid.uuid4().hex}",
            sender=f"user{index}@example.ru",
            subject=subject,
            received_at="",
            status="draft_ready",
            raw_text="",
            lines=[RfqLine(idx=1, raw_text="x")],
        )
        if assignee:
            store_.set_assignee(rfq_id, assignee)
        return rfq_id

    def test_search_is_casefolded_and_escaped(self) -> None:
        store_ = self._store("search")
        self._add(store_, 1, "Заявка на материалы")
        self._add(store_, 2, "Скидка 100% на всё")
        self._add(store_, 3, "заявка срочно")
        self.assertEqual(
            {row["subject"] for row in store_.list_rfqs(10, query="ЗАЯВКА")},
            {"Заявка на материалы", "заявка срочно"},
        )
        self.assertEqual(
            [row["subject"] for row in store_.list_rfqs(10, query="100%")],
            ["Скидка 100% на всё"],
        )
        self.assertEqual(
            [row["subject"] for row in store_.list_rfqs(10, query="%")],
            ["Скидка 100% на всё"],
        )

    def test_pagination_has_no_duplicates_when_time_equal(self) -> None:
        store_ = self._store("pagination")
        ids = [self._add(store_, index, f"Заявка {index}") for index in range(5)]
        with store_._connect() as conn:
            conn.execute("UPDATE rfqs SET created_at = '2026-11-01T00:00:00+00:00'")
        seen: list[str] = []
        for offset in range(0, 6, 2):
            seen.extend(row["id"] for row in store_.list_rfqs(2, offset=offset))
        self.assertEqual(len(seen), len(set(seen)), "страницы повторяют строки")
        self.assertEqual(set(seen), set(ids))

    def test_report_is_scoped_to_manager_queue(self) -> None:
        store_ = self._store("report")
        self._add(store_, 1, "своя", assignee="me")
        self._add(store_, 2, "свободная")
        self._add(store_, 3, "чужая", assignee="other")
        everything = store_.report(30)
        scoped = store_.report(30, assignee="me")
        self.assertEqual(everything["rfqs"], 3)
        self.assertEqual(scoped["rfqs"], 2, "в сводку попадают чужие заявки")
        only_mine = store_.report(30, assignee="me", include_unassigned=False)
        self.assertEqual(only_mine["rfqs"], 1)

    def test_backfill_fills_search_text_for_old_rows(self) -> None:
        """База без search_text (как до миграции) начинает искать после старта."""
        path = support.subdir("inbox-store") / f"legacy-{uuid.uuid4().hex[:6]}.sqlite3"
        store_ = Store(path)
        self._add(store_, 1, "Старая заявка")
        # имитируем базу до появления колонки: заявка без нормализованного текста
        with store_._connect() as conn:
            conn.execute("UPDATE rfqs SET search_text = ''")
        store_.init_schema()
        # _INITIALIZED помнит файл; сбрасываем метку, как при новом процессе
        from kpbot import store as store_module

        store_module._INITIALIZED.discard(str(path.resolve()))
        Store(path)
        self.assertEqual(
            [row["subject"] for row in store_.list_rfqs(10, query="старая")],
            ["Старая заявка"],
        )


if __name__ == "__main__":
    unittest.main()
