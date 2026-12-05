"""Админка: доступ только у администратора, защита последнего админа."""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import unittest
import uuid
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote

_TMP = support.subdir("admin_ui")
os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.users import ROLE_ADMIN, ROLE_MANAGER  # noqa: E402
from kpbot.web import app, pipeline, settings, store  # noqa: E402


def csrf_from(client: TestClient, url: str = "/ui/admin/users") -> str:
    page = client.get(url)
    marker = 'name="csrf_token" value="'
    start = page.text.index(marker) + len(marker)
    return page.text[start : page.text.index('"', start)]


class AdminPanelTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": settings.ui_password})
        store.ensure_default_admin(settings.ui_password)

    def test_dashboard_opens_for_admin(self) -> None:
        response = self.client.get("/ui/admin")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Админка", response.text)

    def test_manager_cannot_open_admin(self) -> None:
        try:
            store.create_user(email="mgr-admin-test@test.ru", password="managerpass", role=ROLE_MANAGER)
        except Exception:  # noqa: BLE001 - остался с прошлого прогона
            pass
        manager = TestClient(app, follow_redirects=False)
        manager.post("/ui/login", data={"email": "mgr-admin-test@test.ru", "password": "managerpass"})
        self.assertEqual(manager.get("/ui/admin").status_code, 403)
        self.assertEqual(manager.get("/ui/admin/users").status_code, 403)
        self.assertEqual(manager.get("/ui/admin/events").status_code, 403)

    def test_create_user_and_see_it_in_list(self) -> None:
        token = csrf_from(self.client)
        response = self.client.post(
            "/ui/admin/users",
            data={"email": "new-manager@test.ru", "name": "Новый", "password": "strongpass1", "role": "manager",
                  "csrf_token": token},
        )
        self.assertEqual(response.status_code, 303)
        page = self.client.get("/ui/admin/users")
        self.assertIn("new-manager@test.ru", page.text)

    def test_cannot_delete_last_admin(self) -> None:
        admins = [u for u in store.users() if u.role == ROLE_ADMIN]
        target = admins[0]
        token = csrf_from(self.client)
        response = self.client.post(
            f"/ui/admin/users/{target.id}/delete", data={"csrf_token": token}
        )
        self.assertEqual(response.status_code, 303)
        self.assertIsNotNone(store.user_by_id(target.id))

    def test_password_reset_changes_login(self) -> None:
        try:
            user = store.create_user(email="reset-me@test.ru", password="oldpassword", role=ROLE_MANAGER)
        except Exception:  # noqa: BLE001
            user = next(u for u in store.users() if u.email == "reset-me@test.ru")
        token = csrf_from(self.client)
        self.client.post(
            f"/ui/admin/users/{user.id}/password",
            data={"password": "newpassword1", "csrf_token": token},
        )
        fresh = TestClient(app, follow_redirects=False)
        response = fresh.post("/ui/login", data={"email": "reset-me@test.ru", "password": "newpassword1"})
        self.assertEqual(response.status_code, 303)

    def test_manager_cannot_approve_above_limit(self) -> None:
        email = f"limit-{uuid.uuid4().hex[:6]}@test.ru"
        store.create_user(email=email, password="managerpass", role=ROLE_MANAGER)
        manager = TestClient(app, follow_redirects=False)
        self.assertEqual(
            manager.post("/ui/login", data={"email": email, "password": "managerpass"}).status_code,
            303,
        )
        rfq = pipeline.process_text(
            "уголок 50х50 — 10 шт", sender="limit@test.ru", subject="Лимит"
        )
        token = csrf_from(manager, f"/ui/rfq/{rfq.rfq_id}")
        old_limit = settings.approval_limit
        settings.approval_limit = Decimal("100.00")
        try:
            response = manager.post(
                f"/ui/rfq/{rfq.rfq_id}/approve", data={"csrf_token": token}
            )
        finally:
            settings.approval_limit = old_limit
        self.assertEqual(response.status_code, 303)
        self.assertIn("лимит", unquote(response.headers["location"]))
        self.assertNotEqual(store.get_rfq(rfq.rfq_id)["status"], "approved")

    def test_events_page_shows_actions(self) -> None:
        store.log_event("test_event", "unittest", "проверка журнала")
        page = self.client.get("/ui/admin/events")
        self.assertIn("test_event", page.text)

    def test_destructive_forms_confirm_without_inline_script(self) -> None:
        # CSP запрещает inline-обработчики: onsubmit="confirm(...)" не выполнялся,
        # и «Заблокировать» срабатывало сразу по клику.
        page = self.client.get("/ui/admin/users")
        self.assertIn('data-confirm="', page.text)
        self.assertNotIn("onsubmit=", page.text)
        self.assertNotIn("onclick=", page.text)
        csp = page.headers.get("content-security-policy", "")
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("unsafe-inline", csp.split("script-src")[-1].split(";")[0])

    def test_confirm_handler_is_shipped_in_app_js(self) -> None:
        script = self.client.get("/static/app.js")
        self.assertEqual(script.status_code, 200)
        self.assertIn("data-confirm", script.text)

    def test_role_change_is_saved(self) -> None:
        """Смена роли селектом должна сохраняться, а не только показывать flash."""
        email = f"role-save-{uuid.uuid4().hex[:6]}@test.ru"
        user = store.create_user(email=email, password="strongpass1", role=ROLE_MANAGER)
        token = csrf_from(self.client)
        response = self.client.post(
            f"/ui/admin/users/{user.id}/role",
            data={"role": ROLE_ADMIN, "csrf_token": token},
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(store.user_by_id(user.id).role, ROLE_ADMIN)
        page = self.client.get("/ui/admin/users")
        self.assertIn(f"{user.email}", page.text)
        self.assertIn('<span class="badge">admin</span>', page.text)

        response = self.client.post(
            f"/ui/admin/users/{user.id}/role",
            data={"role": ROLE_MANAGER, "csrf_token": token},
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(store.user_by_id(user.id).role, ROLE_MANAGER)

    def test_invalid_role_is_rejected_without_500(self) -> None:
        # Регрессия: подменённое значение роли доходило до check_role и валило
        # запрос в 500 вместо понятного сообщения.
        user = store.create_user(email="role-guard@test.ru", password="strongpass1", role=ROLE_MANAGER)
        token = csrf_from(self.client)
        response = self.client.post(
            f"/ui/admin/users/{user.id}/role",
            data={"role": "client_admin", "csrf_token": token},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("неизвестная роль", unquote(response.headers["location"]))
        self.assertEqual(store.user_by_id(user.id).role, ROLE_MANAGER)

    def test_invalid_company_status_is_rejected_without_500(self) -> None:
        from kpbot.cabinet_store import CabinetStore

        cabinet = CabinetStore(settings.db_path)
        company = cabinet.create_company("ООО Статус-Тест")
        token = csrf_from(self.client)
        response = self.client.post(
            f"/ui/admin/clients/{company['id']}/status",
            data={"status": "что-угодно", "csrf_token": token},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("active или blocked", unquote(response.headers["location"]))
        self.assertEqual(cabinet.company(company["id"])["status"], "active")

    def test_failed_client_creation_leaves_no_orphan_company(self) -> None:
        # Компания и первый пользователь создаются двумя записями: если вторая
        # падает, клиент без входа не должен оставаться в списке.
        from kpbot.cabinet_store import CabinetStore

        cabinet = CabinetStore(settings.db_path)
        existing = cabinet.create_company("ООО Уже-Здесь")
        cabinet.create_user(
            existing["id"], email="busy@test.ru", password="password1", role="client_admin"
        )
        token = csrf_from(self.client)
        response = self.client.post(
            "/ui/admin/clients",
            data={
                "csrf_token": token,
                "name": "ООО Осиротевшая",
                "email": "busy@test.ru",
                "role": "client_admin",
            },
        )
        self.assertEqual(response.status_code, 303)
        names = [item["name"] for item in cabinet.list_companies()]
        self.assertNotIn("ООО Осиротевшая", names)

    def test_learned_tab_marks_pairs_that_do_not_work(self) -> None:
        # Вкладка «Обучение» должна показывать, какие пары реально влияют на
        # разбор: правок больше, чем подтверждений — пара не работает.
        store.forget_learned(None)
        try:
            store.learn_match("уголок 50 на 50", "ANG-50")
            store.learn_match("уголок 50 на 50", "ANG-50")
            store.learn_match("кабель 3 на 2.5", "CBL-3X25")
            store.learn_miss("кабель 3 на 2.5", "CBL-3X25")
            store.learn_miss("кабель 3 на 2.5", "CBL-3X25")
            store.learn_miss("кабель 3 на 2.5", "CBL-3X25")
            page = self.client.get("/ui/admin/learned")
            self.assertEqual(page.status_code, 200)
            self.assertIn("из них работают", page.text)
            pairs = {item["key"]: item for item in store.learned_pairs(50)}
            self.assertTrue(pairs["уголок 50 на 50"]["active"])
            self.assertFalse(pairs["кабель 3 на 2.5"]["active"])
            self.assertEqual(store.learned_active_count(), 1)
        finally:
            store.forget_learned(None)

    def test_nav_shows_admin_link_for_shared_login(self) -> None:
        # При входе общим паролем пользователя нет, но права администратора есть:
        # ссылка на раздел должна быть на месте (раньше сервер пускал, а ссылки не было).
        page = self.client.get("/ui")
        self.assertIn('href="/ui/admin"', page.text)

    def test_blocked_user_can_be_restored(self) -> None:
        # Блокировка — мягкое удаление, и она должна быть обратимой: иначе ошибка
        # в одном нажатии требует новую учётку, а заявки остаются на старой.
        user = store.create_user(email="restore-me@test.ru", password="password-1", role=ROLE_MANAGER)
        token = csrf_from(self.client)
        self.assertEqual(
            self.client.post(f"/ui/admin/users/{user.id}/delete", data={"csrf_token": token}).status_code,
            303,
        )
        self.assertIsNone(store.user_by_id(user.id))
        page = self.client.get("/ui/admin/users")
        self.assertIn("restore-me@test.ru", page.text)  # в списке заблокированных
        self.assertIn(f"/ui/admin/users/{user.id}/restore", page.text)

        response = self.client.post(f"/ui/admin/users/{user.id}/restore", data={"csrf_token": token})
        self.assertEqual(response.status_code, 303)
        restored = store.user_by_id(user.id)
        self.assertIsNotNone(restored)
        fresh = TestClient(app, follow_redirects=False)
        login = fresh.post("/ui/login", data={"email": "restore-me@test.ru", "password": "password-1"})
        self.assertEqual(login.status_code, 303)
        self.assertNotIn(user.id, [item.id for item in store.blocked_users()])
        self.assertIn("restore-me@test.ru", self.client.get("/ui/admin/users").text)

    def test_restore_unknown_user_is_reported(self) -> None:
        token = csrf_from(self.client)
        response = self.client.post(
            "/ui/admin/users/нет-такого/restore", data={"csrf_token": token}
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("не найден", unquote(response.headers["location"]))

    def test_restore_requires_admin(self) -> None:
        store.create_user(email="mgr-restore@test.ru", password="managerpass", role=ROLE_MANAGER)
        manager = TestClient(app, follow_redirects=False)
        manager.post("/ui/login", data={"email": "mgr-restore@test.ru", "password": "managerpass"})
        response = manager.post("/ui/admin/users/x/restore", data={"csrf_token": "нет"})
        self.assertEqual(response.status_code, 403)

    def test_signature_placeholders_are_visible_in_form(self) -> None:
        # Подстановки подписи — это текст письма, а не выражение шаблона.
        # Jinja съедала {{подписант}} как переменную: подсказка была пустой
        # («Подстановки: , , , .»), а в поле подписи стояли дырки.
        # В разметке скобки записаны мнемониками — смотрим, что увидит браузер.
        import html as html_module

        raw = self.client.get("/ui/admin?tab=company").text
        self.assertNotIn("{{", raw)  # инвариант: необработанных выражений нет
        shown = html_module.unescape(raw)
        for token in ("{{подписант}}", "{{компания}}", "{{телефон}}", "{{почта}}"):
            self.assertIn(token, shown, token)

    def test_empty_key_does_not_wipe_learning(self) -> None:
        # «Удалить» у пары приходит с ключом. Пустой ключ без формы «Забыть всё»
        # не должен стирать всё обучение — иначе опечатка в разметке разучит сервис.
        store.forget_learned(None)
        try:
            store.learn_match("уголок 50 на 50", "ANG-50")
            token = csrf_from(self.client)
            response = self.client.post(
                "/ui/admin/learned/forget", data={"key": "", "csrf_token": token}
            )
            self.assertEqual(response.status_code, 303)
            self.assertEqual(store.learned_count(), 1)
        finally:
            store.forget_learned(None)

    def test_unhandled_error_page_has_request_id_without_traceback(self) -> None:
        # Вместо голого «Internal Server Error» — страница с номером запроса:
        # по нему в журнале находится причина, а трассировка наружу не уходит.
        import asyncio

        from starlette.requests import Request

        from kpbot.web import unhandled_error

        request = Request(
            {
                "type": "http", "method": "POST", "path": "/ui/admin/users",
                "headers": [], "query_string": b"", "scheme": "http",
                "server": ("test", 80), "client": ("127.0.0.1", 1),
                "root_path": "", "http_version": "1.1",
            }
        )
        request.scope["kpbot_request_id"] = "req-abc-123"
        response = asyncio.run(unhandled_error(request, RuntimeError("секрет в тексте")))
        body = response.body.decode()
        self.assertEqual(response.status_code, 500)
        self.assertIn("req-abc-123", body)
        self.assertNotIn("Traceback", body)
        self.assertNotIn("секрет в тексте", body)
        self.assertEqual(response.headers["x-request-id"], "req-abc-123")


    def test_client_password_is_shown_fully_with_long_name(self) -> None:
        """B-096: пароль «покажите один раз» обрезался вместе с flash.

        Длинное название компании уезжало в тот же `flash[:300]`, что и пароль:
        админ создавал клиента с пустым паролем (сервис генерировал свой) и
        получал обрезанную строку — войти клиенту было нечем.
        """
        import re as _re

        token = csrf_from(self.client, "/ui/admin?tab=clients")
        name = ("Длинное название филиала " * 12)[:199]
        email = "long-name-client@test.local"
        response = self.client.post(
            "/ui/admin/clients",
            data={"csrf_token": token, "name": name, "email": email,
                  "role": "client_admin", "password": ""},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("Покажите один раз", response.text)
        match = _re.search(r"пароль: ([A-Za-z0-9_\-]+)", response.text)
        self.assertIsNotNone(match, "пароль не показан целиком")
        password = match.group(1)
        self.assertGreaterEqual(len(password), 8)

        cabinet = TestClient(app, follow_redirects=False)
        login = cabinet.post("/cabinet/login", data={"email": email, "password": password})
        self.assertEqual(login.status_code, 303, "показанный пароль не подходит")

    def test_client_user_password_is_shown_fully_with_long_email(self) -> None:
        import re as _re

        from kpbot.cabinet_store import CabinetStore

        company = CabinetStore(settings.db_path).create_company("Пароли", inn="", kpp="")
        email = ("a" * 60) + "@" + ("b" * 50) + ".ru"
        token = csrf_from(self.client, "/ui/admin?tab=clients")
        response = self.client.post(
            f"/ui/admin/clients/{company['id']}/users",
            data={"csrf_token": token, "email": email, "role": "client_manager",
                  "password": ""},
        )
        self.assertEqual(response.status_code, 200)
        match = _re.search(r"пароль: ([A-Za-z0-9_\-]+)", response.text)
        self.assertIsNotNone(match, "пароль сотрудника не показан целиком")

        cabinet = TestClient(app, follow_redirects=False)
        login = cabinet.post("/cabinet/login", data={"email": email, "password": match.group(1)})
        self.assertEqual(login.status_code, 303)

    def test_password_reset_is_shown_fully_with_long_email(self) -> None:
        import re as _re

        from kpbot.cabinet_store import CabinetStore

        cabinet_store = CabinetStore(settings.db_path)
        company = cabinet_store.create_company("Сброс", inn="", kpp="")
        email = ("a" * 55) + "@" + ("c" * 55) + ".ru"
        user = cabinet_store.create_user(
            company["id"], email=email, password="old-pass-123", role="client_admin"
        )
        token = csrf_from(self.client, "/ui/admin?tab=clients")
        response = self.client.post(
            f"/ui/admin/clients/{company['id']}/users/{user['id']}/password",
            data={"csrf_token": token},
        )
        self.assertEqual(response.status_code, 200)
        match = _re.search(r"пароль: ([A-Za-z0-9_\-]+)", response.text)
        self.assertIsNotNone(match, "новый пароль не показан целиком")

        cabinet = TestClient(app, follow_redirects=False)
        login = cabinet.post("/cabinet/login", data={"email": email, "password": match.group(1)})
        self.assertEqual(login.status_code, 303)


    def test_mobile_tabs_and_actions_meet_touch_minimum(self) -> None:
        """B-097: на 390 вкладки были 40 px, кнопки в карточках — 38 px."""
        css = self.client.get("/static/app.css").text
        marker = "АДМИНКА НА ТЕЛЕФОНЕ"
        self.assertIn(marker, css)
        block = css[css.index(marker):]
        self.assertIn(".tabs a", block)
        self.assertIn(".admin-card .mini", block)
        self.assertGreaterEqual(block.count("min-height: 44px"), 2)

    def test_long_email_wraps_inside_card(self) -> None:
        """B-098: длинная почта уезжала за край карточки и обрезалась."""
        css = self.client.get("/static/app.css").text
        self.assertIn("overflow-wrap: anywhere", css)
        self.assertIn(".cards-table td", css)

    def test_active_tab_is_scrolled_into_view(self) -> None:
        """B-099: активная вкладка за правым краем — не видно, где ты."""
        script = self.client.get("/static/app.js").text
        self.assertIn('querySelector(".tabs")', script)
        self.assertIn("scrollLeft", script)


if __name__ == "__main__":
    unittest.main()
