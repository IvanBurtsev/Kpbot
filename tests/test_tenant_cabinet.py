"""Мультитенантность кабинета: вход по ссылке поставщика и своя база."""

import support  # общий стенд: изолированные данные, сеть запрещена

import unittest
import uuid

from fastapi.testclient import TestClient

from kpbot.cabinet_store import CabinetStore
from kpbot.store import Store
from kpbot.tenant_ctx import CLIENT_TENANT_COOKIE
from kpbot.web import app, registry, settings

TMP = support.subdir("tenant-cabinet")


class TenantCabinetTest(unittest.TestCase):
    def setUp(self) -> None:
        suffix = uuid.uuid4().hex[:8]
        self.path = TMP / f"tenant-{suffix}.sqlite3"
        self.tenant = registry.create(f"ООО Поставщик-{suffix}", self.path)
        self.company = CabinetStore(self.path).create_company(f"ООО Покупатель-{suffix}", inn="7700000000")
        self.password = "password1"
        self.user = CabinetStore(self.path).create_user(
            self.company["id"],
            email=f"client-{suffix}@test.ru",
            password=self.password,
            role="client_admin",
        )
        self.client = TestClient(app, follow_redirects=False)

    def test_login_by_supplier_link_uses_tenant_db(self) -> None:
        page = self.client.get(f"/cabinet/login?t={self.tenant['id']}")
        self.assertEqual(page.status_code, 200)
        self.assertIn(self.tenant["name"], page.text)

        response = self.client.post(
            "/cabinet/login",
            data={
                "email": self.user["email"],
                "password": self.password,
                "tenant": self.tenant["id"],
            },
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn(CLIENT_TENANT_COOKIE, response.cookies)
        self.assertEqual(response.cookies[CLIENT_TENANT_COOKIE].count("."), 2)

        dashboard = self.client.get("/cabinet")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(self.company["name"], dashboard.text)

        # Вход без кода проверяется отдельным тестом: он ищет базу по e-mail.

    def test_unknown_tenant_code_is_404(self) -> None:
        page = self.client.get("/cabinet/login?t=zzzzzzzz")
        self.assertEqual(page.status_code, 404)
        self.assertIn("не найден", page.text)

    def test_login_without_supplier_link_finds_tenant_by_email(self) -> None:
        # Клиент поставщика не обязан помнить ссылку с кодом: вход по e-mail
        # должен найти его базу, иначе пароль «неверный» при верном пароле.
        response = self.client.post(
            "/cabinet/login",
            data={"email": self.user["email"], "password": self.password},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn(CLIENT_TENANT_COOKIE, response.cookies)
        dashboard = self.client.get("/cabinet")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(self.company["name"], dashboard.text)

    def test_default_login_clears_stale_tenant_context(self) -> None:
        # Сначала входим в кабинет клиента поставщика — остаётся tenant-кука.
        self.client.post(
            "/cabinet/login",
            data={
                "email": self.user["email"],
                "password": self.password,
                "tenant": self.tenant["id"],
            },
        )
        self.assertIn(CLIENT_TENANT_COOKIE, self.client.cookies)

        suffix = uuid.uuid4().hex[:8]
        default_store = CabinetStore(settings.db_path)
        company = default_store.create_company(f"Основной покупатель-{suffix}")
        email = f"default-{suffix}@test.ru"
        default_store.create_user(
            company["id"], email=email, password="password1", role="client_admin"
        )
        response = self.client.post(
            "/cabinet/login", data={"email": email, "password": "password1"}
        )
        self.assertEqual(response.status_code, 303)
        # Кука прошлого клиента снята, а сессия основной базы работает.
        dashboard = self.client.get("/cabinet")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(company["name"], dashboard.text)

    def test_login_without_link_is_ambiguous_for_two_suppliers(self) -> None:
        other_path = TMP / f"tenant-other-{uuid.uuid4().hex[:8]}.sqlite3"
        registry.create(f"ООО Второй-{uuid.uuid4().hex[:8]}", other_path)
        other_company = CabinetStore(other_path).create_company("ООО Покупатель-2")
        CabinetStore(other_path).create_user(
            other_company["id"],
            email=self.user["email"],
            password="password2",
            role="client_admin",
        )
        response = self.client.post(
            "/cabinet/login",
            data={"email": self.user["email"], "password": self.password},
        )
        self.assertEqual(response.status_code, 409)
        self.assertIn("нескольких поставщиков", response.text)

    def test_paused_tenant_is_403_not_404(self) -> None:
        registry.set_status(self.tenant["id"], "paused")
        page = self.client.get(f"/cabinet/login?t={self.tenant['id']}")
        self.assertEqual(page.status_code, 403)
        self.assertIn("приостановлен", page.text)
        # POST по прямой ссылке тоже объясняет паузу, а не «не найдено».
        response = self.client.post(
            "/cabinet/login",
            data={
                "email": self.user["email"],
                "password": self.password,
                "tenant": self.tenant["id"],
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("приостановлен", response.text)

    def test_logout_clears_client_tenant_cookie(self) -> None:
        self.client.post(
            "/cabinet/login",
            data={"email": self.user["email"], "password": self.password, "tenant": self.tenant["id"]},
        )
        self.assertIn(CLIENT_TENANT_COOKIE, self.client.cookies)
        # Выход теперь проверяет CSRF, как и остальные формы кабинета.
        from kpbot.cabinet import CLIENT_COOKIE
        from kpbot.security import csrf_for

        token = csrf_for(settings.session_secret, self.client.cookies.get(CLIENT_COOKIE))
        response = self.client.post("/cabinet/logout", data={"csrf_token": token})
        self.assertEqual(response.status_code, 303)
        self.assertNotIn(CLIENT_TENANT_COOKIE, self.client.cookies)

    def test_api_uses_tenant_header(self) -> None:
        Store(self.path).replace_price_items([])
        # Ключ владельца не должен подставляться в чужой кабинет.
        owner = self.client.get(
            "/cabinet/api/1c/prices",
            headers={"X-API-Key": settings.api_key, "X-Tenant": self.tenant["id"]},
        )
        self.assertEqual(owner.status_code, 401)
        # Свой ключ клиента — работает.
        tenant_key = registry.issue_key(self.tenant["id"])
        headers = {"X-API-Key": tenant_key, "X-Tenant": self.tenant["id"]}
        response = self.client.get("/cabinet/api/1c/prices", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])
        self.assertEqual(
            self.client.get(
                "/cabinet/api/1c/prices",
                headers={"X-API-Key": tenant_key, "X-Tenant": "nope"},
            ).status_code,
            401,
        )


if __name__ == "__main__":
    unittest.main()
