"""Личный кабинет клиента: вход, каталог, корзина, заказы, изоляция, 1С-заглушки."""

import support  # общий стенд: изолированные данные, сеть запрещена

import re
import time
import unittest
import uuid
from decimal import Decimal
from urllib.parse import unquote

from fastapi.testclient import TestClient

from kpbot.cabinet import CLIENT_COOKIE
from kpbot.cabinet_store import CabinetStore
from kpbot.security import csrf_for
from kpbot.store import Store
from kpbot.web import app, pipeline, settings

supplier = Store(settings.db_path)
pipeline.ensure_price_list()
STOCK_SKU = supplier.price_items()[0]
SUPPLIER_CSRF = ""


def csrf_from(html: str) -> str:
    marker = 'name="csrf_token" value="'
    start = html.index(marker) + len(marker)
    return html[start : html.index('"', start)]


def make_company(admin: bool = True):
    cabinet = CabinetStore(settings.db_path)
    suffix = uuid.uuid4().hex[:8]
    company = cabinet.create_company(f"ООО Тест-{suffix}", inn="7700000000")
    password = "password1"
    user = cabinet.create_user(company["id"], email=f"admin-{suffix}@test.ru",
                               password=password, role="client_admin" if admin else "client_manager")
    return cabinet, company, user, password


def _reset_csrf(client, token: str) -> str:
    """CSRF-токен формы сброса: с раунда 2 POST /cabinet/reset без него отклоняется."""
    page = client.get(f"/cabinet/reset?t={token}")
    marker = 'name="csrf_token" value="'
    start = page.text.index(marker) + len(marker)
    return page.text[start : page.text.index('"', start)]


class CabinetBase(unittest.TestCase):
    def setUp(self) -> None:
        self.cabinet, self.company, self.user, self.password = make_company()
        self.client = TestClient(app, follow_redirects=False)
        response = self.client.post("/cabinet/login",
                                    data={"email": self.user["email"], "password": self.password})
        self.assertEqual(response.status_code, 303)
        self.csrf = csrf_for(settings.session_secret, self.client.cookies.get(CLIENT_COOKIE))
        self.cabinet.set_pack(STOCK_SKU.sku, 10)
        self.cabinet.set_price(self.company["id"], STOCK_SKU.sku, "1.00")
        supplier.replace_stock([(STOCK_SKU.sku, "100", STOCK_SKU.unit, "Основной склад")])


class LoginTest(CabinetBase):
    def test_wrong_password(self) -> None:
        fresh = TestClient(app, follow_redirects=False)
        response = fresh.post("/cabinet/login",
                              data={"email": self.user["email"], "password": "wrongpass1"})
        self.assertEqual(response.status_code, 401)

    def test_blocked_company_cannot_login(self) -> None:
        self.cabinet.set_company_status(self.company["id"], "blocked")
        fresh = TestClient(app, follow_redirects=False)
        response = fresh.post("/cabinet/login",
                              data={"email": self.user["email"], "password": self.password})
        self.assertEqual(response.status_code, 403)
        self.assertIn("приостановлен", response.text)

    def test_expired_session_is_explained(self) -> None:
        """Сессия кончилась — на форме входа объяснение, а не молчание (B-074)."""
        fresh = TestClient(app, follow_redirects=False)
        fresh.cookies.set(CLIENT_COOKIE, "expired-token")
        response = fresh.get("/cabinet")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/cabinet/login?e=expired")
        page = fresh.get(response.headers["location"])
        self.assertEqual(page.status_code, 200)
        self.assertIn("сессия истекла", page.text)

    def test_login_without_cookie_has_no_message(self) -> None:
        fresh = TestClient(app, follow_redirects=False)
        response = fresh.get("/cabinet")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/cabinet/login")
        page = fresh.get("/cabinet/login")
        self.assertNotIn("сессия истекла", page.text)

    def test_manager_has_no_finance(self) -> None:
        manager, company, user, password = make_company(admin=False)
        fresh = TestClient(app, follow_redirects=False)
        fresh.post("/cabinet/login", data={"email": user["email"], "password": password})
        page = fresh.get("/cabinet")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("Кредитный лимит", page.text)
        admin_page = self.client.get("/cabinet")
        self.assertIn("Кредитный лимит", admin_page.text)


