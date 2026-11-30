"""Запуск Chrome в браузерном харнессе: под root нужен `--no-sandbox`.

Дефект B-044: прод-матрицу запускали под root, Chrome отказывался стартовать с
sandbox и не открывал debug-порт — харнесс падал «Chrome не открыл порт
отладки», поэтому полная матрица с ролью admin на проде не поднималась.
Здесь проверяется выбор флагов, сам браузер не запускается.
"""

import support  # noqa: F401 - общий стенд: изолированные данные, сеть запрещена

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

PASS_PATH = Path(__file__).resolve().parents[1] / "scripts" / "e2e" / "pass.py"


def load_pass():
    spec = importlib.util.spec_from_file_location("kpbot_e2e_pass", PASS_PATH)
    module = importlib.util.module_from_spec(spec)
    # Без регистрации в sys.modules dataclasses не находят модуль класса.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


harness = load_pass()


class NoSandboxDecisionTest(unittest.TestCase):
    def test_root_gets_no_sandbox(self) -> None:
        self.assertTrue(harness.resolve_no_sandbox(False, 0))

    def test_regular_user_keeps_sandbox(self) -> None:
        self.assertFalse(harness.resolve_no_sandbox(False, 1000))

    def test_explicit_flag_wins_for_regular_user(self) -> None:
        self.assertTrue(harness.resolve_no_sandbox(True, 1000))

    def test_auto_detection_uses_euid(self) -> None:
        with patch.object(harness.os, "geteuid", return_value=0, create=True):
            self.assertTrue(harness.resolve_no_sandbox(False))
        with patch.object(harness.os, "geteuid", return_value=1000, create=True):
            self.assertFalse(harness.resolve_no_sandbox(False))


class ChromeArgsTest(unittest.TestCase):
    def test_no_sandbox_flags_are_added(self) -> None:
        args = harness.chrome_args(
            "chrome", 9222, Path("profile"), headless=True, no_sandbox=True
        )
        self.assertIn("--no-sandbox", args)
        self.assertIn("--disable-dev-shm-usage", args)
        self.assertIn("--headless=new", args)
        self.assertIn("--remote-debugging-port=9222", args)

    def test_sandbox_flags_are_absent_by_default(self) -> None:
        args = harness.chrome_args("chrome", 9222, Path("profile"))
        self.assertNotIn("--no-sandbox", args)
        self.assertNotIn("--disable-dev-shm-usage", args)

    def test_cli_flag(self) -> None:
        self.assertTrue(harness.parse_args(["--no-sandbox"]).no_sandbox)
        self.assertFalse(harness.parse_args([]).no_sandbox)
