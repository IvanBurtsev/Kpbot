"""Доступ: API-ключ, подписанная сессия, CSRF, простой rate limit.

Сервис намеренно не тащит JWT и OAuth: сессия — HMAC-подписанная метка
времени в HttpOnly-cookie, CSRF — отдельный HMAC от сессии.
Пароли — PBKDF2-HMAC-SHA256; сессии и rate limit — в памяти процесса.
Redis и Argon2id — план на 2–3 клиента, а не текущее состояние.
"""

from __future__ import annotations

import hashlib
import hmac
import threading
import time
from collections import deque
from typing import Any

SESSION_COOKIE = "kpbot_session"
CSRF_FIELD = "csrf_token"


def client_ip(request: Any, trusted_proxies: set[str]) -> str:
    """Адрес клиента с учётом X-Forwarded-For только от доверенного прокси.

    Без списка доверенных адресов заголовок игнорируется: иначе любой клиент
    подставит чужой IP и обойдёт лимит попыток входа.
    """
    peer = request.client.host if getattr(request, "client", None) else "unknown"
    if peer in trusted_proxies:
        # Заголовок дописывается слева направо: правый адрес поставил ближайший
        # доверенный прокси, левые может подставить кто угодно.
        forwarded = [
            part.strip()
            for part in (request.headers.get("x-forwarded-for") or "").split(",")
            if part.strip()
        ]
        for address in reversed(forwarded):
            if address not in trusted_proxies:
                return address[:64]
    return peer


def _host_of(url: str) -> str:
    """Имя хоста из адреса: «https://a.b:8443/x» → «a.b». Порт и схему не учитываем."""
    text = (url or "").strip().lower()
    if not text:
        return ""
    host = text.split("://", 1)[-1].split("/", 1)[0]
    if host.startswith("["):  # IPv6 в скобках
        return host.split("]", 1)[0] + "]"
    return host.rsplit(":", 1)[0] if ":" in host else host


def same_origin(request: Any, public_base_url: str, *, allow_opaque: bool = False) -> bool:
    """Запрос пришёл со страницы того же сайта.

    Браузер присылает Origin на POST. Если он есть и указывает на другой сайт —
    это login CSRF (чужой сайт авторизует жертву в своём аккаунте). Отсутствие
    заголовка не блокируем: старые клиенты и curl его не шлют.

    Сравниваются имена хостов, а не полные адреса: владелец может открыть сервис
    по IP или по второму домену (прокси при этом передаёт Host без порта, а
    браузер шлёт Origin с портом), и раньше такой вход отвечал 403 «запрос пришёл
    с другого сайта» — со стороны это выглядело как «пароль не подходит».

    allow_opaque разрешает ``Origin: null`` для формы входа, если браузер
    сообщает ``Sec-Fetch-Site: same-origin/same-site``. Такой Origin бывает у
    страницы, открытой в sandbox-iframe или расширением, которое чистит
    заголовки; запрос всё равно инициирован самим сайтом, а не чужим документом.
    """
    origin = (request.headers.get("origin") or "").strip().rstrip("/")
    if not origin:
        return True
    allowed = {_host_of(public_base_url), _host_of(request.headers.get("host") or "")}
    allowed.discard("")
    if _host_of(origin) in allowed:
        return True
    if allow_opaque and origin.lower() == "null":
        fetch_site = (request.headers.get("sec-fetch-site") or "").strip().lower()
        return fetch_site in {"same-origin", "same-site"}
    return False


