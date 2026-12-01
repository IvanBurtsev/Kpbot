"""Пользователи и роли.

Пароли хранятся как PBKDF2-HMAC-SHA256 с солью (stdlib, без внешних зависимостей).
Новые хеши — 600 000 итераций; хеши прежних версий на 200 000 принимаются,
чтобы обновление не заблокировало вход существующим пользователям.
Роли простые: admin видит и правит всё, manager — только заявки на себе и свободные.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass

ITERATIONS = 600_000
LEGACY_ITERATIONS = 200_000
ROLE_ADMIN = "admin"
ROLE_MANAGER = "manager"
ROLES = (ROLE_ADMIN, ROLE_MANAGER)


def _pbkdf2(password: str, salt: str, iterations: int) -> str:
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations
    )
    return digest.hex()


def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    """Возвращает (соль, хеш). Новые хеши — 600 000 итераций."""
    salt = salt or secrets.token_hex(16)
    return salt, _pbkdf2(password, salt, ITERATIONS)


def verify_password(password: str, salt: str, expected_hash: str) -> bool:
    """Проверяет хеш; принимает и старые 200 000 итераций, и новые 600 000."""
    for iterations in (ITERATIONS, LEGACY_ITERATIONS):
        if hmac.compare_digest(_pbkdf2(password, salt, iterations), expected_hash):
            return True
    return False


@dataclass(frozen=True, slots=True)
class User:
    id: str
    email: str
    role: str
    name: str = ""
    # ISO-время последней смены пароля: сессии, выданные раньше, недействительны.
    password_changed_at: str = ""

    @property
    def is_admin(self) -> bool:
        return self.role == ROLE_ADMIN

    @property
    def title(self) -> str:
        return self.name or self.email


def normalize_email(value: str) -> str:
    return (value or "").strip().lower()


def check_role(role: str) -> str:
    role = (role or ROLE_MANAGER).strip().lower()
    if role not in ROLES:
        raise ValueError(f"неизвестная роль: {role}")
    return role