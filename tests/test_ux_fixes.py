"""Правки по отзывам: понятные статусы, подсказки, список без почты, 1С из UI."""

import support  # общий стенд: изолированные данные, сеть запрещена

import re
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from kpbot.security import SESSION_COOKIE, csrf_for
from kpbot.store import Store
from kpbot.web import app, settings, store


class UxFixesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": settings.ui_password})
        session = self.client.cookies.get(SESSION_COOKIE)
        self.csrf = csrf_for(settings.session_secret, session)

    def _rfq(self, sender: str, text: str = "уголок 50х50 — 10 шт") -> str:
        response = self.client.post(
            "/api/v1/rfqs",
            json={"sender": sender, "subject": "Заявка", "text": text},
            headers={"X-API-Key": settings.api_key},
        )
        self.assertIn(response.status_code, (200, 201))
        return response.json()["rfq_id"]

    def test_inbox_shows_company_not_email(self) -> None:
        self._rfq("ИП Сергеев <sergeev.demo@example.ru>")
        page = self.client.get("/ui")
        self.assertEqual(page.status_code, 200)
        self.assertIn("ИП Сергеев", page.text)
        self.assertNotIn("sergeev.demo@example.ru", page.text)
        # в карточке почта остаётся
        rfq_id = store.list_rfqs(1)[0]["id"]
        card = self.client.get(f"/ui/rfq/{rfq_id}")
        self.assertIn("sergeev.demo@example.ru", card.text)

    def test_attention_column_has_explanation(self) -> None:
        self._rfq("ООО Тест <a@b.ru>", "1. монтаж кабель-канала — 100 м")
        page = self.client.get("/ui")
        self.assertIn("похоже, но не точно", page.text)  # title у числа
        self.assertIn("Проверить", page.text)

    def test_statuses_speak_about_quote(self) -> None:
        self._rfq("ООО Статус <s@b.ru>")
        page = self.client.get("/ui")
        self.assertIn("КП готово", page.text)
        card = self.client.get(f"/ui/rfq/{store.list_rfqs(1)[0]['id']}")
        self.assertIn("Путь заявки", card.text)
        self.assertIn("КП отправлено", card.text)

    def test_dropzone_and_script_are_served(self) -> None:
        page = self.client.get("/ui/prices")
        self.assertIn("data-dropzone", page.text)
        script = self.client.get("/static/app.js")
        self.assertEqual(script.status_code, 200)
        self.assertIn("dropzone", script.text)

    def test_mobile_nav_scroll_hint_is_wired(self) -> None:
        """B-072: правый край меню затемняется, когда пункты не влезли."""
        script = self.client.get("/static/app.js").text
        css = self.client.get("/static/app.css").text
        self.assertIn("can-scroll", script)
        self.assertIn("mask-image", css)

    def test_mobile_search_field_does_not_stretch(self) -> None:
        """B-073: в колонке поле поиска растёт по ширине, а не по высоте."""
        css = self.client.get("/static/app.css").text
        index = css.index(".row.filters input[type=search]")
        self.assertIn("flex: 0 0 auto", css[index : index + 160])

    def test_swipe_nav_is_wired_to_header_only(self) -> None:
        """Свайп живёт в шапке и не перехватывает прокрутку таблиц."""
        script = self.client.get("/static/app.js").text
        self.assertIn("touchstart", script)
        self.assertIn("touch-action", self.client.get("/static/app.css").text)
        # Зона свайпа — .nav, а не весь документ: иначе таблицу не прокрутить.
        self.assertIn('document.querySelector(".nav")', script)


class HeaderLogoutTest(unittest.TestCase):
    """«Выйти» не уезжает вместе с прокручиваемым меню.

    На 390 px шесть разделов шире экрана, и кнопка выхода оказывалась за правым
    краем: её видели только после свайпа (а при увеличенном шрифте — никогда).
    Теперь меню прокручивается отдельно, выход стоит вне прокрутки.
    """

    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": settings.ui_password})

    def test_logout_is_outside_the_scrolling_nav(self) -> None:
        html = self.client.get("/ui").text
        nav_start = html.index('<nav class="nav">')
        nav_end = html.index("</nav>", nav_start)
        nav_html = html[nav_start:nav_end]
        self.assertNotIn("/ui/logout", nav_html, "кнопка выхода снова внутри прокрутки")
        self.assertIn('class="inline nav-exit"', html)
        wrap_start = html.index('<div class="nav-wrap">')
        self.assertLess(wrap_start, nav_start)
        self.assertGreater(html.index('class="inline nav-exit"'), nav_end)

    def test_mobile_css_scrolls_menu_but_pins_exit(self) -> None:
        css = self.client.get("/static/app.css").text
        # Мобильное меню прокручивается и умеет сжиматься в строке с выходом.
        self.assertIn(".nav-wrap {", css)
        self.assertIn(".nav-exit {", css)
        mobile = css[css.index("@media (max-width: 768px)") :]
        self.assertIn(".nav-exit", mobile)
        self.assertIn("flex: 1 1 auto", mobile)
        self.assertIn("min-width: 0", mobile)


