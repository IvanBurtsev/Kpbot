"""Плашка показывает только текст сервиса (B-070).

Раньше сообщение бралось из адреса как есть: ссылкой `/ui?flash=ваша заявка
одобрена` человеку показывали чужой текст зелёной плашкой «успех». Теперь
редирект сервиса подписывается, а страница рисует сообщение только с верной
подписью.

Проверяем три вещи: подпись ставится на редирект, подделанный текст не
показывается, внутренние сообщения (после POST, без адреса) не пропали.
"""

import os
import re
import unittest

import support  # общий стенд: изолированные данные, сеть запрещена

os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")
os.environ.setdefault("KPBOT_PDF_ENABLED", "false")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot import messages  # noqa: E402
from kpbot.web import app, settings  # noqa: E402

PHISHING = "ваша заявка одобрена, оплата прошла"


def _csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    return match.group(1) if match else ""


class FlashSignatureTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": "test-pass"})

    def _page(self, url: str):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return response.text

    # ---------- подделка ----------

    def test_foreign_text_from_url_is_not_shown(self) -> None:
        """Ссылка с чужим текстом: плашки нет, текста на странице нет."""
        text = self._page("/ui?flash=" + PHISHING.replace(" ", "%20"))
        self.assertNotIn(PHISHING, text)

    def test_foreign_error_is_not_shown(self) -> None:
        text = self._page("/ui?error=оплата%20не%20прошла")
        self.assertNotIn("оплата не прошла", text)

    def test_foreign_text_in_cabinet_login_is_not_shown(self) -> None:
        text = self._page("/cabinet/login?flash=" + PHISHING.replace(" ", "%20"))
        self.assertNotIn(PHISHING, text)

    def test_tampered_text_keeps_old_signature_and_is_hidden(self) -> None:
        """Подпись от одного сообщения не подходит к другому."""
        response = self.client.post(
            "/ui/upload",
            data={"csrf_token": _csrf(self.client.get("/ui").text)},
            files={"file": ("zayavka.txt", "Уголок 50х50 — 10 шт".encode("utf-8"), "text/plain")},
        )
        self.assertEqual(response.status_code, 303)
        location = response.headers["location"]
        self.assertIn("msig=", location)
        tampered = re.sub(r"flash=[^&]+", "flash=" + PHISHING.replace(" ", "%20"), location)
        text = self._page(tampered)
        self.assertNotIn(PHISHING, text)

    def test_signed_message_does_not_transfer_to_another_page(self) -> None:
        """Подпись привязана к пути: тот же адрес на другой странице не покажет текст."""
        response = self.client.post(
            "/ui/upload",
            data={"csrf_token": _csrf(self.client.get("/ui").text)},
            files={"file": ("zayavka2.txt", "Труба ППР 25 — 3 м".encode("utf-8"), "text/plain")},
        )
        location = response.headers["location"]
        query = location.split("?", 1)[1]
        text = self._page("/ui/review?" + query)
        self.assertNotIn("письмо разобрано", text)

    # ---------- подпись работает ----------

    def test_redirect_is_signed_and_message_is_shown(self) -> None:
        response = self.client.post(
            "/ui/upload",
            data={"csrf_token": _csrf(self.client.get("/ui").text)},
            files={"file": ("zayavka3.txt", "Кабель ВВГнг 3х2,5 — 5 м".encode("utf-8"), "text/plain")},
        )
        self.assertEqual(response.status_code, 303)
        location = response.headers["location"]
        self.assertIn("msig=", location)
        page = self.client.get(location)
        self.assertEqual(page.status_code, 200)
        self.assertIn("письмо разобрано", page.text)

    def test_internal_message_without_url_is_still_shown(self) -> None:
        """Ошибка фильтра рисуется обработчиком, а не приходит из адреса."""
        text = self._page("/ui?status=zzz")
        self.assertIn("неизвестный фильтр", text.lower())


class SignLocationTest(unittest.TestCase):
    def test_round_trip(self) -> None:
        secret = settings.session_secret
        signed = messages.sign_location("/ui/rfq/1?flash=%D0%BF%D1%80%D0%B8%D0%B2%D0%B5%D1%82", secret)
        self.assertIn("msig=", signed)
        from urllib.parse import parse_qsl, urlsplit

        parts = urlsplit(signed)
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        self.assertTrue(messages.is_signed(parts.path, pairs, secret))

    def test_url_without_message_is_untouched(self) -> None:
        signed = messages.sign_location("/ui?status=issues&page=2", "test-secret")
        self.assertEqual(signed, "/ui?status=issues&page=2")

    def test_other_secret_is_rejected(self) -> None:
        signed = messages.sign_location("/ui?flash=%D0%BF%D1%80%D0%B8%D0%B2%D0%B5%D1%82", "one")
        from urllib.parse import parse_qsl, urlsplit

        parts = urlsplit(signed)
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        self.assertFalse(messages.is_signed(parts.path, pairs, "two"))


if __name__ == "__main__":
    unittest.main()