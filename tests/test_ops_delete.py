"""Удаление клиента со страницы «Клиенты» (/ui/ops).

Проверяем не только «кнопка есть», но и последствия: реестр, ключ API, база,
папка документов и бэкап перед удалением. Основную базу удалить нельзя,
без CSRF и не владельцем — тоже.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import sqlite3
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

_TMP = support.subdir("ops_delete")
os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.pipeline import tenant_out_dir  # noqa: E402
from kpbot.security import csrf_for, make_user_session  # noqa: E402
from kpbot.store import Store  # noqa: E402
from kpbot.users import ROLE_MANAGER  # noqa: E402
from kpbot.web import TENANT_COOKIE, app, registry, settings, store  # noqa: E402


def csrf(client: TestClient) -> str:
    return csrf_for(settings.session_secret, client.cookies.get("kpbot_session"))


class OpsDeleteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": settings.ui_password})
        registry.ensure_default()
        self.created: list[dict] = []

    def tearDown(self) -> None:
        for tenant in self.created:
            try:
                registry.delete(tenant["id"])
            except Exception:  # noqa: BLE001 - уже удалён тестом
                pass
            path = Path(tenant["db_path"])
            for suffix in ("", "-wal", "-shm"):
                Path(str(path) + suffix).unlink(missing_ok=True)
        for backup in settings.data_dir.glob("backups/deleted-*.sqlite3"):
            backup.unlink(missing_ok=True)

    def make_tenant(self, name: str | None = None) -> dict:
        code = "del" + uuid.uuid4().hex[:8]
        path = _TMP / f"{code}.sqlite3"
        tenant = registry.create(name or f"Удаляемый-{code}", path, tenant_id=code)
        Store(path).init_schema()
        registry.issue_key(code)
        out = tenant_out_dir(settings, path)
        out.mkdir(parents=True, exist_ok=True)
        (out / "kp.html").write_text("документ клиента", encoding="utf-8")
        tenant["out_dir"] = out
        self.created.append(tenant)
        return tenant

    def test_page_has_delete_button_for_client(self) -> None:
        tenant = self.make_tenant("ООО Удаляемый")
        page = self.client.get("/ui/ops")
        self.assertEqual(page.status_code, 200)
        self.assertIn("/ui/ops/delete", page.text)
        self.assertIn(f'value="{tenant["id"]}"', page.text)
        self.assertIn("Удалить", page.text)
        # у основной базы кнопки удаления быть не должно
        default_row = page.text.split(f'<code>{tenant["id"]}</code>')[0]
        self.assertNotIn('action="/ui/ops/delete"', default_row.split('data-label="Действия"')[-1])

    def test_delete_requires_csrf(self) -> None:
        tenant = self.make_tenant()
        response = self.client.post("/ui/ops/delete", data={"tenant_id": tenant["id"]})
        self.assertEqual(response.status_code, 403)
        self.assertIsNotNone(registry.get(tenant["id"]))

    def test_delete_removes_registry_db_key_and_documents(self) -> None:
        tenant = self.make_tenant("ООО Насовсем")
        tenant_id = tenant["id"]
        self.assertTrue(Path(tenant["db_path"]).exists())
        response = self.client.post(
            "/ui/ops/delete",
            data={"csrf_token": csrf(self.client), "tenant_id": tenant_id},
        )
        self.assertEqual(response.status_code, 303, response.text)
        self.assertIsNone(registry.get(tenant_id), "клиент остался в реестре")
        self.assertFalse(Path(tenant["db_path"]).exists(), "файл базы остался")
        self.assertFalse(registry.verify_key(tenant_id, "любой"), "ключ клиента не удалён")
        self.assertFalse(tenant["out_dir"].exists(), "папка документов осталась")
        backups = list(settings.data_dir.glob(f"backups/deleted-{tenant_id}-*.sqlite3"))
        self.assertTrue(backups, "перед удалением не осталось копии базы")
        page = self.client.get("/ui/ops")
        self.assertNotIn("ООО Насовсем", page.text)

    def test_default_cannot_be_deleted(self) -> None:
        response = self.client.post(
            "/ui/ops/delete", data={"csrf_token": csrf(self.client), "tenant_id": "default"}
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("нельзя", unquote(response.headers.get("location", "")))
        self.assertIsNotNone(registry.get("default"))

    def test_unknown_client_reports_error(self) -> None:
        response = self.client.post(
            "/ui/ops/delete",
            data={"csrf_token": csrf(self.client), "tenant_id": "нет-такого"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("error=", response.headers.get("location", ""))

    def test_manager_cannot_delete(self) -> None:
        tenant = self.make_tenant()
        email = f"mgr-del-{uuid.uuid4().hex[:8]}@test.ru"
        store.create_user(email=email, password="managerpass", role=ROLE_MANAGER)
        manager = TestClient(app, follow_redirects=False)
        login = manager.post("/ui/login", data={"email": email, "password": "managerpass"})
        self.assertEqual(login.status_code, 303, login.text)
        response = manager.post(
            "/ui/ops/delete",
            data={"csrf_token": csrf(manager), "tenant_id": tenant["id"]},
        )
        self.assertEqual(response.status_code, 403)
        self.assertIsNotNone(registry.get(tenant["id"]))

    def test_backup_failure_keeps_client(self) -> None:
        tenant = self.make_tenant()
        with patch(
            "kpbot.web._backup_before_tenant_delete",
            side_effect=sqlite3.Error("диск недоступен"),
        ):
            response = self.client.post(
                "/ui/ops/delete",
                data={"csrf_token": csrf(self.client), "tenant_id": tenant["id"]},
            )
        self.assertEqual(response.status_code, 303)
        self.assertIn("копию", unquote(response.headers.get("location", "")))
        self.assertIsNotNone(registry.get(tenant["id"]), "клиент удалён без копии базы")

    def test_deleting_current_client_clears_tenant_cookie(self) -> None:
        tenant = self.make_tenant()
        store.ensure_default_admin(settings.ui_password)
        owner = TestClient(app, follow_redirects=False)
        login = owner.post(
            "/ui/login", data={"email": "admin@local", "password": settings.ui_password}
        )
        self.assertEqual(login.status_code, 303, login.text)
        owner.cookies.set(
            TENANT_COOKIE,
            make_user_session(settings.session_secret, tenant["id"], 86400),
        )
        response = owner.post(
            "/ui/ops/delete", data={"csrf_token": csrf(owner), "tenant_id": tenant["id"]}
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn(TENANT_COOKIE, response.headers.get("set-cookie", ""))


if __name__ == "__main__":
    unittest.main()
