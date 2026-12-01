"""Удаление клиента со страницы «Клиенты» (/ui/ops).

Проверяем не только «кнопка есть», но и последствия: реестр, ключ API, база,
папка документов и бэкап перед удалением. Основную базу удалить нельзя,
без CSRF и не владельцем — тоже.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import shutil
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
            if tenant.get("keep_db"):
                continue
            path = Path(tenant["db_path"])
            for suffix in ("", "-wal", "-shm"):
                candidate = Path(str(path) + suffix)
                try:
                    candidate.unlink(missing_ok=True)
                except OSError:
                    if candidate.is_dir():
                        shutil.rmtree(candidate, ignore_errors=True)
        for backup in settings.data_dir.glob("backups/deleted-*.sqlite3"):
            backup.unlink(missing_ok=True)

    def make_tenant(self, name: str | None = None) -> dict:
        code = "del" + uuid.uuid4().hex[:8]
        path = settings.tenants_dir / f"{code}.sqlite3"
        tenant = registry.create(name or f"Удаляемый-{code}", path, tenant_id=code)
        store = Store(path)
        store.init_schema()
        conn = sqlite3.connect(str(path))
        conn.execute("CREATE TABLE IF NOT EXISTS marker(v TEXT)")
        conn.execute("INSERT INTO marker VALUES ('клиент-на-месте')")
        conn.commit()
        conn.close()
        registry.issue_key(code)
        out = tenant_out_dir(settings, path)
        out.mkdir(parents=True, exist_ok=True)
        (out / "kp.html").write_text("документ клиента", encoding="utf-8")
        tenant["out_dir"] = out
        self.created.append(tenant)
        return tenant

    def register_row(self, name: str, path: Path, *, keep_db: bool = False) -> dict:
        code = "row" + uuid.uuid4().hex[:8]
        tenant = registry.create(name, path, tenant_id=code)
        tenant["keep_db"] = keep_db
        self.created.append(tenant)
        return tenant

    def delete(self, tenant_id: str):
        return self.client.post(
            "/ui/ops/delete",
            data={"csrf_token": csrf(self.client), "tenant_id": tenant_id},
        )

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
        after = owner.get("/ui")
        self.assertEqual(after.status_code, 303, "после удаления текущей базы нет 500/зависания")

    def test_main_database_under_other_id_is_protected(self) -> None:
        # Реестр мог сохранить основную базу под другим id: путь важнее id.
        alt = self.register_row("Основная под чужим id", settings.db_path, keep_db=True)
        response = self.delete(alt["id"])
        self.assertEqual(response.status_code, 303)
        self.assertIn("основную", unquote(response.headers.get("location", "")))
        self.assertIsNotNone(registry.get(alt["id"]), "основная база удалена под другим id")

    def test_shared_database_is_not_deleted(self) -> None:
        first = self.make_tenant("Первый")
        second = self.register_row("Второй на той же базе", Path(first["db_path"]))
        response = self.delete(first["id"])
        self.assertEqual(response.status_code, 303)
        self.assertIn("используется", unquote(response.headers.get("location", "")))
        self.assertIsNotNone(registry.get(first["id"]))
        self.assertIsNotNone(registry.get(second["id"]))
        self.assertTrue(Path(first["db_path"]).exists(), "файл общей базы удалён")

    def test_database_outside_clients_dir_is_not_deleted(self) -> None:
        path = _TMP / f"outside-{uuid.uuid4().hex[:8]}.sqlite3"
        Store(path).init_schema()
        row = self.register_row("База вне каталога", path)
        response = self.delete(row["id"])
        self.assertEqual(response.status_code, 303)
        self.assertIn("вне каталога", unquote(response.headers.get("location", "")))
        self.assertTrue(path.exists(), "файл вне каталога клиентов удалён")

    def test_symlink_database_is_not_deleted(self) -> None:
        target = settings.tenants_dir / f"sym-target-{uuid.uuid4().hex[:8]}.sqlite3"
        Store(target).init_schema()
        self.addCleanup(target.unlink, missing_ok=True)
        link = settings.tenants_dir / f"sym-link-{uuid.uuid4().hex[:8]}.sqlite3"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("символические ссылки недоступны в этой системе")
        row = self.register_row("Симлинк", link)
        response = self.delete(row["id"])
        self.assertEqual(response.status_code, 303)
        self.assertIn("символическ", unquote(response.headers.get("location", "")))
        self.assertTrue(link.exists(), "ссылка удалена")
        self.assertTrue(target.exists(), "цель ссылки удалена")

    def test_database_that_is_a_directory_is_not_deleted(self) -> None:
        path = settings.tenants_dir / f"dir-{uuid.uuid4().hex[:8]}.sqlite3"
        path.mkdir(parents=True)
        row = self.register_row("Каталог вместо базы", path)
        response = self.delete(row["id"])
        self.assertEqual(response.status_code, 303)
        self.assertIn("не файл", unquote(response.headers.get("location", "")))
        self.assertTrue(path.is_dir(), "каталог удалён")

    def test_documents_path_that_is_a_file_is_removed(self) -> None:
        tenant = self.make_tenant()
        shutil.rmtree(tenant["out_dir"], ignore_errors=True)
        tenant["out_dir"].write_text("не каталог", encoding="utf-8")
        response = self.delete(tenant["id"])
        self.assertEqual(response.status_code, 303)
        self.assertFalse(tenant["out_dir"].exists(), "файл на месте папки документов остался")

    def test_backup_is_valid_and_contains_client_data(self) -> None:
        tenant = self.make_tenant("С данными")
        response = self.delete(tenant["id"])
        self.assertEqual(response.status_code, 303)
        backups = list(settings.data_dir.glob(f"backups/deleted-{tenant['id']}-*.sqlite3"))
        self.assertEqual(len(backups), 1, f"ожидалась одна копия, найдено {len(backups)}")
        conn = sqlite3.connect(str(backups[0]))
        try:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(
                conn.execute("SELECT v FROM marker").fetchone()[0], "клиент-на-месте"
            )
        finally:
            conn.close()

    def test_only_target_files_are_removed(self) -> None:
        first = self.make_tenant("Первый")
        second = self.make_tenant("Второй")
        sentinel = second["out_dir"] / "keep.html"
        sentinel.write_text("не трогать", encoding="utf-8")
        response = self.delete(first["id"])
        self.assertEqual(response.status_code, 303)
        self.assertTrue(Path(second["db_path"]).exists(), "база второго клиента удалена")
        self.assertTrue(second["out_dir"].exists(), "папка второго клиента удалена")
        self.assertTrue(sentinel.exists(), "файл второго клиента удалён")
        self.assertIsNotNone(registry.get(second["id"]))

    def test_get_is_not_allowed(self) -> None:
        self.assertEqual(self.client.get("/ui/ops/delete").status_code, 405)

    def test_sql_injection_id_is_not_a_client(self) -> None:
        response = self.delete("' OR 1=1 --")
        self.assertEqual(response.status_code, 303)
        self.assertIn("не найден", unquote(response.headers.get("location", "")))
        self.assertIsNotNone(registry.get("default"))

    def test_second_delete_is_not_500(self) -> None:
        tenant = self.make_tenant()
        self.assertEqual(self.delete(tenant["id"]).status_code, 303)
        second = self.delete(tenant["id"])
        self.assertEqual(second.status_code, 303)
        self.assertIn("не", unquote(second.headers.get("location", "")))

    def test_tampered_id_does_not_escape_backup_dir(self) -> None:
        code = f"../evil{uuid.uuid4().hex[:6]}"
        path = settings.tenants_dir / f"tamper-{uuid.uuid4().hex[:6]}.sqlite3"
        Store(path).init_schema()
        row = self.register_row("Подменённый id", path)
        # переименовываем запись реестра на «злой» id, как будто её правили вручную
        with sqlite3.connect(str(settings.tenants_db_path)) as conn, conn:
            conn.execute("UPDATE tenants SET id = ? WHERE id = ?", (code, row["id"]))
        self.created.append({**row, "id": code})
        response = self.delete(code)
        self.assertEqual(response.status_code, 303)
        backups = list(settings.data_dir.glob("backups/deleted-*evil*.sqlite3"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].parent, settings.data_dir / "backups")
        self.assertNotIn("/", backups[0].name)
        self.assertNotIn("\\", backups[0].name)


if __name__ == "__main__":
    unittest.main()
