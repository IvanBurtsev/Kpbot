#!/usr/bin/env python3
"""Браузерный харнесс kpbot: голый Chrome DevTools Protocol, без Playwright.

Зачем: HTTP-тест видит код ответа, но не видит, что человек реально получил
на экране. Здесь проверяется то, что раньше смотрели глазами:

* вход под ролью (admin / manager / client_admin / client_manager);
* каждая страница матрицы: код ответа, текстовый маркер «что должно быть»,
  отсутствие маркеров ошибок (Internal Server Error, Traceback, None, nan, null,
  незакрытые шаблоны Jinja);
* ошибки консоли браузера и нарушения CSP;
* ширина 1500 px и 390 px: нет горизонтальной прокрутки документа;
* скриншоты и JSON-отчёт;
* код возврата 1 при любом провале — годится для CI и для «сдал смену».

Playwright не нужен и не ставится: запускается системный Chrome, общение с ним
идёт по WebSocket. Клиент WebSocket — на стандартной библиотеке, чтобы скрипт
работал на сервере без лишних пакетов.

Примеры:

    python scripts/e2e/pass.py --url http://127.0.0.1:8010 \\
        --admin-email admin@test.local --admin-password '...' \\
        --manager-email manager@test.local --manager-password '...' \\
        --client-admin-email director@example.ru --client-admin-password '...' \\
        --client-manager-email zakupki@example.ru --client-manager-password '...'

Пароли можно не писать в командной строке: переменные окружения
KPBOT_E2E_ADMIN_EMAIL / KPBOT_E2E_ADMIN_PASSWORD и такие же для остальных ролей.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]

# Маркеры, которых на нормальной странице быть не должно. Проверяются по
# видимому тексту (innerText), а не по HTML: в разметке бывают служебные строки.
# «{{ }}» сюда не входят: в подсказке настроек это законные подстановки
# ({{подписант}}, {{компания}}), а не незакрытый шаблон.
ERROR_MARKERS = (
    "Internal Server Error",
    "Traceback (most recent call last)",
    "jinja2.exceptions",
    "UndefinedError",
    "NoneType",
)
# Отдельные слова проверяются по границам: «nan» внутри русского слова — не ошибка.
ERROR_WORDS = ("None", "null", "nan")

LOGIN_PATHS = {"/ui/login", "/cabinet/login"}

WIDTHS = {"desktop": 1500, "mobile": 390}
HEIGHT = 900

# ---------------------------------------------------------------------------
# Матрица экранов: путь → ожидаемый код под ролью и маркер.
#
# Роли: anonymous, admin, manager (интерфейс поставщика),
# client_admin, client_manager (кабинет покупателя).
# Роли, которых нет в словаре roles, не проверяются (клетка не считается).
# ---------------------------------------------------------------------------
PAGES: list[dict[str, Any]] = [
    # --- общее ---
    {"name": "healthz", "path": "/healthz", "roles": {"anonymous": 200},
     "marker": "ok"},
    {"name": "api-docs", "path": "/api/docs", "roles": {"anonymous": 200},
     "marker": "OAS 3.1"},
    {"name": "redoc", "path": "/redoc", "roles": {"anonymous": 303},
     "redirect_to": "/api/docs", "marker_redirect": "OAS 3.1"},
    {"name": "login-ui", "path": "/ui/login", "roles": {"anonymous": 200, "admin": 303},
     "marker": "Вход", "marker_redirect": "Разобрать письмо"},
    {"name": "login-cabinet", "path": "/cabinet/login",
     "roles": {"anonymous": 200, "client_admin": 303},
     "marker": "Кабинет клиента", "marker_redirect": "Здравствуйте"},
    # --- заявки ---
    {"name": "inbox", "path": "/ui", "roles": {"anonymous": 303, "manager": 200, "admin": 200},
     "marker": "Разобрать письмо", "marker_redirect": "Вход"},
    {"name": "inbox-search", "path": "/ui?q=уголок", "roles": {"manager": 200, "admin": 200},
     "marker": "Заявки"},
    {"name": "inbox-empty", "path": "/ui?q=нет-такого-письма-никогда",
     "roles": {"manager": 200, "admin": 200}, "marker": "Заявки"},
    {"name": "stats", "path": "/ui/stats", "roles": {"anonymous": 303, "manager": 200, "admin": 200},
     "marker": "Разобрать письмо", "marker_redirect": "Вход"},
    {"name": "rfq", "path": "/ui/rfq/{rfq_id}",
     "roles": {"anonymous": 303, "manager": 200, "admin": 200},
     "marker": "Расчёт", "marker_redirect": "Вход"},
    {"name": "rfq-kp-html", "path": "/ui/rfq/{rfq_id}/kp.html",
     "roles": {"anonymous": 303, "manager": 200, "admin": 200},
     "marker": "Коммерческое предложение", "marker_redirect": "Вход"},
    {"name": "rfq-bad-id", "path": "/ui/rfq/" + "0" * 32,
     "roles": {"anonymous": 303, "manager": 404, "admin": 404},
     "marker": "заявка не найдена", "marker_redirect": "Вход"},
    # --- прайс ---
    {"name": "prices", "path": "/ui/prices",
     "roles": {"anonymous": 303, "manager": 200, "admin": 200},
     "marker": "Прайс", "marker_redirect": "Вход"},
    {"name": "prices-search", "path": "/ui/prices?q=уголок",
     "roles": {"manager": 200, "admin": 200}, "marker": "Прайс"},
    # --- подключение, админка, настройки ---
    {"name": "setup", "path": "/ui/setup",
     "roles": {"anonymous": 303, "manager": 403, "admin": 200},
     "marker": "Подключение сервиса", "marker_redirect": "Вход",
     "marker403": "раздел только для администратора"},
    {"name": "settings", "path": "/ui/settings",
     "roles": {"anonymous": 303, "manager": 403, "admin": 200},
     "marker": "Реквизиты компании", "marker_redirect": "Вход",
     "marker403": "раздел только для администратора"},
    {"name": "admin-state", "path": "/ui/admin",
     "roles": {"anonymous": 303, "manager": 403, "admin": 200},
     "marker": "Что включено", "marker_redirect": "Вход",
     "marker403": "раздел только для администратора"},
    {"name": "admin-users-tab", "path": "/ui/admin?tab=users",
     "roles": {"manager": 403, "admin": 200},
     "marker": "Пользователи", "marker403": "раздел только для администратора"},
    {"name": "admin-learned-tab", "path": "/ui/admin?tab=learned",
     "roles": {"manager": 403, "admin": 200},
     "marker": "Что сервис выучил", "marker403": "раздел только для администратора"},
    {"name": "admin-events-tab", "path": "/ui/admin?tab=events",
     "roles": {"manager": 403, "admin": 200},
     "marker": "Журнал событий", "marker403": "раздел только для администратора"},
    {"name": "admin-company-tab", "path": "/ui/admin?tab=company",
     "roles": {"manager": 403, "admin": 200},
     "marker": "Реквизиты компании", "marker403": "раздел только для администратора"},
    {"name": "admin-clients-tab", "path": "/ui/admin?tab=clients",
     "roles": {"manager": 403, "admin": 200},
     "marker": "Клиенты ЛК", "marker403": "раздел только для администратора"},
    {"name": "admin-orders-tab", "path": "/ui/admin?tab=orders",
     "roles": {"manager": 403, "admin": 200},
     "marker": "Заказы из ЛК", "marker403": "раздел только для администратора"},
    {"name": "admin-users", "path": "/ui/admin/users",
     "roles": {"manager": 403, "admin": 200},
     "marker": "Пользователи", "marker403": "раздел только для администратора"},
    {"name": "admin-events", "path": "/ui/admin/events",
     "roles": {"manager": 403, "admin": 200},
     "marker": "Журнал событий", "marker403": "раздел только для администратора"},
    {"name": "admin-learned", "path": "/ui/admin/learned",
     "roles": {"manager": 403, "admin": 200},
     "marker": "Что сервис выучил", "marker403": "раздел только для администратора"},
    {"name": "ops", "path": "/ui/ops",
     "roles": {"anonymous": 303, "manager": 403, "admin": 200},
     "marker": "Новый клиент", "marker_redirect": "Вход",
     "marker403": "раздел владельца сервиса"},
    # --- отчёт ---
    {"name": "report", "path": "/ui/report",
     "roles": {"anonymous": 303, "manager": 200, "admin": 200},
     "marker": "Отчёт пилота", "marker_redirect": "Вход"},
    {"name": "report-day", "path": "/ui/report?days=1",
     "roles": {"manager": 200, "admin": 200}, "marker": "Отчёт пилота"},
    {"name": "report-empty", "path": "/ui/report?days=3650",
     "roles": {"manager": 200, "admin": 200}, "marker": "Отчёт пилота"},
    # --- кабинет покупателя ---
    {"name": "cabinet-dashboard", "path": "/cabinet",
     "roles": {"anonymous": 303, "admin": 303, "client_admin": 200, "client_manager": 200},
     "marker": "Здравствуйте", "marker_redirect": "Кабинет клиента"},
    {"name": "cabinet-catalog", "path": "/cabinet/catalog",
     "roles": {"anonymous": 303, "admin": 303, "client_admin": 200, "client_manager": 200},
     "marker": "Каталог", "marker_redirect": "Кабинет клиента"},
    {"name": "cabinet-cart", "path": "/cabinet/cart",
     "roles": {"anonymous": 303, "admin": 303, "client_admin": 200, "client_manager": 200},
     "marker": "Корзина", "marker_redirect": "Кабинет клиента"},
    {"name": "cabinet-orders", "path": "/cabinet/orders",
     "roles": {"anonymous": 303, "admin": 303, "client_admin": 200, "client_manager": 200},
     "marker": "История заказов", "marker_redirect": "Кабинет клиента"},
    {"name": "cabinet-order", "path": "/cabinet/orders/{order_id}",
     "roles": {"anonymous": 303, "admin": 303, "client_admin": 200, "client_manager": 200},
     "marker": "Состав заказа", "marker_redirect": "Кабинет клиента"},
    {"name": "cabinet-order-invoice", "path": "/cabinet/orders/{order_id}/doc/invoice",
     "roles": {"client_admin": 200, "client_manager": 403},
     "marker": "Счёт на оплату", "marker403": "администратору компании"},
    {"name": "cabinet-order-upd", "path": "/cabinet/orders/{order_id}/doc/upd",
     "roles": {"client_admin": 200, "client_manager": 403},
     "marker": "Универсальный передаточный документ", "marker403": "администратору компании"},
    {"name": "cabinet-order-bad-id", "path": "/cabinet/orders/" + "0" * 32,
     "roles": {"client_admin": 404, "client_manager": 404},
     "marker": "заказ не найден"},
    {"name": "cabinet-act", "path": "/cabinet/documents/act",
     "roles": {"anonymous": 303, "client_admin": 200, "client_manager": 403},
     "marker": "Акт сверки", "marker_redirect": "Кабинет клиента",
     "marker403": "акт сверки доступен администратору компании"},
    {"name": "cabinet-password", "path": "/cabinet/password",
     "roles": {"anonymous": 303, "client_admin": 200, "client_manager": 200},
     "marker": "Смена пароля", "marker_redirect": "Кабинет клиента"},
    {"name": "cabinet-forgot", "path": "/cabinet/forgot",
     "roles": {"anonymous": 200, "client_admin": 200},
     "marker": "Восстановление пароля"},
]

ROLE_LABELS = {
    "anonymous": "без входа",
    "admin": "администратор",
    "manager": "менеджер",
    "client_admin": "клиент: администратор",
    "client_manager": "клиент: менеджер",
}

# ---------------------------------------------------------------------------
# Минимальный клиент WebSocket (RFC 6455) на стандартной библиотеке.
# ---------------------------------------------------------------------------


class WSError(RuntimeError):
    pass


class WebSocket:
    """Клиент WebSocket: только текстовые кадры, ping/pong и закрытие."""

    def __init__(self, url: str, timeout: float = 30.0) -> None:
        parts = urlsplit(url)
        host = parts.hostname or "127.0.0.1"
        port = parts.port or (443 if parts.scheme == "wss" else 80)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        raw = socket.create_connection((host, port), timeout=timeout)
        if parts.scheme == "wss":
            import ssl

            raw = ssl.create_default_context().wrap_socket(raw, server_hostname=host)
        self.sock = raw
        self.sock.settimeout(timeout)
        self._buf = b""
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(request.encode("ascii"))
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise WSError("соединение закрыто до рукопожатия")
            response += chunk
        head, _, rest = response.partition(b"\r\n\r\n")
        self._buf = rest
        status_line = head.split(b"\r\n", 1)[0]
        if b" 101 " not in status_line:
            raise WSError(f"рукопожатие не удалось: {status_line!r}")

    # -- низкий уровень ----------------------------------------------------
    def _recv_exact(self, size: int) -> bytes:
        while len(self._buf) < size:
            chunk = self.sock.recv(max(4096, size - len(self._buf)))
            if not chunk:
                raise WSError("соединение закрыто")
            self._buf += chunk
        data, self._buf = self._buf[:size], self._buf[size:]
        return data

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        header = bytearray([0x80 | opcode])
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", length)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", length)
        mask = os.urandom(4)
        header += mask
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self) -> str:
        fragments: list[bytes] = []
        while True:
            first = self._recv_exact(2)
            fin = bool(first[0] & 0x80)
            opcode = first[0] & 0x0F
            masked = bool(first[1] & 0x80)
            length = first[1] & 0x7F
            if length == 126:
                length = struct.unpack(">H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length)
            if masked:
                payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
            if opcode == 0x8:  # close
                raise WSError("сервер закрыл соединение")
            if opcode == 0x9:  # ping
                self._send_frame(0xA, payload)
                continue
            if opcode == 0xA:  # pong
                continue
            if opcode in (0x1, 0x2, 0x0):
                fragments.append(payload)
                if fin:
                    return b"".join(fragments).decode("utf-8", errors="replace")

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except Exception:  # noqa: BLE001 - закрытие не должно падать
            pass
        try:
            self.sock.close()
        except Exception:  # noqa: BLE001
            pass


class CDP:
    """Канал к одной странице Chrome: вызовы и накопление событий."""

    def __init__(self, ws_url: str, timeout: float = 30.0) -> None:
        self.ws = WebSocket(ws_url, timeout=timeout)
        self.timeout = timeout
        self._id = 0
        self.events: list[dict[str, Any]] = []

    def call(self, method: str, params: dict | None = None, timeout: float | None = None):
        self._id += 1
        message_id = self._id
        self.ws.sock.settimeout(timeout or self.timeout)
        self.ws.send_text(json.dumps({"id": message_id, "method": method, "params": params or {}}))
        deadline = time.monotonic() + (timeout or self.timeout)
        while True:
            remaining = max(0.1, deadline - time.monotonic())
            self.ws.sock.settimeout(remaining)
            try:
                message = json.loads(self.ws.recv_text())
            except (TimeoutError, socket.timeout) as exc:
                raise WSError(f"таймаут CDP {method}") from exc
            if message.get("id") == message_id:
                if "error" in message:
                    raise WSError(f"{method}: {message['error']}")
                return message.get("result", {})
            # window.confirm из app.js блокирует страницу до ответа.
            # В headless диалог никто не закроет — принимаем его сами.
            if message.get("method") == "Page.javascriptDialogOpening":
                self._accept_dialog()
                continue
            self.events.append(message)

    def _accept_dialog(self) -> None:
        self._id += 1
        message_id = self._id
        self.ws.send_text(json.dumps({
            "id": message_id,
            "method": "Page.handleJavaScriptDialog",
            "params": {"accept": True},
        }))
        while True:
            message = json.loads(self.ws.recv_text())
            if message.get("id") == message_id:
                return
            if message.get("method") == "Page.javascriptDialogOpening":
                break  # следующий диалог закроет внешний цикл
            self.events.append(message)

    def evaluate(self, expression: str):
        result = self.call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        if "exceptionDetails" in result:
            details = result["exceptionDetails"]
            raise WSError(f"JS: {details.get('text')}: {details.get('exception', {}).get('description', '')}")
        return result.get("result", {}).get("value")

    def close(self) -> None:
        self.ws.close()


# ---------------------------------------------------------------------------
# Запуск Chrome и вспомогательные функции.
# ---------------------------------------------------------------------------


def find_chrome(explicit: str = "") -> str:
    candidates = []
    if explicit:
        candidates.append(explicit)
    env = os.environ.get("CHROME_PATH")
    if env:
        candidates.append(env)
    if os.name == "nt":
        for base in (os.environ.get("PROGRAMFILES(X86)", ""), os.environ.get("PROGRAMFILES", ""),
                     os.environ.get("LOCALAPPDATA", "")):
            if base:
                candidates.append(str(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"))
    else:
        for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    raise SystemExit("Chrome не найден: укажите --chrome или переменную CHROME_PATH")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def resolve_no_sandbox(flag: bool = False, euid: int | None = None) -> bool:
    """Нужен ли Chrome флаг `--no-sandbox`.

    Под root (сервер, контейнер) Chrome не стартует с sandbox: debug-порт не
    открывается, и харнесс падал «Chrome не открыл порт отладки». Поэтому под
    euid 0 флаг включается сам, `--no-sandbox` — для остальных случаев.
    """
    if flag:
        return True
    if euid is None:
        geteuid = getattr(os, "geteuid", None)
        euid = geteuid() if callable(geteuid) else None
    return euid == 0


def chrome_args(
    binary: str,
    port: int,
    profile: Path,
    *,
    headless: bool = True,
    no_sandbox: bool = False,
) -> list[str]:
    """Аргументы запуска Chrome.

    Вынесено из класса, чтобы проверять в тестах без запуска браузера: под root
    обязан появиться `--no-sandbox`, иначе прод-матрица не поднимается.
    """
    args = [
        binary,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-sync",
        "--disable-default-apps",
        "--disable-translate",
        "--metrics-recording-only",
        "--mute-audio",
        "--hide-scrollbars",
        "--remote-allow-origins=*",
        f"--window-size={WIDTHS['desktop']},{HEIGHT}",
    ]
    if headless:
        args.append("--headless=new")
    if no_sandbox:
        # В контейнере ещё и маленький /dev/shm: без второго флага вкладки падают.
        args.extend(["--no-sandbox", "--disable-dev-shm-usage"])
    args.append("about:blank")
    return args


def wait_devtools(port: int, timeout: float = 20.0) -> dict:
    deadline = time.monotonic() + timeout
    url = f"http://127.0.0.1:{port}/json/version"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as response:
                return json.loads(response.read().decode("utf-8"))
        except Exception:  # noqa: BLE001 - Chrome ещё стартует
            time.sleep(0.15)
    raise SystemExit(f"Chrome не открыл порт отладки {port}")


def page_ws_url(port: int) -> str:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as response:
        targets = json.loads(response.read().decode("utf-8"))
    for target in targets:
        if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
            return target["webSocketDebuggerUrl"]
    # Chromium без вкладки: создаём пустую (в новых версиях нужен PUT).
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/json/new?about:blank", method="PUT"
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        target = json.loads(response.read().decode("utf-8"))
    return target["webSocketDebuggerUrl"]


class Chrome:
    def __init__(
        self, binary: str, profile: Path, headless: bool = True, no_sandbox: bool = False
    ) -> None:
        self.port = free_port()
        self.profile = profile
        self.no_sandbox = no_sandbox
        profile.mkdir(parents=True, exist_ok=True)
        args = chrome_args(
            binary, self.port, profile, headless=headless, no_sandbox=no_sandbox
        )
        self.log = profile / "chrome.log"
        self._log = open(self.log, "wb")
        self.process = subprocess.Popen(args, stdout=self._log, stderr=subprocess.STDOUT)
        self.version = wait_devtools(self.port)
        self.ws_url = page_ws_url(self.port)

    def close(self) -> None:
        try:
            self.process.terminate()
            self.process.wait(timeout=8)
        except Exception:  # noqa: BLE001
            try:
                self.process.kill()
            except Exception:  # noqa: BLE001
                pass
        try:
            self._log.close()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# Страница: навигация, ожидание загрузки, события.
# ---------------------------------------------------------------------------


PAGE_STATE_JS = r"""
(() => {
  const doc = document.documentElement;
  const body = document.body;
  const text = body ? body.innerText : "";
  const links = Array.from(document.querySelectorAll("a[href]"))
    .map(a => a.getAttribute("href"))
    .filter(Boolean);
  const buttons = Array.from(document.querySelectorAll("button"))
    .map(b => (b.innerText || "").trim())
    .filter(Boolean);
  const forms = Array.from(document.querySelectorAll("form"))
    .map(f => ({action: f.getAttribute("action"), method: (f.getAttribute("method") || "get").toLowerCase()}));
  return {
    title: document.title,
    h1: Array.from(document.querySelectorAll("h1")).map(h => (h.innerText || "").trim()),
    text: text,
    url: location.href,
    path: location.pathname,
    ready: document.readyState,
    scrollWidth: doc ? doc.scrollWidth : 0,
    clientWidth: doc ? doc.clientWidth : 0,
    bodyScrollWidth: body ? body.scrollWidth : 0,
    links: links,
    buttons: buttons,
    forms: forms,
    tableRows: document.querySelectorAll("table tbody tr").length,
    hasTopbar: !!document.querySelector("header.topbar"),
    csrfInputs: document.querySelectorAll('input[name="csrf_token"]').length,
  };
})()
"""


class BrowserPage:
    def __init__(self, cdp: CDP, base: str) -> None:
        self.cdp = cdp
        self.base = base.rstrip("/")

    def setup(self) -> None:
        for method in ("Page.enable", "Runtime.enable", "Log.enable", "Network.enable"):
            self.cdp.call(method)
        self.cdp.call("Network.setCacheDisabled", {"cacheDisabled": True})
        self.cdp.call("Page.setLifecycleEventsEnabled", {"enabled": True})

    def width(self, width: int) -> None:
        self.cdp.call(
            "Emulation.setDeviceMetricsOverride",
            {
                "width": width,
                "height": HEIGHT,
                "deviceScaleFactor": 1,
                "mobile": width <= 480,
                "screenWidth": width,
                "screenHeight": HEIGHT,
            },
        )

    def goto(self, path: str) -> dict[str, Any]:
        url = self.base + path
        self.cdp.events.clear()
        navigation = {"status": None, "url": url, "request_id": None}
        self.cdp.call("Page.navigate", {"url": url})
        # Ждём готовности документа, но не дольше 20 секунд: подвисшая
        # страница должна стать дефектом, а не вечным ожиданием.
        deadline = time.monotonic() + 20
        state = "loading"
        while time.monotonic() < deadline:
            try:
                state = self.cdp.evaluate("document.readyState")
            except WSError:
                state = "loading"
            if state == "complete":
                break
            time.sleep(0.1)
        time.sleep(0.2)
        info: dict[str, Any] = {"navigation": navigation, "state": state}
        try:
            info.update(self.cdp.evaluate(PAGE_STATE_JS) or {})
        except WSError as exc:
            info["error"] = str(exc)
        info["events"] = self.cdp.events[:]
        info["navigation"] = _navigation_from_events(self.cdp.events, url)
        return info

    def evaluate(self, expression: str):
        return self.cdp.evaluate(expression)

    def wait_for(self, expression: str, timeout: float = 15.0, poll: float = 0.15) -> bool:
        """Ждёт, пока выражение станет истинным (для переходов после POST)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if self.evaluate(expression):
                    return True
            except WSError:
                pass
            time.sleep(poll)
        return False

    def upload(self, selector: str, file_path: Path) -> bool:
        """Выбирает файл в input[type=file] через CDP (как человек в диалоге)."""
        document = self.cdp.call("DOM.getDocument", {"depth": 1})
        node = self.cdp.call(
            "DOM.querySelector",
            {"nodeId": document["root"]["nodeId"], "selector": selector},
        )
        node_id = node.get("nodeId")
        if not node_id:
            return False
        self.cdp.call(
            "DOM.setFileInputFiles",
            {"files": [str(file_path)], "nodeId": node_id},
        )
        return True

    def click_submit(self, form_action: str) -> bool:
        """Нажимает кнопку отправки в форме с указанным action."""
        # См. _tenant_button: подтверждения принимаем, иначе headless-браузер
        # отменяет отправку, а сценарий выглядит «кнопка не работает».
        self.evaluate("window.confirm = () => true")
        expression = f"""
        (function() {{
          const form = document.querySelector('form[action="{form_action}"]');
          if (!form) return false;
          const button = form.querySelector('button[type="submit"]') || form.querySelector('button');
          if (!button) {{ form.submit(); return true; }}
          button.click();
          return true;
        }})()
        """
        return bool(self.evaluate(expression))

    def screenshot(self, target: Path) -> bool:
        try:
            result = self.cdp.call(
                "Page.captureScreenshot",
                {"format": "png", "captureBeyondViewport": False},
                timeout=15,
            )
        except WSError:
            return False
        data = result.get("data")
        if not data:
            return False
        target.write_bytes(base64.b64decode(data))
        return True

    def login(self, kind: str, email: str, password: str) -> dict[str, Any]:
        """Вход через настоящую форму: проверяется и страница входа, и POST."""
        path = "/ui/login" if kind == "ui" else "/cabinet/login"
        landing = "/ui" if kind == "ui" else "/cabinet"
        self.goto(path)
        expression = f"""
        (function() {{
          const form = document.querySelector('form[action="{path}"]')
                    || document.querySelector('form');
          if (!form) return "no-form";
          const emailInput = form.querySelector('input[name="email"]');
          const passwordInput = form.querySelector('input[name="password"]');
          if (!passwordInput) return "no-password";
          if (emailInput) emailInput.value = {json.dumps(email)};
          passwordInput.value = {json.dumps(password)};
          const button = form.querySelector('button[type="submit"]') || form.querySelector('button');
          if (button) button.click(); else form.submit();
          return "submitted";
        }})()
        """
        submitted = self.evaluate(expression)
        if submitted not in ("submitted", None):
            return {"ok": False, "detail": f"форма входа: {submitted}"}
        deadline = time.monotonic() + 15
        path_now = ""
        while time.monotonic() < deadline:
            try:
                path_now = self.evaluate("location.pathname") or ""
            except WSError:
                path_now = ""
            # /ui/login начинается с /ui, а /cabinet/login — с /cabinet:
            # «успехом» считается только страница после входа, а не форма.
            if path_now and path_now not in LOGIN_PATHS and (
                path_now == landing or path_now.startswith(landing + "/")
            ):
                time.sleep(0.2)
                return {"ok": True, "path": path_now}
            time.sleep(0.1)
        try:
            text = self.evaluate("document.body ? document.body.innerText : ''") or ""
        except WSError:
            text = ""
        return {"ok": False, "detail": f"остался на {path_now or '?'}: {text[:160]}"}

    def discover(self, page_path: str, pattern: str) -> str:
        info = self.goto(page_path)
        import re

        for link in info.get("links") or []:
            match = re.search(pattern, link)
            if match:
                return match.group(1)
        return ""