def _hmac(secret: str, payload: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()


def constant_time_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def make_session(secret: str, ttl: int) -> str:
    issued = int(time.time())
    payload = str(issued)
    return f"{payload}.{_hmac(secret, payload)}"


def make_user_session(secret: str, user_id: str, ttl: int) -> str:
    """Сессия конкретного пользователя: uid.время.подпись."""
    payload = f"{user_id}.{int(time.time())}"
    return f"{payload}.{_hmac(secret, payload)}"


def _session_payload(secret: str, token: str | None, ttl: int) -> tuple[str, int] | None:
    """Проверяет подпись и срок; возвращает (id пользователя, время выдачи)."""
    if not token:
        return None
    parts = token.split(".")
    if len(parts) != 3:
        return None
    user_id, issued, signature = parts
    if not issued.isdigit():
        return None
    if not constant_time_equal(_hmac(secret, f"{user_id}.{issued}"), signature):
        return None
    issued_at = int(issued)
    if issued_at > time.time() + 60 or time.time() - issued_at > ttl:
        return None
    return user_id, issued_at


def user_from_session(secret: str, token: str | None, ttl: int) -> str | None:
    """Возвращает id пользователя, если подпись и срок в порядке."""
    payload = _session_payload(secret, token, ttl)
    return payload[0] if payload else None


def session_issued_at(secret: str, token: str | None, ttl: int) -> int | None:
    """Когда выдан токен: нужно, чтобы отозвать сессии после смены пароля."""
    payload = _session_payload(secret, token, ttl)
    return payload[1] if payload else None


def verify_session(secret: str, token: str | None, ttl: int) -> bool:
    if not token or "." not in token:
        return False
    payload, signature = token.rsplit(".", 1)
    if not payload.isdigit():
        return False
    issued = int(payload)
    if issued > time.time() + 60:  # часы в будущем — отвергаем
        return False
    if time.time() - issued > ttl:
        return False
    return constant_time_equal(_hmac(secret, payload), signature)


def csrf_for(secret: str, session: str | None) -> str:
    return _hmac(secret, f"csrf:{session or 'anonymous'}")


def verify_csrf(secret: str, session: str | None, token: str | None) -> bool:
    if not token:
        return False
    return constant_time_equal(csrf_for(secret, session), token)


class RateLimiter:
    """Скользящее окно в памяти. Для одного процесса этого достаточно."""

    WINDOW = 60.0

    def __init__(self, per_minute: int) -> None:
        self.per_minute = max(1, per_minute)
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        """Проверить и записать попытку одной операцией (без гонки между ними)."""
        now = time.monotonic()
        with self._lock:
            bucket = self._hits.setdefault(key, deque())
            self._expire(bucket, now)
            if len(bucket) >= self.per_minute:
                return False
            bucket.append(now)
            self._prune(now)
            return True

    def check(self, key: str) -> bool:
        """Только проверить, не записывая попытку.

        Нужно входу: успешный вход не должен тратить квоту попыток. Иначе офис
        за одним адресом (NAT) упирается в лимит на десятом сотруднике и видит
        «слишком много попыток», хотя пароли у всех верные.
        """
        now = time.monotonic()
        with self._lock:
            bucket = self._hits.get(key)
            if not bucket:
                return True
            self._expire(bucket, now)
            return len(bucket) < self.per_minute

    def hit(self, key: str) -> None:
        """Записать неудачную попытку (после проверки `check`)."""
        now = time.monotonic()
        with self._lock:
            bucket = self._hits.setdefault(key, deque())
            self._expire(bucket, now)
            bucket.append(now)
            self._prune(now)

    @staticmethod
    def _expire(bucket: deque[float], now: float) -> None:
        while bucket and now - bucket[0] > RateLimiter.WINDOW:
            bucket.popleft()

    def _prune(self, now: float) -> None:
        if len(self._hits) <= 10_000:
            return
        # Не сбрасываем счётчики всем (это способ обойти лимит), а выкидываем
        # только записи, которые уже не влияют на окно, и самые старые.
        stale = [k for k, hits in self._hits.items() if not hits or now - hits[-1] > self.WINDOW]
        for stale_key in stale:
            self._hits.pop(stale_key, None)
        if len(self._hits) > 10_000:
            oldest = sorted(self._hits.items(), key=lambda pair: pair[1][-1])
            for stale_key, _ in oldest[: len(oldest) // 4]:
                self._hits.pop(stale_key, None)