class CabinetHeaderTest(CabinetBase):
    """«Выйти» в кабинете — вне прокручиваемого меню, как в интерфейсе поставщика."""

    def test_logout_is_outside_scrolling_nav(self) -> None:
        html = self.client.get("/cabinet/catalog").text
        nav_start = html.index('<nav class="nav cabinet-nav">')
        nav_end = html.index("</nav>", nav_start)
        self.assertNotIn("/cabinet/logout", html[nav_start:nav_end])
        self.assertIn('class="inline nav-exit"', html)
        self.assertGreater(html.index('class="inline nav-exit"'), nav_end)


class CatalogCartOrderTest(CabinetBase):
    def test_catalog_shows_personal_price_and_pack(self) -> None:
        page = self.client.get("/cabinet/catalog")
        self.assertEqual(page.status_code, 200)
        self.assertIn(STOCK_SKU.sku, page.text)
        self.assertIn("ваша цена", page.text)
        self.assertIn("10", page.text)  # кратность

    def test_cart_rounds_to_pack_and_creates_order(self) -> None:
        self.client.post("/cabinet/cart/add",
                         data={"csrf_token": self.csrf, "sku": STOCK_SKU.sku, "qty": "15"})
        cart = self.client.get("/cabinet/cart")
        self.assertIn("20", cart.text)

        response = self.client.post("/cabinet/orders",
                                    data={"csrf_token": self.csrf, "comment": "доставка до 12"})
        self.assertEqual(response.status_code, 303)
        order_id = response.headers["location"].split("/orders/")[1].split("?")[0]
        order = self.cabinet.order(order_id)
        self.assertEqual(order["status"], "pending")
        self.assertEqual(order["comment"], "доставка до 12")
        self.assertEqual(Decimal(order["total"]), Decimal("24.40"))  # 20 × 1 ₽ + НДС 22%
        self.assertTrue(order["rfq_id"])
        rfq = supplier.get_rfq(order["rfq_id"])
        self.assertEqual(rfq["status"], "draft_ready")
        self.assertEqual(supplier.get_quote(order["rfq_id"])["total"], "24.40")
        self.assertEqual(self.cabinet.cart_items(self.user["id"]), [])

    def test_stock_limit_is_enforced(self) -> None:
        self.client.post("/cabinet/cart/add",
                         data={"csrf_token": self.csrf, "sku": STOCK_SKU.sku, "qty": "200"})
        before = len(self.cabinet.list_orders(self.company["id"]))
        response = self.client.post("/cabinet/orders", data={"csrf_token": self.csrf})
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", response.headers["location"])
        self.assertIn("на складе", unquote(response.headers["location"]))
        self.assertEqual(len(self.cabinet.list_orders(self.company["id"])), before)

    def test_csrf_required(self) -> None:
        response = self.client.post("/cabinet/cart/add",
                                    data={"sku": STOCK_SKU.sku, "qty": "10"})
        self.assertEqual(response.status_code, 403)


class InclusiveDeliveryOrderTest(CabinetBase):
    """Итог заказа в ЛК совпадает с КП, даже если цены уже с НДС и есть доставка."""

    def setUp(self) -> None:
        super().setUp()
        supplier.set_settings({"prices_include_vat": "1", "delivery_price": "122.00"})
        self.addCleanup(
            lambda: supplier.set_settings({"prices_include_vat": "", "delivery_price": ""})
        )
        self.cabinet.set_price(self.company["id"], STOCK_SKU.sku, "122.00")

    def test_order_total_matches_generated_quote(self) -> None:
        self.client.post(
            "/cabinet/cart/add",
            data={"csrf_token": self.csrf, "sku": STOCK_SKU.sku, "qty": "10"},
        )
        cart = self.client.get("/cabinet/cart")
        self.assertEqual(cart.status_code, 200)
        self.assertIn("Сумма с НДС по товарам", cart.text)
        self.assertIn("1 220,00", cart.text)
        response = self.client.post("/cabinet/orders", data={"csrf_token": self.csrf})
        self.assertEqual(response.status_code, 303)
        order_id = response.headers["location"].split("/orders/")[1].split("?")[0]
        order = self.cabinet.order(order_id)
        quote = supplier.get_quote(order["rfq_id"])
        self.assertEqual(Decimal(order["total"]), Decimal(quote["total"]))
        # 1220 с НДС + 122 доставка с НДС = 1342, а не 1488 (НДС дважды).
        self.assertEqual(Decimal(order["total"]), Decimal("1342.00"))
        self.assertEqual(quote["prices_include_vat"], 1)
        self.assertEqual(quote["delivery_vat"], "22.00")

        doc = self.client.get(f"/cabinet/orders/{order_id}/doc/invoice")
        self.assertEqual(doc.status_code, 200)
        self.assertIn("Доставка", doc.text)
        self.assertIn("1 100,00", doc.text)  # 1000 товары без НДС + 100 доставка без НДС
        self.assertIn("1 342,00", doc.text)


