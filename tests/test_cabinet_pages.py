"""Страницы кабинета: деньги, корзина, заказы, акт, API 1С.

Регрессии аудита 29.11.2026:
  * деньги печатались как «1220.00» вместо «1 220,00»;
  * в корзину можно было положить несуществующий артикул;
  * количество в корзине не приводилось к кратности;
  * история заказов обрывалась на 100 без страниц;
  * номер заказа и акт считали дату по UTC, а не по Москве;
  * битый id заказа шёл в имя файла документа;
  * API 1С принимал «мусор» в финансы и молча писал 0.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import re
import unittest
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import unquote

from fastapi.testclient import TestClient

from kpbot.cabinet import CLIENT_COOKIE
from kpbot.cabinet_store import CabinetStore, local_today
from kpbot.security import csrf_for
from kpbot.store import Store
from kpbot.web import app, pipeline, settings

supplier = Store(settings.db_path)
pipeline.ensure_price_list()
SKU = supplier.price_items()[0]


def make_client(admin: bool = True):
    cabinet = CabinetStore(settings.db_path)
    suffix = uuid.uuid4().hex[:8]
    company = cabinet.create_company(f"ООО Страницы-{suffix}", inn="7700000000")
    password = "password1"
    user = cabinet.create_user(
        company["id"],
        email=f"pages-{suffix}@test.ru",
        password=password,
        role="client_admin" if admin else "client_manager",
    )
    client = TestClient(app, follow_redirects=False)
    login = client.post(
        "/cabinet/login", data={"email": user["email"], "password": password}
    )
    assert login.status_code == 303, login.status_code
    csrf = csrf_for(settings.session_secret, client.cookies.get(CLIENT_COOKIE))
    cabinet.set_pack(SKU.sku, 10)
    cabinet.set_price(company["id"], SKU.sku, "1000.00")
    supplier.replace_stock([(SKU.sku, "1000", SKU.unit, "Основной склад")])
    return cabinet, company, user, client, csrf


class CabinetPagesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.cabinet, self.company, self.user, self.client, self.csrf = make_client()

    def _add(self, qty: str = "10") -> None:
        self.client.post(
            "/cabinet/cart/add",
            data={"csrf_token": self.csrf, "sku": SKU.sku, "qty": qty},
        )

    def _order(self) -> str:
        if not self.cabinet.cart_items(self.user["id"]):
            self._add()
        response = self.client.post(
            "/cabinet/orders", data={"csrf_token": self.csrf, "comment": "тест"}
        )
        self.assertEqual(response.status_code, 303, response.text[:200])
        return response.headers["location"].split("/orders/")[1].split("?")[0]

    # ---------- деньги ----------

    def test_money_is_russian_everywhere(self) -> None:
        self._add()
        cart = self.client.get("/cabinet/cart")
        self.assertIn("12 200,00", cart.text)
        self.assertNotRegex(cart.text, r"12200\.00")

        catalog = self.client.get("/cabinet/catalog")
        self.assertIn("1 000,00", catalog.text)

        order_id = self._order()
        dashboard = self.client.get("/cabinet")
        self.assertIn("12 200,00", dashboard.text)
        orders = self.client.get("/cabinet/orders")
        self.assertIn("12 200,00", orders.text)
        card = self.client.get(f"/cabinet/orders/{order_id}")
        self.assertIn("12 200,00", card.text)

    # ---------- корзина ----------

    def test_unknown_sku_is_not_added(self) -> None:
        response = self.client.post(
            "/cabinet/cart/add",
            data={"csrf_token": self.csrf, "sku": "NOPE-404", "qty": "10"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("нет в прайсе", unquote(response.headers["location"]))
        self.assertEqual(self.cabinet.cart_items(self.user["id"]), [])

    def test_cart_qty_is_rounded_to_pack(self) -> None:
        self._add("10")
        self.client.post(
            "/cabinet/cart/qty",
            data={"csrf_token": self.csrf, "sku": SKU.sku, "qty": "15"},
        )
        self.assertEqual(self.cabinet.cart_qty(self.user["id"], SKU.sku), 20)

    def test_cart_qty_unknown_sku_is_rejected(self) -> None:
        response = self.client.post(
            "/cabinet/cart/qty",
            data={"csrf_token": self.csrf, "sku": "NOPE", "qty": "10"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("нет в прайсе", unquote(response.headers["location"]))

    # ---------- заказы и id ----------

    def test_malformed_order_id_is_a_page_404(self) -> None:
        page = self.client.get("/cabinet/orders/not-an-id")
        self.assertEqual(page.status_code, 404)
        self.assertIn("заказ не найден", page.text)
        self.assertNotIn("Traceback", page.text)

    def test_orders_pagination_offset(self) -> None:
        for index in range(3):
            self.cabinet.create_order(
                company_id=self.company["id"],
                created_by=self.user["id"],
                number=f"ЛК-TEST-{index}",
                comment="",
                total="1",
                lines=[{"sku": SKU.sku, "name": SKU.name, "qty": 1, "price": "1", "amount": "1"}],
            )
        first = self.cabinet.list_orders(self.company["id"], limit=2, offset=0)
        second = self.cabinet.list_orders(self.company["id"], limit=2, offset=2)
        self.assertEqual(len(first), 2)
        self.assertEqual(len(second), 1)
        self.assertFalse({row["id"] for row in first} & {row["id"] for row in second})

    def test_order_number_uses_local_day(self) -> None:
        number = self.cabinet.next_number()
        self.assertTrue(number.startswith(f"ЛК-{local_today():%Y%m%d}-"), number)

    def test_orders_between_uses_local_date(self) -> None:
        order = self.cabinet.create_order(
            company_id=self.company["id"],
            created_by=self.user["id"],
            number=f"ЛК-DATE-{uuid.uuid4().hex[:4]}",
            comment="",
            total="1",
            lines=[{"sku": SKU.sku, "name": SKU.name, "qty": 1, "price": "1", "amount": "1"}],
        )
        with self.cabinet._connect() as conn, conn:
            conn.execute(
                "UPDATE cabinet_orders SET created_at = ? WHERE id = ?",
                ("2026-11-28T21:30:00+00:00", order["id"]),
            )
        # 21:30 UTC = 00:30 МСК 29 ноября
        local = self.cabinet.orders_between(self.company["id"], "2026-11-29", "2026-11-29")
        utc_day = self.cabinet.orders_between(self.company["id"], "2026-11-28", "2026-11-28")
        self.assertIn(order["id"], [row["id"] for row in local])
        self.assertNotIn(order["id"], [row["id"] for row in utc_day])

    def test_order_keeps_unit_of_measure(self) -> None:
        order_id = self._order()
        order = self.cabinet.order(order_id)
        self.assertEqual(order["lines"][0]["unit"], SKU.unit)
        card = self.client.get(f"/cabinet/orders/{order_id}")
        self.assertIn(SKU.unit, card.text)
        doc = self.client.get(f"/cabinet/orders/{order_id}/doc/upd")
        self.assertIn(SKU.unit, doc.text)

    def test_unknown_doc_kind_is_404(self) -> None:
        order_id = self._order()
        response = self.client.get(f"/cabinet/orders/{order_id}/doc/unknown")
        self.assertEqual(response.status_code, 404)

    def test_catalog_bad_page_falls_back(self) -> None:
        page = self.client.get("/cabinet/catalog?page=abc")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Каталог", page.text)

    def test_failed_quote_does_not_leave_orphan_rfq(self) -> None:
        from unittest.mock import patch

        self._add()
        before = supplier.stats()["rfqs"]
        with patch.object(Store, "save_quote", side_effect=RuntimeError("boom")):
            response = self.client.post(
                "/cabinet/orders", data={"csrf_token": self.csrf, "comment": ""}
            )
        self.assertEqual(response.status_code, 303)
        self.assertIn("не удалось", unquote(response.headers["location"]))
        self.assertEqual(supplier.stats()["rfqs"], before, "заявка-сирота осталась")
        self.assertEqual(self.cabinet.list_orders(self.company["id"]), [])

    # ---------- документы ----------

    def test_document_dates_are_russian_and_have_viewport(self) -> None:
        order_id = self._order()
        doc = self.client.get(f"/cabinet/orders/{order_id}/doc/invoice")
        self.assertEqual(doc.status_code, 200)
        self.assertIn('name="viewport"', doc.text)
        self.assertRegex(doc.text, r"Счёт действителен к оплате до <b>\d{2}\.\d{2}\.\d{4}</b>")
        self.assertNotRegex(doc.text, r"действителен к оплате до <b>\d{4}-\d{2}-\d{2}</b>")

    def test_act_period_is_swapped_with_note(self) -> None:
        self._order()
        page = self.client.get(
            "/cabinet/documents/act?start=2035-12-31&end=2035-01-01"
        )
        self.assertEqual(page.status_code, 200)
        self.assertIn("даты переставлены", page.text)
        self.assertIn("с 01.01.2035 по 31.12.2035", page.text)
        self.assertIn('name="viewport"', page.text)

    def test_act_is_for_admin_only(self) -> None:
        _, _, _, manager, _ = make_client(admin=False)
        self.assertEqual(manager.get("/cabinet/documents/act").status_code, 403)

    # ---------- меню ----------

    def test_nav_marks_current_page(self) -> None:
        catalog = self.client.get("/cabinet/catalog")
        self.assertRegex(catalog.text, r'<a href="/cabinet/catalog" class="active">')
        cart = self.client.get("/cabinet/cart")
        self.assertRegex(cart.text, r'<a href="/cabinet/cart" class="active">')

    # ---------- API 1С ----------

    def test_settlements_rejects_garbage(self) -> None:
        headers = {"X-API-Key": settings.api_key}
        bad_number = self.client.post(
            "/cabinet/api/1c/settlements",
            json={"company_id": self.company["id"], "balance": "много"},
            headers=headers,
        )
        self.assertEqual(bad_number.status_code, 422)
        bad_status = self.client.post(
            "/cabinet/api/1c/settlements",
            json={"company_id": self.company["id"], "status": "zzz"},
            headers=headers,
        )
        self.assertEqual(bad_status.status_code, 422)
        ok = self.client.post(
            "/cabinet/api/1c/settlements",
            json={"company_id": self.company["id"], "balance": "1000.50", "debt": "250"},
            headers=headers,
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(Decimal(self.cabinet.company(self.company["id"])["balance"]), Decimal("1000.50"))


if __name__ == "__main__":
    unittest.main()
