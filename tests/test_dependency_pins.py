"""Зависимости: метаданные пакета не должны разрешать уязвимые версии.

Аудит 01.12.2026 нашёл pypdf 5.x с набором CVE. `requirements.txt` подняли до
6.21.4, а `pyproject.toml` остался с `pypdf>=4,<6`: установка через `pip install .`
снова приносила 5.9.0 со всеми уязвимостями. Здесь проверяется, что нижние
границы в двух файлах совпадают и что pypdf не откатывается ниже исправленной.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import re
import tomllib
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
# Версия, в которой закрыты CVE из аудита 01.12.2026 (PYSEC-2026-4154…4159).
PYPdf_FIXED = (6, 21, 4)


def _name(spec: str) -> str:
    return re.split(r"[<>=!~\[;\s]", spec.strip(), maxsplit=1)[0].lower()


def _floor(spec: str) -> str:
    match = re.search(r">=\s*([0-9][^,\s;]*)", spec)
    return match.group(1) if match else ""


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", text)[:3])


def _requirements() -> dict[str, str]:
    result: dict[str, str] = {}
    for line in (BASE / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            result[_name(line)] = line
    return result


def _project() -> dict[str, str]:
    data = tomllib.loads((BASE / "pyproject.toml").read_text(encoding="utf-8"))
    return {_name(item): item for item in data["project"]["dependencies"]}


class DependencyPinsTest(unittest.TestCase):
    def test_pypdf_is_not_below_fixed_release(self) -> None:
        for source, specs in (("requirements.txt", _requirements()), ("pyproject.toml", _project())):
            floor = _floor(specs["pypdf"])
            self.assertTrue(floor, f"{source}: у pypdf нет нижней границы")
            self.assertGreaterEqual(
                _version(floor), PYPdf_FIXED,
                f"{source}: pypdf>={floor} разрешает уязвимые 5.x (нужно >=6.21.4)",
            )

    def test_both_manifests_have_the_same_floor(self) -> None:
        requirements = _requirements()
        project = _project()
        drift = {}
        for name, spec in requirements.items():
            if name not in project:
                continue
            if _floor(spec) != _floor(project[name]):
                drift[name] = (f"requirements: >={_floor(spec)}", f"pyproject: >={_floor(project[name])}")
        self.assertEqual(drift, {}, f"нижние границы зависимостей разошлись: {drift}")


if __name__ == "__main__":
    unittest.main()