class HeaderActiveSectionTest(unittest.TestCase):
    """B-084: в шапке видно, в каком разделе находишься.

    На 390 px меню прокручивается, а «Админка» — последний пункт: страница
    «Админка» открывалась, но подсвеченный пункт стоял за правым краем, и
    человек не видел, где он находится (замечание владельца 05.12).
    """

    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": settings.ui_password})

    def _nav(self, path: str) -> str:
        html = self.client.get(path).text
        start = html.index('<nav class="nav">')
        return html[start : html.index("</nav>", start)]

    def test_every_top_page_marks_exactly_its_own_section(self) -> None:
        for path in ("/ui", "/ui/review", "/ui/prices", "/ui/admin"):
            nav = self._nav(path)
            self.assertEqual(nav.count('class="active"'), 1, path)
            self.assertIn(f'<a href="{path}" class="active">', nav, path)

    def test_last_section_is_the_active_one_on_admin_page(self) -> None:
        """Именно этот случай уезжал за край: активный пункт — последний."""
        nav = self._nav("/ui/admin")
        links = re.findall(r'<a href="([^"]+)"', nav)
        self.assertEqual(links[-1], "/ui/admin")
        self.assertIn('<a href="/ui/admin" class="active">', nav)

    def test_script_scrolls_menu_to_the_active_item(self) -> None:
        script = self.client.get("/static/app.js").text
        self.assertIn('querySelector("a.active")', script)
        self.assertIn("getBoundingClientRect", script)
        self.assertIn("nav.scrollLeft", script)
        self.assertIn('addEventListener("resize"', script)

    def test_scrolled_menu_fades_the_left_edge_too(self) -> None:
        """Когда меню прокручено к «Админке», слева тоже есть разделы."""
        script = self.client.get("/static/app.js").text
        css = self.client.get("/static/app.css").text
        self.assertIn("can-scroll-left", script)
        self.assertIn(".nav.can-scroll-left", css)
        self.assertIn(".nav.can-scroll.can-scroll-left", css)


class OneCFromUiTest(unittest.TestCase):
    class FakeClient:
        def prices(self):
            return [{"sku": "KR-001", "name": "Уголок", "unit": "шт", "price": "99"}]

        def stock_auto(self):
            return [("KR-001", "5", "шт", "Основной склад")]

    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": settings.ui_password})
        session = self.client.cookies.get(SESSION_COOKIE)
        self.csrf = csrf_for(settings.session_secret, session)

    def test_prices_from_1c_updates_price_list(self) -> None:
        old_url, settings.one_c_base_url = settings.one_c_base_url, "https://1c.example"
        with patch("kpbot.web.client_from_settings", return_value=OneCFromUiTest.FakeClient()):
            response = self.client.post("/ui/prices/from-1c", data={"csrf_token": self.csrf})
        settings.one_c_base_url = old_url
        self.assertEqual(response.status_code, 303)
        self.assertIn("1%D0%A1", response.headers["location"])  # «1С» в flash
        prices = {item.sku: item.price for item in store.price_items()}
        self.assertEqual(str(prices["KR-001"]), "99")

    def test_stock_from_1c_updates_stock(self) -> None:
        old_url, settings.one_c_base_url = settings.one_c_base_url, "https://1c.example"
        with patch("kpbot.web.client_from_settings", return_value=OneCFromUiTest.FakeClient()):
            response = self.client.post("/ui/prices/stock-1c", data={"csrf_token": self.csrf})
        settings.one_c_base_url = old_url
        self.assertEqual(response.status_code, 303)
        self.assertEqual(store.stock_count(), 1)
        self.assertEqual(store.stock_map()["KR-001"]["qty"], "5")


class SoftDeleteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(support.ROOT / "soft-delete.sqlite3")
        import uuid
        self.email = f"manager-{uuid.uuid4().hex[:8]}@test.ru"
        self.user = self.store.create_user(email=self.email, password="password1")

    def test_blocked_user_cannot_login_and_disappears(self) -> None:
        self.store.delete_user(self.user.id)
        self.assertIsNone(self.store.authenticate(self.email, "password1"))
        self.assertIsNone(self.store.user_by_id(self.user.id))
        self.assertNotIn(self.email, [user.email for user in self.store.users()])

    def test_blocked_admin_is_not_counted(self) -> None:
        admin = self.store.create_user(email="admin2@test.ru", password="password1", role="admin")
        before = self.store.admin_count()
        self.store.delete_user(admin.id)
        self.assertEqual(self.store.admin_count(), before - 1)


if __name__ == "__main__":
    unittest.main()
