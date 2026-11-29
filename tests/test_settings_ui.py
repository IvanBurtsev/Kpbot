"""Настройки компании: реквизиты в КП и подпись в письме."""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import unittest
from pathlib import Path
from urllib.parse import unquote

_TMP = support.subdir("settings_ui")
os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.web import app, pipeline, settings, store  # noqa: E402


def csrf(client: TestClient) -> str:
    page = client.get("/ui/settings")
    marker = 'name="csrf_token" value="'
    start = page.text.index(marker) + len(marker)
    return page.text[start : page.text.index('"', start)]


class CompanySettingsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": settings.ui_password})

    def tearDown(self) -> None:
        with store._connect() as conn, conn:
            conn.execute("DELETE FROM app_settings")

    def test_saved_settings_reach_quote_and_signature(self) -> None:
        token = csrf(self.client)
        response = self.client.post(
            "/ui/settings",
            data={
                "csrf_token": token,
                "name": "ООО «Тест-Снаб»",
                "inn": "7701234567",
                "kpp": "770101001",
                "address": "Москва, ул. Тестовая, 1",
                "phone": "+7 495 111-22-33",
                "email": "sales@test-snab.ru",
                "signer": "Петров П. П., директор",
                "signature": "С уважением,\n{{подписант}}\n{{компания}}",
                "kp_intro": "Цены действительны 7 дней",
            },
        )
        self.assertEqual(response.status_code, 303)

        company = pipeline.company()
        self.assertEqual(company["name"], "ООО «Тест-Снаб»")
        self.assertEqual(company["inn"], "7701234567")

        rfq = pipeline.process_text("уголок 50х50 — 10 шт", sender="a@b.ru", subject="Заявка")
        quote = store.get_quote(rfq.rfq_id)
        from kpbot.pipeline import build_reply_text_from_store

        text = build_reply_text_from_store(store.get_rfq(rfq.rfq_id), quote, rfq.rfq_id, company)
        self.assertIn("Петров П. П.", text)
        self.assertIn("ООО «Тест-Снаб»", text)

        html = (settings.out_dir / f"{rfq.rfq_id}.html").read_text(encoding="utf-8")
        self.assertIn("Тест-Снаб", html)
        self.assertIn("7701234567", html)
        self.assertIn("Цены действительны 7 дней", html)

    def test_vat_20_is_not_saved(self) -> None:
        """С 2026 года 20% незаконна: настройка не сохраняется, человек видит причину.

        С раунда 3 причина — жёлтое замечание (`?warning=`), а не зелёное
        `?flash=`: зелёное «сохранено» рядом с «не применяется» читалось как успех.
        """
        token = csrf(self.client)
        response = self.client.post(
            "/ui/settings",
            data={"csrf_token": token, "name": "ООО «Ставка»", "vat_rate": "20"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertNotEqual(store.get_settings().get("vat_rate"), "0.2000")
        self.assertIn("warning=", response.headers["location"])
        self.assertIn("01.01.2026", unquote(response.headers["location"]))
        # ставка не записалась — расчёт возьмёт законные 22% из конфига
        self.assertEqual(pipeline.calc().vat_rate, settings.vat_rate)

    def test_vat_22_is_saved(self) -> None:
        token = csrf(self.client)
        response = self.client.post(
            "/ui/settings",
            data={"csrf_token": token, "name": "ООО «Ставка»", "vat_rate": "22"},
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(store.get_settings().get("vat_rate"), "0.2200")

    def test_manager_cannot_open_settings(self) -> None:
        try:
            store.create_user(email="mgr-settings@test.ru", password="managerpass", role="manager")
        except Exception:  # noqa: BLE001
            pass
        manager = TestClient(app, follow_redirects=False)
        manager.post("/ui/login", data={"email": "mgr-settings@test.ru", "password": "managerpass"})
        self.assertEqual(manager.get("/ui/settings").status_code, 403)

    def test_wizard_step_1_does_not_wipe_bank_details(self) -> None:
        """Мастер «Подключение» не содержит банковских полей.

        Раньше apply_company_form записывал все ключи подряд, и сохранение шага 1
        стирало расчётный счёт, банк, корр. счёт, подпись и вводный текст — они
        уходят в счёт и УПД клиента, то есть пропадали из документов.
        """
        token = csrf(self.client)
        self.client.post(
            "/ui/settings",
            data={
                "csrf_token": token,
                "name": "ООО «Банк»",
                "account": "40702810100000012345",
                "bank": "ПАО Сбербанк",
                "bik": "044525225",
                "corr_account": "30101810400000000225",
                "signature": "С уважением, {{подписант}}",
                "kp_intro": "Цены действительны 7 дней",
            },
        )
        saved = store.get_settings()
        self.assertEqual(saved.get("company_bank"), "ПАО Сбербанк")

        # шаг 1 визарда: только реквизиты шапки КП
        self.client.post(
            "/ui/setup/company",
            data={
                "csrf_token": token,
                "name": "ООО «Банк»",
                "inn": "7700000000",
                "kpp": "770001001",
                "address": "Москва",
                "phone": "+7 495 000-00-00",
                "email": "sales@example.ru",
                "signer": "Иванов И. И.",
                "color": "#1a5fd0",
            },
        )
        after = store.get_settings()
        self.assertEqual(after.get("company_account"), "40702810100000012345")
        self.assertEqual(after.get("company_bank"), "ПАО Сбербанк")
        self.assertEqual(after.get("company_bik"), "044525225")
        self.assertEqual(after.get("company_corr_account"), "30101810400000000225")
        self.assertEqual(after.get("company_signature"), "С уважением, {{подписант}}")
        self.assertEqual(after.get("company_kp_intro"), "Цены действительны 7 дней")
        self.assertEqual(after.get("company_address"), "Москва")  # пришедшее поле обновилось

    def test_logo_reaches_quote_html_and_docx(self) -> None:
        """Логотип из настроек должен попадать и в HTML, и в DOCX.

        В DOCX его раньше не было: клиент получал документ без бренда, хотя
        поле в админке заполнено.
        """
        import base64
        import zipfile

        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
        )
        token = csrf(self.client)
        response = self.client.post(
            "/ui/settings",
            data={"csrf_token": token, "name": "ООО «Лого»"},
            files={"logo": ("logo.png", png, "image/png")},
        )
        self.assertEqual(response.status_code, 303)
        self.assertTrue(
            store.get_settings().get("company_logo", "").startswith("data:image/png;base64,")
        )

        rfq = pipeline.process_text("уголок 50х50 — 10 шт", sender="logo@b.ru", subject="Лого")
        html = (settings.out_dir / f"{rfq.rfq_id}.html").read_text(encoding="utf-8")
        self.assertIn("data:image/png;base64,", html)
        with zipfile.ZipFile(settings.out_dir / f"{rfq.rfq_id}.docx") as archive:
            media = [name for name in archive.namelist() if name.startswith("word/media/")]
        self.assertTrue(media, "логотип не попал в DOCX")

    def test_unsupported_logo_does_not_break_docx(self) -> None:
        """SVG python-docx не понимает: КП обязано создаться и без логотипа."""
        import base64
        import zipfile

        token = csrf(self.client)
        self.client.post(
            "/ui/settings",
            data={"csrf_token": token, "name": "ООО «Вектор»"},
            files={"logo": ("logo.svg", b"<svg xmlns='http://www.w3.org/2000/svg'/>", "image/svg+xml")},
        )
        rfq = pipeline.process_text("уголок 50х50 — 10 шт", sender="svg@b.ru", subject="Вектор")
        docx = settings.out_dir / f"{rfq.rfq_id}.docx"
        self.assertTrue(docx.exists())
        with zipfile.ZipFile(docx) as archive:
            media = [name for name in archive.namelist() if name.startswith("word/media/")]
        self.assertFalse(media)


if __name__ == "__main__":
    unittest.main()