def _url_key(url: str) -> tuple[str, str]:
    """Путь и запрос без процентов: Chrome кодирует кириллицу в адресе."""
    from urllib.parse import unquote, urlsplit

    parts = urlsplit(url or "")
    return (unquote(parts.path), unquote(parts.query))


def _navigation_from_events(events: list[dict[str, Any]], target_url: str) -> dict[str, Any]:
    """Код первого ответа на навигацию: 303 при редиректе, 403 у чужой роли.

    Сравнение адресов точное. Раньше было `startswith`, и ответ /ui/login
    (200) засчитывался как ответ на /ui — 303 превращался в 200.
    """
    result = {"status": None, "url": target_url, "final_url": None, "requests": 0}
    target_key = _url_key(target_url)
    first_status = None
    for event in events:
        method = event.get("method")
        params = event.get("params") or {}
        if method == "Network.requestWillBeSent" and params.get("type") == "Document":
            request = params.get("request") or {}
            if _url_key(request.get("url") or "") == target_key:
                result["requests"] += 1
            # 3xx не приходит отдельным responseReceived: Chrome кладёт ответ
            # в redirectResponse следующего запроса, где url — уже цель.
            redirect = params.get("redirectResponse") or {}
            if redirect and _url_key(redirect.get("url") or "") == target_key:
                if first_status is None:
                    first_status = redirect.get("status")
        elif method == "Network.responseReceived" and params.get("type") == "Document":
            response = params.get("response") or {}
            if _url_key(response.get("url") or "") == target_key and first_status is None:
                first_status = response.get("status")
        elif method == "Page.frameNavigated":
            frame = params.get("frame") or {}
            if not frame.get("parentId"):
                result["final_url"] = frame.get("url")
    result["status"] = first_status
    return result


