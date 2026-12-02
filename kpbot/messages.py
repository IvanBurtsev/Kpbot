"""Сообщения в адресе: подпись, чтобы плашка показывала только текст сервиса.

Плашки «успех/ошибка/замечание» приходят на страницу параметрами адреса
(`?flash=`, `?error=`, `?warning=`). Так удобно: после POST редирект, F5 не
переспрашивает отправку. Но адрес может составить кто угодно: ссылкой
`/ui?flash=ваша заявка одобрена` человеку показывали чужой текст зелёной
плашкой «успех» (B-070).

Решение: сервер сам подписывает адрес, который отдаёт в `Location`, а страница
показывает сообщения только с верной подписью. Подпись — HMAC на секрете
сессии, поэтому подделать текст нельзя, а динамические сообщения («прайс
обновлён: 12 позиций») продолжают работать: подписывается готовый адрес.

Подписывается путь и все параметры запроса, кроме самой подписи: сообщение,
перенесённое на другую страницу, тоже не покажется.
"""

from __future__ import annotations

import hashlib
import hmac
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

# Параметры, которые видит человек. Остальные (q, status, page) не подписываем —
# они не рисуются как сообщение и живут в адресе как обычные фильтры.
MESSAGE_PARAMS = ("flash", "error", "warning")
SIG_PARAM = "msig"


def _payload(path: str, pairs: list[tuple[str, str]]) -> str:
    body = "&".join(
        f"{quote(str(key), safe='')}={quote(str(value), safe='')}"
        for key, value in pairs
        if key != SIG_PARAM
    )
    return f"{path}?{body}"


def sign(path: str, pairs: list[tuple[str, str]], secret: str) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        _payload(path, pairs).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]


def has_message(pairs: list[tuple[str, str]]) -> bool:
    return any(key in MESSAGE_PARAMS and value for key, value in pairs)


def sign_location(location: str, secret: str) -> str:
    """Подписать адрес редиректа, если в нём есть сообщение для человека."""
    parts = urlsplit(location)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    if not has_message(pairs):
        return location
    if any(key == SIG_PARAM for key, _ in pairs):
        # Подпись уже стоит (адрес собран повторно) — второй раз не подписываем.
        return location
    query = parts.query
    if query:
        query += "&"
    query += urlencode({SIG_PARAM: sign(parts.path, pairs, secret)})
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def is_signed(path: str, pairs: list[tuple[str, str]], secret: str) -> bool:
    """Проверить подпись адреса. Адрес без сообщений считается нормальным."""
    if not has_message(pairs):
        return True
    given = next((value for key, value in pairs if key == SIG_PARAM), "")
    if not given:
        return False
    return hmac.compare_digest(sign(path, pairs, secret), given)