class IsolationTest(CabinetBase):
    def test_other_company_cannot_open_order(self) -> None:
        self.client.post("/cabinet/cart/add",
                         data={"csrf_token": self.csrf, "sku": STOCK_SKU.sku, "qty": "10"})
        created = self.client.post("/cabinet/orders", data={"csrf_token": self.csrf})
        order_id = created.headers["location"].split("/orders/")[1].split("?")[0]

        _, _, other_user, other_password = make_company(admin=False)
        other = TestClient(app, follow_redirects=False)
        other.post("/cabinet/login", data={"email": other_user["email"], "password": other_password})
        page = other.get(f"/cabinet/orders/{order_id}")
        self.assertEqual(page.status_code, 404)
        self.assertNotIn(order_id, page.text)
        self.assertEqual(CabinetStore(settings.db_path).list_orders(other_user["company_id"]), [])


class PasswordChangeTest(CabinetBase):
    def test_password_change_revokes_sessions(self) -> None:
        page = self.client.get("/cabinet/password")
        self.assertEqual(page.status_code, 200)
        # в токене время с точностью до секунды — ждём смену секунды
        time.sleep(1.1)
        changed = self.client.post(
            "/cabinet/password",
            data={
                "csrf_token": self.csrf,
                "current": self.password,
                "new": "new-password-1",
                "repeat": "new-password-1",
            },
        )
        self.assertEqual(changed.status_code, 303)
        self.assertEqual(self.client.get("/cabinet").status_code, 303)

        fresh = TestClient(app, follow_redirects=False)
        old = fresh.post(
            "/cabinet/login", data={"email": self.user["email"], "password": self.password}
        )
        self.assertEqual(old.status_code, 401)
        new = fresh.post(
            "/cabinet/login", data={"email": self.user["email"], "password": "new-password-1"}
        )
        self.assertEqual(new.status_code, 303)

    def test_wrong_current_password_is_rejected(self) -> None:
        response = self.client.post(
            "/cabinet/password",
            data={
                "csrf_token": self.csrf,
                "current": "wrong-pass-1",
                "new": "new-password-1",
                "repeat": "new-password-1",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("неверен", response.text)

    def test_password_mismatch_is_rejected(self) -> None:
        response = self.client.post(
            "/cabinet/password",
            data={
                "csrf_token": self.csrf,
                "current": self.password,
                "new": "new-password-1",
                "repeat": "other-password-1",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("не совпадают", response.text)


class PasswordResetTest(CabinetBase):
    def test_reset_link_sets_new_password(self) -> None:
        token = self.cabinet.create_password_reset(self.user["id"])
        page = self.client.get(f"/cabinet/reset?t={token}")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Новый пароль", page.text)

        csrf = _reset_csrf(self.client, token)
        response = self.client.post(
            "/cabinet/reset",
            data={"csrf_token": csrf, "token": token, "new": "reset-pass-1",
                  "repeat": "reset-pass-1"},
        )
        self.assertEqual(response.status_code, 303)

        fresh = TestClient(app, follow_redirects=False)
        new = fresh.post(
            "/cabinet/login", data={"email": self.user["email"], "password": "reset-pass-1"}
        )
        self.assertEqual(new.status_code, 303)
        old = fresh.post(
            "/cabinet/login", data={"email": self.user["email"], "password": self.password}
        )
        self.assertEqual(old.status_code, 401)

    def test_token_is_single_use(self) -> None:
        token = self.cabinet.create_password_reset(self.user["id"])
        self.assertIsNotNone(self.cabinet.consume_password_reset(token))
        self.assertIsNone(self.cabinet.consume_password_reset(token))
        csrf = _reset_csrf(self.client, token)
        reused = self.client.post(
            "/cabinet/reset",
            data={"csrf_token": csrf, "token": token, "new": "reset-pass-1",
                  "repeat": "reset-pass-1"},
        )
        self.assertEqual(reused.status_code, 400)
        self.assertIn("недействительна", reused.text)

    def test_broken_link_shows_error_not_form(self) -> None:
        page = self.client.get("/cabinet/reset?t=broken-token")
        self.assertEqual(page.status_code, 400)
        self.assertIn("недействительна", page.text)
        self.assertNotIn("Сохранить пароль", page.text)

    def test_forgot_answers_same_for_unknown_email(self) -> None:
        known = self.client.post("/cabinet/forgot", data={"email": self.user["email"]})
        unknown = self.client.post("/cabinet/forgot", data={"email": "nobody@example.ru"})
        self.assertEqual(known.status_code, 200)
        self.assertEqual(unknown.status_code, 200)
        self.assertIn("Если такой адрес есть", known.text)
        self.assertIn("Если такой адрес есть", unknown.text)

    def test_short_password_is_rejected(self) -> None:
        token = self.cabinet.create_password_reset(self.user["id"])
        csrf = _reset_csrf(self.client, token)
        response = self.client.post(
            "/cabinet/reset",
            data={"csrf_token": csrf, "token": token, "new": "short", "repeat": "short"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("короче", response.text)


class AdminAndDocsTest(CabinetBase):
    def _order(self) -> str:
        self.client.post("/cabinet/cart/add",
                         data={"csrf_token": self.csrf, "sku": STOCK_SKU.sku, "qty": "10"})
        created = self.client.post("/cabinet/orders", data={"csrf_token": self.csrf})
        return created.headers["location"].split("/orders/")[1].split("?")[0]

    def _supplier(self) -> TestClient:
        client = TestClient(app, follow_redirects=False)
        client.post("/ui/login", data={"password": settings.ui_password})
        return client

    def test_supplier_creates_client_and_orders_visible(self) -> None:
        admin = self._supplier()
        page = admin.get("/ui/admin?tab=clients")
        token = csrf_from(page.text)
        suffix = uuid.uuid4().hex[:6]
        response = admin.post("/ui/admin/clients", data={
            "csrf_token": token,
            "name": f"ООО Новый-{suffix}",
            "email": f"new-{suffix}@test.ru",
            "role": "client_admin",
        })
        # пароль показывается в теле ответа, а не в адресе (чтобы не утёк в логи)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Покажите один раз", response.text)
        password = re.search(r"пароль: ([A-Za-z0-9_\-]+)", response.text).group(1)
        fresh = TestClient(app, follow_redirects=False)
        login = fresh.post("/cabinet/login",
                           data={"email": f"new-{suffix}@test.ru", "password": password})
        self.assertEqual(login.status_code, 303)

        order_id = self._order()
        admin_page = admin.get("/ui/admin?tab=orders")
        self.assertIn(self.cabinet.order(order_id)["number"], admin_page.text)
        self.assertIn("заявка", admin_page.text)

    def test_status_is_visible_to_client(self) -> None:
        order_id = self._order()
        admin = self._supplier()
        token = csrf_from(admin.get("/ui/admin?tab=orders").text)
        response = admin.post(f"/ui/admin/orders/{order_id}/status",
                              data={"csrf_token": token, "status": "shipped"})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.cabinet.order(order_id)["status"], "shipped")
        page = self.client.get(f"/cabinet/orders/{order_id}")
        self.assertIn("Отгружен", page.text)

    def test_status_change_is_logged_for_client(self) -> None:
        order_id = self._order()
        admin = self._supplier()
        token = csrf_from(admin.get("/ui/admin?tab=orders").text)
        changed = admin.post(
            f"/ui/admin/orders/{order_id}/status",
            data={"csrf_token": token, "status": "shipped"},
        )
        self.assertEqual(changed.status_code, 303)
        events = self.cabinet.recent_order_events(self.company["id"])
        self.assertTrue(events)
        self.assertEqual(events[0]["status"], "shipped")
        dashboard = self.client.get("/cabinet")
        self.assertIn("Что происходит с заказами", dashboard.text)
        self.assertIn("Отгружен", dashboard.text)

    def test_forbidden_transition_is_explained_not_500(self) -> None:
        # Регрессия: order_transition_error ссылался на несозданное имя
        # ORDER_STATUS_LABELS, и любой запрещённый переход отдавал 500 вместо
        # объяснения — в админке и в API для 1С.
        order_id = self._order()
        admin = self._supplier()
        token = csrf_from(admin.get("/ui/admin?tab=orders").text)
        self.assertEqual(
            admin.post(
                f"/ui/admin/orders/{order_id}/status",
                data={"csrf_token": token, "status": "shipped"},
            ).status_code,
            303,
        )
        back = admin.post(
            f"/ui/admin/orders/{order_id}/status",
            data={"csrf_token": token, "status": "pending"},
        )
        self.assertEqual(back.status_code, 303)
        self.assertIn("нельзя перевести", unquote(back.headers["location"]))
        self.assertEqual(self.cabinet.order(order_id)["status"], "shipped")

    def test_same_status_is_not_an_error(self) -> None:
        # Форма приходит с выбранным текущим статусом: «нажал кнопку» не должно
        # давать ошибку, письмо клиенту и лишнее событие в истории заказа.
        order_id = self._order()
        admin = self._supplier()
        token = csrf_from(admin.get("/ui/admin?tab=orders").text)
        before = len(self.cabinet.recent_order_events(self.company["id"], limit=100))
        response = admin.post(
            f"/ui/admin/orders/{order_id}/status",
            data={"csrf_token": token, "status": "pending"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("статус уже", unquote(response.headers["location"]))
        self.assertEqual(
            len(self.cabinet.recent_order_events(self.company["id"], limit=100)), before
        )

    def test_terminal_status_has_no_status_form(self) -> None:
        order_id = self._order()
        admin = self._supplier()
        token = csrf_from(admin.get("/ui/admin?tab=orders").text)
        admin.post(
            f"/ui/admin/orders/{order_id}/status",
            data={"csrf_token": token, "status": "shipped"},
        )
        page = admin.get("/ui/admin?tab=orders")
        self.assertIn("переходов нет", page.text)

    def test_1c_api_forbidden_transition_is_409(self) -> None:
        order_id = self._order()
        client = TestClient(app, follow_redirects=False)
        headers = {"X-API-Key": settings.api_key}
        shipped = client.post(
            f"/cabinet/api/1c/orders/{order_id}/status",
            json={"status": "shipped"},
            headers=headers,
        )
        self.assertEqual(shipped.status_code, 200)
        refused = client.post(
            f"/cabinet/api/1c/orders/{order_id}/status",
            json={"status": "pending"},
            headers=headers,
        )
        self.assertEqual(refused.status_code, 409)
        self.assertIn("нельзя", refused.json()["error"])
        # повторная выгрузка того же статуса — идемпотентна
        again = client.post(
            f"/cabinet/api/1c/orders/{order_id}/status",
            json={"status": "shipped"},
            headers=headers,
        )
        self.assertEqual(again.status_code, 200)
        self.assertTrue(again.json().get("unchanged"))

    def test_supplier_resets_client_password(self) -> None:
        admin = self._supplier()
        page = admin.get("/ui/admin?tab=clients")
        token = csrf_from(page.text)
        response = admin.post(
            f"/ui/admin/clients/{self.company['id']}/users/{self.user['id']}/password",
            data={"csrf_token": token},
        )
        self.assertEqual(response.status_code, 200)
        found = re.search(r"пароль: ([A-Za-z0-9_\-]+)", response.text)
        self.assertIsNotNone(found)
        new_password = found.group(1)

        fresh = TestClient(app, follow_redirects=False)
        login = fresh.post(
            "/cabinet/login", data={"email": self.user["email"], "password": new_password}
        )
        self.assertEqual(login.status_code, 303)
        # старый пароль больше не работает
        old = TestClient(app, follow_redirects=False).post(
            "/cabinet/login", data={"email": self.user["email"], "password": self.password}
        )
        self.assertEqual(old.status_code, 401)

    def test_supplier_blocks_and_restores_client_employee(self) -> None:
        # Уволенного сотрудника нужно отключать отдельно от компании: раньше
        # оставался только вариант «заблокировать всех» либо ничего.
        admin = self._supplier()
        token = csrf_from(admin.get("/ui/admin?tab=clients").text)
        company_id, user_id = self.company["id"], self.user["id"]

        blocked = admin.post(
            f"/ui/admin/clients/{company_id}/users/{user_id}/block", data={"csrf_token": token}
        )
        self.assertEqual(blocked.status_code, 303)
        self.assertIsNone(self.cabinet.user_by_id(user_id))
        fresh = TestClient(app, follow_redirects=False)
        self.assertEqual(
            fresh.post(
                "/cabinet/login", data={"email": self.user["email"], "password": self.password}
            ).status_code,
            401,
        )
        page = admin.get("/ui/admin?tab=clients")
        self.assertIn(f"/users/{user_id}/restore", page.text)
        self.assertIn("заблокирован", page.text)

        restored = admin.post(
            f"/ui/admin/clients/{company_id}/users/{user_id}/restore", data={"csrf_token": token}
        )
        self.assertEqual(restored.status_code, 303)
        self.assertIsNotNone(self.cabinet.user_by_id(user_id))
        self.assertEqual(
            fresh.post(
                "/cabinet/login", data={"email": self.user["email"], "password": self.password}
            ).status_code,
            303,
        )

    def test_block_client_employee_of_other_company_is_refused(self) -> None:
        _, _other_company, other_user, _ = make_company()
        admin = self._supplier()
        token = csrf_from(admin.get("/ui/admin?tab=clients").text)
        response = admin.post(
            f"/ui/admin/clients/{self.company['id']}/users/{other_user['id']}/block",
            data={"csrf_token": token},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("не найден", unquote(response.headers["location"]))
        # чужой сотрудник не тронут
        self.assertIsNotNone(self.cabinet.user_by_id(other_user["id"]))

    def test_supplier_fixes_client_requisites(self) -> None:
        # Реквизиты уходят в счёт и УПД: опечатку в ИНН, допущенную при создании,
        # должно быть чем исправить.
        admin = self._supplier()
        token = csrf_from(admin.get("/ui/admin?tab=clients").text)
        company_id = self.company["id"]
        response = admin.post(
            f"/ui/admin/clients/{company_id}/requisites",
            data={
                "csrf_token": token,
                "name": "ООО Исправленное",
                "inn": "7701234567",
                "kpp": "770101001",
            },
        )
        self.assertEqual(response.status_code, 303)
        company = self.cabinet.company(company_id)
        self.assertEqual(company["name"], "ООО Исправленное")
        self.assertEqual(company["inn"], "7701234567")
        self.assertEqual(company["kpp"], "770101001")

        empty = admin.post(
            f"/ui/admin/clients/{company_id}/requisites",
            data={"csrf_token": token, "name": "   ", "inn": "1"},
        )
        self.assertEqual(empty.status_code, 303)
        self.assertIn("пустым", unquote(empty.headers["location"]))
        self.assertEqual(self.cabinet.company(company_id)["name"], "ООО Исправленное")
        self.assertEqual(self.cabinet.company(company_id)["inn"], "7701234567")

    def test_order_shows_supplier_request_status(self) -> None:
        order_id = self._order()
        page = self.client.get(f"/cabinet/orders/{order_id}")
        self.assertIn("Заявка поставщику", page.text)
        self.assertIn("КП готово", page.text)

    def test_repeat_order_requires_csrf(self) -> None:
        order_id = self._order()
        response = self.client.post(f"/cabinet/orders/{order_id}/repeat")
        self.assertEqual(response.status_code, 403)

    def test_catalog_reports_total_and_page(self) -> None:
        page = self.client.get("/cabinet/catalog")
        self.assertIn("Найдено:", page.text)
        self.assertIn("показаны", page.text)

    def test_documents_and_act(self) -> None:
        order_id = self._order()
        doc = self.client.get(f"/cabinet/orders/{order_id}/doc/invoice")
        self.assertEqual(doc.status_code, 200)
        self.assertIn(self.cabinet.order(order_id)["number"], doc.text)
        self.assertIn("Всего к оплате", doc.text)
        self.assertIn("НДС", doc.text)
        # дата документа — ДД.ММ.ГГГГ, а не срез ISO-строки 2026-11-28
        self.assertRegex(doc.text, r"от \d{2}\.\d{2}\.\d{4}")
        self.assertNotRegex(doc.text, r"от \d{4}-\d{2}-\d{2}")
        # реквизиты не настроены в тестовой базе — документ обязан сказать это прямо
        self.assertIn("Банковские реквизиты не заполнены", doc.text)

        upd = self.client.get(f"/cabinet/orders/{order_id}/doc/upd")
        self.assertEqual(upd.status_code, 200)
        self.assertIn("Универсальный передаточный документ", upd.text)
        self.assertIn("Главный бухгалтер", upd.text)

        self.cabinet.update_status(order_id, "shipped")
        act = self.client.get("/cabinet/documents/act")
        self.assertIn("Акт сверки", act.text)
        self.assertIn("за период с", act.text)
        self.assertIn("Оборот за период", act.text)
        self.assertRegex(act.text, r"за период с \d{2}\.\d{2}\.\d{4}")
        self.assertNotRegex(act.text, r"за период с \d{4}-\d{2}-\d{2}")

        empty = self.client.get("/cabinet/documents/act?start=2035-01-01&end=2035-12-31")
        self.assertIn("за выбранный период заказов нет", empty.text)

        self.cabinet.update_status(order_id, "cancelled")
        cancelled = self.client.get("/cabinet/documents/act")
        self.assertIn("Отменённые заказы", cancelled.text)

        _, _, manager, password = make_company(admin=False)
        fresh = TestClient(app, follow_redirects=False)
        fresh.post("/cabinet/login", data={"email": manager["email"], "password": password})
        self.assertEqual(fresh.get("/cabinet/documents/act").status_code, 403)

    def test_act_counts_only_shipped(self) -> None:
        """Акт сверки — по отгруженным: «в обработке» не оборот."""
        order_id = self._order()
        page = self.client.get("/cabinet/documents/act")
        self.assertIn("за выбранный период заказов нет", page.text)
        self.assertIn("Заказы в обработке (1)", page.text)

        self.cabinet.update_status(order_id, "shipped")
        page = self.client.get("/cabinet/documents/act")
        self.assertIn(self.cabinet.order(order_id)["number"], page.text)
        self.assertIn("Оборот за период", page.text)
        self.assertNotIn("Заказы в обработке", page.text)


class OneCStubTest(CabinetBase):
    def test_stock_and_prices_require_key(self) -> None:
        self.assertEqual(self.client.get("/cabinet/api/1c/stock").status_code, 401)
        ok = self.client.get("/cabinet/api/1c/stock", headers={"X-API-Key": settings.api_key})
        self.assertEqual(ok.status_code, 200)
        self.assertTrue(any(row["sku"] == STOCK_SKU.sku for row in ok.json()))
        prices = self.client.get("/cabinet/api/1c/prices", headers={"X-API-Key": settings.api_key})
        self.assertEqual(prices.status_code, 200)

    def test_settlements_update_finance(self) -> None:
        response = self.client.post(
            "/cabinet/api/1c/settlements",
            json={"company_id": self.company["id"], "balance": "1000", "debt": "250",
                  "credit_limit": "5000", "status": "active"},
            headers={"X-API-Key": settings.api_key},
        )
        self.assertEqual(response.status_code, 200)
        company = self.cabinet.company(self.company["id"])
        self.assertEqual(Decimal(company["debt"]), Decimal("250"))
        self.assertEqual(Decimal(company["balance"]), Decimal("1000"))

    def test_order_status_from_1c(self) -> None:
        self.client.post("/cabinet/cart/add",
                         data={"csrf_token": self.csrf, "sku": STOCK_SKU.sku, "qty": "10"})
        created = self.client.post("/cabinet/orders", data={"csrf_token": self.csrf})
        order_id = created.headers["location"].split("/orders/")[1].split("?")[0]
        response = self.client.post(
            f"/cabinet/api/1c/orders/{order_id}/status",
            json={"status": "processing"},
            headers={"X-API-Key": settings.api_key},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.cabinet.order(order_id)["status"], "processing")


if __name__ == "__main__":
    unittest.main()
