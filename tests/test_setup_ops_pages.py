"""Страницы «Подключение» и «Клиенты» (владелец): права, почта, откаты, даты.

Регрессии аудита 29.11.2026:
  * «почта готова» означала только SMTP, хотя шаг обещает приём заявок;
  * страница показывала общий ящик .env вместо ящика клиента;
  * владелец, войдя в базу клиента, не мог вернуться в «Клиенты»;
  * пауза текущего клиента выбрасывала владельца на вход;
  * статус клиента и ключ API менялись без проверки значения и без подтверждения;
  * половина клиента оставалась в реестре, если администратор не завёлся;
  * дата создания клиента печаталась как ISO-срез.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import re
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

from fastapi.testclient import TestClient

from kpbot.store import Store
from kpbot.web import app, registry, settings, store

CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


def _csrf(client: TestClient, path: str = "/ui/ops") -> str:
    page = client.get(path)
    assert page.status_code == 200, page.status_code
    match = CSRF_RE.search(page.text)
    assert match, f"csrf не найден на {path}"
    return match.group(1)


def _login(client: TestClient, email: str = "", password: str | None = None) -> None:
    data = {"password": password or settings.ui_password}
    if email:
        data["email"] = email
    client.post("/ui/login", data=data, follow_redirects=False)


def _owner_client() -> tuple[TestClient, str]:
    """Клиент с настоящей сессией владельца (не общий пароль)."""
    email = f"owner-{uuid.uuid4().hex[:8]}@example.ru"
    store.create_user(email=email, password="owner-pass-1", role="admin", name="Владелец")
    client = TestClient(app, follow_redirects=False)
    _login(client, email, "owner-pass-1")
    return client, email


def _make_tenant(name: str) -> dict:
    tenant_id = uuid.uuid4().hex[:12]
    path = settings.tenants_dir / f"{tenant_id}.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    tenant = registry.create(name, path, tenant_id=tenant_id)
    Store(path).init_schema()
    return tenant


def _flash(response) -> str:
    """Сообщение из Location: браузер показывает его раскодированным."""
    return unquote(response.headers.get("location", ""))


def _switch(client: TestClient, tenant_id: str):
    token = _csrf(client)
    return client.post(
        "/ui/ops/switch", data={"csrf_token": token, "tenant_id": tenant_id}
    )


class SetupPageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        _login(self.client)

    def test_company_step_rejects_empty_name(self) -> None:
        before = store.get_settings().get("company_name", "")
        token = _csrf(self.client, "/ui/setup")
        response = self.client.post(
            "/ui/setup/company", data={"csrf_token": token, "name": "  ", "inn": "7701234567"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("название компании обязательно", response.text)
        self.assertEqual(store.get_settings().get("company_name", ""), before)

    def test_logo_problems_are_reported_not_silent(self) -> None:
        """Логотип не сохранился — это видно жёлтым, а не «реквизиты сохранены»."""
        token = _csrf(self.client, "/ui/setup")
        big = b"\x89PNG\r\n\x1a\n" + b"0" * (300 * 1024)
        response = self.client.post(
            "/ui/setup/company",
            data={"csrf_token": token, "name": "ООО Логотип", "email": "box@example.ru"},
            files={"logo": ("logo.png", big, "image/png")},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("warning=", response.headers["location"])
        page = self.client.get(response.headers["location"]).text
        self.assertIn("логотип", page)
        self.assertIn('class="warn"', page)
        self.assertEqual(store.get_settings().get("company_logo", ""), "")

        wrong = self.client.post(
            "/ui/setup/company",
            data={"csrf_token": token, "name": "ООО Логотип", "email": "box@example.ru"},
            files={"logo": ("note.txt", b"hello", "text/plain")},
        )
        self.assertIn("warning=", wrong.headers["location"])

        small = b"\x89PNG\r\n\x1a\n" + b"0" * 1024
        ok = self.client.post(
            "/ui/setup/company",
            data={"csrf_token": token, "name": "ООО Логотип", "email": "box@example.ru"},
            files={"logo": ("logo.png", small, "image/png")},
        )
        self.assertNotIn("warning=", ok.headers["location"])
        self.assertTrue(store.get_settings().get("company_logo", ""), "логотип не сохранён")

    def test_company_step_rejects_broken_email(self) -> None:
        token = _csrf(self.client, "/ui/setup")
        response = self.client.post(
            "/ui/setup/company",
            data={"csrf_token": token, "name": "ООО Тест", "email": "не-почта"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("почта компании выглядит некорректно", response.text)

    def test_mail_check_talks_about_both_channels(self) -> None:
        token = _csrf(self.client, "/ui/setup")
        response = self.client.post("/ui/setup/mail", data={"csrf_token": token})
        self.assertEqual(response.status_code, 200)
        self.assertIn("приём:", response.text)
        self.assertIn("отправка:", response.text)
        # в стенде почта не настроена — не должно быть зелёного «готово»
        self.assertIn("не настроен", response.text)
        self.assertIn("выключена", response.text)

    def test_setup_shows_tenant_mailbox_not_global_env(self) -> None:
        tenant = _make_tenant(f"Почта {uuid.uuid4().hex[:6]}")
        Store(Path(tenant["db_path"])).set_settings(
            {
                "mail_imap_host": "imap.tenant.example",
                "mail_imap_user": "box@tenant.example",
                "mail_imap_folder": "Заявки",
            }
        )
        owner, _ = _owner_client()
        switched = _switch(owner, tenant["id"])
        self.assertEqual(switched.status_code, 303)

        page = owner.get("/ui/setup")
        self.assertEqual(page.status_code, 200)
        self.assertIn("imap.tenant.example", page.text)
        self.assertIn("box@tenant.example", page.text)
        self.assertIn("Заявки", page.text)

    def test_mail_state_requires_receive_and_send(self) -> None:
        from kpbot.web import mail_state, setup_state

        state = mail_state()
        self.assertFalse(state["imap_ready"], "в стенде нет ящика")
        self.assertFalse(state["smtp_ready"], "в стенде отправка выключена")
        self.assertFalse(setup_state()["done"])

        saved = store.get_settings()
        try:
            store.set_settings(
                {
                    "company_name": "ООО Тест",
                    "mail_imap_host": "imap.example",
                    "mail_imap_user": "box@example",
                    "mail_imap_password": "encrypted",
                }
            )
            state = mail_state()
            self.assertTrue(state["imap_ready"])
            self.assertFalse(state["smtp_ready"])
            self.assertFalse(setup_state()["done"], "приём без отправки — не «готово»")
        finally:
            with store._connect() as conn, conn:
                conn.execute("DELETE FROM app_settings")
            store.set_settings(saved)

    def test_done_is_true_only_when_both_channels_ready(self) -> None:
        from kpbot.web import setup_state

        ready = {
            "imap_ready": True, "smtp_ready": True, "mail_ready": True,
            "imap_credential": "пароль", "imap_host": "h", "imap_port": "993",
            "imap_user": "u", "imap_folder": "INBOX", "smtp_host": "s",
            "smtp_port": 587, "smtp_user": "u", "smtp_from": "u",
        }
        with patch("kpbot.web.mail_state", return_value=ready), \
                patch.object(store, "price_count", return_value=3), \
                patch.object(store, "get_settings", return_value={"company_name": "ООО"}):
            self.assertTrue(setup_state()["done"])


class OpsPageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client, self.owner_email = _owner_client()

    def test_ops_page_date_is_russian(self) -> None:
        page = self.client.get("/ui/ops")
        self.assertEqual(page.status_code, 200)
        self.assertRegex(page.text, r"\d{2}\.\d{2}\.\d{4}")
        self.assertNotRegex(page.text, r"20\d{2}-\d{2}-\d{2}")

    def test_create_rejects_duplicate_email(self) -> None:
        email = f"dup-{uuid.uuid4().hex[:8]}@example.ru"
        token = _csrf(self.client)
        first = self.client.post(
            "/ui/ops/create", data={"csrf_token": token, "name": "Первый", "email": email}
        )
        self.assertEqual(first.status_code, 200)
        before = len(registry.list())
        token = _csrf(self.client)
        second = self.client.post(
            "/ui/ops/create", data={"csrf_token": token, "name": "Второй", "email": email}
        )
        self.assertEqual(second.status_code, 303)
        self.assertIn("уже используется", _flash(second))
        self.assertEqual(len(registry.list()), before)

    def test_create_rejects_broken_email(self) -> None:
        token = _csrf(self.client)
        before = len(registry.list())
        response = self.client.post(
            "/ui/ops/create",
            data={"csrf_token": token, "name": "Без почты", "email": "not-an-email"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("корректная почта", _flash(response))
        self.assertEqual(len(registry.list()), before)

    def test_failed_creation_leaves_no_tenant(self) -> None:
        name = f"Откат {uuid.uuid4().hex[:6]}"
        token = _csrf(self.client)
        with patch.object(Store, "create_user", side_effect=RuntimeError("boom")):
            response = self.client.post(
                "/ui/ops/create",
                data={"csrf_token": token, "name": name, "email": f"roll-{uuid.uuid4().hex[:6]}@example.ru"},
            )
        self.assertEqual(response.status_code, 303)
        self.assertIn("не создан", _flash(response))
        self.assertEqual([t for t in registry.list() if t["name"] == name], [])

    def test_switch_to_missing_db_is_refused(self) -> None:
        tenant = _make_tenant(f"Пропавшая {uuid.uuid4().hex[:6]}")
        Path(tenant["db_path"]).unlink()
        response = _switch(self.client, tenant["id"])
        self.assertEqual(response.status_code, 303)
        self.assertIn("не найдена", _flash(response))
        self.assertNotIn("kpbot_tenant", response.cookies)
        self.assertEqual(self.client.get("/ui").status_code, 200)

    def test_ops_page_marks_missing_db(self) -> None:
        tenant = _make_tenant(f"Нет файла {uuid.uuid4().hex[:6]}")
        Path(tenant["db_path"]).unlink()
        page = self.client.get("/ui/ops")
        self.assertIn("нет файла", page.text)
        self.assertIn(tenant["name"], page.text)

    def test_switch_to_paused_tenant_is_refused(self) -> None:
        tenant = _make_tenant(f"Пауза {uuid.uuid4().hex[:6]}")
        registry.set_status(tenant["id"], "paused")
        response = _switch(self.client, tenant["id"])
        self.assertEqual(response.status_code, 303)
        self.assertIn("приостановлен", _flash(response))
        self.assertNotIn("kpbot_tenant", response.cookies)
        # владелец остался в основной базе, а не на форме входа
        self.assertEqual(self.client.get("/ui").status_code, 200)

    def test_invalid_status_is_reported_not_500(self) -> None:
        tenant = _make_tenant(f"Статус {uuid.uuid4().hex[:6]}")
        token = _csrf(self.client)
        response = self.client.post(
            "/ui/ops/status",
            data={"csrf_token": token, "tenant_id": tenant["id"], "status": "zzz"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("active", _flash(response))
        self.assertEqual(registry.get(tenant["id"])["status"], "active")

    def test_unknown_tenant_status_is_reported(self) -> None:
        token = _csrf(self.client)
        response = self.client.post(
            "/ui/ops/status",
            data={"csrf_token": token, "tenant_id": "no-such", "status": "paused"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("не найден", _flash(response))

    def test_default_tenant_cannot_be_paused(self) -> None:
        token = _csrf(self.client)
        response = self.client.post(
            "/ui/ops/status",
            data={"csrf_token": token, "tenant_id": "default", "status": "paused"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("нельзя", _flash(response))
        self.assertEqual(registry.get("default")["status"], "active")

    def test_owner_can_return_to_ops_from_tenant(self) -> None:
        tenant = _make_tenant(f"Возврат {uuid.uuid4().hex[:6]}")
        self.assertEqual(_switch(self.client, tenant["id"]).status_code, 303)
        page = self.client.get("/ui/ops")
        self.assertEqual(page.status_code, 200, "из базы клиента «Клиенты» недоступны")
        self.assertIn(tenant["name"], page.text)
        self.assertIn("вы здесь", page.text)

        token = _csrf(self.client)
        back = self.client.post(
            "/ui/ops/switch", data={"csrf_token": token, "tenant_id": "default"}
        )
        self.assertEqual(back.status_code, 303)

    def test_pausing_current_tenant_returns_to_default(self) -> None:
        tenant = _make_tenant(f"Текущая {uuid.uuid4().hex[:6]}")
        self.assertEqual(_switch(self.client, tenant["id"]).status_code, 303)
        token = _csrf(self.client)
        response = self.client.post(
            "/ui/ops/status",
            data={"csrf_token": token, "tenant_id": tenant["id"], "status": "paused"},
        )
        self.assertEqual(response.status_code, 303)
        # кука клиента снята: следующий запрос — уже основная база, не форма входа
        page = self.client.get("/ui")
        self.assertEqual(page.status_code, 200)

    def test_key_is_shown_once_and_page_is_not_cached(self) -> None:
        tenant = _make_tenant(f"Ключ {uuid.uuid4().hex[:6]}")
        token = _csrf(self.client)
        response = self.client.post(
            "/ui/ops/key", data={"csrf_token": token, "tenant_id": tenant["id"]}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("kpb_", response.text)
        self.assertEqual(response.headers.get("cache-control"), "no-store")

    def test_ops_actions_require_csrf(self) -> None:
        tenant = _make_tenant(f"CSRF {uuid.uuid4().hex[:6]}")
        response = self.client.post(
            "/ui/ops/status", data={"tenant_id": tenant["id"], "status": "paused"}
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(registry.get(tenant["id"])["status"], "active")

    def test_manager_cannot_open_ops(self) -> None:
        email = f"mgr-ops-{uuid.uuid4().hex[:8]}@example.ru"
        store.create_user(email=email, password="managerpass", role="manager")
        manager = TestClient(app, follow_redirects=False)
        _login(manager, email, "managerpass")
        self.assertEqual(manager.get("/ui/ops").status_code, 403)


if __name__ == "__main__":
    unittest.main()
