"""Ручной CRUD прайса: добавление, правка, удаление, роли, CSRF, изоляция.

ТЗ — docs/TZ_PRICE_CRUD.md. Проверяем не только «кнопка работает», но и
обещанное поведение: артикул — точный идентификатор, повтор без учёта регистра
отвергается, 20 % и 18 % не применяются, открытые заявки сохраняют снимок,
а возврат на прайс не теряет поиск и страницу.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import re
import unittest
import uuid
from decimal import Decimal
from urllib.parse import quote, unquote

os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")
os.environ.setdefault("KPBOT_PDF_ENABLED", "false")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.store import Store  # noqa: E402
from kpbot.tenancy import get_registry  # noqa: E402
from kpbot.users import ROLE_MANAGER  # noqa: E402
from kpbot.web import app, limiter, pipeline, settings, store  # noqa: E402


def _csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    return match.group(1) if match else ""


def _flash(response) -> str:
    match = re.search(r"flash=([^&]+)", response.headers.get("location", ""))
    return unquote(match.group(1)) if match else ""


def _error(response) -> str:
    match = re.search(r"error=([^&]+)", response.headers.get("location", ""))
    return unquote(match.group(1)) if match else ""


class PriceCrudTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Базовый прайс нужен для проверки дублей и правки «настоящей» позиции.
        pipeline.ensure_price_list()

    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": "test-pass"})
        self.saved_items = store.price_items()
        self.saved_updated_at = store.price_updated_at()
        self.token = _csrf(self.client.get("/ui/prices").text)

    def tearDown(self) -> None:
        store.replace_price_items(self.saved_items)

    # ---------- 1. добавление ----------

    def test_add_position_saves_fields_and_keeps_search_and_page(self) -> None:
        response = self.client.post(
            "/ui/prices/new",
            data={
                "csrf_token": self.token,
                "sku": "ADD-1",
                "name": "Новая позиция CRUD",
                "unit": "кв.м",
                "price": "1 234,50",
                "vat_rate": "10",
                "q": "уголок",
                "page": "3",
            },
        )
        self.assertEqual(response.status_code, 303, response.text[:300])
        location = response.headers["location"]
        self.assertIn(f"q={quote('уголок')}", location, "поиск потерян в возврате")
        self.assertIn("page=3", location, "страница потеряна в возврате")
        self.assertIn("flash=", location)

        page = self.client.get(location).text
        self.assertIn("позиция добавлена: ADD-1", page)

        item = store.price_item("ADD-1")
        self.assertIsNotNone(item)
        self.assertEqual(item.name, "Новая позиция CRUD")
        self.assertEqual(item.unit, "м2", "единица не приведена к канонической")
        self.assertEqual(item.price, Decimal("1234.50"))
        self.assertEqual(item.vat_rate, Decimal("0.10"))
        self.assertEqual(store.price_count(), len(self.saved_items) + 1)
        self.assertNotEqual(store.price_updated_at(), self.saved_updated_at)
        self.assertIn("price_item_add", [e["action"] for e in store.list_events(5)])

        # Форма правки должна открыться с теми же значениями: цена — с запятой,
        # ставка — выбранной, а не «10.0 % — не применяется» (дефект стенда).
        form = self.client.get("/ui/prices/edit", params={"sku": "ADD-1"})
        self.assertIn('value="1234,50"', form.text)
        self.assertIn('value="10" selected', form.text)

    def test_add_works_on_empty_price_list(self) -> None:
        store.replace_price_items([])
        token = _csrf(self.client.get("/ui/prices").text)
        response = self.client.post(
            "/ui/prices/new",
            data={"csrf_token": token, "sku": "EMPTY-1", "name": "Первая",
                  "unit": "", "price": "5", "vat_rate": ""},
        )
        self.assertEqual(response.status_code, 303, response.text[:300])
        self.assertEqual(store.price_item("EMPTY-1").unit, "шт")

    # ---------- 2. дубли без учёта регистра ----------

    def test_duplicate_sku_in_any_case_is_rejected(self) -> None:
        count = store.price_count()
        for variant in ("KR-001", "kr-001", "Kr-001"):
            response = self.client.post(
                "/ui/prices/new",
                data={"csrf_token": self.token, "sku": variant, "name": "Дубль",
                      "unit": "шт", "price": "1", "vat_rate": ""},
            )
            self.assertEqual(response.status_code, 400, variant)
            self.assertIn("уже есть", response.text)
            self.assertIn("Дубль", response.text, "введённое название потеряно")
        self.assertEqual(store.price_count(), count)

    # ---------- 3. мусор ----------

    def test_garbage_fields_are_rejected_with_reason_and_nothing_saved(self) -> None:
        count = store.price_count()
        cases = [
            ({"sku": "", "name": "Без кода", "price": "1"}, "артикул обязателен"),
            ({"sku": "G-1", "name": "", "price": "1"}, "наименование обязательно"),
            ({"sku": "G-2", "name": "Цена", "price": "abc"}, "цена"),
            ({"sku": "G-3", "name": "Цена", "price": "-1"}, "отрицательной"),
            ({"sku": "G-4", "name": "Цена", "price": "1.234"}, "двух знаков"),
            ({"sku": "G-5", "name": "Цена", "price": "Infinity"}, "цена"),
            ({"sku": "G" * 65, "name": "Длинный код", "price": "1"}, "длиннее 64"),
            ({"sku": "G-6", "name": "И" * 501, "price": "1"}, "длиннее 500"),
        ]
        for fields, expected in cases:
            data = {"csrf_token": self.token, "unit": "шт", "vat_rate": "", **fields}
            response = self.client.post("/ui/prices/new", data=data)
            self.assertEqual(response.status_code, 400, fields)
            self.assertIn(expected, response.text, fields)
        self.assertEqual(store.price_count(), count, "мусор попал в прайс")

    # ---------- 4. НДС ----------

    def test_illegal_vat_rates_are_explained_and_legal_ones_saved(self) -> None:
        for bad in ("20", "18"):
            response = self.client.post(
                "/ui/prices/new",
                data={"csrf_token": self.token, "sku": f"VAT-{bad}", "name": "Ставка",
                      "unit": "шт", "price": "100", "vat_rate": bad},
            )
            self.assertEqual(response.status_code, 400, bad)
            self.assertIn("не применяется с 01.01.2026", response.text)
            self.assertIn("законные", response.text)
            self.assertIsNone(store.price_item(f"VAT-{bad}"))

        for legal in ("22", "10", "7", "5", "0"):
            response = self.client.post(
                "/ui/prices/new",
                data={"csrf_token": self.token, "sku": f"VAT-{legal}", "name": "Ставка",
                      "unit": "шт", "price": "100", "vat_rate": legal},
            )
            self.assertEqual(response.status_code, 303, legal)
            self.assertEqual(store.price_item(f"VAT-{legal}").vat_rate,
                             Decimal(legal) / 100, legal)

        response = self.client.post(
            "/ui/prices/new",
            data={"csrf_token": self.token, "sku": "VAT-CLIENT", "name": "Без ставки",
                  "unit": "шт", "price": "100", "vat_rate": ""},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIsNone(store.price_item("VAT-CLIENT").vat_rate, "ставка клиента — None")

    # ---------- 5. правка ----------

    def test_edit_changes_fields_but_keeps_sku(self) -> None:
        form = self.client.get("/ui/prices/edit", params={"sku": "KR-001"})
        self.assertEqual(form.status_code, 200)
        self.assertIn("Изменить позицию", form.text)
        self.assertIn("KR-001", form.text)
        self.assertIn('value="34,50"', form.text, "цена в форме — с запятой")

        response = self.client.post(
            "/ui/prices/edit",
            data={"csrf_token": _csrf(form.text), "original_sku": "KR-001",
                  "name": "Уголок переименованный", "unit": "уп",
                  "price": "99,99", "vat_rate": "5"},
        )
        self.assertEqual(response.status_code, 303, response.text[:300])
        item = store.price_item("KR-001")
        self.assertEqual(item.name, "Уголок переименованный")
        self.assertEqual(item.unit, "уп")
        self.assertEqual(item.price, Decimal("99.99"))
        self.assertEqual(item.vat_rate, Decimal("0.05"))
        self.assertEqual(store.price_count(), len(self.saved_items))
        self.assertIn("price_item_update", [e["action"] for e in store.list_events(5)])

    def test_edit_and_delete_unknown_sku_is_a_page_not_500(self) -> None:
        response = self.client.get("/ui/prices/edit", params={"sku": "НЕТ-ТАКОГО"})
        self.assertEqual(response.status_code, 404)
        self.assertIn("не найдена", response.text.lower())

        response = self.client.post(
            "/ui/prices/edit",
            data={"csrf_token": self.token, "original_sku": "НЕТ-ТАКОГО",
                  "name": "x", "unit": "шт", "price": "1", "vat_rate": ""},
        )
        self.assertEqual(response.status_code, 404)
        self.assertIn("нет-такого", response.text.lower())

    # ---------- 6. удаление ----------

    def test_delete_removes_row_and_asks_confirmation(self) -> None:
        page = self.client.get("/ui/prices").text
        self.assertIn('action="/ui/prices/delete"', page)
        block = page.split('action="/ui/prices/delete"', 1)[1][:400]
        self.assertIn("data-confirm", block)

        count = store.price_count()
        response = self.client.post(
            "/ui/prices/delete", data={"csrf_token": self.token, "sku": "KR-001"}
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("удалена: KR-001", _flash(response))
        self.assertIsNone(store.price_item("KR-001"))
        self.assertEqual(store.price_count(), count - 1)
        self.assertIn("price_item_delete", [e["action"] for e in store.list_events(5)])

    def test_second_delete_says_so_instead_of_500(self) -> None:
        self.client.post("/ui/prices/delete", data={"csrf_token": self.token, "sku": "KR-002"})
        response = self.client.post(
            "/ui/prices/delete", data={"csrf_token": self.token, "sku": "KR-002"}
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("уже удалили", _error(response))
        self.assertEqual(self.client.get(response.headers["location"]).status_code, 200)

    # ---------- 7. роли ----------

    def test_manager_reads_but_cannot_change(self) -> None:
        email = f"crud-manager-{uuid.uuid4().hex[:8]}@test.local"
        store.create_user(email=email, password="manager-pass-1", role=ROLE_MANAGER)
        manager = TestClient(app, follow_redirects=False)
        manager.post("/ui/login", data={"email": email, "password": "manager-pass-1"})

        self.assertEqual(manager.get("/ui/prices").status_code, 200)
        page = manager.get("/ui/prices").text
        self.assertNotIn("Добавить позицию", page)
        self.assertNotIn('action="/ui/prices/delete"', page)
        self.assertNotIn("/ui/prices/edit?", page)

        self.assertEqual(manager.get("/ui/prices/new").status_code, 403)
        self.assertEqual(
            manager.get("/ui/prices/edit", params={"sku": "KR-001"}).status_code, 403
        )
        for url, data in (
            ("/ui/prices/new", {"sku": "M-1", "name": "Менеджер", "price": "1"}),
            ("/ui/prices/edit", {"original_sku": "KR-001", "name": "Менеджер",
                                 "price": "1", "unit": "шт"}),
            ("/ui/prices/delete", {"sku": "KR-001"}),
        ):
            self.assertEqual(manager.post(url, data=data).status_code, 403, url)
        self.assertIsNotNone(store.price_item("KR-001"), "менеджер изменил прайс")

        admin_page = self.client.get("/ui/prices").text
        self.assertIn("Добавить позицию", admin_page)
        self.assertIn('action="/ui/prices/delete"', admin_page)

    # ---------- 8. CSRF и лимит ----------

    def test_post_without_csrf_is_refused(self) -> None:
        for url, data in (
            ("/ui/prices/new", {"sku": "CSRF-1", "name": "x", "price": "1"}),
            ("/ui/prices/edit", {"original_sku": "KR-001", "name": "x",
                                 "price": "1", "unit": "шт"}),
            ("/ui/prices/delete", {"sku": "KR-001"}),
        ):
            response = self.client.post(url, data=data)
            self.assertEqual(response.status_code, 403, url)
        self.assertIsNone(store.price_item("CSRF-1"))
        self.assertIsNotNone(store.price_item("KR-001"))

    def test_rate_limit_stops_a_script(self) -> None:
        saved = limiter.per_minute
        limiter.per_minute = 1
        limiter._hits.clear()
        try:
            first = self.client.post(
                "/ui/prices/new",
                data={"csrf_token": self.token, "sku": "RL-1", "name": "Лимит",
                      "unit": "шт", "price": "1", "vat_rate": ""},
            )
            second = self.client.post(
                "/ui/prices/new",
                data={"csrf_token": self.token, "sku": "RL-2", "name": "Лимит",
                      "unit": "шт", "price": "1", "vat_rate": ""},
            )
        finally:
            limiter.per_minute = saved
            limiter._hits.clear()
        self.assertEqual(first.status_code, 303)
        self.assertEqual(second.status_code, 429)
        self.assertIsNone(store.price_item("RL-2"))

    # ---------- 9. изоляция ----------

    def test_crud_in_client_base_does_not_touch_main_base(self) -> None:
        tenant_id = uuid.uuid4().hex[:12]
        path = settings.tenants_dir / f"{tenant_id}.sqlite3"
        path.parent.mkdir(parents=True, exist_ok=True)
        tenant = get_registry(settings).create(
            f"CRUD изоляция {tenant_id}", path, tenant_id=tenant_id
        )
        Store(path).init_schema()

        switch = self.client.post(
            "/ui/ops/switch",
            data={"csrf_token": _csrf(self.client.get("/ui/ops").text),
                  "tenant_id": tenant["id"]},
        )
        self.assertEqual(switch.status_code, 303, switch.text[:300])
        try:
            token = _csrf(self.client.get("/ui/prices").text)
            response = self.client.post(
                "/ui/prices/new",
                data={"csrf_token": token, "sku": "TENANT-1", "name": "Клиентская",
                      "unit": "шт", "price": "7", "vat_rate": ""},
            )
            self.assertEqual(response.status_code, 303, response.text[:300])
            self.assertIsNotNone(Store(path).price_item("TENANT-1"))
            self.assertIsNone(store.price_item("TENANT-1"), "позиция утекла в основную базу")
        finally:
            self.client.post(
                "/ui/ops/switch",
                data={"csrf_token": _csrf(self.client.get("/ui/ops").text),
                      "tenant_id": "default"},
            )

    # ---------- 10. влияние на заявки ----------

    def test_open_rfq_keeps_snapshot_while_new_one_uses_new_price(self) -> None:
        def make_rfq(text: str) -> str:
            result = pipeline.process_text(
                text, sender="crud@example.ru", subject="Заявка CRUD",
                message_id=f"crud-{uuid.uuid4().hex}",
            )
            return result.rfq_id

        old_id = make_rfq("уголок 50х50 — 10 шт")
        old_quote = store.get_quote(old_id)
        self.assertIsNotNone(old_quote)
        old_price = old_quote["lines"][0]["price"]

        response = self.client.post(
            "/ui/prices/edit",
            data={"csrf_token": self.token, "original_sku": "KR-001",
                  "name": "Уголок монтажный 50х50 мм стальной", "unit": "шт",
                  "price": "100", "vat_rate": ""},
        )
        self.assertEqual(response.status_code, 303)

        unchanged = store.get_quote(old_id)
        self.assertEqual(unchanged["lines"][0]["price"], old_price)
        self.assertEqual(unchanged["total"], old_quote["total"], "снимок КП пересчитан")
        self.assertEqual(self.client.get(f"/ui/rfq/{old_id}").status_code, 200)

        new_id = make_rfq("уголок 50х50 — 10 шт")
        new_quote = store.get_quote(new_id)
        self.assertEqual(Decimal(new_quote["lines"][0]["price"]), Decimal("100"))
        self.assertNotEqual(new_quote["total"], old_quote["total"])

    def test_remember_by_deleted_sku_is_refused(self) -> None:
        result = pipeline.process_text(
            "невидаль-порошок — 5 шт", sender="crud2@example.ru", subject="Заявка CRUD",
            message_id=f"crud-{uuid.uuid4().hex}",
        )
        rfq = store.get_rfq(result.rfq_id)
        line = next(row for row in rfq["lines"] if row["status"] != "ok")

        self.client.post("/ui/prices/delete", data={"csrf_token": self.token, "sku": "KR-001"})
        response = self.client.post(
            f"/ui/review/{result.rfq_id}/{line['idx']}/remember",
            data={"csrf_token": self.token, "sku": "KR-001",
                  "raw_text": line["raw_text"], "status": ""},
        )
        self.assertEqual(response.status_code, 303, "вместо отказа — не 303")
        self.assertTrue(_error(response), "отказ не объяснён человеку")
        self.assertEqual(self.client.get(response.headers["location"]).status_code, 200)

    # ---------- 11. экспорт и импорт ----------

    def test_created_row_survives_export_import_cycle(self) -> None:
        from io import BytesIO

        from openpyxl import load_workbook

        response = self.client.post(
            "/ui/prices/new",
            data={"csrf_token": self.token, "sku": "EXP-1", "name": "=1+1",
                  "unit": "шт", "price": "10", "vat_rate": "22"},
        )
        self.assertEqual(response.status_code, 303)
        export = self.client.get("/ui/prices/export.xlsx")
        cells = {cell.value for row in load_workbook(BytesIO(export.content)).active.iter_rows()
                 for cell in row}
        self.assertIn("'=1+1", cells, "формула не обезврежена при выгрузке")

        uploaded = self.client.post(
            "/ui/prices/upload",
            data={"csrf_token": self.token},
            files={"file": ("export.xlsx", export.content,
                            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        )
        self.assertEqual(uploaded.status_code, 303, uploaded.text[:300])
        item = store.price_item("EXP-1")
        self.assertIsNotNone(item, "новая строка не пережила цикл")
        self.assertEqual(item.name, "=1+1", "защитный апостроф остался в названии")
        self.assertEqual(item.vat_rate, Decimal("0.22"))


if __name__ == "__main__":
    unittest.main()
