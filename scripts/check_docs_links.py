"""Проверка относительных ссылок в документации.

Ссылки на файлы, которых нет, ломаются молча: github показывает 404, а читатель
решает, что документа нет. Скрипт проходит по всем *.md репозитория и проверяет
каждую относительную ссылку.

    python scripts/check_docs_links.py        # проверка, код возврата 1 при ошибках
    python scripts/check_docs_links.py --fix  # поправить ссылки после переноса файлов

--fix ищет файл с тем же именем в другом месте репозитория и переписывает ссылку;
если подходящих файлов два или нет — ссылка не трогается, а проблема печатается.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".tmp", "node_modules", "vendor", "1c-test", ".git", ".venv"}
# Архивный пакет дизайна: ссылки внутри указывают на файлы, которых в
# репозитории нет, и это нормально — он хранится как снимок, а не как документация.
SKIP_PREFIXES = ("docs/archive/",)

LINK = re.compile(r"\]\(([^)\s]+)\)")
EXTERNAL = ("http://", "https://", "mailto:", "tel:", "#")


def markdown_files() -> list[Path]:
    files = []
    for path in ROOT.rglob("*.md"):
        parts = set(path.relative_to(ROOT).parts)
        if parts & SKIP_DIRS:
            continue
        relative = path.relative_to(ROOT).as_posix()
        if relative.startswith(SKIP_PREFIXES):
            continue
        files.append(path)
    return sorted(files)


def by_name(files: list[Path]) -> dict[str, list[Path]]:
    index: dict[str, list[Path]] = {}
    for path in files:
        index.setdefault(path.name, []).append(path)
    return index


def check(fix: bool) -> int:
    files = markdown_files()
    index = by_name(files)
    broken = 0
    rewritten = 0
    for path in files:
        text = path.read_text(encoding="utf-8")
        changed = False

        def handle(match: re.Match, path=path) -> str:
            nonlocal broken, rewritten, changed
            target = match.group(1)
            if target.startswith(EXTERNAL):
                return match.group(0)
            raw, sep, anchor = target.partition("#")
            if not raw:
                return match.group(0)
            if (path.parent / raw).exists():
                return match.group(0)
            candidates = index.get(Path(raw).name, [])
            if fix and len(candidates) == 1:
                new = Path(os.path.relpath(candidates[0], path.parent)).as_posix()
                if sep:
                    new = f"{new}#{anchor}"
                changed = True
                rewritten += 1
                print(f"  поправлено {path.relative_to(ROOT)}: {raw} -> {new}")
                return f"]({new})"
            broken += 1
            hint = f"кандидатов: {len(candidates)}" if candidates else "файла нет"
            print(f"  СЛОМАНО {path.relative_to(ROOT)}: {raw} ({hint})")
            return match.group(0)

        new_text = LINK.sub(handle, text)
        if changed and fix:
            path.write_text(new_text, encoding="utf-8")

    print(f"проверено файлов: {len(files)} · поправлено: {rewritten} · сломано: {broken}")
    return 1 if broken else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Проверка ссылок в markdown")
    parser.add_argument("--fix", action="store_true", help="поправить ссылки после переноса файлов")
    args = parser.parse_args()
    return check(args.fix)


if __name__ == "__main__":
    sys.exit(main())
