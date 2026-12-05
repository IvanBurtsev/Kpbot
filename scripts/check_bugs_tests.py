"""Сверка реестра дефектов с регрессионными тестами.

Каждая закрытая запись `docs/BUGS.md` должна ссылаться на тест, который
существует в `tests/`: иначе регрессия «закрыта» словами, а не проверкой, и
следующий агент не заметит, что доказательство исчезло.

Проверяются ссылки в обратных кавычках трёх видов:
* `tests/test_login_page.py` — модуль;
* `tests/test_login_page.py::SessionExpiredTest` — модуль и класс/функция;
* `test_login_page.test_email_survives_wrong_password` — модуль и символ;
* `test_successful_logins_do_not_spend_quota` — имя где угодно в `tests/`.

Код возврата 1 — есть ссылки на несуществующие тесты.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUGS = ROOT / "docs" / "BUGS.md"
TESTS_DIR = ROOT / "tests"

MODULE_RE = re.compile(r"(?:tests/)?(test_[a-z0-9_]+)\.py")
SYMBOL_AFTER_MODULE_RE = re.compile(r"\.py(?:::|\.)([A-Za-z_][A-Za-z0-9_]*)")
BARE_SYMBOL_RE = re.compile(r"\b(test_[a-z0-9_]{3,})\b")
MODULE_SYMBOL_RE = re.compile(r"\b(test_[a-z0-9_]+)\.([A-Za-z_][A-Za-z0-9_]*)\b")


def load_sources() -> dict[str, str]:
    return {
        path.stem: path.read_text(encoding="utf-8")
        for path in sorted(TESTS_DIR.glob("test_*.py"))
    }


def bug_rows(text: str) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    for line in text.splitlines():
        if not line.startswith("| B-"):
            continue
        bug_id = line.split("|")[1].strip()
        rows.append((bug_id, line))
    return rows


def check_reference(token: str, sources: dict[str, str]) -> tuple[bool, str]:
    """Проверяет одну ссылку. Возвращает (валидна, пояснение)."""
    token = token.strip()

    module = MODULE_RE.search(token)
    if module:
        stem = module.group(1)
        if stem not in sources:
            return False, f"нет модуля tests/{stem}.py"
        symbol = SYMBOL_AFTER_MODULE_RE.search(token)
        if symbol:
            name = symbol.group(1)
            if name not in sources[stem]:
                return False, f"в tests/{stem}.py нет {name}"
        return True, f"tests/{stem}.py"

    pair = MODULE_SYMBOL_RE.search(token)
    if pair and pair.group(1) in sources:
        stem, name = pair.group(1), pair.group(2)
        if name not in sources[stem]:
            return False, f"в tests/{stem}.py нет {name}"
        return True, f"tests/{stem}.py::{name}"

    bare = BARE_SYMBOL_RE.search(token)
    if bare:
        name = bare.group(1)
        if name in sources:
            return True, f"tests/{name}.py"
        # Сокращение модуля: `test_prod_fixes` → `test_prod_fixes_2026_11_29.py`.
        prefixed = [stem for stem in sources if stem.startswith(name)]
        if prefixed:
            return True, f"tests/{prefixed[0]}.py"
        for stem, source in sources.items():
            if re.search(rf"\b{re.escape(name)}\b", source):
                return True, f"{stem}.py::{name}"
        return False, f"теста {name} нет ни в одном модуле"

    return False, ""


def main() -> int:
    text = BUGS.read_text(encoding="utf-8-sig")
    sources = load_sources()
    rows = bug_rows(text)
    problems: list[str] = []
    without_tests: list[str] = []
    checked = 0

    for bug_id, line in rows:
        tokens = re.findall(r"`([^`]+)`", line)
        found = 0
        local_problems: list[str] = []
        for token in tokens:
            # В командах вида `python -m unittest ... -p "test_x.py"` тоже ищем.
            for piece in re.split(r"[\s\"]+", token):
                if "test_" not in piece:
                    continue
                ok, detail = check_reference(piece, sources)
                if not detail:
                    continue
                checked += 1
                if ok:
                    found += 1
                else:
                    local_problems.append(f"{bug_id}: {piece} — {detail}")
        if local_problems:
            problems.extend(local_problems)
        if found == 0:
            without_tests.append(bug_id)

    print(f"записей в реестре: {len(rows)}")
    print(f"проверено ссылок на тесты: {checked}")
    print(f"записей без теста: {len(without_tests)}")
    if without_tests:
        print("  " + ", ".join(without_tests))
    if problems:
        print("сломанные ссылки:")
        for problem in problems:
            print("  " + problem)
        return 1
    print("сломанных ссылок: 0")
    return 0


if __name__ == "__main__":
    sys.exit(main())
