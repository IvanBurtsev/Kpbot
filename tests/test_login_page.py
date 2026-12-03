"""Страница входа: форма, ошибки, квоты попыток.

Проверяем то, что видит человек и что решает безопасность:
* неудачный вход — редирект на GET, а не ответ 401: иначе Chrome предлагает
  «Обновить пароль» и затирает сохранённый верный пароль неверным (B-065);
* введённый логин не пропадает после неверного пароля;
* логин экранируется (в поле нельзя протащить разметку);
* успешные входы не тратят квоту попыток — офис за одним адресом не блокируется;
* неудачные входы квоту тратят и упираются в 429 с `Retry-After`.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import re
import unittest
import uuid

os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")
os.environ.setdefault("KPBOT_ENV", "dev")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.web import (  # noqa: E402
    SESSION_COOKIE,
    app,
    limiter,
    login_guard,
    login_limiter,
    settings,
    store,
)


class LoginPageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        suffix = uuid.uuid4().hex[:6]
        cls.email = f"login-page-{suffix}@test.local"
        cls.password = "login-page-pass"
        store.create_user(email=cls.email, password=cls.password, role="manager", name="Вход")

    def setUp(self) -> None:
        self._limits = (limiter.per_minute, login_limiter.per_minute)
        limiter.per_minute = 100_000
        login_limiter.per_minute = 100_000
        limiter._hits.clear()
        login_limiter._hits.clear()
        login_guard._states.clear()

    def tearDown(self) -> None:
        limiter.per_minute, login_limiter.per_minute = self._limits
        limiter._hits.clear()
        login_limiter._hits.clear()
        login_guard._states.clear()

    def client(self) -> TestClient:
        return TestClient(app, follow_redirects=False)

    def failed_login(self, client: TestClient, email: str, password: str = "неверный"):
        """Отправляет форму и возвращает страницу ошибки после редиректа."""
        response = client.post("/ui/login", data={"email": email, "password": password})
        self.assertEqual(response.status_code, 303, response.text)
        location = response.headers["location"]
        self.assertIn("/ui/login?e=", location)
        return client.get(location)

    # -- форма -----------------------------------------------------------

    def test_email_survives_wrong_password(self) -> None:
        page = self.failed_login(self.client(), "ivan@example.ru")
        self.assertEqual(page.status_code, 200)
        self.assertIn('value="ivan@example.ru"', page.text)
        self.assertIn("неверный логин или пароль", page.text)

    def test_email_is_escaped(self) -> None:
        page = self.failed_login(self.client(), '"><script>alert(1)</script>')
        self.assertNotIn("<script>alert(1)</script>", page.text)
        self.assertIn("&lt;script&gt;", page.text)

    def test_form_has_no_value_when_empty(self) -> None:
        response = self.client().get("/ui/login")
        self.assertEqual(response.status_code, 200)
        self.assertIn('name="email"', response.text)
        self.assertNotIn('value="None"', response.text)

    def test_prod_form_requires_email_and_focuses_it(self) -> None:
        """Как в проде: вход одним паролем выключен — фокус должен быть в почте.

        Раньше фокус стоял в пароле: человек вводил пароль, жал Enter и получал
        «нужен логин», хотя логин никто не спрашивал.
        """
        old = settings.allow_shared_login
        settings.allow_shared_login = False
        try:
            body = self.client().get("/ui/login").text
            email_tag = re.search(r"<input[^>]*name=\"email\"[^>]*>", body).group(0)
            password_tag = re.search(r"<input[^>]*name=\"password\"[^>]*>", body).group(0)
            self.assertIn("required", email_tag)
            self.assertIn("autofocus", email_tag)
            self.assertNotIn("autofocus", password_tag)

            page = self.failed_login(self.client(), "ivan@example.ru")
            password_tag = re.search(r"<input[^>]*name=\"password\"[^>]*>", page.text).group(0)
            email_tag = re.search(r"<input[^>]*name=\"email\"[^>]*>", page.text).group(0)
            # Почта уже подставлена — курсор в пароль, чтобы не искать поле.
            self.assertIn("autofocus", password_tag)
            self.assertNotIn("autofocus", email_tag)
        finally:
            settings.allow_shared_login = old

    # -- браузер не должен предлагать «Обновить пароль» (B-065) ----------

    def test_failed_login_is_redirect_not_401(self) -> None:
        client = self.client()
        response = client.post("/ui/login", data={"email": self.email, "password": "нет"})
        self.assertEqual(response.status_code, 303, response.text)
        self.assertEqual(response.headers["location"].split("?")[0], "/ui/login")
        page = client.get(response.headers["location"])
        # Итоговая страница — обычный GET 200: браузер не видит в ней отправку
        # пароля и не предлагает обновить сохранённый.
        self.assertEqual(page.status_code, 200)
        self.assertIn('name="password"', page.text)

    def test_error_page_survives_refresh(self) -> None:
        """F5 на странице ошибки не переспрашивает «отправить форму повторно»."""
        client = self.client()
        page = self.failed_login(client, self.email)
        again = client.get(page.request.url)
        self.assertEqual(again.status_code, 200)
        self.assertIn("неверный логин или пароль", again.text)

    def test_unknown_error_code_shows_nothing(self) -> None:
        body = self.client().get("/ui/login?e=<script>alert(1)</script>").text
        self.assertNotIn("<script>alert(1)</script>", body)
        self.assertNotIn("неверный логин", body)

    # -- квоты -----------------------------------------------------------

    def test_successful_logins_do_not_spend_quota(self) -> None:
        login_limiter.per_minute = 2
        client = self.client()
        codes = [
            client.post("/ui/login", data={"email": self.email, "password": self.password}).status_code
            for _ in range(4)
        ]
        self.assertEqual(codes, [303, 303, 303, 303], codes)

    def test_failed_logins_spend_quota(self) -> None:
        login_limiter.per_minute = 2
        client = self.client()
        codes = [
            client.post("/ui/login", data={"email": self.email, "password": "нет"}).status_code
            for _ in range(3)
        ]
        self.assertEqual(codes, [303, 303, 429], codes)

    def test_blocked_login_has_retry_after(self) -> None:
        login_limiter.per_minute = 1
        client = self.client()
        self.assertEqual(
            client.post("/ui/login", data={"email": self.email, "password": "нет"}).status_code, 303
        )
        blocked = client.post("/ui/login", data={"email": self.email, "password": "нет"})
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.headers.get("retry-after"), "60")
        self.assertIn("слишком много попыток", blocked.text)

    def test_blocked_attempts_do_not_extend_the_window(self) -> None:
        """Повторные запросы в блокировке не должны продлевать её бесконечно."""
        login_limiter.per_minute = 1
        client = self.client()
        client.post("/ui/login", data={"email": self.email, "password": "нет"})
        for _ in range(5):
            self.assertEqual(
                client.post("/ui/login", data={"email": self.email, "password": "нет"}).status_code,
                429,
            )
        # Внутри окна одна записанная попытка: как только окно кончится, вход
        # снова возможен. Проверяем, что счётчик не вырос до пяти.
        self.assertEqual(len(login_limiter._hits["login:testclient"]), 1)

    # -- серия неудач: предупреждение и блокировка (B-066) ----------------

    def test_warning_shows_remaining_attempts(self) -> None:
        client = self.client()
        page = None
        for _ in range(4):
            page = self.failed_login(client, self.email)
        self.assertIn("Осталось 1 попытка", page.text)
        self.assertIn("до временной блокировки", page.text)

    def test_five_failures_block_the_login(self) -> None:
        client = self.client()
        for _ in range(4):
            self.failed_login(client, self.email)
        fifth = client.post("/ui/login", data={"email": self.email, "password": "нет"})
        self.assertEqual(fifth.status_code, 303)
        self.assertIn("e=blocked", fifth.headers["location"])
        page = client.get(fifth.headers["location"])
        self.assertEqual(page.status_code, 429)
        self.assertIn("временно заблокирован", page.text)
        self.assertTrue(page.headers.get("retry-after"))
        # Время уходит в разметку, чтобы браузер тикал сам (B-067).
        match = re.search(r'data-countdown="(\d+)"', page.text)
        self.assertIsNotNone(match, "нет обратного отсчёта в разметке")
        self.assertEqual(int(match.group(1)), 60)
        self.assertIn("60 секунд", page.text)

    def test_blocked_page_keeps_countdown_after_refresh(self) -> None:
        """F5 в блокировке не должен терять отсчёт (B-068)."""
        client = self.client()
        for _ in range(4):
            self.failed_login(client, self.email)
        fifth = client.post("/ui/login", data={"email": self.email, "password": "нет"})
        location = fifth.headers["location"]
        first = re.search(r'data-countdown="(\d+)"', client.get(location).text)
        self.assertIsNotNone(first, "нет отсчёта на странице блокировки")
        again = client.get(location)
        second = re.search(r'data-countdown="(\d+)"', again.text)
        self.assertIsNotNone(second, "после обновления отсчёт пропал")
        self.assertLessEqual(int(second.group(1)), int(first.group(1)))

    def test_block_ignores_the_correct_password(self) -> None:
        """Пока идёт блокировка, верный пароль тоже не пускает — иначе она бессмысленна."""
        client = self.client()
        for _ in range(4):
            self.failed_login(client, self.email)
        client.post("/ui/login", data={"email": self.email, "password": "нет"})
        blocked = client.post("/ui/login", data={"email": self.email, "password": self.password})
        self.assertEqual(blocked.status_code, 303)
        self.assertIn("e=wait", blocked.headers["location"])
        page = client.get(blocked.headers["location"])
        self.assertEqual(page.status_code, 429)
        self.assertIn("временно заблокирован", page.text)
        self.assertNotIn("kpbot_session", blocked.cookies)

    def test_successful_login_resets_the_series(self) -> None:
        client = self.client()
        for _ in range(4):
            self.failed_login(client, self.email)
        ok = client.post("/ui/login", data={"email": self.email, "password": self.password})
        self.assertEqual(ok.status_code, 303)
        page = None
        for _ in range(4):
            page = self.failed_login(client, self.email)
        self.assertNotIn("заблокирован", page.text)


class SessionExpiredTest(unittest.TestCase):
    """Просроченная сессия объясняется, а не молча выкидывает (B-074).

    Владелец загрузил файл из вкладки, где сессия уже кончилась: браузер
    показал форму входа без единого слова, и было непонятно, что с файлом.
    """

    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)

    def test_page_with_expired_cookie_explains_itself(self) -> None:
        self.client.cookies.set(SESSION_COOKIE, "expired-token")
        response = self.client.get("/ui")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/ui/login?e=expired")
        page = self.client.get(response.headers["location"])
        self.assertEqual(page.status_code, 200)
        self.assertIn("сессия истекла", page.text)

    def test_upload_with_expired_cookie_says_upload_is_lost(self) -> None:
        self.client.cookies.set(SESSION_COOKIE, "expired-token")
        response = self.client.post("/ui/upload", data={})
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/ui/login?e=expired")
        page = self.client.get(response.headers["location"])
        self.assertIn("повторите", page.text)

    def test_without_cookie_login_is_plain(self) -> None:
        response = self.client.get("/ui")
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "/ui/login")
        page = self.client.get("/ui/login")
        self.assertNotIn("сессия истекла", page.text)


if __name__ == "__main__":
    unittest.main()
