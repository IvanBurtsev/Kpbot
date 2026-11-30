"""`1c-setup`: в неинтерактивном запуске мастер не ждёт ввод.

Дефект B-043: `1c-setup --json` без `--url/--user/--password` в смене 01.12.2026
простоял 25 минут — мастер молча ждал строку в терминале (а без tty падал
`EOFError` с трассировкой). Живая база при этом отвечает за 2,4 с.
"""

import support  # noqa: F401 - общий стенд: изолированные данные, сеть запрещена

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from kpbot.cli import cmd_one_c_setup


def _args(**over):
    values = {
        "url": "",
        "user": "",
        "password": "",
        "service_url": "",
        "json": True,
        "save": False,
        "timeout": 60.0,
    }
    values.update(over)
    return SimpleNamespace(**values)


class FakeClient:
    last: "FakeClient | None" = None

    def __init__(self, *args, **kwargs) -> None:
        self.args = args
        self.kwargs = kwargs
        self.steps: list[str] = []
        FakeClient.last = self

    def diagnose(self, progress=None):
        if progress is not None:
            progress("метаданные")
            progress("prices")
        return {
            "configuration": "Бухгалтерия 3.0",
            "note": "чтение справочников и счёт",
            "entities_total": 1067,
            "features": {"orders": False, "invoice": True, "stock_register": False},
            "reads": {
                "nomenclature": {"ok": True, "detail": "3 позиций"},
                "prices": {"ok": True, "detail": "3 цен"},
                "stock": {"ok": False, "detail": "регистра нет"},
                "warehouses": {"ok": True, "detail": "2 складов"},
            },
            "write_via_service": False,
        }


class FakeTty(io.StringIO):
    def isatty(self) -> bool:
        return True


class NonInteractiveTest(unittest.TestCase):
    def test_missing_credentials_fail_fast_instead_of_waiting(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdin", io.StringIO()), \
                patch("builtins.input", side_effect=AssertionError("нельзя спрашивать ввод")), \
                patch("kpbot.one_c.OneCClient", side_effect=AssertionError("сети быть не должно")), \
                redirect_stdout(out), redirect_stderr(err):
            code = cmd_one_c_setup(_args())
        self.assertEqual(code, 2)
        message = err.getvalue()
        for flag in ("--url", "--user", "--password"):
            self.assertIn(flag, message)
        self.assertIn("неинтерактивном", message)
        self.assertEqual(out.getvalue(), "")

    def test_flags_are_enough_and_json_is_clean(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdin", io.StringIO()), \
                patch("builtins.input", side_effect=AssertionError("нельзя спрашивать ввод")), \
                patch("getpass.getpass", side_effect=AssertionError("нельзя спрашивать пароль")), \
                patch("kpbot.one_c.OneCClient", FakeClient), \
                redirect_stdout(out), redirect_stderr(err):
            code = cmd_one_c_setup(
                _args(url="https://1c.example/base", user="kpbot", password="secret", timeout=5.0)
            )
        self.assertEqual(code, 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report["configuration"], "Бухгалтерия 3.0")
        self.assertEqual(FakeClient.last.kwargs["timeout"], 5.0)
        # прогресс идёт в stderr и не портит JSON в stdout
        self.assertIn("метаданные", err.getvalue())
        self.assertIn("prices", err.getvalue())

    def test_terminal_still_asks_for_missing_fields(self) -> None:
        answers = iter(["https://1c.example/base", "kpbot"])
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdin", FakeTty()), \
                patch("builtins.input", side_effect=answers), \
                patch("getpass.getpass", return_value="secret"), \
                patch("kpbot.one_c.OneCClient", FakeClient), \
                redirect_stdout(out), redirect_stderr(err):
            code = cmd_one_c_setup(_args())
        self.assertEqual(code, 0)
        self.assertEqual(FakeClient.last.args[0], "https://1c.example/base")
        self.assertEqual(FakeClient.last.args[1], "kpbot")


if __name__ == "__main__":
    unittest.main()