# ---------------------------------------------------------------------------
# Проверки.
# ---------------------------------------------------------------------------


def error_texts(events: list[dict[str, Any]], ignore_urls: tuple[str, ...] = ()) -> list[str]:
    """Ошибки консоли, исключения JS и нарушения CSP.

    Ответ самого документа (403 у чужой роли, 404 у битого id) Chrome пишет
    в журнал как «Failed to load resource». Это не ошибка страницы: код ответа
    уже проверен отдельно, поэтому такие записи не считаются.
    """
    ignore = {_url_key(url) for url in ignore_urls if url}
    found: list[str] = []
    for event in events:
        method = event.get("method")
        params = event.get("params") or {}
        if method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            text = details.get("exception", {}).get("description") or details.get("text") or "исключение JS"
            found.append(f"JS: {str(text).splitlines()[0][:300]}")
        elif method == "Runtime.consoleAPICalled" and params.get("type") == "error":
            args = params.get("args") or []
            parts = []
            for arg in args:
                parts.append(str(arg.get("value") or arg.get("description") or arg.get("type") or ""))
            found.append("console.error: " + " ".join(parts)[:300])
        elif method == "Log.entryAdded":
            entry = params.get("entry") or {}
            if entry.get("level") != "error":
                continue
            url = entry.get("url") or ""
            if entry.get("source") == "network" and _url_key(url) in ignore:
                continue
            found.append(
                f"log/{entry.get('source', '?')}: {str(entry.get('text', ''))[:300]}"
            )
    return found


def text_problems(text: str) -> list[str]:
    """Маркеры ошибок в видимом тексте страницы."""
    problems = []
    for marker in ERROR_MARKERS:
        if marker in text:
            problems.append(f"на странице «{marker}»")
    import re

    for word in ERROR_WORDS:
        if re.search(rf"(?<![A-Za-zА-Яа-я]){re.escape(word)}(?![A-Za-zА-Яа-я])", text):
            problems.append(f"на странице слово «{word}»")
    return problems


@dataclass
class CellResult:
    role: str
    page: str
    path: str
    width: int
    expected: int | None = None
    status: int | None = None
    ok: bool = True
    skipped: str = ""
    problems: list[str] = field(default_factory=list)
    console: list[str] = field(default_factory=list)
    final_path: str = ""
    screenshot: str = ""
    ms: int = 0

    def fail(self, message: str) -> None:
        self.ok = False
        self.problems.append(message)

    def as_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "page": self.page,
            "path": self.path,
            "width": self.width,
            "expected": self.expected,
            "status": self.status,
            "ok": self.ok,
            "skipped": self.skipped,
            "problems": self.problems,
            "console": self.console,
            "final_path": self.final_path,
            "screenshot": self.screenshot,
            "ms": self.ms,
        }


