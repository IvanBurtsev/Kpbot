"""Проверка реквизитов: формат ловит «78ывп7868768» до записи в документы.

Дефект: форма реквизитов проверяла только длину поля. ИНН «78ывп7868768»,
КПП «ву3464574» и телефон «+7 (495) опр000-00-00» сохранялись и печатались
в КП, счёте и УПД.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import re
import unittest

os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")
os.environ.setdefault("KPBOT_PDF_ENABLED", "false")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.cabinet_store import CabinetStore  # noqa: E402
from kpbot.validate import (  # noqa: E402
    check_account,
    check_bik,
    check_inn,
    check_kpp,
    check_name,
    check_phone,
)
from kpbot.web import app, settings, store  # noqa: E402


class ValidatorTest(unittest.TestCase):
    def test_inn_with_letters_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            check_inn("78ывп7868768")

    def test_inn_length_is_checked(self) -> None:
        with self.assertRaises(ValueError):
            check_inn("12345")
        with self.assertRaises(ValueError):
            check_inn("12345678901")

    def test_valid_inn_passes_silently(self) -> None:
        self.assertEqual(check_inn("7707083893"), ("7707083893", ""))
        self.assertEqual(check_inn("500100732259"), ("500100732259", ""))

    def test_inn_checksum_mismatch_is_a_warning_not_an_error(self) -> None:
        value, note = check_inn("7700000000")
        self.assertEqual(value, "7700000000")
        self.assertIn("контрольного числа", note)

    def test_empty_requisites_are_allowed(self) -> None:
        # Мастер подключения можно пройти частично: пустое поле — не ошибка.
        self.assertEqual(check_inn(""), ("", ""))
        self.assertEqual(check_kpp(""), "")
        self.assertEqual(check_phone(""), "")
        self.assertEqual(check_account(""), "")
        self.assertEqual(check_bik(""), "")

    def test_kpp_format(self) -> None:
        self.assertEqual(check_kpp("770001001"), "770001001")
        with self.assertRaises(ValueError):
            check_kpp("ву3464574")
        with self.assertRaises(ValueError):
            check_kpp("77000100")

    def test_phone_is_normalized(self) -> None:
        self.assertEqual(check_phone("8 999 123-45-67"), "+7 (999) 123-45-67")
        self.assertEqual(check_phone("9991234567"), "+7 (999) 123-45-67")
        self.assertEqual(check_phone("+7 (495) 000-00-00"), "+7 (495) 000-00-00")
        with self.assertRaises(ValueError):
            check_phone("+7 (495) опр000-00-00")
        with self.assertRaises(ValueError):
            check_phone("123")

    def test_account_and_bik(self) -> None:
        self.assertEqual(check_account("40817810099910004312"), "40817810099910004312")
        self.assertEqual(check_bik("044525225"), "044525225")
        with self.assertRaises(ValueError):
            check_account("123")
        with self.assertRaises(ValueError):
            check_bik("123")

    def test_company_name_needs_letters(self) -> None:
        self.assertEqual(check_name("ООО «Ромашка»"), "ООО «Ромашка»")
        with self.assertRaises(ValueError):
            check_name("12345")
        with self.assertRaises(ValueError):
            check_name("   ")


class CompanyFormTest(unittest.TestCase):
    """Форма реквизитов: ошибка формата — 400, данные не меняются."""

    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": settings.ui_password})
        self.before = store.get_settings()

    def _csrf(self, url: str) -> str:
        page = self.client.get(url).text
        match = re.search(r'name="csrf_token" value="([^"]+)"', page)
        return match.group(1) if match else ""

    def _post(self, url: str, data: dict[str, str]):
        payload = {"csrf_token": self._csrf(url), **data}
        return self.client.post(url, data=payload)

    def test_junk_inn_is_refused_and_not_saved(self) -> None:
        response = self._post(
            "/ui/setup/company",
            {"name": "ООО «Проверка»", "inn": "78ывп7868768", "kpp": "770001001"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("ИНН", response.text)
        self.assertEqual(
            store.get_settings().get("company_inn"), self.before.get("company_inn")
        )

    def test_junk_kpp_is_refused(self) -> None:
        response = self._post(
            "/ui/setup/company",
            {"name": "ООО «Проверка»", "inn": "7707083893", "kpp": "ву3464574"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("КПП", response.text)

    def test_junk_phone_is_refused(self) -> None:
        response = self._post(
            "/ui/setup/company",
            {"name": "ООО «Проверка»", "inn": "7707083893", "phone": "+7 (495) опр000-00-00"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("телефон", response.text.lower())

    def test_valid_requisites_are_saved_normalized(self) -> None:
        response = self._post(
            "/ui/setup/company",
            {
                "name": "ООО «Проверка»",
                "inn": "7707083893",
                "kpp": "770001001",
                "phone": "8 999 123-45-67",
            },
        )
        self.assertEqual(response.status_code, 303)
        saved = store.get_settings()
        self.assertEqual(saved["company_inn"], "7707083893")
        self.assertEqual(saved["company_kpp"], "770001001")
        self.assertEqual(saved["company_phone"], "+7 (999) 123-45-67")

    def test_bad_checksum_is_saved_with_warning(self) -> None:
        from urllib.parse import unquote

        response = self._post(
            "/ui/setup/company", {"name": "ООО «Проверка»", "inn": "7700000000"}
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("контрольного", unquote(response.headers.get("location", "")))
        self.assertEqual(store.get_settings()["company_inn"], "7700000000")

    def test_client_company_requisites_are_validated(self) -> None:
        cabinet = CabinetStore(settings.db_path)
        with self.assertRaises(ValueError):
            cabinet.create_company("ООО «Плохой ИНН»", inn="78ывп7868768")
        company = cabinet.create_company("ООО «Хороший ИНН»", inn="7707083893")
        self.assertEqual(company["inn"], "7707083893")
        with self.assertRaises(ValueError):
            cabinet.update_company(company["id"], inn="ву3464574")


if __name__ == "__main__":
    unittest.main()
