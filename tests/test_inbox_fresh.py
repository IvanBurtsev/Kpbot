"""«Заявки»: фильтр по исполнителю и счётчик «пришло ещё N» (B-075).

Страница не перезагружается сама — иначе у человека пропадали бы фильтры и
прокрутка. Вместо этого открытая вкладка раз в полминуты спрашивает только
число новых заявок и показывает плашку с кнопкой «Показать».

Проверяем: счётчик считает именно новые и по тем же фильтрам, что и список;
чужое менеджеру не считается и не показывается; фильтр по исполнителю не
ломает область видимости ролей.
"""

import os
import time
import unittest
import uuid

import support  # общий стенд: изолированные данные, сеть запрещена

os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")
os.environ.setdefault("KPBOT_PDF_ENABLED", "false")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.web import app, pipeline, settings, store  # noqa: E402


def _make_rfq(subject: str, sender: str = "client@example.ru") -> str:
    rfq_id = pipeline.process_text(
        "уголок 50х50 — 10 шт", sender=sender, subject=subject
    ).rfq_id
    # Соседние заявки должны иметь разный created_at: счётчик сравнивает
    # (время, id), и микросекундная пауза убирает дрожание порядка.
    time.sleep(0.003)
    return rfq_id


def _cursor(rfq_id: str) -> tuple[str, str]:
    row = store.get_rfq(rfq_id)
    assert row is not None
    return row["created_at"], row["id"]


class InboxFreshTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        suffix = uuid.uuid4().hex[:8]
        cls.manager = store.create_user(
            email=f"fresh-manager-{suffix}@example.ru",
            password="fresh-pass-1",
            role="manager",
            name="Менеджер Счётчик",
        )
        cls.other = store.create_user(
            email=f"fresh-other-{suffix}@example.ru",
            password="fresh-pass-2",
            role="manager",
            name="Другой Счётчик",
        )
        cls.first_id = _make_rfq("Счётчик альфа")
        cls.own_id = _make_rfq("Счётчик своя")
        cls.free_id = _make_rfq("Счётчик свободная")
        cls.foreign_id = _make_rfq("Счётчик чужая")
        store.set_assignee(cls.own_id, cls.manager.id)
        store.set_assignee(cls.foreign_id, cls.other.id)

    def client(self, email: str | None = None, password: str = "") -> TestClient:
        client = TestClient(app, follow_redirects=False)
        if email:
            form = {"email": email, "password": password}
        else:
            # Общий вход: в тестах он разрешён и даёт права администратора.
            form = {"password": settings.ui_password}
        response = client.post("/ui/login", data=form)
        self.assertEqual(response.status_code, 303, "вход не удался")
        return client

    def count(self, client: TestClient, cursor: tuple[str, str], **params: str) -> int:
        response = client.get(
            "/ui/inbox/count",
            params={"after": cursor[0], "after_id": cursor[1], **params},
        )
        self.assertEqual(response.status_code, 200, response.text[:200])
        return int(response.json()["new"])

    # ---------- счётчик ----------

    def test_count_needs_login(self) -> None:
        anonymous = TestClient(app, follow_redirects=False)
        response = anonymous.get("/ui/inbox/count")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"], "нужен вход")

    def test_count_grows_by_one_after_new_letter(self) -> None:
        admin = self.client()
        cursor = _cursor(self.free_id)
        before = self.count(admin, cursor)
        _make_rfq("Счётчик дельта")
        self.assertEqual(self.count(admin, cursor), before + 1)

    def test_count_rejects_broken_cursor(self) -> None:
        response = self.client().get("/ui/inbox/count", params={"after": "вчера"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("курсор", response.json()["error"])

    def test_count_respects_manager_scope(self) -> None:
        """Свободную менеджер считает, чужую закреплённую — нет."""
        manager = self.client(self.manager.email, "fresh-pass-1")
        admin = self.client()
        cursor = _cursor(self.first_id)
        manager_before = self.count(manager, cursor)
        admin_before = self.count(admin, cursor)

        _make_rfq("Счётчик новая свободная")
        self.assertEqual(self.count(admin, cursor), admin_before + 1)
        self.assertEqual(self.count(manager, cursor), manager_before + 1)

        foreign = _make_rfq("Счётчик новая чужая")
        store.set_assignee(foreign, self.other.id)
        self.assertEqual(self.count(admin, cursor), admin_before + 2)
        self.assertEqual(self.count(manager, cursor), manager_before + 1)

    def test_count_respects_search_filter(self) -> None:
        admin = self.client()
        cursor = _cursor(self.first_id)
        _make_rfq("Счётчик маркер-уникум")
        self.assertEqual(self.count(admin, cursor, q="маркер-уникум"), 1)
        self.assertEqual(self.count(admin, cursor, q="такого-нет-нигде"), 0)

    # ---------- фильтр по исполнителю ----------

    def test_free_filter_shows_only_unassigned(self) -> None:
        page = self.client().get("/ui", params={"assignee": "free"})
        self.assertEqual(page.status_code, 200)
        self.assertIn("Счётчик свободная", page.text)
        self.assertNotIn("Счётчик своя", page.text)
        self.assertNotIn("Счётчик чужая", page.text)

    def test_admin_filter_by_user(self) -> None:
        page = self.client().get("/ui", params={"assignee": self.other.id})
        self.assertEqual(page.status_code, 200)
        self.assertIn("Счётчик чужая", page.text)
        self.assertNotIn("Счётчик своя", page.text)
        self.assertNotIn("Счётчик свободная", page.text)

    def test_manager_me_filter(self) -> None:
        manager = self.client(self.manager.email, "fresh-pass-1")
        page = manager.get("/ui", params={"assignee": "me"})
        self.assertEqual(page.status_code, 200)
        self.assertIn("Счётчик своя", page.text)
        self.assertNotIn("Счётчик свободная", page.text)
        self.assertNotIn("Счётчик чужая", page.text)

    def test_manager_cannot_peek_at_other_user(self) -> None:
        manager = self.client(self.manager.email, "fresh-pass-1")
        page = manager.get("/ui", params={"assignee": self.other.id})
        self.assertEqual(page.status_code, 200)
        self.assertIn("исполнитель не найден", page.text)
        self.assertNotIn("Счётчик чужая", page.text)
        self.assertIn("Счётчик своя", page.text)

    def test_assignee_select_and_reset_link(self) -> None:
        page = self.client().get("/ui", params={"assignee": "free"})
        self.assertIn('<select name="assignee"', page.text)
        self.assertIn('<option value="free" selected>', page.text)
        self.assertIn('href="/ui">Сбросить</a>', page.text)

    def test_assignee_select_lists_users_for_admin_only(self) -> None:
        admin_page = self.client().get("/ui")
        self.assertIn("Менеджер Счётчик", admin_page.text)
        manager = self.client(self.manager.email, "fresh-pass-1")
        manager_page = manager.get("/ui")
        self.assertNotIn("Другой Счётчик", manager_page.text)

    # ---------- плашка ----------

    def test_banner_is_hidden_and_polls(self) -> None:
        page = self.client().get("/ui")
        self.assertIn("data-fresh-url", page.text)
        self.assertIn("data-fresh-reload", page.text)
        self.assertIn("data-fresh-count", page.text)
        self.assertRegex(page.text, r'class="notice"[^>]*hidden')

    def test_banner_url_carries_filters(self) -> None:
        page = self.client().get("/ui", params={"assignee": "free", "status": "issues"})
        self.assertIn("assignee=free", page.text)
        self.assertIn("status=issues", page.text)


class CountStoreTest(unittest.TestCase):
    """Счётчик на уровне Store: только свободные и строго после курсора."""

    def test_only_unassigned_and_after(self) -> None:
        marker = uuid.uuid4().hex[:8]
        free = _make_rfq(f"Счётчик свободная {marker}")
        cursor = _cursor(free)
        self.assertEqual(store.count_rfqs(only_unassigned=True, after=cursor, query=marker), 0)

        own = _make_rfq(f"Счётчик занятая {marker}")
        store.set_assignee(own, "someone@example.ru")
        self.assertEqual(store.count_rfqs(only_unassigned=True, after=cursor, query=marker), 0)
        self.assertEqual(store.count_rfqs(after=cursor, query=marker), 1)


if __name__ == "__main__":
    unittest.main()