class Runner:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.base = args.url.rstrip("/")
        self.out_dir = Path(args.out)
        if not self.out_dir.is_absolute():
            self.out_dir = ROOT / self.out_dir
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        self.shots_dir = self.out_dir / stamp
        self.shots_dir.mkdir(parents=True, exist_ok=True)
        self.cells: list[CellResult] = []
        self.credentials: dict[str, tuple[str, str]] = {}
        self.infrastructure_error = ""
        self.chrome_version = ""
        self.resolved: dict[str, str] = {}

    # -- подготовка -------------------------------------------------------
    def credentials_for(self, role: str) -> tuple[str, str] | None:
        if role == "anonymous":
            return ("", "")
        prefix = f"KPBOT_E2E_{role.upper()}"
        email = getattr(self.args, f"{role}_email", "") or os.environ.get(f"{prefix}_EMAIL", "")
        password = getattr(self.args, f"{role}_password", "") or os.environ.get(f"{prefix}_PASSWORD", "")
        if role == "admin":
            email = email or "admin@local"
            password = password or os.environ.get("KPBOT_UI_PASSWORD", "")
        if not email or not password:
            return None
        return (email, password)

    def login_kind(self, role: str) -> str:
        return "ui" if role in ("admin", "manager") else "cabinet"

    def run(self) -> int:
        no_sandbox = resolve_no_sandbox(bool(getattr(self.args, "no_sandbox", False)))
        try:
            binary = find_chrome(self.args.chrome)
            profile = self.shots_dir / "chrome-profile"
            chrome = Chrome(
                binary, profile, headless=not self.args.headed, no_sandbox=no_sandbox
            )
        except SystemExit as exc:
            print(f"[fail] {exc}")
            return 2
        except Exception as exc:  # noqa: BLE001
            print(f"[fail] Chrome не запустился: {exc}")
            return 2
        self.chrome_version = str(chrome.version.get("Browser", ""))
        suffix = " · --no-sandbox (root/контейнер)" if no_sandbox else ""
        print(f"Chrome: {self.chrome_version} · {binary}{suffix}")
        page = None
        try:
            cdp = CDP(chrome.ws_url, timeout=self.args.timeout)
            page = BrowserPage(cdp, self.base)
            page.setup()
            scenario = getattr(self.args, "scenario", "matrix")
            if scenario in ("matrix", "all"):
                self._run_roles(page)
            for name in ("demo", "setup", "ops", "admin", "cabinet"):
                if scenario == name or scenario == "all":
                    self._run_scenario(page, name)
        except Exception as exc:  # noqa: BLE001
            self.infrastructure_error = f"{type(exc).__name__}: {exc}"
            print(f"[fail] инфраструктура харнесса: {self.infrastructure_error}")
        finally:
            if page is not None:
                page.cdp.close()
            chrome.close()
        return self._finish()

    # -- роли -------------------------------------------------------------
    def _run_roles(self, page: BrowserPage) -> None:
        roles = self.args.role or ["admin", "manager", "client_admin", "client_manager"]
        for role in roles:
            creds = self.credentials_for(role)
            if creds is None:
                self._skip_role(role, "нет логина/пароля (аргументы или KPBOT_E2E_*)")
                continue
            self.credentials[role] = creds
            if role == "admin":
                self._discover_ids(page, creds)
            self._run_role(page, role, creds)
        if "anonymous" in (self.args.role or []) or not self.args.role:
            self._run_role(page, "anonymous", ("", ""))

    def _skip_role(self, role: str, reason: str) -> None:
        for spec in PAGES:
            if role in spec["roles"]:
                cell = CellResult(role=role, page=spec["name"], path=spec["path"], width=0)
                cell.skipped = reason
                self.cells.append(cell)
        print(f"[skip] {ROLE_LABELS.get(role, role)}: {reason}")

    def _discover_ids(self, page: BrowserPage, creds: tuple[str, str]) -> None:
        """Находит реальные id заявки и заказа, чтобы матрица шла по живым данным."""
        login = page.login("ui", *creds)
        if not login.get("ok"):
            print(f"[fail] вход администратора: {login.get('detail')}")
            return
        if self.args.rfq_id:
            self.resolved["rfq_id"] = self.args.rfq_id
        else:
            self.resolved["rfq_id"] = page.discover("/ui", r"/ui/rfq/([0-9a-f]{32})")
        print(f"заявка для матрицы: {self.resolved.get('rfq_id') or '—'}")
        # Заказ ищем в кабинете: для этого нужен вход клиента.
        if self.args.order_id:
            self.resolved["order_id"] = self.args.order_id
            return
        cabinet = self.credentials_for("client_admin")
        if cabinet:
            page.cdp.call("Network.clearBrowserCookies")
            cabinet_login = page.login("cabinet", *cabinet)
            if cabinet_login.get("ok"):
                self.resolved["order_id"] = page.discover(
                    "/cabinet/orders", r"/cabinet/orders/([0-9a-f]{32})"
                )
            else:
                print(f"[warn] вход клиента для поиска заказа: {cabinet_login.get('detail')}")
        print(f"заказ для матрицы: {self.resolved.get('order_id') or '—'}")

    # -- одна роль --------------------------------------------------------
    def _run_role(self, page: BrowserPage, role: str, creds: tuple[str, str]) -> None:
        page.cdp.call("Network.clearBrowserCookies")
        if role != "anonymous":
            login = page.login(self.login_kind(role), *creds)
            if not login.get("ok"):
                cell = CellResult(role=role, page="login", path="", width=0)
                cell.fail(f"вход не выполнен: {login.get('detail')}")
                self.cells.append(cell)
                print(f"[fail] вход {ROLE_LABELS.get(role, role)}: {login.get('detail')}")
                return
            print(f"[ ok ] вход: {ROLE_LABELS.get(role, role)}")

        specs = list(PAGES)
        if self.args.pages:
            wanted = {item.strip() for item in self.args.pages.split(",") if item.strip()}
            specs = [spec for spec in specs if spec["name"] in wanted or spec["path"] in wanted]

        for spec in specs:
            if role not in spec["roles"]:
                continue
            expected = spec["roles"][role]
            path, missing = self._resolve_path(spec["path"])
            if missing:
                cell = CellResult(role=role, page=spec["name"], path=spec["path"], width=0)
                cell.skipped = f"нет {missing} на стенде"
                self.cells.append(cell)
                continue
            for width_name, width in WIDTHS.items():
                if width_name in (self.args.skip_widths or ""):
                    continue
                self._check_cell(page, role, spec, path, expected, width)

    def _resolve_path(self, template: str) -> tuple[str, str]:
        """Подставляет id заявки/заказа; возвращает (путь, чего не хватает)."""
        path = template
        for key in ("rfq_id", "order_id"):
            placeholder = "{" + key + "}"
            if placeholder in path:
                value = self.resolved.get(key) or ""
                if not value:
                    return path, key
                path = path.replace(placeholder, value)
        return path, ""

    def _check_cell(
        self,
        page: BrowserPage,
        role: str,
        spec: dict[str, Any],
        path: str,
        expected: int,
        width: int,
    ) -> None:
        cell = CellResult(role=role, page=spec["name"], path=path, width=width, expected=expected)
        started = time.monotonic()
        page.width(width)
        info = page.goto(path)
        cell.ms = int((time.monotonic() - started) * 1000)
        nav = info.get("navigation") or {}
        cell.status = nav.get("status")
        cell.final_path = info.get("path") or ""
        text = info.get("text") or ""

        if info.get("error"):
            cell.fail(f"страница не отдала DOM: {info['error']}")

        # 1. Код ответа. У 303 в браузере финальная страница 200, поэтому
        #    сверяем код первого ответа на навигацию.
        if cell.status is None:
            cell.fail("не удалось определить код ответа навигации")
        elif cell.status != expected:
            cell.fail(f"код {cell.status}, ожидался {expected}")

        # 2. Куда привёл редирект. 303 — это либо форма входа (для гостя),
        #    либо рабочая страница (если человек уже вошёл), либо явно
        #    указанный адрес (/redoc → /api/docs).
        if expected == 303:
            target = spec.get("redirect_to") or ""
            landing = "/cabinet" if role in ("client_admin", "client_manager") else "/ui"
            landed_home = cell.final_path == landing or cell.final_path.startswith(landing + "/")
            if cell.final_path not in LOGIN_PATHS and not landed_home and cell.final_path != target:
                cell.fail(f"после 303 открылось {cell.final_path or '?'}, а не вход")
            marker = spec.get("marker_redirect") or ""
        elif expected == 403:
            marker = spec.get("marker403") or "нет доступа"
        elif expected == 200:
            marker = spec.get("marker") or ""
        else:
            marker = spec.get("marker") or ""
        if marker and marker not in text:
            # Swagger UI и другие страницы с JS дорисовываются после load:
            # даём до 2 секунд, иначе честная страница считается пустой.
            for _ in range(10):
                time.sleep(0.2)
                try:
                    text = page.evaluate("document.body ? document.body.innerText : ''") or ""
                except WSError:
                    break
                if marker in text:
                    break
        if marker and marker not in text:
            cell.fail(f"нет маркера «{marker}»")

        # 3. Маркеры ошибок и незакрытые шаблоны.
        cell.problems.extend(text_problems(text))

        # 4. Консоль: ошибки JS и CSP. Ответ самого документа (403/404) — не
        #    ошибка страницы: код уже проверен выше.
        cell.console = error_texts(
            info.get("events") or (),
            ignore_urls=(self.base + path, info.get("url") or "", nav.get("final_url") or ""),
        )
        if cell.console and not self.args.allow_console:
            cell.fail(f"ошибок консоли: {len(cell.console)}")

        # 5. Горизонтальная прокрутка на 1500 и 390 px.
        scroll_width = int(info.get("scrollWidth") or 0)
        client_width = int(info.get("clientWidth") or width)
        if scroll_width > client_width + 1:
            cell.fail(f"горизонтальная прокрутка: {scroll_width} > {client_width}")

        # 6. Пустая страница — отдельный дефект, даже если код 200.
        if expected == 200 and len(text.strip()) < 20:
            cell.fail("страница пустая")

        # 7. Скриншот.
        if not self.args.no_screenshots:
            shot = self.shots_dir / f"{role}-{spec['name']}-{width}.png"
            if page.screenshot(shot):
                cell.screenshot = str(shot.relative_to(ROOT)) if shot.is_relative_to(ROOT) else str(shot)

        self.cells.append(cell)
        mark = "[ ok ]" if cell.ok else "[fail]"
        detail = f"{cell.status} · {cell.ms} мс"
        if cell.problems:
            detail += " · " + "; ".join(cell.problems[:3])
        print(f"{mark} {ROLE_LABELS.get(role, role):22} {width:>4}px {path:42} {detail}")

    def _run_scenario(self, page: BrowserPage, name: str) -> None:
        """Сценарий пути: одно письмо/мастер/клиенты/кабинет — по имени."""
        role = "client_admin" if name == "cabinet" else "admin"
        creds = self.credentials_for(role)
        if creds is None:
            cell = CellResult(role="scenario", page=f"{name}-login", path="", width=0)
            cell.skipped = f"нет логина/пароля {role}"
            self.cells.append(cell)
            return
        page.cdp.call("Network.clearBrowserCookies")
        login = page.login("cabinet" if name == "cabinet" else "ui", *creds)
        if not login.get("ok"):
            cell = CellResult(role="scenario", page=f"{name}-login", path="", width=0)
            cell.fail(f"вход не выполнен: {login.get('detail')}")
            self.cells.append(cell)
            print(f"[fail] сценарий {name}: вход — {login.get('detail')}")
            return
        if name == "demo":
            scenario = DemoScenario(page, self.shots_dir, self.base)
        elif name == "setup":
            scenario = SetupScenario(page, self.shots_dir)
        elif name == "ops":
            scenario = OpsScenario(page, self.shots_dir)
        elif name == "cabinet":
            scenario = CabinetScenario(page, self.shots_dir, self.base)
        else:
            scenario = AdminScenario(page, self.shots_dir, self.base)
        try:
            results = scenario.run()
        except Exception as exc:  # noqa: BLE001 - провал шага не должен терять отчёт
            cell = CellResult(role="scenario", page=f"{name}-abort", path="", width=0)
            cell.fail(f"{type(exc).__name__}: {exc}")
            scenario.results.append(cell)
            results = scenario.results
        for cell in results:
            self.cells.append(cell)
            mark = "[ ok ]" if cell.ok else "[fail]"
            detail = "; ".join(cell.problems[:3])
            print(f"{mark} {'сценарий':22} {cell.page:34} {cell.status or '—'} {detail}")

    # -- отчёт ------------------------------------------------------------
    def _finish(self) -> int:
        checked = [cell for cell in self.cells if not cell.skipped]
        failed = [cell for cell in checked if not cell.ok]
        skipped = [cell for cell in self.cells if cell.skipped]
        report = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "base_url": self.base,
            "chrome": self.chrome_version,
            "infrastructure_error": self.infrastructure_error,
            "summary": {
                "cells_total": len(self.cells),
                "cells_checked": len(checked),
                "cells_skipped": len(skipped),
                "cells_failed": len(failed),
                "pages": len({cell.page for cell in checked}),
                "screenshots": sum(1 for cell in checked if cell.screenshot),
            },
            "cells": [cell.as_dict() for cell in self.cells],
        }
        report_path = self.shots_dir / "report.json"
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        # Последний отчёт — рядом, чтобы не искать дату в имени каталога.
        latest = self.out_dir / "report.json"
        latest.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

        print("\n" + "-" * 78)
        print(
            f"проверено ячеек: {len(checked)} · провалено: {len(failed)} · "
            f"пропущено: {len(skipped)} · страниц: {report['summary']['pages']}"
        )
        if skipped:
            print("пропущено (не считается провалом):")
            for cell in skipped[:20]:
                print(f"  - {cell.role} {cell.page}: {cell.skipped}")
        if failed:
            print("провалы:")
            for cell in failed:
                print(
                    f"  - {cell.role} {cell.width}px {cell.path}: "
                    + "; ".join(cell.problems)
                )
        print(f"отчёт: {report_path}")
        print(f"скриншоты: {self.shots_dir}")
        if self.infrastructure_error:
            return 2
        return 1 if failed else 0


