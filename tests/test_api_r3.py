"""API, раунд 3: ошибки — JSON на любом входе, выгрузка заказов страницами.

Каждый тест соответствует дефекту из docs/AUDIT_API_2026-11-29.md.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import unittest
from unittest.mock import patch

os.environ["KPBOT_API_KEY"] = "test-key"
os.environ["KPBOT_UI_PASSWORD"] = "test-pass"
os.environ["KPBOT_SESSION_SECRET"] = "test-secret"

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.cabinet_store import CabinetStore  # noqa: E402
from kpbot.web import app, settings  # noqa: E402

KEY = {"X-API-Key": "test-key"}


def make_order(cabinet: CabinetStore, company_id: str, number: str, created_at: str) -> None:
    order = cabinet.create_order(
        company_id=company_id,
        created_by="test",
        number=number,
        comment="",
        total="100.00",
        lines=[{"sku": "E-1", "name": "Ёлка", "unit": "шт", "qty": "1",
                "price": "100.00", "amount": "100.00"}],
    )
    with cabinet._connect() as conn, conn:
        conn.execute(
            "UPDATE cabinet_orders SET created_at = ? WHERE id = ?", (created_at, order["id"])
        )


class ApiR3Test(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.loud = TestClient(app, follow_redirects=False, raise_server_exceptions=False)

    def test_unhandled_error_in_api_is_json(self) -> None:
        # Раньше необработанная ошибка отдавала HTML-страницу на /api/*:
        # интеграция разбирала тело как JSON и падала на разборе ошибки.
        with patch("kpbot.web.store.stats", side_effect=RuntimeError("падение")):
            response = self.loud.get("/api/v1/stats", headers=KEY)
        self.assertEqual(response.status_code, 500)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))
        body = response.json()
        self.assertIn("внутренняя ошибка", body["detail"])
        self.assertTrue(body["request_id"])
        self.assertNotIn("Traceback", response.text)
        self.assertEqual(response.headers["x-request-id"], body["request_id"])

    def test_unhandled_error_in_ui_is_still_a_page(self) -> None:
        self.loud.post("/ui/login", data={"password": settings.ui_password})
        with patch("kpbot.web.store.stats", side_effect=RuntimeError("падение")):
            response = self.loud.get("/ui/admin?tab=state")
        self.assertEqual(response.status_code, 500)
        self.assertIn("text/html", response.headers["content-type"])
        self.assertIn("Внутренняя ошибка", response.text)

    def test_cabinet_api_unauthorized_is_json(self) -> None:
        # 1С получала голый текст «unauthorized» вместо JSON.
        for path in ("/cabinet/api/1c/stock", "/cabinet/api/1c/prices", "/cabinet/api/1c/orders"):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 401, path)
            self.assertTrue(
                response.headers["content-type"].startswith("application/json"), path
            )
            self.assertFalse(response.json()["ok"], path)
            self.assertIn("ключ", response.json()["error"], path)

    def test_cabinet_api_wrong_tenant_is_json(self) -> None:
        response = self.client.get("/cabinet/api/1c/orders", headers={"X-Tenant": "no-such-tenant"})
        self.assertEqual(response.status_code, 401)
        self.assertTrue(response.headers["content-type"].startswith("application/json"))

    def test_cabinet_api_orders_are_paged(self) -> None:
        # Без страниц 1С видела только 200 последних заказов и о старых не узнавала.
        cabinet = CabinetStore(settings.db_path)
        company = cabinet.create_company("ООО Страницы-1С")
        base = "2026-11-20T10:00:0{}Z"
        for index in range(5):
            make_order(cabinet, company["id"], f"ЛК-ТЕСТ-{index}", base.format(index))

        first = self.client.get("/cabinet/api/1c/orders?limit=2", headers=KEY)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(len(first.json()), 2)
        total = int(first.headers["x-total-count"])
        self.assertGreaterEqual(total, 5)
        self.assertEqual(first.headers["x-has-more"], "true")

        second = self.client.get("/cabinet/api/1c/orders?limit=2&offset=2", headers=KEY)
        self.assertEqual(second.status_code, 200)
        first_ids = [item["id"] for item in first.json()]
        second_ids = [item["id"] for item in second.json()]
        self.assertFalse(set(first_ids) & set(second_ids), "страницы не должны пересекаться")

    def test_cabinet_api_orders_bad_limit_does_not_500(self) -> None:
        for query in ("limit=abc", "limit=-5", "offset=мусор", "limit=100000"):
            response = self.client.get(f"/cabinet/api/1c/orders?{query}", headers=KEY)
            self.assertEqual(response.status_code, 200, query)

    def test_cabinet_api_orders_default_page_size_kept(self) -> None:
        # По умолчанию — те же 200, что и раньше: старые интеграции не ломаются.
        response = self.client.get("/cabinet/api/1c/orders", headers=KEY)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(response.json()), 200)
        self.assertIn("x-total-count", response.headers)
        self.assertIn("x-has-more", response.headers)


if __name__ == "__main__":
    unittest.main()
