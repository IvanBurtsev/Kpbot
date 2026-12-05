"""HTTP-матрица ролей: каждый маршрут × каждая роль → ожидаемый код.

Зачем это отдельно от браузерного прохода (`scripts/e2e/pass.py`): тест
проверяет контракт доступа без браузера и без сети — быстро и в CI. Если
маршрут появился, а в матрице его нет, тест падает: «не описано» — это дыра,
а не «наверное, всё хорошо».

Правила ожиданий:
* без входа страницы интерфейса отдают 303 на форму входа;
* чужая роль получает 403, а не пустую страницу;
* битый/чужой id — 404, не 500;
* POST без CSRF-токена — 403 (кроме входа и API с ключом).

Отдельный тест сверяет список POST-маршрутов с наличием CSRF-проверки в коде:
новый POST без проверки не проскочит незамеченным.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import inspect
import os
import unittest
import uuid

_TMP = support.subdir("matrix")
os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")
os.environ.setdefault("KPBOT_PDF_ENABLED", "false")
os.environ.setdefault("KPBOT_ENV", "dev")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.cabinet_store import CabinetStore  # noqa: E402
from kpbot.web import app, pipeline, settings, store  # noqa: E402

ROLES = ("anonymous", "admin", "manager", "client_admin", "client_manager")


# ---------------------------------------------------------------------------
# Сбор маршрутов приложения (FastAPI 0.141 прячет include_router в обёртку).
# ---------------------------------------------------------------------------


def all_routes() -> dict[tuple[str, str], object]:
    found: dict[tuple[str, str], object] = {}

    def walk(routes):
        for route in routes:
            path = getattr(route, "path", None)
            methods = getattr(route, "methods", None)
            if path and methods:
                for method in methods:
                    if method in ("HEAD", "OPTIONS"):
                        continue
                    found.setdefault((method, path), route.endpoint)
            for attr in ("routes", "router", "original_router"):
                nested = getattr(route, attr, None)
                if nested is not None and getattr(nested, "routes", None) is not None:
                    walk(nested.routes)

    walk(app.routes)
    return found


# ---------------------------------------------------------------------------
# Ожидания. Ключ — (метод, шаблон пути) ровно как в приложении.
# ---------------------------------------------------------------------------

ANY = 200
LOGIN = 303
DENIED = 403
NOT_FOUND = 404

OK = {
    200: "200 — страница открыта",
    303: "303 — на форму входа",
    403: "403 — чужая роль",
    404: "404 — не найдено",
}

GET_MATRIX: dict[str, dict[str, int]] = {
    "/": {role: 307 for role in ROLES},
    "/healthz": {role: 200 for role in ROLES},
    "/favicon.ico": {role: 200 for role in ROLES},
    "/api/docs": {role: 200 for role in ROLES},
    "/redoc": {role: 303 for role in ROLES},
    "/api/openapi.json": {role: 200 for role in ROLES},
    "/api/v1/health": {role: 200 for role in ROLES},
    "/api/v1/rfqs/{rfq_id}": {role: 401 for role in ROLES},
    "/api/v1/stats": {role: 401 for role in ROLES},
    "/ui": {"anonymous": 303, "admin": 200, "manager": 200,
            "client_admin": 303, "client_manager": 303},
    "/ui/stats": {"anonymous": 303, "admin": 200, "manager": 200,
                  "client_admin": 303, "client_manager": 303},
    "/ui/report": {"anonymous": 303, "admin": 200, "manager": 200,
                   "client_admin": 303, "client_manager": 303},
    "/ui/review": {"anonymous": 303, "admin": 200, "manager": 200,
                   "client_admin": 303, "client_manager": 303},
    # Счётчик для открытой вкладки: отдаёт только число, без входа — 401 JSON,
    # а не страница входа (это запрос из JS, а не переход человека).
    "/ui/inbox/count": {"anonymous": 401, "admin": 200, "manager": 200,
                        "client_admin": 401, "client_manager": 401},
    "/ui/prices": {"anonymous": 303, "admin": 200, "manager": 200,
                   "client_admin": 303, "client_manager": 303},
    "/ui/prices/export.xlsx": {"anonymous": 303, "admin": 200, "manager": 200,
                               "client_admin": 303, "client_manager": 303},
    "/ui/prices/search": {"anonymous": 303, "admin": 200, "manager": 200,
                          "client_admin": 303, "client_manager": 303},
    "/ui/prices/new": {"anonymous": 303, "admin": 200, "manager": 403,
                       "client_admin": 303, "client_manager": 303},
    "/ui/prices/edit": {"anonymous": 303, "admin": 404, "manager": 403,
                        "client_admin": 303, "client_manager": 303},
    "/ui/setup": {"anonymous": 303, "admin": 200, "manager": 403,
                  "client_admin": 303, "client_manager": 303},
    "/ui/settings": {"anonymous": 303, "admin": 200, "manager": 403,
                     "client_admin": 303, "client_manager": 303},
    "/ui/admin": {"anonymous": 303, "admin": 200, "manager": 403,
                  "client_admin": 303, "client_manager": 303},
    "/ui/admin/users": {"anonymous": 303, "admin": 200, "manager": 403,
                        "client_admin": 303, "client_manager": 303},
    "/ui/admin/events": {"anonymous": 303, "admin": 200, "manager": 403,
                         "client_admin": 303, "client_manager": 303},
    "/ui/admin/learned": {"anonymous": 303, "admin": 200, "manager": 403,
                          "client_admin": 303, "client_manager": 303},
    "/ui/ops": {"anonymous": 303, "admin": 200, "manager": 403,
                "client_admin": 303, "client_manager": 303},
    "/ui/login": {"anonymous": 200, "admin": 303, "manager": 303,
                  "client_admin": 200, "client_manager": 200},
    "/ui/rfq/{rfq_id}": {"anonymous": 303, "admin": 200, "manager": 200,
                         "client_admin": 303, "client_manager": 303},
    "/ui/rfq/{rfq_id}/kp.html": {"anonymous": 303, "admin": 200, "manager": 200,
                                 "client_admin": 303, "client_manager": 303},
    "/ui/rfq/{rfq_id}/kp.docx": {"anonymous": 303, "admin": 200, "manager": 200,
                                 "client_admin": 303, "client_manager": 303},
    "/ui/rfq/{rfq_id}/kp-office": {"anonymous": 303, "admin": 200, "manager": 200,
                                   "client_admin": 303, "client_manager": 303},
    "/ui/rfq/{rfq_id}/kp.pdf": {"anonymous": 303, "admin": 404, "manager": 404,
                                "client_admin": 303, "client_manager": 303},
    "/ui/rfq/{rfq_id}/export.xlsx": {"anonymous": 303, "admin": 200, "manager": 200,
                                     "client_admin": 303, "client_manager": 303},
    "/cabinet": {"anonymous": 303, "admin": 303, "manager": 303,
                 "client_admin": 200, "client_manager": 200},
    "/cabinet/": {"anonymous": 303, "admin": 303, "manager": 303,
                  "client_admin": 200, "client_manager": 200},
    "/cabinet/catalog": {"anonymous": 303, "admin": 303, "manager": 303,
                         "client_admin": 200, "client_manager": 200},
    "/cabinet/cart": {"anonymous": 303, "admin": 303, "manager": 303,
                      "client_admin": 200, "client_manager": 200},
    "/cabinet/orders": {"anonymous": 303, "admin": 303, "manager": 303,
                        "client_admin": 200, "client_manager": 200},
    "/cabinet/login": {"anonymous": 200, "admin": 200, "manager": 200,
                       "client_admin": 303, "client_manager": 303},
    "/cabinet/forgot": {role: 200 for role in ROLES},
    "/cabinet/reset": {role: 200 for role in ROLES},
    "/cabinet/password": {"anonymous": 303, "admin": 303, "manager": 303,
                          "client_admin": 200, "client_manager": 200},
    "/cabinet/orders/{order_id}": {"anonymous": 303, "admin": 303, "manager": 303,
                                   "client_admin": 200, "client_manager": 200},
    "/cabinet/orders/{order_id}/doc/{kind}": {
        "anonymous": 303, "admin": 303, "manager": 303,
        "client_admin": 200, "client_manager": 403,
    },
    "/cabinet/documents/act": {"anonymous": 303, "admin": 303, "manager": 303,
                               "client_admin": 200, "client_manager": 403},
    "/cabinet/api/1c/stock": {role: 401 for role in ROLES},
    "/cabinet/api/1c/prices": {role: 401 for role in ROLES},
    "/cabinet/api/1c/orders": {role: 401 for role in ROLES},
}

# POST без CSRF-токена: интерфейс поставщика и кабинет должны ответить 403.
POST_MATRIX: dict[str, dict[str, int]] = {
    "/ui/login": {role: 0 for role in ROLES},  # проверяется отдельно (вход)
    "/ui/logout": {"anonymous": 303, "admin": 403, "manager": 403,
                   "client_admin": 303, "client_manager": 303},
    "/ui/upload": {"anonymous": 303, "admin": 403, "manager": 403,
                   "client_admin": 303, "client_manager": 303},
    "/ui/prices/upload": {"anonymous": 303, "admin": 403, "manager": 403,
                          "client_admin": 303, "client_manager": 303},
    "/ui/prices/stock": {"anonymous": 303, "admin": 403, "manager": 403,
                         "client_admin": 303, "client_manager": 303},
    "/ui/prices/from-1c": {"anonymous": 303, "admin": 403, "manager": 403,
                           "client_admin": 303, "client_manager": 303},
    "/ui/prices/stock-1c": {"anonymous": 303, "admin": 403, "manager": 403,
                            "client_admin": 303, "client_manager": 303},
    "/ui/prices/new": {"anonymous": 303, "admin": 403, "manager": 403,
                       "client_admin": 303, "client_manager": 303},
    "/ui/prices/edit": {"anonymous": 303, "admin": 403, "manager": 403,
                        "client_admin": 303, "client_manager": 303},
    "/ui/prices/delete": {"anonymous": 303, "admin": 403, "manager": 403,
                          "client_admin": 303, "client_manager": 303},
    "/ui/settings": {"anonymous": 303, "admin": 403, "manager": 403,
                     "client_admin": 303, "client_manager": 303},
    "/ui/setup/company": {"anonymous": 303, "admin": 403, "manager": 403,
                          "client_admin": 303, "client_manager": 303},
    "/ui/setup/price": {"anonymous": 303, "admin": 403, "manager": 403,
                        "client_admin": 303, "client_manager": 303},
    "/ui/setup/mail": {"anonymous": 303, "admin": 403, "manager": 403,
                       "client_admin": 303, "client_manager": 303},
    "/ui/ops/create": {"anonymous": 403, "admin": 403, "manager": 403,
                       "client_admin": 403, "client_manager": 403},
    "/ui/ops/switch": {"anonymous": 403, "admin": 403, "manager": 403,
                       "client_admin": 403, "client_manager": 403},
    "/ui/ops/status": {"anonymous": 403, "admin": 403, "manager": 403,
                       "client_admin": 403, "client_manager": 403},
    "/ui/ops/key": {"anonymous": 403, "admin": 403, "manager": 403,
                    "client_admin": 403, "client_manager": 403},
    "/ui/ops/delete": {"anonymous": 403, "admin": 403, "manager": 403,
                       "client_admin": 403, "client_manager": 403},
    "/ui/ops/delete": {"anonymous": 403, "admin": 403, "manager": 403,
                       "client_admin": 403, "client_manager": 403},
    "/ui/admin/users": {"anonymous": 303, "admin": 403, "manager": 403,
                        "client_admin": 303, "client_manager": 303},
    "/ui/admin/users/{user_id}/role": {"anonymous": 303, "admin": 403, "manager": 403,
                                       "client_admin": 303, "client_manager": 303},
    "/ui/admin/users/{user_id}/password": {"anonymous": 303, "admin": 403, "manager": 403,
                                           "client_admin": 303, "client_manager": 303},
    "/ui/admin/users/{user_id}/delete": {"anonymous": 303, "admin": 403, "manager": 403,
                                         "client_admin": 303, "client_manager": 303},
    "/ui/admin/users/{user_id}/restore": {"anonymous": 303, "admin": 403, "manager": 403,
                                          "client_admin": 303, "client_manager": 303},
    "/ui/admin/clients": {"anonymous": 303, "admin": 403, "manager": 403,
                          "client_admin": 303, "client_manager": 303},
    "/ui/admin/clients/{company_id}/requisites": {
        "anonymous": 303, "admin": 403, "manager": 403,
        "client_admin": 303, "client_manager": 303},
    "/ui/admin/clients/{company_id}/status": {
        "anonymous": 303, "admin": 403, "manager": 403,
        "client_admin": 303, "client_manager": 303},
    "/ui/admin/clients/{company_id}/users": {
        "anonymous": 303, "admin": 403, "manager": 403,
        "client_admin": 303, "client_manager": 303},
    "/ui/admin/clients/{company_id}/users/{user_id}/password": {
        "anonymous": 303, "admin": 403, "manager": 403,
        "client_admin": 303, "client_manager": 303},
    "/ui/admin/clients/{company_id}/users/{user_id}/block": {
        "anonymous": 303, "admin": 403, "manager": 403,
        "client_admin": 303, "client_manager": 303},
    "/ui/admin/clients/{company_id}/users/{user_id}/restore": {
        "anonymous": 303, "admin": 403, "manager": 403,
        "client_admin": 303, "client_manager": 303},
    "/ui/admin/orders/{order_id}/status": {
        "anonymous": 303, "admin": 403, "manager": 403,
        "client_admin": 303, "client_manager": 303},
    "/ui/admin/learned/forget": {"anonymous": 303, "admin": 403, "manager": 403,
                                 "client_admin": 303, "client_manager": 303},
    "/ui/rfq/{rfq_id}/approve": {"anonymous": 303, "admin": 403, "manager": 403,
                                 "client_admin": 303, "client_manager": 303},
    "/ui/rfq/{rfq_id}/reject": {"anonymous": 303, "admin": 403, "manager": 403,
                                "client_admin": 303, "client_manager": 303},
    "/ui/rfq/{rfq_id}/send": {"anonymous": 303, "admin": 403, "manager": 403,
                              "client_admin": 303, "client_manager": 303},
    "/ui/rfq/{rfq_id}/reprice": {"anonymous": 303, "admin": 403, "manager": 403,
                                 "client_admin": 303, "client_manager": 303},
    "/ui/rfq/{rfq_id}/assign": {"anonymous": 303, "admin": 403, "manager": 403,
                                "client_admin": 303, "client_manager": 303},
    "/ui/rfq/{rfq_id}/lines/add": {"anonymous": 303, "admin": 403, "manager": 403,
                                   "client_admin": 303, "client_manager": 303},
    "/ui/rfq/{rfq_id}/lines/{idx}/confirm": {
        "anonymous": 303, "admin": 403, "manager": 403,
        "client_admin": 303, "client_manager": 303},
    "/ui/rfq/{rfq_id}/lines/{idx}/update": {
        "anonymous": 303, "admin": 403, "manager": 403,
        "client_admin": 303, "client_manager": 303},
    "/ui/rfq/{rfq_id}/lines/{idx}/delete": {
        "anonymous": 303, "admin": 403, "manager": 403,
        "client_admin": 303, "client_manager": 303},
    "/ui/review/{rfq_id}/{idx}/remember": {
        "anonymous": 303, "admin": 403, "manager": 403,
        "client_admin": 303, "client_manager": 303},
    "/cabinet/login": {role: 0 for role in ROLES},  # проверяется отдельно
    "/cabinet/forgot": {role: 0 for role in ROLES},  # публичная форма, свой лимит
    "/cabinet/reset": {role: 0 for role in ROLES},   # нужен токен из письма
    "/cabinet/logout": {role: 403 for role in ROLES},
    "/cabinet/password": {"anonymous": 303, "admin": 303, "manager": 303,
                          "client_admin": 403, "client_manager": 403},
    "/cabinet/cart/add": {"anonymous": 303, "admin": 303, "manager": 303,
                          "client_admin": 403, "client_manager": 403},
    "/cabinet/cart/qty": {"anonymous": 303, "admin": 303, "manager": 303,
                          "client_admin": 403, "client_manager": 403},
    "/cabinet/cart/remove": {"anonymous": 303, "admin": 303, "manager": 303,
                             "client_admin": 403, "client_manager": 403},
    "/cabinet/orders": {"anonymous": 303, "admin": 303, "manager": 303,
                        "client_admin": 403, "client_manager": 403},
    "/cabinet/orders/{order_id}/repeat": {
        "anonymous": 303, "admin": 303, "manager": 303,
        "client_admin": 403, "client_manager": 403},
    "/api/v1/rfqs": {role: 401 for role in ROLES},
    "/api/v1/rfqs/{rfq_id}/approve": {role: 401 for role in ROLES},
    "/cabinet/api/1c/orders/{order_id}/status": {role: 401 for role in ROLES},
    "/cabinet/api/1c/settlements": {role: 401 for role in ROLES},
}

# POST без CSRF-проверки — только там, где её заменяет другой механизм.
CSRF_EXEMPT = {
    "/ui/login": "вход: same_origin + rate limit, сессии ещё нет",
    "/cabinet/login": "вход клиента: same_origin + rate limit, сессии ещё нет",
    "/cabinet/forgot": "восстановление пароля: только письмо, без cookie",
    "/api/v1/rfqs": "API: ключ X-API-Key, cookie не используется",
    "/api/v1/rfqs/{rfq_id}/approve": "API: ключ X-API-Key",
    "/cabinet/api/1c/orders/{order_id}/status": "API 1С: ключ X-API-Key",
    "/cabinet/api/1c/settlements": "API 1С: ключ X-API-Key",
}


class MatrixCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        suffix = uuid.uuid4().hex[:6]
        cls.admin_password = settings.ui_password
        cls.manager_email = f"matrix-manager-{suffix}@test.local"
        cls.manager_password = "matrix-manager-pass"
        try:
            store.create_user(
                email=cls.manager_email, password=cls.manager_password,
                role="manager", name="Матрица",
            )
        except Exception:  # noqa: BLE001 - пользователь мог остаться с прошлого прогона
            pass

        cls.rfq_id = pipeline.process_text(
            "уголок 50х50 — 10 шт", sender="matrix@example.ru", subject="Матрица ролей"
        ).rfq_id
        cls.bad_rfq = "0" * 32

        pipeline.ensure_price_list()
        cabinet = CabinetStore(settings.db_path)
        cls.company = cabinet.create_company(f"Матрица А {suffix}", inn="2634000001")
        cls.client_admin_email = f"matrix-client-{suffix}@test.local"
        cls.client_manager_email = f"matrix-client-manager-{suffix}@test.local"
        cls.client_password = "matrix-client-pass"
        cls.client_admin = cabinet.create_user(
            cls.company["id"], email=cls.client_admin_email,
            password=cls.client_password, role="client_admin", name="Клиент",
        )
        cls.client_manager = cabinet.create_user(
            cls.company["id"], email=cls.client_manager_email,
            password=cls.client_password, role="client_manager", name="Закупщик",
        )
        item = store.price_items()[0]
        cls.order = cabinet.create_order(
            company_id=cls.company["id"], created_by=cls.client_admin["id"],
            number=cabinet.next_number(), comment="матрица",
            total=str(item.price * 2), lines=[{
                "sku": item.sku, "name": item.name, "unit": item.unit,
                "qty": 2, "price": str(item.price), "amount": str(item.price * 2),
            }],
        )
        cls.foreign_company = cabinet.create_company(f"Матрица Б {suffix}")
        cls.foreign_order = cabinet.create_order(
            company_id=cls.foreign_company["id"], created_by="x",
            number=cabinet.next_number(), comment="чужая",
            total="1.00", lines=[{
                "sku": "X", "name": "Чужая", "unit": "шт",
                "qty": 1, "price": "1.00", "amount": "1.00",
            }],
        )
        # Второй пользователь нужен как id для маршрутов с user_id.
        cls.some_user_id = cls.client_admin["id"]

    def setUp(self) -> None:
        self.clients = {}
        self.clients["anonymous"] = TestClient(app, follow_redirects=False)
        for role in ("admin", "manager"):
            client = TestClient(app, follow_redirects=False)
            if role == "admin":
                client.post("/ui/login", data={"password": self.admin_password})
            else:
                client.post("/ui/login", data={
                    "email": self.manager_email, "password": self.manager_password,
                })
            self.clients[role] = client
        for role in ("client_admin", "client_manager"):
            client = TestClient(app, follow_redirects=False)
            email = self.client_admin_email if role == "client_admin" else self.client_manager_email
            response = client.post("/cabinet/login", data={
                "email": email, "password": self.client_password,
            })
            self.assertEqual(response.status_code, 303, f"вход {role}")
            self.clients[role] = client
        self.substitutions = {
            "rfq_id": self.rfq_id,
            "order_id": self.order["id"],
            "bad_rfq": self.bad_rfq,
            "kind": "invoice",
            "user_id": self.some_user_id,
            "company_id": self.company["id"],
            "idx": "1",
        }

    def resolve(self, template: str) -> str:
        path = template
        for key, value in self.substitutions.items():
            path = path.replace("{" + key + "}", str(value))
        return path

    # -- покрытие ---------------------------------------------------------
    def test_every_route_is_in_the_matrix(self) -> None:
        routes = all_routes()
        for method, expected in (("GET", GET_MATRIX), ("POST", POST_MATRIX)):
            actual = {path for (verb, path) in routes if verb == method}
            self.assertEqual(
                actual, set(expected),
                f"{method}: не описаны в матрице {sorted(actual - set(expected))}; "
                f"лишние в матрице {sorted(set(expected) - actual)}",
            )
        # Параметризованный doc/{kind} должен проверяться на всех видах ниже.

    # -- GET --------------------------------------------------------------
    def test_get_matrix(self) -> None:
        for template, per_role in GET_MATRIX.items():
            path = self.resolve(template)
            for role in ROLES:
                expected = per_role[role]
                with self.subTest(path=template, role=role):
                    response = self.clients[role].get(path)
                    self.assertEqual(
                        response.status_code, expected,
                        f"{role} GET {path}: {response.status_code}, ожидался {expected} "
                        f"({OK.get(expected, '')}); тело: {response.text[:160]}",
                    )

    # -- POST без CSRF ----------------------------------------------------
    def test_post_without_csrf_is_rejected(self) -> None:
        for template, per_role in POST_MATRIX.items():
            path = self.resolve(template)
            for role in ROLES:
                expected = per_role[role]
                if expected == 0:  # публичная форма, проверяется отдельно
                    continue
                with self.subTest(path=template, role=role):
                    response = self.clients[role].post(path, data={})
                    self.assertEqual(
                        response.status_code, expected,
                        f"{role} POST {path}: {response.status_code}, ожидался {expected}; "
                        f"тело: {response.text[:160]}",
                    )

    # -- CSRF-инвентаризация ----------------------------------------------
    def test_post_routes_have_csrf_or_documented_exemption(self) -> None:
        routes = all_routes()
        unprotected: set[str] = set()
        for (method, path), endpoint in routes.items():
            if method != "POST":
                continue
            try:
                source = inspect.getsource(endpoint)
            except (OSError, TypeError):  # встроенная функция — проверяем по имени
                source = ""
            if not any(
                token in source
                for token in ("verify_csrf", "verified_form", "_check_csrf", "csrf_for")
            ):
                unprotected.add(path)
        self.assertEqual(
            unprotected, set(CSRF_EXEMPT),
            "POST без CSRF: "
            f"новые {sorted(unprotected - set(CSRF_EXEMPT))}; "
            f"исключения, где CSRF уже есть {sorted(set(CSRF_EXEMPT) - unprotected)}",
        )

    # -- API --------------------------------------------------------------
    def test_api_key_opens_own_data_only(self) -> None:
        headers = {"X-API-Key": settings.api_key}
        rfq = self.clients["anonymous"].get(f"/api/v1/rfqs/{self.rfq_id}", headers=headers)
        self.assertEqual(rfq.status_code, 200)
        self.assertEqual(rfq.json()["rfq"]["id"], self.rfq_id)
        stats = self.clients["anonymous"].get("/api/v1/stats", headers=headers)
        self.assertEqual(stats.status_code, 200)
        self.assertIn("rfqs", stats.json())
        bad = self.clients["anonymous"].get(f"/api/v1/rfqs/{self.bad_rfq}", headers=headers)
        self.assertEqual(bad.status_code, 404)
        # Ключ владельца не должен приниматься как ключ чужого клиента.
        foreign = self.clients["anonymous"].get(
            "/api/v1/stats",
            headers={**headers, "X-Tenant": "no-such-tenant"},
        )
        self.assertIn(foreign.status_code, (401, 404))
        self.assertNotIn("Traceback", foreign.text)

    # -- битые id ---------------------------------------------------------
    def test_bad_ids_are_404_not_500(self) -> None:
        templates = [
            "/ui/rfq/{bad}",
            "/ui/rfq/{bad}/kp.html",
            "/ui/rfq/{bad}/export.xlsx",
            "/cabinet/orders/{bad}",
            "/cabinet/orders/{bad}/doc/invoice",
        ]
        for template in templates:
            path = template.replace("{bad}", self.bad_rfq)
            for role in ("admin", "manager", "client_admin", "client_manager"):
                with self.subTest(path=path, role=role):
                    response = self.clients[role].get(path)
                    self.assertNotEqual(response.status_code, 500, f"{role} {path}")
                    self.assertIn(response.status_code, (303, 403, 404), f"{role} {path}")
                    self.assertNotIn("Traceback", response.text)

    # -- чужие данные -----------------------------------------------------
    def test_foreign_company_order_is_404(self) -> None:
        for role in ("client_admin", "client_manager"):
            response = self.clients[role].get(
                f"/cabinet/orders/{self.foreign_order['id']}"
            )
            self.assertEqual(response.status_code, 404, role)
            document = self.clients[role].get(
                f"/cabinet/orders/{self.foreign_order['id']}/doc/invoice"
            )
            # 403 — финансовый документ закрыт роли закупщика; 404 — чужой заказ.
            self.assertIn(document.status_code, (403, 404), role)

    # -- документы заказа ------------------------------------------------
    def test_order_documents_by_role(self) -> None:
        order_id = self.order["id"]
        cases = {
            "invoice": {"client_admin": 200, "client_manager": 403},
            "upd": {"client_admin": 200, "client_manager": 403},
            "kp": {"client_admin": 200, "client_manager": 200},
            "nope": {"client_admin": 404, "client_manager": 404},
        }
        for kind, expectations in cases.items():
            for role, expected in expectations.items():
                with self.subTest(kind=kind, role=role):
                    response = self.clients[role].get(
                        f"/cabinet/orders/{order_id}/doc/{kind}"
                    )
                    self.assertEqual(
                        response.status_code, expected,
                        f"{role} {kind}: {response.status_code}; {response.text[:120]}",
                    )

    # -- login ------------------------------------------------------------
    def test_login_rejects_wrong_password_and_allows_manager(self) -> None:
        client = TestClient(app, follow_redirects=False)
        bad = client.post("/ui/login", data={"email": self.manager_email, "password": "нет"})
        self.assertEqual(bad.status_code, 303, bad.text)
        self.assertIn("/ui/login?e=bad", bad.headers["location"])
        good = client.post("/ui/login", data={
            "email": self.manager_email, "password": self.manager_password,
        })
        self.assertEqual(good.status_code, 303)
        self.assertIn("kpbot_session", good.cookies)


if __name__ == "__main__":
    unittest.main()