class DemoScenario:
    """Демонстрационный путь: письмо → заявка → карточка → КП → одобрение.

    Проверяет не отдельные экраны, а переходы между ними: загрузку файла через
    настоящий input[type=file], пересчёт строки, одобрение, честно выключенную
    отправку и отказ. Данные меняются только на стенде-копии.
    """

    def __init__(self, page: BrowserPage, out_dir: Path, base: str) -> None:
        self.page = page
        self.out_dir = out_dir
        self.base = base
        self.results: list[CellResult] = []

    # -- проверки ---------------------------------------------------------
    def _cell(self, name: str, path: str) -> CellResult:
        cell = CellResult(role="scenario", page=name, path=path, width=WIDTHS["desktop"], expected=200)
        self.results.append(cell)
        return cell

    def _shot(self, cell: CellResult, name: str) -> None:
        target = self.out_dir / f"demo-{name}.png"
        if self.page.screenshot(target):
            cell.screenshot = (
                str(target.relative_to(ROOT)) if target.is_relative_to(ROOT) else str(target)
            )

    def _text(self) -> str:
        return self.page.evaluate("document.body ? document.body.innerText : ''") or ""

    def _fail(self, cell: CellResult, problem: str) -> None:
        cell.ok = False
        cell.problems.append(problem)
        cell.final_path = str(self.page.evaluate("location.pathname") or "")

    def _wait_path(self, prefix: str, timeout: float = 20.0) -> bool:
        expression = f"location.pathname.startsWith({json.dumps(prefix)})"
        return self.page.wait_for(expression, timeout=timeout)

    def _letter(self, name: str, body: str) -> Path:
        """Своё письмо на каждый прогон: чужой Message-ID даёт дубль."""
        import uuid

        token = uuid.uuid4().hex[:10]
        path = self.out_dir / f"{name}-{token}.eml"
        path.write_text(
            "From: scenario@example.ru\n"
            "To: sales@example.ru\n"
            f"Subject: Сценарий {name} {token}\n"
            f"Message-ID: <scenario-{name}-{token}@example.ru>\n"
            "MIME-Version: 1.0\n"
            'Content-Type: text/plain; charset="utf-8"\n'
            "Content-Transfer-Encoding: 8bit\n\n"
            f"{body}\n",
            encoding="utf-8",
        )
        return path

    # -- сценарий ---------------------------------------------------------
    def run(self) -> list[CellResult]:
        letter = self._letter(
            "clean", "Уголок 50х50 — 10 шт\nКабель ВВГнг 3х2,5 — 5 м"
        )
        second = self._letter("second", "Труба ППР 25 — 3 м")
        wrong = self.out_dir / "not-a-letter.png"
        wrong.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)

        # 1. Очередь и загрузка настоящего письма.
        cell = self._cell("demo-01-upload", "/ui")
        self.page.goto("/ui")
        if not self.page.upload('input[type="file"]', letter):
            self._fail(cell, "не найден input[type=file]")
            return self.results
        if not self.page.click_submit("/ui/upload"):
            self._fail(cell, "не найдена форма загрузки письма")
            return self.results
        if not self._wait_path("/ui/rfq/"):
            self._fail(cell, "после загрузки не открылась карточка заявки")
            self._shot(cell, "01-upload")
            return self.results
        rfq_id = str(self.page.evaluate("location.pathname") or "").rsplit("/", 1)[-1]
        text = self._text()
        if "Расчёт" not in text:
            self._fail(cell, "в карточке нет расчёта")
        if "Письмо клиента" not in text:
            self._fail(cell, "в карточке нет текста письма")
        self._shot(cell, "01-upload")

        # 2. Повторная загрузка того же письма не создаёт вторую заявку.
        cell = self._cell("demo-02-duplicate", "/ui")
        self.page.goto("/ui")
        self.page.upload('input[type="file"]', letter)
        self.page.click_submit("/ui/upload")
        self._wait_path(f"/ui/rfq/{rfq_id}")
        duplicate_text = self._text()
        if "письмо уже было обработано" not in duplicate_text:
            self._fail(cell, "повтор не сказал «письмо уже было обработано»")
        self._shot(cell, "02-duplicate")

        # 3. Не тот тип файла — понятная ошибка, а не молчание.
        cell = self._cell("demo-03-wrong-type", "/ui")
        self.page.goto("/ui")
        self.page.upload('input[type="file"]', wrong)
        self.page.click_submit("/ui/upload")
        self.page.wait_for("document.body && document.body.innerText.includes('поддерживаются только')", 10)
        wrong_text = self._text()
        if "поддерживаются только .eml и .txt" not in wrong_text:
            self._fail(cell, "на чужой тип файла нет понятного сообщения")
        cell.status = 400 if "выберите файл" in wrong_text or "только .eml" in wrong_text else 200
        self._shot(cell, "03-wrong-type")

        # 4. Правка количества и пересчёт.
        cell = self._cell("demo-04-edit-line", f"/ui/rfq/{rfq_id}")
        self.page.goto(f"/ui/rfq/{rfq_id}")
        before = self.page.evaluate(
            "document.querySelector('.totals .grand dd')?.innerText || ''"
        )
        changed = self.page.evaluate(
            """
            (function(){
              const form = document.querySelector('form[action$="/lines/1/update"]');
              if (!form) return false;
              const qty = form.querySelector('input[name="qty"]');
              if (!qty) return false;
              qty.value = "12";
              const button = form.querySelector('button[type="submit"]');
              if (button) button.click(); else form.submit();
              return true;
            })()
            """
        )
        if not changed:
            self._fail(cell, "не найдена форма количества строки 1")
        else:
            self.page.wait_for(
                "document.body && document.body.innerText.includes('строки сохранены')", 15
            )
            after = self.page.evaluate(
                "document.querySelector('.totals .grand dd')?.innerText || ''"
            )
            if "строки сохранены" not in self._text():
                self._fail(cell, "после сохранения строки нет подтверждения")
            if before and after and before == after:
                self._fail(cell, f"сумма не пересчиталась ({before} → {after})")
        self._shot(cell, "04-edit-line")

        # 5. Одобрение: письмо без человека не уходит, но ответ готовится.
        cell = self._cell("demo-05-approve", f"/ui/rfq/{rfq_id}")
        self.page.goto(f"/ui/rfq/{rfq_id}")
        if not self.page.click_submit(f"/ui/rfq/{rfq_id}/approve"):
            self._fail(cell, "нет кнопки одобрения")
        else:
            self.page.wait_for(
                "document.body && document.body.innerText.includes('одобрено')", 15
            )
            text = self._text()
            if "одобрено, черновик ответа" not in text:
                self._fail(cell, "после одобрения нет сообщения о черновике")
            if "одобрена" not in text:
                self._fail(cell, "статус заявки не стал «одобрена»")
            if "Отправка писем выключена" not in text:
                self._fail(cell, "выключенный SMTP не показан честно")
            if "Журнал" not in text:
                self._fail(cell, "в карточке нет журнала решений")
        self._shot(cell, "05-approve")

        # 6. КП HTML открывается в браузере и содержит документ.
        cell = self._cell("demo-06-kp", f"/ui/rfq/{rfq_id}/kp.html")
        info = self.page.goto(f"/ui/rfq/{rfq_id}/kp.html")
        text = info.get("text") or ""
        if "Коммерческое предложение" not in text:
            self._fail(cell, "КП HTML не открылся как документ")
        if "НДС" not in text:
            self._fail(cell, "в КП нет строки НДС")
        cell.status = (info.get("navigation") or {}).get("status")
        self._shot(cell, "06-kp")

        # 7. Отказ: причина и статус сохраняются.
        cell = self._cell("demo-07-reject", "/ui")
        self.page.goto("/ui")
        self.page.upload('input[type="file"]', second)
        self.page.click_submit("/ui/upload")
        if not self._wait_path("/ui/rfq/"):
            self._fail(cell, "второе письмо не открыло карточку")
            self._shot(cell, "07-reject")
            return self.results
        rejected_id = str(self.page.evaluate("location.pathname") or "").rsplit("/", 1)[-1]
        clicked = self.page.evaluate(
            f"""
            (function(){{
              const form = document.querySelector('form[action="/ui/rfq/{rejected_id}/reject"]');
              if (!form) return false;
              const reason = form.querySelector('input[name="reason"]');
              if (reason) reason.value = "проверка отказа";
              const button = form.querySelector('button[type="submit"]');
              if (button) button.click(); else form.submit();
              return true;
            }})()
            """
        )
        if not clicked:
            self._fail(cell, "нет формы отказа")
        else:
            self.page.wait_for(
                "document.body && document.body.innerText.includes('отклонено')", 15
            )
            text = self._text()
            if "отклонено" not in text:
                self._fail(cell, "после отказа нет подтверждения")
            if "отказ" not in text:
                self._fail(cell, "статус заявки не стал «отказ»")
        self._shot(cell, "07-reject")
        return self.results


