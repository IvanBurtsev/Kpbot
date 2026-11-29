"""Кабинет клиента, раунд 2: корзина при битой цене, CSRF сброса пароля, кэш PDF.

Каждый тест соответствует дефекту из docs/AUDIT_CABINET_R2_2026-11-29.md.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import sqlite3
import unittest
import uuid
from decimal import Decimal

from fastapi.testclient import TestClient

from kpbot.cabinet import CLIENT_COOKIE, _doc_pdf_path
from kpbot.cabinet_store import CabinetStore
from kpbot.security import csrf_for
from kpbot.store import Store
from kpbot.web import app, pipeline, settings

supplier = Store(settings.db_path)
pipeline.ensure_price_list()
SKU = supplier.price_items()[0]


def make_client():
    cabinet = CabinetStore(settings.db_path)
    suffix = uuid.uuid4().hex[:8]
    company = cabinet.create_company(f"ООО Корзина-{suffix}", inn="7700000000")
    password = "password1"
    user = cabinet.create_user(
        company["id"],
        email=f"cart-{suffix}@test.ru",
        password=password,
        role="client_admin",
    )
    client = TestClient(app, follow_redirects=False)
    assert client.post(
        "/cabinet/login", data={"email": user["email"], "password": password}
    ).status_code == 303
    csrf = csrf_for(settings.session_secret, client.cookies.get(CLIENT_COOKIE))
    cabinet.set_pack(SKU.sku, 10)
    cabinet.set_price(company["id"], SKU.sku, "1000.00")
    supplier.replace_stock([(SKU.sku, "1000", SKU.unit, "Основной склад")])
    return cabinet, company, user, client, csrf


class CabinetR3Test(unittest.TestCase):
    def setUp(self) -> None:
        self.cabinet, self.company, self.user, self.client, self.csrf = make_client()

    # ---------- корзина и персональные цены ----------

    def _break_price(self) -> None:
        """Битая цена прямо в базе: так выглядели данные, записанные до проверки."""
        with sqlite3.connect(settings.db_path) as conn:
            conn.execute(
                "UPDATE cabinet_prices SET price = ? WHERE sku = ?", ("-5", SKU.sku)
            )

    def test_cart_survives_invalid_price(self) -> None:
        # Отрицательная персональная цена валила /cabinet/cart в 500: ошибка в
        # данных поставщика выключала покупателю оформление заказа.
        self.client.post(
            "/cabinet/cart/add", data={"csrf_token": self.csrf, "sku": SKU.sku, "qty": "10"}
        )
        self._break_price()
        response = self.client.get("/cabinet/cart")
        self.assertEqual(response.status_code, 200)
        self.assertIn("не рассчитывается", response.text)
        self.assertNotIn("Внутренняя ошибка", response.text)
        # кнопка оформления не показывается, пока позиция не убрана
        self.assertNotIn('action="/cabinet/orders"', response.text)

    def test_empty_cart_message_stays(self) -> None:
        response = self.client.get("/cabinet/cart")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Корзина пуста", response.text)

    def test_cart_totals_still_visible(self) -> None:
        self.client.post(
            "/cabinet/cart/add", data={"csrf_token": self.csrf, "sku": SKU.sku, "qty": "10"}
        )
        response = self.client.get("/cabinet/cart")
        self.assertIn("10 000,00", response.text)
        self.assertIn("2 200,00", response.text)  # НДС 22 %
        self.assertIn("12 200,00", response.text)  # итого
        self.assertIn('action="/cabinet/orders"', response.text)

    def test_set_price_rejects_negative(self) -> None:
        with self.assertRaises(ValueError):
            self.cabinet.set_price(self.company["id"], SKU.sku, "-5")
        self.assertEqual(
            Decimal(self.cabinet.price_map(self.company["id"])[SKU.sku]), Decimal("1000.00")
        )

    def test_set_price_rejects_garbage(self) -> None:
        for value in ("много", "nan", "inf"):
            with self.assertRaises(ValueError, msg=value):
                self.cabinet.set_price(self.company["id"], SKU.sku, value)
        self.assertEqual(
            Decimal(self.cabinet.price_map(self.company["id"])[SKU.sku]), Decimal("1000.00")
        )

    def test_set_price_accepts_zero_and_decimal(self) -> None:
        self.cabinet.set_price(self.company["id"], SKU.sku, "0")
        self.assertEqual(Decimal(self.cabinet.price_map(self.company["id"])[SKU.sku]), Decimal("0"))
        self.cabinet.set_price(self.company["id"], SKU.sku, Decimal("1234.56"))
        self.assertEqual(Decimal(self.cabinet.price_map(self.company["id"])[SKU.sku]), Decimal("1234.56"))

    # ---------- сброс пароля ----------

    def test_reset_requires_csrf(self) -> None:
        # POST /cabinet/reset менял пароль без проверки токена: инвариант
        # «CSRF на всех POST» здесь не выполнялся.
        token = self.cabinet.create_password_reset(self.user["id"])
        stranger = TestClient(app, follow_redirects=False)
        response = stranger.post(
            "/cabinet/reset",
            data={"token": token, "new": "hacked-pass", "repeat": "hacked-pass"},
        )
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(self.cabinet.authenticate(self.user["email"], "hacked-pass"))
        self.assertIsNotNone(self.cabinet.authenticate(self.user["email"], "password1"))

    def test_reset_works_with_csrf(self) -> None:
        token = self.cabinet.create_password_reset(self.user["id"])
        page = self.client.get(f"/cabinet/reset?t={token}")
        self.assertIn('name="csrf_token"', page.text)
        csrf = page.text.split('name="csrf_token" value="')[1].split('"')[0]
        response = self.client.post(
            "/cabinet/reset",
            data={"csrf_token": csrf, "token": token, "new": "fresh-pass", "repeat": "fresh-pass"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIsNotNone(self.cabinet.authenticate(self.user["email"], "fresh-pass"))

    # ---------- кэш PDF документов ----------

    def test_pdf_name_follows_content(self) -> None:
        html_path = settings.out_dir / "doc" / "cabinet-x-invoice.html"
        first = _doc_pdf_path(html_path, "a" * 12)
        second = _doc_pdf_path(html_path, "b" * 12)
        self.assertNotEqual(first, second)
        self.assertIn("invoice", first.name)

    def _make_order(self) -> str:
        self.client.post(
            "/cabinet/cart/add", data={"csrf_token": self.csrf, "sku": SKU.sku, "qty": "10"}
        )
        response = self.client.post("/cabinet/orders", data={"csrf_token": self.csrf})
        self.assertEqual(response.status_code, 303)
        return response.headers["location"].split("?")[0].rsplit("/", 1)[-1]

    def test_stale_pdf_is_not_served(self) -> None:
        # Старый файл кэша (по прежней схеме имени) не должен подменять документ.
        order_id = self._make_order()
        response = self.client.get(f"/cabinet/orders/{order_id}/doc/invoice")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Счёт на оплату", response.text)

        from kpbot.pipeline import tenant_out_dir

        out_dir = tenant_out_dir(settings, settings.db_path)
        out_dir.mkdir(parents=True, exist_ok=True)
        stale = out_dir / f"cabinet-{order_id}-invoice.pdf"
        stale.write_bytes(b"%PDF-1.4 old invoice " + b"x" * 2000)
        response = self.client.get(f"/cabinet/orders/{order_id}/doc/invoice")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Счёт на оплату", response.text)
        self.assertNotIn("application/pdf", response.headers.get("content-type", ""))

    def test_pdf_cache_is_rebuilt_after_requisites_change(self) -> None:
        """Кэш PDF не должен отдавать счёт со старыми реквизитами поставщика."""
        import kpbot.cabinet as cabinet_module
        from kpbot.store import Store

        order_id = self._make_order()
        supplier = Store(settings.db_path)
        first_name = f"ООО До-{uuid.uuid4().hex[:6]}"
        second_name = f"ООО После-{uuid.uuid4().hex[:6]}"
        supplier.set_settings({"company_name": first_name})

        original_convert = cabinet_module.html_to_pdf
        original_pdf = settings.pdf_enabled

        def fake_pdf(html_path, pdf_path):
            pdf_path.write_bytes(b"%PDF-1.4\n" + html_path.read_bytes())
            return True, "ok"

        cabinet_module.html_to_pdf = fake_pdf
        settings.pdf_enabled = True
        try:
            first = self.client.get(f"/cabinet/orders/{order_id}/doc/invoice")
            self.assertEqual(first.status_code, 200)
            self.assertIn("application/pdf", first.headers.get("content-type", ""))
            self.assertIn(first_name.encode("utf-8"), first.content)

            supplier.set_settings({"company_name": second_name})
            second = self.client.get(f"/cabinet/orders/{order_id}/doc/invoice")
            self.assertEqual(second.status_code, 200)
            self.assertIn(second_name.encode("utf-8"), second.content)
            self.assertNotIn(first_name.encode("utf-8"), second.content)
            self.assertNotEqual(first.content, second.content)
        finally:
            cabinet_module.html_to_pdf = original_convert
            settings.pdf_enabled = original_pdf


if __name__ == "__main__":
    unittest.main()
