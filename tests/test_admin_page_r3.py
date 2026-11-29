"""Админка, раунд 3: ложная готовность почты, реквизиты и сообщения человеку.

Каждый тест соответствует дефекту из docs/AUDIT_ADMIN_PAGE_R2_2026-11-29.md.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import unittest
from unittest.mock import patch
from urllib.parse import unquote

os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.cabinet_store import CabinetStore  # noqa: E402
from kpbot.users import ROLE_MANAGER  # noqa: E402
from kpbot.web import app, settings, store  # noqa: E402


def csrf_from(client: TestClient, url: str = "/ui/admin/users") -> str:
    page = client.get(url)
    marker = 'name="csrf_token" value="'
    start = page.text.index(marker) + len(marker)
    return page.text[start : page.text.index('"', start)]


def location_of(response) -> str:
    return unquote(response.headers.get("location", ""))


class AdminR3Test(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = dict(store.get_settings())
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": settings.ui_password})
        store.ensure_default_admin(settings.ui_password)

    def tearDown(self) -> None:
        # Настройки — общая таблица: чужой тест не должен получить наши правки.
        store.set_settings({key: "" for key in store.get_settings()})
        store.set_settings(self._saved)

    def _settings_post(self, **fields) -> object:
        data = {"csrf_token": csrf_from(self.client, "/ui/admin?tab=company"), **fields}
        return self.client.post("/ui/settings", data=data)

    # ---------- «Состояние»: почта ----------

    def test_mail_badge_is_not_green_without_password(self) -> None:
        # Раньше значок «Почта: подключена» ставился по одному логину: ящик был
        # указан, пароля приложения (или OAuth) не было, письма не принимались,
        # а админка показывала зелёное «подключена».
        state = {
            "imap_ready": False,
            "imap_credential": "нет",
            "imap_host": "imap.test.ru",
            "imap_port": "993",
            "imap_user": "zakaz@test.ru",
            "imap_folder": "INBOX",
            "smtp_ready": False,
            "smtp_host": "",
            "smtp_port": "465",
            "smtp_user": "",
            "smtp_from": "",
            "mail_ready": False,
        }
        with patch("kpbot.web.mail_state", return_value=state):
            page = self.client.get("/ui/admin?tab=state")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn(">подключена<", page.text)
        self.assertIn("настроена не полностью", page.text)
        self.assertIn("нет пароля приложения или OAuth", page.text)

    def test_mail_badge_is_green_when_ready(self) -> None:
        state = {
            "imap_ready": True,
            "imap_credential": "пароль приложения",
            "imap_host": "imap.test.ru",
            "imap_port": "993",
            "imap_user": "zakaz@test.ru",
            "imap_folder": "INBOX",
            "smtp_ready": True,
            "smtp_host": "smtp.test.ru",
            "smtp_port": "465",
            "smtp_user": "zakaz@test.ru",
            "smtp_from": "zakaz@test.ru",
            "mail_ready": True,
        }
        with patch("kpbot.web.mail_state", return_value=state):
            page = self.client.get("/ui/admin?tab=state")
        self.assertIn(">подключена<", page.text)
        self.assertIn("вход: пароль приложения", page.text)

    # ---------- реквизиты компании ----------

    def test_empty_company_name_is_refused(self) -> None:
        # Пустое название уходит в шапку КП, счёт и УПД: сервер обязан отказать,
        # а не стирать его с зелёным «настройки сохранены».
        response = self._settings_post(name="", vat_rate="22", delivery_price="0", vat_mode="1")
        self.assertEqual(response.status_code, 400)
        self.assertIn("название компании обязательно", response.text)
        self.assertEqual(store.get_settings().get("company_name", ""), self._saved.get("company_name", ""))

    def test_whitespace_company_name_is_refused(self) -> None:
        response = self._settings_post(name="   ", vat_rate="22", delivery_price="0", vat_mode="1")
        self.assertEqual(response.status_code, 400)

    def test_long_company_name_is_refused(self) -> None:
        response = self._settings_post(name="Ж" * 300, vat_rate="22", delivery_price="0", vat_mode="1")
        self.assertEqual(response.status_code, 400)
        self.assertIn("длиннее 200", response.text)

    def test_bad_company_email_is_refused(self) -> None:
        # Мастер /ui/setup проверял почту, а вкладка «Компания» — нет: в подпись
        # письма и в КП уходила «не-почта».
        response = self._settings_post(
            name="ООО Ромашка", email="не-почта", vat_rate="22", delivery_price="0", vat_mode="1"
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("почта компании выглядит некорректно", response.text)

    def test_illegal_vat_rate_warning_is_not_green(self) -> None:
        # Замечание о ставке показывалось зелёным flash рядом с «сохранено»:
        # человек читал «ставка НДС 20% не применяется» как подтверждение успеха.
        response = self._settings_post(
            name="ООО Ромашка", vat_rate="20", delivery_price="0", vat_mode="1"
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("warning=", location_of(response))
        page = self.client.get(location_of(response))
        self.assertIn('class="warn"', page.text)
        self.assertIn("не применяется с 01.01.2026", page.text)
        self.assertNotIn('class="ok"', page.text)
        self.assertNotEqual(store.get_settings().get("vat_rate"), "0.2000")

    def test_non_numeric_vat_rate_is_reported(self) -> None:
        # НДС «abc» молча игнорировался: страница писала «настройки сохранены».
        previous = store.get_settings().get("vat_rate", "")
        response = self._settings_post(
            name="ООО Ромашка", vat_rate="abc", delivery_price="0", vat_mode="1"
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("не число", location_of(response))
        self.assertEqual(store.get_settings().get("vat_rate", ""), previous)

    def test_vat_rate_out_of_range_is_reported(self) -> None:
        response = self._settings_post(
            name="ООО Ромашка", vat_rate="-5", delivery_price="0", vat_mode="1"
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("вне 0..100", location_of(response))

    def test_negative_delivery_is_reported(self) -> None:
        response = self._settings_post(
            name="ООО Ромашка", vat_rate="22", delivery_price="-100", vat_mode="1"
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("отрицательной", location_of(response))

    def test_non_numeric_delivery_is_reported(self) -> None:
        response = self._settings_post(
            name="ООО Ромашка", vat_rate="22", delivery_price="дорого", vat_mode="1"
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("не число", location_of(response))

    def test_successful_save_stays_green(self) -> None:
        response = self._settings_post(
            name="ООО Ромашка", vat_rate="22", delivery_price="0", vat_mode="1"
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("flash=", location_of(response))
        page = self.client.get(location_of(response))
        self.assertIn('class="ok"', page.text)
        self.assertEqual(store.get_settings().get("vat_rate"), "0.2200")

    def test_long_signature_is_saved_truncated_and_reported(self) -> None:
        # Подпись письма обрезалась до 500 символов молча.
        response = self._settings_post(
            name="ООО Ромашка", signature="Ж" * 600, vat_rate="22", delivery_price="0", vat_mode="1"
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("обрезанными", location_of(response))
        self.assertEqual(len(store.get_settings().get("company_signature", "")), 500)

    # ---------- люди ----------

    def test_duplicate_user_email_is_explained_in_russian(self) -> None:
        # Второй пользователь с той же почтой показывал «UNIQUE constraint
        # failed: users.email» — технический текст SQLite вместо подсказки.
        token = csrf_from(self.client)
        data = {"email": "dup-user@test.ru", "password": "strongpass1", "role": "manager",
                "csrf_token": token}
        self.client.post("/ui/admin/users", data=data)
        response = self.client.post("/ui/admin/users", data=data)
        self.assertEqual(response.status_code, 303)
        message = location_of(response)
        self.assertIn("уже занят", message)
        self.assertNotIn("UNIQUE", message)

    def test_user_email_length_is_limited(self) -> None:
        token = csrf_from(self.client)
        response = self.client.post(
            "/ui/admin/users",
            data={"email": "ж" * 400 + "@test.ru", "password": "strongpass1", "role": "manager",
                  "csrf_token": token},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("нужна корректная почта", location_of(response))
        self.assertFalse(any(u.email.startswith("жжж") for u in store.users()))

    def test_local_login_domain_is_still_allowed(self) -> None:
        # admin@local — штатный вход демо-стенда и владельца: точка в домене
        # не обязательна, и проверка не должна его отбраковать.
        token = csrf_from(self.client)
        response = self.client.post(
            "/ui/admin/users",
            data={"email": "operator@local", "password": "strongpass1", "role": ROLE_MANAGER,
                  "csrf_token": token},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("создан", location_of(response))
        self.assertTrue(any(u.email == "operator@local" for u in store.users()))

    def test_client_name_length_is_limited(self) -> None:
        # Название клиента печатается в счёте и УПД; правка ограничена 200
        # символами, а создание принимало сколько угодно.
        cabinet = CabinetStore(settings.db_path)
        token = csrf_from(self.client, "/ui/admin?tab=clients")
        response = self.client.post(
            "/ui/admin/clients",
            data={"csrf_token": token, "name": "Ж" * 400, "email": "long-name@test.ru",
                  "role": "client_admin"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("длиннее 200", location_of(response))
        self.assertFalse(any(item["name"].startswith("ЖЖ") for item in cabinet.list_companies()))

    def test_client_email_is_validated(self) -> None:
        cabinet = CabinetStore(settings.db_path)
        token = csrf_from(self.client, "/ui/admin?tab=clients")
        response = self.client.post(
            "/ui/admin/clients",
            data={"csrf_token": token, "name": "ООО Почта", "email": "не-почта",
                  "role": "client_admin"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("корректный e-mail", location_of(response))
        self.assertFalse(any(item["name"] == "ООО Почта" for item in cabinet.list_companies()))

    def test_duplicate_cabinet_user_email_is_explained_in_russian(self) -> None:
        cabinet = CabinetStore(settings.db_path)
        company = cabinet.create_company("ООО Дубль-ЛК")
        cabinet.create_user(
            company["id"], email="dup-cabinet@test.ru", password="password1", role="client_admin"
        )
        token = csrf_from(self.client, "/ui/admin?tab=clients")
        response = self.client.post(
            f"/ui/admin/clients/{company['id']}/users",
            data={"csrf_token": token, "email": "dup-cabinet@test.ru", "role": "client_manager"},
        )
        self.assertEqual(response.status_code, 303)
        message = location_of(response)
        self.assertIn("уже занят", message)
        self.assertNotIn("UNIQUE", message)


if __name__ == "__main__":
    unittest.main()