class SetupScenario:
    """Мастер «Подключение»: три шага и честное «не всё готово»."""

    def __init__(self, page: BrowserPage, out_dir: Path) -> None:
        self.page = page
        self.out_dir = out_dir
        self.results: list[CellResult] = []

    def _cell(self, name: str) -> CellResult:
        cell = CellResult(role="scenario", page=name, path="/ui/setup", width=WIDTHS["desktop"])
        self.results.append(cell)
        return cell

    def run(self) -> list[CellResult]:
        cell = self._cell("setup-01-steps")
        info = self.page.goto("/ui/setup")
        text = info.get("text") or ""
        for marker in ("Шаг 1. Реквизиты компании", "Шаг 2. Прайс-лист", "Шаг 3. Почта"):
            if marker not in text:
                cell.ok = False
                cell.problems.append(f"нет шага «{marker}»")
        if "Не всё готово" not in text:
            cell.ok = False
            cell.problems.append("мастер не говорит, что не всё готово (каналы выключены)")
        if "Готово — можно принимать заявки и отправлять КП" in text:
            cell.ok = False
            cell.problems.append("мастер пишет «готово» при выключенных каналах")
        cell.status = (info.get("navigation") or {}).get("status")
        target = self.out_dir / "setup-01-steps.png"
        if self.page.screenshot(target):
            cell.screenshot = str(target.relative_to(ROOT)) if target.is_relative_to(ROOT) else str(target)

        # Проверка почты при выключенных каналах — два честных сообщения.
        cell = self._cell("setup-02-mail-check")
        clicked = self.page.evaluate(
            """
            (function(){
              const form = document.querySelector('form[action="/ui/setup/mail"]');
              if (!form) return false;
              const button = form.querySelector('button[type="submit"]');
              if (button) button.click(); else form.submit();
              return true;
            })()
            """
        )
        if not clicked:
            cell.ok = False
            cell.problems.append("нет кнопки проверки почты")
        else:
            self.page.wait_for("document.readyState === 'complete'", 10)
            text = self.page.evaluate("document.body ? document.body.innerText : ''") or ""
            if "приём:" not in text:
                cell.ok = False
                cell.problems.append("проверка не сказала про приём")
            if "отправка:" not in text:
                cell.ok = False
                cell.problems.append("проверка не сказала про отправку")
            if "отправка: выключена" not in text:
                cell.ok = False
                cell.problems.append("выключенная отправка не названа явно")
        target = self.out_dir / "setup-02-mail.png"
        if self.page.screenshot(target):
            cell.screenshot = str(target.relative_to(ROOT)) if target.is_relative_to(ROOT) else str(target)
        return self.results


class OpsScenario:
    """Панель владельца: клиент, ключ один раз, вход в базу и назад, пауза."""

    def __init__(self, page: BrowserPage, out_dir: Path) -> None:
        self.page = page
        self.out_dir = out_dir
        self.results: list[CellResult] = []

    def _cell(self, name: str, path: str = "/ui/ops") -> CellResult:
        cell = CellResult(role="scenario", page=name, path=path, width=WIDTHS["desktop"])
        self.results.append(cell)
        return cell

    def _text(self) -> str:
        return self.page.evaluate("document.body ? document.body.innerText : ''") or ""

    def _shot(self, cell: CellResult, name: str) -> None:
        target = self.out_dir / f"ops-{name}.png"
        if self.page.screenshot(target):
            cell.screenshot = str(target.relative_to(ROOT)) if target.is_relative_to(ROOT) else str(target)

    def _tenant_button(self, action: str, tenant_id: str, *, status: str = "") -> bool:
        # data-confirm у форм (приостановка клиента, блокировка) открывает
        # window.confirm; в headless диалог некому закрыть, и click молча
        # отменяется. Для приёмочного прогона подтверждение считаем данным.
        self.page.evaluate("window.confirm = () => true")
        status_part = ""
        if status:
            # Именно &&: с || условие «статус не тот» истинно для любой чужой
            # строки, и клик уходил в первого активного клиента, а не в нужного.
            status_part = (
                f"&& f.querySelector('input[name=\"status\"]')?.value === {json.dumps(status)}"
            )
        return bool(self.page.evaluate(
            f"""
            (function(){{
              const forms = Array.from(document.querySelectorAll('form[action="{action}"]'));
              const form = forms.find(f =>
                f.querySelector('input[name="tenant_id"]')?.value === {json.dumps(tenant_id)} {status_part});
              if (!form) return false;
              const button = form.querySelector('button[type="submit"]');
              if (button) button.click(); else form.submit();
              return true;
            }})()
            """
        ))

    def _tenant_id_by_name(self, name: str) -> str:
        return str(self.page.evaluate(
            f"""
            (function(){{
              const row = Array.from(document.querySelectorAll('tr'))
                .find(r => (r.innerText || '').includes({json.dumps(name)}));
              return row?.querySelector('input[name="tenant_id"]')?.value || '';
            }})()
            """
        ) or "")

    def run(self) -> list[CellResult]:
        import uuid

        token = uuid.uuid4().hex[:6]
        name = f"Стенд {token}"
        email = f"stand-{token}@example.ru"

        # Запоминаем заявку основной базы: в базе клиента её быть не должно.
        info = self.page.goto("/ui")
        import re

        main_match = re.search(r"/ui/rfq/([0-9a-f]{32})", "\n".join(info.get("links") or []))
        main_rfq = main_match.group(1) if main_match else ""

        # 1. Создание клиента: пароль показывается один раз.
        cell = self._cell("ops-01-create")
        self.page.goto("/ui/ops")
        created = self.page.evaluate(
            f"""
            (function(){{
              const form = document.querySelector('form[action="/ui/ops/create"]');
              if (!form) return false;
              form.querySelector('input[name="name"]').value = {json.dumps(name)};
              form.querySelector('input[name="email"]').value = {json.dumps(email)};
              const button = form.querySelector('button[type="submit"]');
              if (button) button.click(); else form.submit();
              return true;
            }})()
            """
        )
        if not created:
            cell.ok = False
            cell.problems.append("нет формы создания клиента")
            return self.results
        self.page.wait_for(
            f"document.body && document.body.innerText.includes({json.dumps('пароль')})", 15
        )
        text = self._text()
        if name not in text:
            cell.ok = False
            cell.problems.append("созданный клиент не появился в списке")
        if "покажется один раз" not in text:
            cell.ok = False
            cell.problems.append("пароль клиента не показан один раз")
        tenant_id = self._tenant_id_by_name(name)
        if not tenant_id:
            cell.ok = False
            cell.problems.append("не найден код созданного клиента")
            return self.results
        self._shot(cell, "01-create")

        # 2. Ключ: показан один раз, после перезагрузки — только «ключ есть».
        cell = self._cell("ops-02-key")
        if not self._tenant_button("/ui/ops/key", tenant_id):
            cell.ok = False
            cell.problems.append("нет кнопки выпуска ключа")
        else:
            self.page.wait_for(
                "!!document.querySelector('.box code')", 15
            )
            key = str(self.page.evaluate("document.querySelector('.box code')?.innerText || ''") or "")
            if len(key) < 20:
                cell.ok = False
                cell.problems.append("ключ не показан")
            self.page.goto("/ui/ops")
            after = self._text()
            if key and key in after:
                cell.ok = False
                cell.problems.append("ключ остался на странице после перезагрузки")
            if "ключ есть" not in after:
                cell.ok = False
                cell.problems.append("после выпуска нет отметки «ключ есть»")
        self._shot(cell, "02-key")

        # 3. Вход в базу клиента: своя пустая очередь.
        cell = self._cell("ops-03-switch", f"/ui/ops/{tenant_id}")
        if not self._tenant_button("/ui/ops/switch", tenant_id):
            cell.ok = False
            cell.problems.append("нет кнопки входа в базу клиента")
        else:
            self.page.wait_for("location.pathname === '/ui'", 20)
            time.sleep(0.4)
            text = self._text()
            if name not in text:
                cell.ok = False
                cell.problems.append("после переключения нет имени клиента в шапке")
            if "Пока пусто" not in text:
                cell.ok = False
                cell.problems.append("в базе клиента не пустая очередь (видны чужие заявки)")
        self._shot(cell, "03-switch")

        # 4. Чужая заявка по прямому адресу в базе клиента — 404.
        cell = self._cell("ops-04-isolation", f"/ui/rfq/{main_rfq}")
        if main_rfq:
            info = self.page.goto(f"/ui/rfq/{main_rfq}")
            text = info.get("text") or ""
            status = (info.get("navigation") or {}).get("status")
            cell.status = status
            if status != 404:
                cell.ok = False
                cell.problems.append(f"чужая заявка отдала {status}, ожидался 404")
            if "заявка не найдена" not in text:
                cell.ok = False
                cell.problems.append("нет сообщения «заявка не найдена»")
        else:
            cell.skipped = "в основной базе нет заявки для проверки"
        self._shot(cell, "04-isolation")

        # 5. Возврат в основную базу.
        cell = self._cell("ops-05-back")
        self.page.goto("/ui/ops")
        if not self._tenant_button("/ui/ops/switch", "default"):
            cell.ok = False
            cell.problems.append("нет кнопки возврата в основную базу")
        else:
            self.page.wait_for("location.pathname === '/ui'", 20)
            time.sleep(0.4)
            text = self._text()
            if main_rfq and f"/ui/rfq/{main_rfq}" not in "\n".join(
                str(link) for link in (self.page.evaluate(
                    "Array.from(document.querySelectorAll('a[href^=\"/ui/rfq/\"]')).map(a=>a.getAttribute('href'))"
                ) or [])
            ):
                cell.ok = False
                cell.problems.append("после возврата не видно заявок основной базы")
        self._shot(cell, "05-back")

        # 6. Пауза и возобновление.
        cell = self._cell("ops-06-pause")
        self.page.goto("/ui/ops")
        if not self._tenant_button("/ui/ops/status", tenant_id, status="paused"):
            cell.ok = False
            cell.problems.append("нет кнопки приостановки")
        else:
            self.page.wait_for(
                "document.body && document.body.innerText.includes('приостановлен')", 15
            )
            if "приостановлен" not in self._text():
                cell.ok = False
                cell.problems.append("клиент не стал приостановленным")
            # Вход в приостановленную базу — отказ, а не разлогин.
            self.page.goto("/ui/ops")
            self._tenant_button("/ui/ops/switch", tenant_id)
            self.page.wait_for(
                "document.body && document.body.innerText.includes('приостановлен')", 15
            )
            if "сначала включите" not in self._text():
                cell.ok = False
                cell.problems.append("вход в приостановленную базу не объяснён")
        self._shot(cell, "06-pause")

        cell = self._cell("ops-07-resume")
        self.page.goto("/ui/ops")
        if not self._tenant_button("/ui/ops/status", tenant_id, status="active"):
            cell.ok = False
            cell.problems.append("нет кнопки включения")
        else:
            self.page.wait_for(
                "document.body && document.body.innerText.includes('активен')", 15
            )
            if "активен" not in self._text():
                cell.ok = False
                cell.problems.append("клиент не включился обратно")
        self._shot(cell, "07-resume")
        return self.results


