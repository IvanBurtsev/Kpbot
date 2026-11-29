"""Опрос почты: обрыв на отметке \\Seen не валит таймер и не даёт Traceback.

В журнале сервера 29.11 были падения kpbot-poll с TimeoutError после того, как
письма уже разобраны: mark_seen открывает второе соединение, и таймаут на нём
возвращал exit 1. Заявки при этом созданы, повтор безопасен.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import unittest
from decimal import Decimal
from types import SimpleNamespace

os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")
os.environ.setdefault("KPBOT_ENV", "dev")

from kpbot.cli import _poll_mailbox  # noqa: E402
from kpbot.mailbox import MailError  # noqa: E402
from kpbot.web import settings  # noqa: E402

RESULT = SimpleNamespace(
    rfq_id="a" * 32, status="draft_ready", lines=1, matched=1, total=Decimal("100.00")
)


class FakePipeline:
    def process_eml_bytes(self, raw, actor="imap"):
        return RESULT

    def out_dir(self):
        from pathlib import Path

        return Path(".")


class FakeMailbox:
    def __init__(self, *, mark_error: Exception | None = None, check_error: Exception | None = None):
        self.mark_error = mark_error
        self.check_error = check_error
        self.marked: list[str] = []

    def check(self):
        if self.check_error:
            raise self.check_error
        return {"folder": "INBOX", "total": 1, "unseen": 1, "auth": "LOGIN"}

    def fetch_unseen(self, limit=10):
        return []

    def fetch_recent(self, limit=10, *, unseen_only=False, readonly=True):
        return [("1", b"raw")]

    def mark_seen(self, uids):
        if self.mark_error:
            raise self.mark_error
        self.marked.extend(uids)


class PollTimeoutTest(unittest.TestCase):
    def setUp(self) -> None:
        self.old_mark_seen = settings.imap_mark_seen
        settings.imap_mark_seen = True

    def tearDown(self) -> None:
        settings.imap_mark_seen = self.old_mark_seen

    def test_mark_seen_timeout_does_not_fail_poll(self) -> None:
        mailbox = FakeMailbox(mark_error=TimeoutError("read operation timed out"))
        code = _poll_mailbox(FakePipeline(), mailbox, SimpleNamespace(dry_run=False, limit=10))
        self.assertEqual(code, 0, "таймаут на mark_seen не должен валить опрос")

    def test_mark_seen_mail_error_does_not_fail_poll(self) -> None:
        mailbox = FakeMailbox(mark_error=MailError("связь с почтой прервалась"))
        code = _poll_mailbox(FakePipeline(), mailbox, SimpleNamespace(dry_run=False, limit=10))
        self.assertEqual(code, 0)

    def test_check_timeout_is_a_clean_failure(self) -> None:
        mailbox = FakeMailbox(check_error=TimeoutError("timed out"))
        code = _poll_mailbox(FakePipeline(), mailbox, SimpleNamespace(dry_run=False, limit=10))
        self.assertEqual(code, 2, "недоступная почта — код 2, без трассировки")


if __name__ == "__main__":
    unittest.main()