class AdminScenario:
    """Админка: семь вкладок, реквизиты, НДС, логотип, пользователи."""

    TABS = (
        ("state", "Что включено"),
        ("users", "Пользователи"),
        ("learned", "Что сервис выучил"),
        ("events", "Журнал событий"),
        ("company", "Реквизиты компании"),
        ("clients", "Клиенты ЛК"),
        ("orders", "Заказы из ЛК"),
    )

    def __init__(self, page: BrowserPage, out_dir: Path, base: str) -> None:
        self.page = page
        self.out_dir = out_dir
        self.base = base
        self.results: list[CellResult] = []

    def _cell(self, name: str, path: str) -> CellResult:
        cell = CellResult(role="scenario", page=name, path=path, width=WIDTHS["desktop"])
        self.results.append(cell)
        return cell

    def _text(self) -> str:
        return self.page.evaluate("document.body ? document.body.innerText : ''") or ""

    def _shot(self, cell: CellResult, name: str) -> None:
        target = self.out_dir / f"admin-{name}.png"
        if self.page.screenshot(target):
            cell.screenshot = str(target.relative_to(ROOT)) if target.is_relative_to(ROOT) else str(target)

    def _fill(self, action: str, values: dict[str, str]) -> bool:
        assignments = "\n".join(
            f"f.querySelector('[name={json.dumps(name)}]').value = {json.dumps(value)};"
            for name, value in values.items()
        )
        return bool(self.page.evaluate(
            f"""
            (function(){{
              const f = document.querySelector('form[action="{action}"]');
              if (!f) return false;
              {assignments}
              const button = f.querySelector('button[type="submit"]');
              if (button) button.click(); else f.submit();
              return true;
            }})()
            """
        ))

    def _letter(self) -> Path:
        import uuid

        token = uuid.uuid4().hex[:10]
        path = self.out_dir / f"admin-{token}.eml"
        path.write_text(
            "From: admin-scenario@example.ru\n"
            "To: sales@example.ru\n"
            f"Subject: Проверка реквизитов {token}\n"
            f"Message-ID: <admin-{token}@example.ru>\n"
            "MIME-Version: 1.0\n"
            'Content-Type: text/plain; charset="utf-8"\n\n'
            "Уголок 50х50 — 4 шт\n",
            encoding="utf-8",
        )
        return path

    def run(self) -> list[CellResult]:
        import uuid

        # 1. Семь вкладок открываются и показывают свой раздел.
        for tab, marker in self.TABS:
            cell = self._cell(f"admin-tab-{tab}", f"/ui/admin?tab={tab}")
            info = self.page.goto(f"/ui/admin?tab={tab}")
            text = info.get("text") or ""
            cell.status = (info.get("navigation") or {}).get("status")
            if marker not in text:
                cell.ok = False
                cell.problems.append(f"нет маркера «{marker}»")
            console = error_texts(
                info.get("events") or (),
                ignore_urls=(self.base + f"/ui/admin?tab={tab}",),
            )
            if console:
                cell.ok = False
                cell.problems.append(f"ошибок консоли: {len(console)}")
            self._shot(cell, f"tab-{tab}")

        # 2. Реквизиты: переименование, НДС 20 отклоняется, 22 сохраняется.
        token = uuid.uuid4().hex[:5]
        new_name = f"ООО Стенд {token}"
        cell = self._cell("admin-company-vat", "/ui/settings")
        self.page.goto("/ui/settings")
        self._fill("/ui/settings", {"name": new_name, "vat_rate": "20"})
        self.page.wait_for(
            "document.body && document.body.innerText.includes('не применяется')", 15
        )
        text = self._text()
        if "не применяется с 01.01.2026" not in text:
            cell.ok = False
            cell.problems.append("НДС 20 % сохранён без предупреждения")
        if "настройки сохранены" in text and "не полностью" not in text:
            cell.ok = False
            cell.problems.append("сохранение с незаконной ставкой показано зелёным")
        saved_rate = str(self.page.evaluate("document.querySelector('input[name=vat_rate]')?.value || ''"))
        if saved_rate != "22":
            cell.ok = False
            cell.problems.append(f"ставка после 20 % стала {saved_rate!r}, ожидалось 22")
        saved_name = str(self.page.evaluate("document.querySelector('input[name=name]')?.value || ''"))
        if saved_name != new_name:
            cell.ok = False
            cell.problems.append("название компании не сохранилось вместе с предупреждением")
        self._shot(cell, "company-vat20")

        cell = self._cell("admin-company-save", "/ui/settings")
        self.page.goto("/ui/settings")
        self._fill("/ui/settings", {"name": new_name, "vat_rate": "22"})
        self.page.wait_for(
            "document.body && document.body.innerText.includes('настройки сохранены')", 15
        )
        text = self._text()
        if "настройки сохранены" not in text:
            cell.ok = False
            cell.problems.append("НДС 22 % не сохранился")
        if new_name not in self.page.evaluate("document.querySelector('input[name=name]')?.value || ''"):
            cell.ok = False
            cell.problems.append("название компании не сохранилось")
        self._shot(cell, "company-save")

        # 3. Логотип: большой, не картинка, нормальный.
        big = self.out_dir / "big-logo.png"
        big.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * (250 * 1024))
        bad = self.out_dir / "logo.txt"
        bad.write_text("не картинка", encoding="utf-8")
        good = ROOT / "kpbot" / "static" / "favicon-32.png"

        for name, path, marker in (
            ("big", big, "логотип больше"),
            ("not-image", bad, "нужен PNG"),
        ):
            cell = self._cell(f"admin-logo-{name}", "/ui/settings")
            self.page.goto("/ui/settings")
            self.page.upload('input[name="logo"]', path)
            self.page.click_submit("/ui/settings")
            self.page.wait_for(
                f"document.body && document.body.innerText.includes({json.dumps(marker)})", 15
            )
            if marker not in self._text():
                cell.ok = False
                cell.problems.append(f"нет замечания «{marker}»")
            if "Traceback" in self._text():
                cell.ok = False
                cell.problems.append("страница с трейсбеком")
            self._shot(cell, f"logo-{name}")

        cell = self._cell("admin-logo-good", "/ui/settings")
        self.page.goto("/ui/settings")
        self.page.upload('input[name="logo"]', good)
        self.page.click_submit("/ui/settings")
        self.page.wait_for(
            "document.body && document.body.innerText.includes('настройки сохранены')", 15
        )
        if not self.page.evaluate("!!document.querySelector('img[alt=\"логотип\"]')"):
            cell.ok = False
            cell.problems.append("логотип не показан после сохранения")
        self._shot(cell, "logo-good")

        # 4. Новое КП содержит новое название компании.
        cell = self._cell("admin-kp-new-company", "/ui")
        self.page.goto("/ui")
        self.page.upload('input[type="file"]', self._letter())
        self.page.click_submit("/ui/upload")
        self.page.wait_for("location.pathname.startsWith('/ui/rfq/')", 20)
        rfq_id = str(self.page.evaluate("location.pathname") or "").rsplit("/", 1)[-1]
        info = self.page.goto(f"/ui/rfq/{rfq_id}/kp.html")
        text = info.get("text") or ""
        if new_name not in text:
            cell.ok = False
            cell.problems.append("в новом КП нет нового названия компании")
        self._shot(cell, "kp-new-company")

        # 5. Пользователи: дубль почты объясняется, блокировка обратима.
        email = f"admin-scenario-{token}@example.ru"
        password = "scenario-pass-1"
        cell = self._cell("admin-users", "/ui/admin?tab=users")
        self.page.goto("/ui/admin?tab=users")
        self._fill(
            "/ui/admin/users",
            {"email": email, "name": "Сценарий", "password": password, "role": "manager"},
        )
        self.page.wait_for(
            f"document.body && document.body.innerText.includes({json.dumps(email)})", 15
        )
        if email not in self._text():
            cell.ok = False
            cell.problems.append("пользователь не создан")
        else:
            self.page.goto("/ui/admin?tab=users")
            self._fill(
                "/ui/admin/users",
                {"email": email, "name": "Дубль", "password": password, "role": "manager"},
            )
            self.page.wait_for(
                "document.body && document.body.innerText.includes('уже занят')", 15
            )
            if "уже занят" not in self._text():
                cell.ok = False
                cell.problems.append("дубль почты не объяснён")
        self._shot(cell, "users")

        cell = self._cell("admin-user-block", "/ui/admin?tab=users")
        self.page.goto("/ui/admin?tab=users")
        blocked = bool(self.page.evaluate(
            f"""
            (function(){{
              const row = Array.from(document.querySelectorAll('tr'))
                .find(r => (r.innerText || '').includes({json.dumps(email)}));
              const button = row?.querySelector('form[action$="/delete"] button');
              if (!button) return false;
              button.click();
              return true;
            }})()
            """
        ))
        if not blocked:
            cell.ok = False
            cell.problems.append("нет кнопки блокировки")
        else:
            self.page.wait_for(
                f"document.body && document.body.innerText.includes({json.dumps('Заблокированные')})", 15
            )
            text = self._text()
            if "Заблокированные" not in text or email not in text:
                cell.ok = False
                cell.problems.append("пользователь не попал в заблокированные")
        self._shot(cell, "user-block")

        cell = self._cell("admin-user-restore", "/ui/admin?tab=users")
        self.page.goto("/ui/admin?tab=users")
        restored = bool(self.page.evaluate(
            f"""
            (function(){{
              const row = Array.from(document.querySelectorAll('tr'))
                .find(r => (r.innerText || '').includes({json.dumps(email)}));
              const button = row?.querySelector('form[action$="/restore"] button');
              if (!button) return false;
              button.click();
              return true;
            }})()
            """
        ))
        if not restored:
            cell.ok = False
            cell.problems.append("нет кнопки разблокировки")
        else:
            self.page.wait_for(
                "document.body && document.body.innerText.includes('доступ вернули')", 15
            )
            if "доступ вернули" not in self._text():
                cell.ok = False
                cell.problems.append("разблокировка не подтверждена")
        self._shot(cell, "user-restore")
        return self.results


class CabinetScenario:
    """Путь покупателя: каталог → корзина → заказ → документы → повтор."""

    def __init__(self, page: BrowserPage, out_dir: Path, base: str) -> None:
        self.page = page
        self.out_dir = out_dir
        self.base = base
        self.results: list[CellResult] = []

    def _cell(self, name: str, path: str) -> CellResult:
        cell = CellResult(role="scenario", page=name, path=path, width=WIDTHS["desktop"])
        self.results.append(cell)
        return cell

    def _text(self) -> str:
        return self.page.evaluate("document.body ? document.body.innerText : ''") or ""

    def _shot(self, cell: CellResult, name: str) -> None:
        target = self.out_dir / f"cabinet-{name}.png"
        if self.page.screenshot(target):
            cell.screenshot = str(target.relative_to(ROOT)) if target.is_relative_to(ROOT) else str(target)

    def _console(self, path: str, info: dict) -> list[str]:
        return error_texts(
            info.get("events") or (),
            ignore_urls=(self.base + path, info.get("url") or ""),
        )

    def run(self) -> list[CellResult]:
        # 1. Каталог: кладём первую доступную позицию в корзину.
        cell = self._cell("cabinet-01-catalog", "/cabinet/catalog")
        info = self.page.goto("/cabinet/catalog")
        cell.status = (info.get("navigation") or {}).get("status")
        if "Каталог" not in (info.get("text") or ""):
            cell.ok = False
            cell.problems.append("каталог не открылся")
        added = self.page.evaluate(
            """
            (function(){
              const button = document.querySelector('form[action="/cabinet/cart/add"] button:not([disabled])');
              if (!button) return false;
              button.click();
              return true;
            })()
            """
        )
        if not added:
            cell.ok = False
            cell.problems.append("нет доступной позиции для заказа")
            return self.results
        self.page.wait_for(
            "document.body && document.body.innerText.includes('добавлено в корзину')", 15
        )
        if "добавлено в корзину" not in self._text():
            cell.ok = False
            cell.problems.append("позиция не добавилась в корзину")
        self._shot(cell, "01-catalog")

        # 2. Корзина: позиция, суммы, оформление.
        cell = self._cell("cabinet-02-cart", "/cabinet/cart")
        info = self.page.goto("/cabinet/cart")
        text = info.get("text") or ""
        if "Корзина пуста" in text:
            cell.ok = False
            cell.problems.append("корзина пуста после добавления")
        if "НДС" not in text or "Итого" not in text:
            cell.ok = False
            cell.problems.append("в корзине нет НДС или итога")
        if self.page.evaluate("!!document.querySelector('form[action=\"/cabinet/orders\"]')") is False:
            cell.ok = False
            cell.problems.append("нет кнопки оформления заказа")
        self._shot(cell, "02-cart")
        if not cell.ok:
            return self.results

        # 3. Заказ: карточка, сумма, документы.
        cell = self._cell("cabinet-03-order", "/cabinet/orders")
        self.page.click_submit("/cabinet/orders")
        if not self.page.wait_for("location.pathname.startsWith('/cabinet/orders/')", 20):
            cell.ok = False
            cell.problems.append("заказ не создан")
            return self.results
        order_id = str(self.page.evaluate("location.pathname") or "").rsplit("/", 1)[-1]
        text = self._text()
        if "Итого с НДС" not in text:
            cell.ok = False
            cell.problems.append("в заказе нет итога с НДС")
        if "Состав заказа" not in text:
            cell.ok = False
            cell.problems.append("в заказе нет состава")
        total = str(self.page.evaluate(
            "document.querySelector('.cabinet-totals .total b')?.innerText || ''"
        ) or "").strip()
        if not total:
            cell.ok = False
            cell.problems.append("не удалось прочитать итог заказа")
        self._shot(cell, "03-order")

        # 4. Счёт: открывается, суммы сходятся с заказом.
        cell = self._cell("cabinet-04-invoice", f"/cabinet/orders/{order_id}/doc/invoice")
        info = self.page.goto(f"/cabinet/orders/{order_id}/doc/invoice")
        text = info.get("text") or ""
        cell.status = (info.get("navigation") or {}).get("status")
        if "Счёт на оплату" not in text:
            cell.ok = False
            cell.problems.append("счёт не открылся")
        if total and total not in text:
            cell.ok = False
            cell.problems.append(f"сумма счёта не совпала с заказом ({total})")
        if "22%" not in text.replace(" ", ""):
            cell.ok = False
            cell.problems.append("в счёте нет ставки НДС 22 %")
        self._shot(cell, "04-invoice")

        # 5. КП и УПД: документы открываются и содержат сумму.
        for kind, marker in (("kp", "Коммерческое предложение"),
                             ("upd", "Универсальный передаточный документ")):
            cell = self._cell(f"cabinet-05-{kind}", f"/cabinet/orders/{order_id}/doc/{kind}")
            info = self.page.goto(f"/cabinet/orders/{order_id}/doc/{kind}")
            text = info.get("text") or ""
            if marker not in text:
                cell.ok = False
                cell.problems.append(f"документ «{marker}» не открылся")
            if total and total not in text:
                cell.ok = False
                cell.problems.append(f"сумма {kind} не совпала с заказом")
            console = self._console(f"/cabinet/orders/{order_id}/doc/{kind}", info)
            if console:
                cell.ok = False
                cell.problems.append(f"ошибок консоли: {len(console)}")
            self._shot(cell, f"05-{kind}")

        # 6. Акт сверки: заказ в периоде.
        #
        # В таблице акта сумма заказа печатается без знака «₽» (валюта указана
        # в итоговой строке), поэтому сравниваем только цифры: раньше проверка
        # искала «1 483,52 ₽» и объявляла провал там, где суммы совпадают.
        def amount_only(value: str) -> str:
            return re.sub(r"[\s\u00a0₽]", "", value or "")

        cell = self._cell("cabinet-06-act", "/cabinet/documents/act")
        info = self.page.goto("/cabinet/documents/act")
        text = info.get("text") or ""
        if "Акт сверки" not in text:
            cell.ok = False
            cell.problems.append("акт сверки не открылся")
        needle = amount_only(total)
        if needle and needle not in amount_only(text):
            cell.ok = False
            cell.problems.append(
                f"суммы акта не совпали с заказом (в акте нет {needle})"
            )
        self._shot(cell, "06-act")

        # 7. Повтор заказа: позиции возвращаются в корзину.
        cell = self._cell("cabinet-07-repeat", f"/cabinet/orders/{order_id}")
        self.page.goto(f"/cabinet/orders/{order_id}")
        self.page.click_submit(f"/cabinet/orders/{order_id}/repeat")
        self.page.wait_for(
            "document.body && document.body.innerText.includes('позиции последнего заказа')", 15
        )
        text = self._text()
        if "позиции последнего заказа" not in text:
            cell.ok = False
            cell.problems.append("повтор не вернул позиции в корзину")
        if "Корзина пуста" in text:
            cell.ok = False
            cell.problems.append("корзина пуста после повтора")
        self._shot(cell, "07-repeat")

        # 8. Забыл пароль без SMTP: ответ не подтверждает адрес, но объясняет.
        cell = self._cell("cabinet-08-forgot", "/cabinet/forgot")
        self.page.goto("/cabinet/forgot")
        self.page.evaluate(
            """
            (function(){
              const form = document.querySelector('form[action="/cabinet/forgot"]');
              if (!form) return false;
              const email = form.querySelector('input[name="email"]');
              if (email) email.value = "buyer@example.ru";
              const button = form.querySelector('button[type="submit"]');
              if (button) button.click(); else form.submit();
              return true;
            })()
            """
        )
        self.page.wait_for(
            "document.body && document.body.innerText.includes('Если такой адрес есть')", 15
        )
        if "Если такой адрес есть" not in self._text():
            cell.ok = False
            cell.problems.append("запрос сброса не дал понятного ответа")
        self._shot(cell, "08-forgot")

        # 9. Битая ссылка сброса — понятная ошибка, не 500.
        cell = self._cell("cabinet-09-reset-bad", "/cabinet/reset")
        info = self.page.goto("/cabinet/reset?t=bogus")
        text = info.get("text") or ""
        cell.status = (info.get("navigation") or {}).get("status")
        if "недействительна" not in text:
            cell.ok = False
            cell.problems.append("битая ссылка сброса не объяснена")
        if cell.status != 400:
            cell.ok = False
            cell.problems.append(f"битая ссылка отдала {cell.status}, ожидался 400")
        self._shot(cell, "09-reset-bad")
        return self.results


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Браузерный проход kpbot по матрице экранов")
    parser.add_argument("--url", default=os.environ.get("KPBOT_URL", "http://127.0.0.1:8010"))
    parser.add_argument("--chrome", default="", help="путь к Chrome (иначе ищем сами)")
    parser.add_argument("--headed", action="store_true", help="показать окно браузера")
    parser.add_argument(
        "--no-sandbox",
        action="store_true",
        help="Chrome без sandbox: нужно под root/в контейнере (под euid 0 включается само)",
    )
    parser.add_argument("--out", default=".tmp/e2e", help="каталог отчётов и скриншотов")
    parser.add_argument("--timeout", type=float, default=30.0, help="таймаут CDP, секунд")
    parser.add_argument("--role", action="append", choices=sorted(ROLE_LABELS),
                        help="ограничить роли (можно несколько раз)")
    parser.add_argument("--pages", default="", help="список имён страниц через запятую")
    parser.add_argument(
        "--scenario", choices=("matrix", "demo", "setup", "ops", "admin", "cabinet", "all"),
        default="matrix",
        help="matrix — экраны; demo — письмо; setup — мастер; ops — клиенты; "
             "admin — админка; cabinet — покупка; all — всё",
    )
    parser.add_argument("--skip-widths", default="", help="desktop,mobile — какие ширины не проверять")
    parser.add_argument("--no-screenshots", action="store_true")
    parser.add_argument("--allow-console", action="store_true",
                        help="не считать ошибки консоли провалом (для отладки)")
    parser.add_argument("--rfq-id", default="")
    parser.add_argument("--order-id", default="")
    for role in ("admin", "manager", "client_admin", "client_manager"):
        parser.add_argument(f"--{role.replace('_', '-')}-email", default="")
        parser.add_argument(f"--{role.replace('_', '-')}-password", default="")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    # Аргументы ролей приходят через дефис, а код читает через подчёркивание.
    for role in ("admin", "manager", "client_admin", "client_manager"):
        for field_name in ("email", "password"):
            dashed = f"{role}_{field_name}"
            underscored = f"{role.replace('_', '-')}_{field_name}"
            if not hasattr(args, dashed):
                setattr(args, dashed, getattr(args, underscored, "") or "")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    return Runner(args).run()


if __name__ == "__main__":
    raise SystemExit(main())

