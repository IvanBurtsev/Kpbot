"""HTTP-слой: интерфейс рекрутера-продавца и версионированное API.

Принципы:
  * интерфейс закрыт паролем (в письмах ПДн), API — ключом в заголовке;
  * любая форма проверяет CSRF; cookie HttpOnly + SameSite=Lax;
  * размер тела ограничен до чтения файла;
  * весь пользовательский текст выводится через autoescape.
"""

from __future__ import annotations

import base64
import html
import logging
import re
import shutil
import sqlite3
import secrets
import string
import threading
import time
import uuid
from dataclasses import replace
from datetime import datetime
from contextvars import ContextVar
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, Header, HTTPException, Request, UploadFile, status
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from pydantic import BaseModel, Field, field_validator

from . import __version__
from .cabinet import ORDER_TRANSITIONS, order_transition_error, router as cabinet_router
from .cabinet_store import (
    CLIENT_ROLES,
    ORDER_STATUS_LABELS,
    ORDER_STATUSES,
    CabinetStore,
)
from .config import LEGAL_VAT_RATES, settings
from .domain import LineStatus, PriceItem, RfqLine, RfqStatus, ValidationError, quantity
from .export import build_rfq_xlsx, check_1c_sheet
from .mailer import MailError, Mailer, build_kp_message, load_attachments, reply_subject
from .mailparse import sender_address, sender_display_name
from .one_c import OneCError, client_from_settings
from .pipeline import (
    NotAnRfq,
    Pipeline,
    build_reply_text_from_store,
    legacy_vat_rates,
    rfq_lines,
    tenant_out_dir,
)
from .pricelist import (
    load_price_items_report,
    load_stock_items,
    merge_prices,
    price_item_from_form,
    warehouse_label,
)
from .render import DEMO_NAMES, DEMO_NOTE, demo_company, render_template, rub
from .report import build_pilot_report
from .security import (
    CSRF_FIELD,
    SESSION_COOKIE,
    RateLimiter,
    client_ip as resolve_client_ip,
    constant_time_equal,
    csrf_for,
    make_session,
    make_user_session,
    same_origin,
    session_issued_at,
    user_from_session,
    verify_csrf,
    verify_session,
)
from .login_guard import LoginGuard
from .messages import MESSAGE_PARAMS, is_signed, sign_location
from .users import ROLE_ADMIN, User, check_role, normalize_email
from .store import REVIEW_STATUSES, Store, utcnow
from .tenancy import get_registry
from .tenant_ctx import CLIENT_TENANT_COOKIE, client_db, current_supplier_db, supplier_db
from .validate import check_company_values
from .uploads import check_upload

from .logs import mask, register_settings_secrets, setup_logging

setup_logging()
register_settings_secrets(settings)
log = logging.getLogger("kpbot.web")

app = FastAPI(
    title="kpbot",
    version=__version__,
    docs_url=None,      # свои страницы: CDN Swagger блокируется политикой CSP
    redoc_url=None,
    openapi_url=None,   # схему отдаём своим маршрутом: в проде он закрыт
)
app.mount("/static", StaticFiles(directory=str(settings.static_dir)), name="static")
app.include_router(cabinet_router)

settings.ensure_dirs()
registry = get_registry(settings)


class TenantStore:
    """Фасад над Store: база выбирается по клиенту из контекста запроса."""

    def __init__(self, default_path: Path) -> None:
        self.default_path = default_path

    def _target(self) -> Store:
        return Store(current_supplier_db(self.default_path))

    def __getattr__(self, name: str):
        return getattr(self._target(), name)


store = TenantStore(settings.db_path)
pipeline = Pipeline(store, settings)
mailer = Mailer(settings)
limiter = RateLimiter(settings.rate_limit_per_minute)
login_limiter = RateLimiter(settings.login_rate_limit_per_minute)
# Отдельно от лимита скорости: серия неудач закрывает вход по логину и по адресу.
# Лимит «10 в минуту» не останавливает медленный подбор — одна попытка в
# 7 секунд не набирает окно, и 11 попыток подряд проходят без блокировки.
login_guard = LoginGuard(
    limit=settings.login_fail_limit,
    ip_limit=settings.login_ip_fail_limit,
    window=settings.login_fail_window_seconds,
    block=settings.login_block_seconds,
    max_block=settings.login_block_max_seconds,
)
# Один процесс обслуживает отправку КП. Двойной клик «Отправить» проходил все
# проверки одновременно; журнал писался уже после SMTP, поэтому окно 30 секунд
# не спасало. Пока письмо летит, заявка помечена «в отправке» в памяти.
_sending: set[str] = set()
_sending_guard = threading.Lock()

CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
    "script-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
)


@app.middleware("http")
async def hardening(request: Request, call_next):
    request_id = (request.headers.get("x-request-id") or uuid.uuid4().hex[:12])[:64]
    started = time.perf_counter()
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > settings.max_upload_bytes + 128 * 1024:
        # Ранний ответ не должен быть «голым»: без nosniff/CSP браузер иначе
        # обрабатывает тело иначе, чем остальные ответы сервиса.
        too_big = PlainTextResponse("файл слишком большой — уменьшите размер", status_code=413)
        too_big.headers.update({
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": CSP,
            "X-Request-ID": request_id,
        })
        return too_big

    # Кука клиента есть, а базы нет (удалена, переименована, клиент приостановлен):
    # запрос нельзя молча переводить в основную базу — это показало бы одному
    # поставщику данные другого. Но и страницу входа блокировать нельзя: со
    # «зависшей» кукой человек не сможет войти вообще.
    stale_tenant = bool(request.cookies.get(TENANT_COOKIE)) and tenant_db_from_request(request) is None
    stale_client = (
        bool(request.cookies.get(CLIENT_TENANT_COOKIE))
        and client_tenant_db_from_request(request) is None
    )
    login_path = request.url.path in ("/ui/login", "/cabinet/login")
    admin_surface = request.url.path.startswith("/ui")
    cabinet_surface = request.url.path.startswith("/cabinet")
    # Испорченная кука другой поверхности не должна выкидывать из этой:
    # «протухшая» кука кабинета на /ui раньше отправляла владельца на вход
    # кабинета и удаляла клиентскую куку.
    if not login_path and stale_tenant and admin_surface:
        log.warning("кука поставщика не разрешилась (%s) — на вход", request.url.path)
        response = RedirectResponse("/ui/login", status_code=status.HTTP_303_SEE_OTHER)
        response.delete_cookie(TENANT_COOKIE, path="/")
        return response
    if not login_path and stale_client and cabinet_surface:
        log.warning("кука кабинета не разрешилась (%s) — на вход", request.url.path)
        response = RedirectResponse("/cabinet/login", status_code=status.HTTP_303_SEE_OTHER)
        response.delete_cookie(CLIENT_TENANT_COOKIE, path="/")
        return response

    tenant_token = supplier_db.set(request_tenant_path(request))
    client_token = client_db.set(client_tenant_db_from_request(request))
    request_token = _CURRENT_REQUEST.set(request)
    # Номер запроса кладём в scope: он же попадёт на страницу ошибки, чтобы
    # человек мог назвать его поддержке, а мы нашли строку в журнале.
    request.scope["kpbot_request_id"] = request_id
    try:
        response = await call_next(request)
    except Exception:
        log.exception("req id=%s %s %s -> 500", request_id, request.method, request.url.path)
        raise
    finally:
        _CURRENT_REQUEST.reset(request_token)
        client_db.reset(client_token)
        supplier_db.reset(tenant_token)
    # Сообщение для человека (flash/error/warning) едет в адресе редиректа —
    # подписываем его здесь, чтобы страница показывала только текст сервиса
    # (B-070). Подпись ставится один раз, на готовый `Location`.
    location = response.headers.get("location")
    if location and 300 <= response.status_code < 400:
        signed = sign_location(location, settings.session_secret)
        if signed != location:
            response.headers["location"] = signed
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("Content-Security-Policy", CSP)
    if login_path and request.method == "GET" or (admin_surface and stale_client) or (
        cabinet_surface and stale_tenant
    ):
        # на странице входа забываем испорченную куку; при успешном входе новая
        # кука выставляется обработчиком, и затирать её нельзя
        if stale_tenant:
            response.delete_cookie(TENANT_COOKIE, path="/")
        if stale_client:
            response.delete_cookie(CLIENT_TENANT_COOKIE, path="/")
    if settings.public_base_url.lower().startswith("https"):
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    response.headers.setdefault("X-Request-ID", request_id)
    if request.url.path.startswith(("/ui", "/cabinet")):
        # В интерфейсе и кабинете бывают пароли API-ключи, ПДн и суммы:
        # браузерный кэш и BFCache не должны их хранить.
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("Pragma", "no-cache")
    duration_ms = (time.perf_counter() - started) * 1000
    log.info(
        "req id=%s %s %s -> %s %.0fms",
        request_id,
        request.method,
        request.url.path,
        response.status_code,
        duration_ms,
    )
    return response


@app.on_event("startup")
async def check_production_config() -> None:
    registry.ensure_default()
    created = store.ensure_default_admin(settings.ui_password)
    if created is not None:
        log.info("создан администратор %s (пароль — из KPBOT_UI_PASSWORD)", created.email)
    _audit_tenants()
    if not settings.is_production:
        return
    problems = settings.production_problems()
    if problems:
        raise RuntimeError(
            "нельзя запускаться в проде с такой конфигурацией:\n  - " + "\n  - ".join(problems)
        )
    log.info("конфигурация прода прошла проверку")


def _audit_tenants() -> None:
    """Кто обслуживается и всё ли на месте.

    Клиент без файла базы — это не «пустой клиент», а отказ в обслуживании:
    запросы к нему отклоняются, и владелец должен узнать об этом из журнала, а не
    от клиента.
    """
    tenants = registry.list()
    active = [t for t in tenants if t["status"] == "active"]
    log.info("клиентов в реестре: %s (активных %s)", len(tenants), len(active))
    for tenant in active:
        if not Path(tenant["db_path"]).exists():
            log.error(
                "база клиента %s (%s) не найдена — его запросы будут отклонены",
                tenant["id"],
                tenant["db_path"],
            )


@app.get("/healthz", include_in_schema=False)
async def healthz() -> dict:
    """Для reverse proxy и systemd: без авторизации, ничего чувствительного."""
    return {"status": "ok", "version": __version__}


@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> FileResponse:
    """Браузер просит /favicon.ico сам, даже если в HTML указан PNG.

    Без этого маршрута каждая страница писала в консоль «Failed to load
    resource: 404», и проверка «0 ошибок консоли» была невыполнима.
    """
    return FileResponse(settings.static_dir / "favicon-32.png", media_type="image/png")


DOCS_HTML = """<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>kpbot API</title>
  <link rel="icon" type="image/png" href="/static/favicon-32.png">
  <link rel="stylesheet" href="/static/docs/swagger-ui.css">
  <style>body{margin:0;background:#fafbfc}</style>
</head>
<body>
  <div id="swagger-ui"></div>
  <script src="/static/docs/swagger-ui-bundle.js"></script>
  <script src="/static/docs/swagger-init.js"></script>
</body>
</html>"""


def _docs_allowed(request: Request) -> bool:
    """В проде документация закрыта: ключ API или вход администратора."""
    if not settings.is_production:
        return True
    return _api_key_ok(request) or is_admin_request(request)


@app.get("/api/docs", include_in_schema=False)
async def api_docs(request: Request) -> HTMLResponse:
    """Документация API локальными файлами: работает без интернета и при CSP.

    Раньше страница собиралась FastAPI с CDN jsdelivr и inline-скриптом:
    политика `script-src 'self'` блокировала и то и другое, и /api/docs
    открывался пустым. Теперь Swagger UI лежит в /static/docs.
    В проде страница и схема закрыты: открытая схема API — лишняя подсказка.
    """
    if not _docs_allowed(request):
        raise HTTPException(status_code=401, detail="API docs закрыты в проде")
    return HTMLResponse(DOCS_HTML)


@app.get("/api/openapi.json", include_in_schema=False)
async def openapi_json(request: Request) -> JSONResponse:
    """Схема OpenAPI: тот же гейт, что и у /api/docs."""
    if not _docs_allowed(request):
        raise HTTPException(status_code=401, detail="API docs закрыты в проде")
    return JSONResponse(app.openapi())


@app.get("/redoc", include_in_schema=False)
async def redoc_redirect() -> RedirectResponse:
    """ReDoc больше не отдельная страница: одна документация, один адрес."""
    return RedirectResponse("/api/docs", status_code=status.HTTP_303_SEE_OTHER)


# ---------- helpers ----------


RFQ_ID_RE = re.compile(r"^[0-9a-f]{32}$")
# Адрес получателя КП. Проверяем до сборки письма: перевод строки в заголовке
# To — это подстановка получателя (Bcc), а не «странный адрес».
EMAIL_RE = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+$")
# Логин сотрудника: домен может быть и локальным («admin@local» — вход демо-стенда
# и владельца), поэтому точку в домене здесь требовать нельзя. Ограничиваем
# только структуру и длину: мусор в логине ломает список людей и журнал.
LOGIN_RE = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+$")

# Названия полей реквизитов для сообщений человеку: «обрезано» без имени поля
# ничего не объясняет, а подпись письма и вводный текст КП он ищет глазами.
COMPANY_FIELD_LABELS = {
    "name": "название",
    "inn": "ИНН",
    "kpp": "КПП",
    "address": "адрес",
    "phone": "телефон",
    "email": "почта",
    "signer": "подписант",
    "signature": "подпись письма",
    "kp_intro": "вводный текст КП",
    "account": "расчётный счёт",
    "bank": "банк",
    "bik": "БИК",
    "corr_account": "корр. счёт",
}


def ensure_rfq_id(rfq_id: str) -> str:
    """Идентификатор заявки — только 32 hex-символа, и только своя заявка.

    Без проверки значения из адреса попадает в путь к файлу (обход каталогов),
    а чужой id — в чужие документы: файлы КП лежат в общем каталоге, поэтому
    доступ проверяется по базе клиента, а не по имени файла.
    """
    if not RFQ_ID_RE.fullmatch(rfq_id or ""):
        raise HTTPException(status_code=404, detail="заявка не найдена")
    request = _CURRENT_REQUEST.get()
    if request is not None and request.url.path.startswith("/ui/"):
        page_path = f"/ui/rfq/{rfq_id}"
        # саму карточку отдаёт обработчик: он умеет показать «не найдено» страницей,
        # а не JSON-ошибкой
        if request.url.path.rstrip("/") != page_path:
            rfq = store.get_rfq(rfq_id)
            if rfq is None:
                raise HTTPException(status_code=404, detail="заявка не найдена")
            user = current_user(request)
            if (
                user is not None
                and not user.is_admin
                and rfq.get("assignee") not in (None, "", user.id)
            ):
                raise HTTPException(status_code=403, detail="заявка закреплена за другим менеджером")
    return rfq_id


def safe_int(value: object, default: int, low: int, high: int) -> int:
    """int из входных данных без падения на мусоре."""
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(low, min(number, high))


# Статусы, по которым можно фильтровать очередь. Значение из адреса сравнивается
# с белым списком: иначе опечатка в ссылке молча давала пустой список, и человек
# не понимал, что фильтр не существует.
RFQ_STATUS_VALUES = frozenset(status.value for status in RfqStatus)


def normalize_status_filter(value: object) -> tuple[str, str]:
    """Фильтр статуса из адреса → (значение, ошибка для человека)."""
    status = str(value or "").strip()[:30]
    if not status:
        return "", ""
    if status == "issues" or status in RFQ_STATUS_VALUES:
        return status, ""
    return "", f"неизвестный фильтр «{status}» — показаны все заявки"


def normalize_assignee_filter(
    value: object, *, user, users: list, is_admin: bool
) -> tuple[str, str | None, bool, bool, str]:
    """Фильтр исполнителя из адреса → (подпись, assignee, свободные, только свободные, ошибка).

    «me» — только свои, «free» — только ничьи, id пользователя — его заявки
    (админ). Менеджеру чужие id не открываются: база остаётся его областью
    видимости, а фильтр сбрасывается с объяснением — как у неизвестного статуса.
    """
    raw = str(value or "").strip()[:64]
    base_assignee = None if (user is None or is_admin) else user.id
    if not raw:
        return "", base_assignee, True, False, ""
    if raw == "me" and user is not None:
        return "me", user.id, False, False, ""
    if raw == "free":
        return "free", None, True, True, ""
    if is_admin and any(person.id == raw for person in users):
        return raw, raw, False, False, ""
    return "", base_assignee, True, False, "исполнитель не найден — фильтр сброшен"


def rfq_scope(request: Request) -> str | None:
    """Чьи заявки видит этот запрос: None — все (админ или общий вход)."""
    user = current_user(request)
    return None if (user is None or user.is_admin) else user.id


def upload_limit_mb() -> str:
    """Лимит файла для подписи в форме: он настраивается, «2 МБ» — не константа."""
    value = settings.max_upload_bytes / (1024 * 1024)
    return f"{value:g}".replace(".", ",")


def inbox_error_page(
    request: Request, *, code: int, error: str = "", flash: str = ""
) -> HTMLResponse:
    """Страница «Заявки» с ошибкой — в том же объёме прав, что и обычная.

    Раньше обработчики ошибок (плохой файл, ненайденная заявка) рисовали
    `store.list_rfqs(100)` без фильтра по исполнителю: менеджер видел в списке
    темы и отправителей чужих заявок. Здесь та же выборка, что и на главной.
    """
    user = current_user(request)
    scope = rfq_scope(request)
    return page(
        "inbox.html",
        request,
        code=code,
        active_page="inbox",
        rfqs=_with_sender_names(store.list_rfqs(100, assignee=scope)),
        users=store.users() if (user and user.is_admin) else [],
        report=store.report(30, assignee=scope),
        error=error,
        flash=flash,
        page_number=1,
        has_next=False,
    )


def _upload_error(error: str) -> RedirectResponse:
    """Ошибка загрузки письма — редирект на GET, а не ответ на POST.

    Раньше отказ приходил страницей прямо на `POST /ui/upload`: F5 предлагал
    «отправить форму повторно», хотя файл уже отклонён (B-071). Теперь как у
    входа после B-065: POST → 303 → обычный GET `/ui?error=…` с красной плашкой.
    """
    return RedirectResponse(f"/ui?error={quote(error)}", status_code=status.HTTP_303_SEE_OTHER)


def rate_key(request: Request) -> str:
    """Лимит считаем по пользователю, иначе несколько менеджеров за одним IP делят квоту."""
    user = current_user(request)
    return f"user:{user.id}" if user else f"ip:{client_ip(request)}"


TENANT_COOKIE = "kpbot_tenant"
# Переключатель базы живёт 12 часов, а не 30 дней: владелец, зашедший к клиенту,
# иначе «застревал» в чужой базе на месяц и видел там другой прайс и заявки.
TENANT_SWITCH_TTL = 12 * 3600
_tenant_db = supplier_db
# Текущий запрос: нужен там, где проверка доступа должна знать, кто пришёл
# (например, скачивание КП по id, а не по карточке).
_CURRENT_REQUEST = ContextVar("kpbot_current_request", default=None)


def _tenant_path_from_token(token: str | None, ttl: int) -> Path | None:
    if not token:
        return None
    tenant_id = user_from_session(settings.session_secret, token, ttl)
    if not tenant_id:
        return None
    tenant = registry.get(tenant_id)
    if not tenant or tenant["status"] != "active":
        return None
    path = Path(tenant["db_path"])
    return path if path.exists() else None


def tenant_db_from_request(request: Request) -> Path | None:
    """База клиента по подписанной куке админки; None — основная база."""
    return _tenant_path_from_token(request.cookies.get(TENANT_COOKIE), TENANT_SWITCH_TTL)


def client_tenant_db_from_request(request: Request) -> Path | None:
    """База поставщика, в кабинет которого вошёл покупатель; None — основная."""
    return _tenant_path_from_token(request.cookies.get(CLIENT_TENANT_COOKIE), 86400 * 30)


def _api_key_ok(request: Request) -> bool:
    """Ключ API. Ключ клиента работает только со своим клиентом.

    Общий ключ владельца адресует только основную базу: иначе утечка одного ключа
    открывала бы заявки и финансы всех клиентов (аудит, дефект 23). Владельцу для
    работы в чужой базе нужен ключ этого клиента — он выдаётся в `/ui/ops`.
    """
    provided = request.headers.get("x-api-key") or ""
    if not provided:
        return False
    code = (request.headers.get("x-tenant") or "").strip()
    if code:
        tenant = registry.get(code)
        if not tenant or tenant["status"] != "active":
            return False
        return registry.verify_key(tenant["id"], provided)
    return constant_time_equal(provided, settings.api_key)


def request_tenant_path(request: Request) -> Path | None:
    """База для запроса: заголовок X-Tenant важнее куки.

    Раньше кука проверялась первой, поэтому ключ клиента B вместе с кукой
    клиента A исполнял запрос в базе A: проверка «ключ подходит к X-Tenant»
    становилась бесполезной. Для API клиента базу определяет ключ, а кука —
    это вход сотрудника в интерфейс, где X-Tenant не передаётся.
    """
    code = (request.headers.get("x-tenant") or "").strip()
    if code:
        if not _api_key_ok(request):
            return None
        tenant = registry.get(code)
        if not tenant or tenant["status"] != "active":
            return None
        path = Path(tenant["db_path"])
        return path if path.exists() else None
    return tenant_db_from_request(request)


def client_ip(request: Request) -> str:
    return resolve_client_ip(request, settings.trusted_proxy_set)


def session_of(request: Request) -> str | None:
    return request.cookies.get(SESSION_COOKIE)


def _changed_at_timestamp(value: str) -> float:
    """ISO-время смены пароля → epoch. Пустое/битое — 0 (проверка не нужна)."""
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def current_supplier_tenant(request: Request) -> str:
    """Код клиента, в чьей базе работает этот запрос (для привязки сессии)."""
    code = user_from_session(
        settings.session_secret, request.cookies.get(TENANT_COOKIE), TENANT_SWITCH_TTL
    )
    if code and registry.get(code):
        return code
    header = (request.headers.get("x-tenant") or "").strip()
    if header and request_tenant_path(request) is not None and registry.get(header):
        return header
    return "default"


def _session_sub(tenant_id: str, user_id: str) -> str:
    """Кому выдан вход: клиент и человек.

    Без клиента в сессии вход одного поставщика принимался бы в базе другого:
    сессия — это просто подписанный id, и проверять его нужно в своём контексте.
    """
    return f"{tenant_id}:{user_id}"


def current_user(request: Request) -> User | None:
    """Кто пришёл: из подписанной куки. None — не авторизован.

    Cookie, выданная до смены пароля, недействительна: иначе уволенный
    сотрудник или украденный ноутбук работал бы до истечения TTL.
    """
    token = session_of(request)
    sub = user_from_session(settings.session_secret, token, settings.session_ttl_seconds)
    if not sub:
        return None
    tenant_id, _, user_id = sub.partition(":")
    if not user_id:
        # сессия старого формата (без клиента) — просим войти заново
        return None
    current = current_supplier_tenant(request)
    if tenant_id == current:
        user = store.user_by_id(user_id)
    elif tenant_id == "default":
        # Владелец сервиса: учётка в основной базе, он смотрит клиентов по /ui/ops.
        owner = Store(settings.db_path).user_by_id(user_id)
        user = owner if (owner is not None and owner.is_admin) else None
    else:
        user = None
    if user is None:
        return None
    changed = _changed_at_timestamp(user.password_changed_at)
    if changed:
        issued = session_issued_at(settings.session_secret, token, settings.session_ttl_seconds)
        if issued is None or issued + 1 < changed:
            return None
    return user


def is_authenticated(request: Request) -> bool:
    if current_user(request) is not None:
        return True
    if not settings.shared_login_allowed:
        # В проде вход общим паролем закрыт: нет ни личности, ни возможности
        # отозвать доступ у одного человека.
        return False
    # совместимость: одиночный пароль из конфигурации работает как вход администратора
    return verify_session(settings.session_secret, session_of(request), settings.session_ttl_seconds)


def actor_of(request: Request) -> str:
    """Кто действует: вошедший пользователь, иначе адрес (общий пароль/демо).

    В журнале должно быть видно человека, а не «ui:127.0.0.1», иначе на вопрос
    «кто одобрил эту цену» ответить нельзя.
    """
    user = current_user(request)
    if user is not None:
        return f"user:{user.email}"
    return f"ui:{client_ip(request)}"


def is_admin_request(request: Request) -> bool:
    """Администратор: пользователь с ролью admin или вход общим паролем."""
    user = current_user(request)
    if user is not None:
        return user.is_admin
    if not settings.shared_login_allowed:
        return False
    return verify_session(settings.session_secret, session_of(request), settings.session_ttl_seconds)


def page(name: str, request: Request, *, code: int = 200, **context: object) -> HTMLResponse:
    session = session_of(request)
    user = current_user(request)
    # Плашка рисуется только из подписанного адреса: чужой текст, вставленный
    # в ссылку (`/ui?flash=заявка одобрена`), до страницы не доходит (B-070).
    # Сообщения, которые обработчик положил сам (ошибки формы после POST), в
    # адресе не стоят и остаются как есть.
    if not is_signed(request.url.path, list(request.query_params.multi_items()), settings.session_secret):
        for key in MESSAGE_PARAMS:
            if key in context:
                context[key] = ""
    body = render_template(
        name,
        authenticated=is_authenticated(request),
        current_user=user,
        is_admin=bool(user and user.is_admin),
        # Пункт меню «Админка» должен совпадать с тем, что пускает сервер:
        # при входе общим паролем (демо/разработка) пользователя нет, но права
        # администратора есть — раньше раздел был доступен, а ссылки на него не было.
        can_admin=is_admin_request(request),
        is_owner=is_owner(request),
        tenant_name=_tenant_name(),
        csrf_token=csrf_for(settings.session_secret, session),
        price_count=store.price_count(),
        smtp_ready=bool(mailer.enabled and mailer.host),
        prices_include_vat=settings.prices_include_vat,
        shared_login_allowed=settings.shared_login_allowed,
        upload_limit_mb=upload_limit_mb(),
        **context,
    )
    return HTMLResponse(body, status_code=code)


def login_redirect(request: Request) -> RedirectResponse:
    """На вход. Если кука была, но сессия кончилась — говорим об этом вслух.

    Молчаливый переход на форму входа выглядел как «меня выкинуло»: человек не
    понимал, почему его загрузка не сработала (B-074). Код ошибки — в адресе,
    текст — в LOGIN_ERRORS: подставить чужой текст через ссылку по-прежнему
    нельзя.
    """
    code = "expired" if request.cookies.get(SESSION_COOKIE) else ""
    target = f"/ui/login?e={code}" if code else "/ui/login"
    return RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)


@app.exception_handler(RequestValidationError)
async def ui_validation_error(request: Request, exc: RequestValidationError):
    """Ошибка разбора запроса: на странице интерфейса — страница, в API — JSON.

    FastAPI по умолчанию отвечает браузеру JSON вида
    `{"detail":[{"loc":["body","file"],"msg":"Field required"}]}`. Человек,
    отправивший форму без файла, видел техническую строку вместо подсказки,
    а страница теряла шапку, меню и фильтры. Для /ui отдаём обычную страницу
    «Заявки» с понятным текстом; поля с ошибкой пишем в журнал, но не в ответ:
    в `input` у FastAPI бывает значение из формы, а это ПДн.
    """
    if not request.url.path.startswith("/ui"):
        return await request_validation_exception_handler(request, exc)
    fields = ", ".join(
        ".".join(str(part) for part in error.get("loc", ()) if part not in ("body", "path", "query"))
        for error in exc.errors()
    )
    log.warning(
        "неверные данные запроса %s %s: %s", request.method, request.url.path, fields[:200]
    )
    if not is_authenticated(request):
        return page("login.html", request, code=422, error="неверные данные запроса")
    if request.url.path.startswith("/ui/review"):
        # Ошибка разбора адреса в очереди: человек работал с ней, поэтому
        # возвращаем туда с объяснением, а не на страницу «Заявки».
        if request.method == "POST":
            message = "номер строки должен быть числом — обновите страницу"
        else:
            message = "неверные параметры адреса — обновите страницу"
        return RedirectResponse(
            f"/ui/review?error={quote(message)}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if request.url.path == "/ui/upload":
        detail = "выберите файл .eml или .txt"
    else:
        detail = "неверные данные запроса — обновите страницу и повторите"
    return inbox_error_page(request, code=422, error=detail)


@app.exception_handler(HTTPException)
@app.exception_handler(StarletteHTTPException)
async def ui_http_error(request: Request, exc: StarletteHTTPException):
    """Ошибка маршрута в интерфейсе — страницей, в API — JSON.

    Раньше неверный адрес заявки (`/ui/rfq/abc`) отдавал браузеру голый JSON
    `{"detail": "заявка не найдена"}`: человек видел техническую строку без
    навигации и не понимал, что делать. Теперь для GET-страниц интерфейса
    показывается обычная страница «Заявки» с тем же сообщением.

    Обработчик регистрируется на starlette-исключение: именно его бросает
    маршрутизатор на неизвестный адрес и неверный метод, а fastapi.HTTPException —
    его подкласс, поэтому покрыты оба случая.
    """
    if request.url.path.startswith("/ui"):
        detail = exc.detail if isinstance(exc.detail, str) else "страница недоступна"
        if detail == "csrf failed":
            detail = "страница устарела — обновите её и повторите действие"
        if detail in {"Not Found", "Method Not Allowed"}:
            detail = (
                "страница не найдена"
                if exc.status_code == 404
                else "этот адрес не поддерживает такой метод запроса"
            )
        if exc.status_code == 401 or not is_authenticated(request):
            # Без входа нельзя показывать очередь: страница ошибки не должна
            # подменять собой авторизацию. Только форма входа с тем же кодом.
            return page("login.html", request, code=exc.status_code, error=detail)
        return inbox_error_page(request, code=exc.status_code, error=detail)
    return JSONResponse(
        {"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers
    )


@app.exception_handler(Exception)
async def unhandled_error(request: Request, exc: Exception):
    """Одна понятная страница на любую необработанную ошибку — и JSON в API.

    Раньше браузер получал голое «Internal Server Error» без единой зацепки:
    трассировка была в журнале, а связать её с действием человека было нечем.
    Теперь на странице и в журнале один и тот же номер запроса, а трассировка
    остаётся только в журнале — наружу её не отдаём.

    В API — JSON: интеграция (1С, скрипт клиента) разбирает ответ как JSON и на
    HTML-странице падала на разборе тела, не понимая, повторить запрос или нет.
    """
    request_id = (
        request.scope.get("kpbot_request_id")
        or (request.headers.get("x-request-id") or "")[:64]
        or uuid.uuid4().hex[:12]
    )
    log.error(
        "необработанная ошибка (%s) %s %s", request_id, request.method, request.url.path,
        exc_info=exc,
    )
    if is_api_request(request):
        return JSONResponse(
            {
                "detail": "внутренняя ошибка сервера",
                "error": "внутренняя ошибка сервера",
                "request_id": request_id,
            },
            status_code=500,
            headers={
                "X-Request-ID": request_id,
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )
    body = f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Внутренняя ошибка · kpbot</title></head>
<body style="font:15px/1.6 -apple-system,Segoe UI,Roboto,Arial,sans-serif;color:#14181f;
             max-width:560px;margin:64px auto;padding:0 20px">
<h1 style="font-size:20px;margin:0 0 12px">Внутренняя ошибка</h1>
<p>Запрос не выполнен. Код для поддержки: <code>{html.escape(request_id)}</code>.</p>
<p style="color:#6b7480">Повторите действие. Если ошибка повторяется — передайте код
администратору: по нему в журнале найдётся точная причина. Если действие меняло данные,
проверьте результат перед повтором.</p>
<p><a href="/ui" style="color:#1a5fd0">Вернуться в интерфейс</a></p>
</body></html>"""
    return HTMLResponse(
        body,
        status_code=500,
        headers={
            "X-Request-ID": request_id,
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            # Страница ошибки проходит мимо обычной обвязки — политику ставим явно.
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
                "frame-ancestors 'none'"
            ),
        },
    )


# ---------- UI ----------


@app.get("/", include_in_schema=False)
async def root() -> RedirectResponse:
    return RedirectResponse("/ui")


def _upload_temp(suffix: str, prefix: str) -> Path:
    """Свой временный файл на каждый запрос.

    Раньше все клиенты писали в общий `price_upload.xlsx`: две одновременные
    загрузки разных поставщиков могли подменить файл друг друга — и прайс
    одного применялся в базе другого. Плюс файл оставался на диске навсегда.
    """
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    return settings.data_dir / f"{prefix}-{uuid.uuid4().hex}{suffix}"


def _with_sender_names(rfqs: list[dict]) -> list[dict]:
    """В списке показываем компанию, а не «компания <почта>» — без дубля."""
    for rfq in rfqs:
        rfq["sender_name"] = sender_display_name(str(rfq.get("sender") or ""))
    return rfqs


@app.get("/ui", response_class=HTMLResponse)
def ui_inbox(request: Request, flash: str = "", error: str = ""):
    if not is_authenticated(request):
        return login_redirect(request)
    user = current_user(request)
    # Менеджер видит свои и свободные заявки — и сводка должна считаться по тем
    # же заявкам, иначе «Заявок за 30 дней» на главной не сходится со списком.
    scope = rfq_scope(request)
    is_admin = is_admin_request(request)
    users = store.users() if is_admin else []
    query = (request.query_params.get("q") or "").strip()[:100]
    status_filter, status_error = normalize_status_filter(
        request.query_params.get("status")
    )
    assignee_filter, assignee_id, include_unassigned, only_unassigned, assignee_error = (
        normalize_assignee_filter(
            request.query_params.get("assignee"), user=user, users=users, is_admin=is_admin
        )
    )
    page_number = safe_int(request.query_params.get("page"), 1, 1, 1000)
    per_page = 50
    # +1 строка, чтобы знать, есть ли следующая страница, не считая COUNT(*)
    rows = store.list_rfqs(
        per_page + 1,
        assignee=assignee_id,
        include_unassigned=include_unassigned,
        only_unassigned=only_unassigned,
        query=query or None,
        status=status_filter or None,
        offset=(page_number - 1) * per_page,
    )
    has_next = len(rows) > per_page
    rfqs = _with_sender_names(rows[:per_page])
    # Курсор для счётчика «пришло ещё N»: самое свежее, что человек уже видит.
    # Пустой список — время отрисовки, чтобы не пропустить первое же письмо.
    cursor = (rfqs[0]["created_at"], rfqs[0]["id"]) if rfqs else (utcnow(), "")
    return page(
        "inbox.html",
        request,
        active_page="inbox",
        rfqs=rfqs,
        users=users,
        report=store.report(30, assignee=scope),
        flash=flash[:200],
        error=(error or status_error or assignee_error)[:300],
        q=query,
        status_filter=status_filter,
        assignee_filter=assignee_filter,
        cursor_after=cursor[0],
        cursor_id=cursor[1],
        page_number=page_number,
        per_page=per_page,
        has_next=has_next,
    )


# Метка времени заявки в адресе счётчика: только канонический вид, который
# отдаёт utcnow() (ISO с часовым поясом). Иначе в SQL ушла бы произвольная строка.
CREATED_AT_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$")


@app.get("/ui/inbox/count")
def ui_inbox_count(
    request: Request,
    q: str = "",
    status: str = "",
    assignee: str = "",
    after: str = "",
    after_id: str = "",
):
    """Сколько заявок пришло после того, что человек уже видит (B-075).

    Отдаёт только число: тянуть весь список ради плашки незачем. Фильтры те же,
    что у страницы, иначе счётчик обещал бы заявки, которых в списке не будет.
    """
    if not is_authenticated(request):
        # Имя `status` в этой функции занято параметром фильтра, поэтому коды —
        # числами: модуль fastapi.status здесь затенён (B-075).
        return JSONResponse({"error": "нужен вход"}, status_code=401)
    user = current_user(request)
    is_admin = is_admin_request(request)
    users = store.users() if is_admin else []
    _, assignee_id, include_unassigned, only_unassigned, _ = normalize_assignee_filter(
        assignee, user=user, users=users, is_admin=is_admin
    )
    status_value, _ = normalize_status_filter(status)
    cursor = None
    after = (after or "").strip()
    if after:
        if not CREATED_AT_RE.match(after[:40]):
            return JSONResponse({"error": "неверный курсор времени"}, status_code=400)
        cursor = (after[:40], (after_id or "").strip()[:40])
    total = store.count_rfqs(
        assignee=assignee_id,
        include_unassigned=include_unassigned,
        only_unassigned=only_unassigned,
        query=(q or "").strip()[:100] or None,
        status=status_value or None,
        after=cursor,
    )
    return JSONResponse({"new": total})


REVIEW_PAGE = 50


@app.get("/ui/review", response_class=HTMLResponse)
def ui_review(
    request: Request, status: str = "", offset: int = 0, flash: str = "", error: str = ""
):
    """Очередь «не разобралось»: строки, которые не вошли в расчёт.

    Раньше сомнительные строки были видны только счётчиком в «Заявках»:
    менеджер открывал карточку за карточкой и не мог запомнить формулировку
    одним действием. Здесь — построчный список и «Запомнить».
    """
    if not is_authenticated(request):
        return login_redirect(request)
    status_filter = status.strip()[:30]
    filter_error = ""
    if status_filter and status_filter not in REVIEW_STATUSES:
        # Раньше такой адрес молча терял фильтр и сообщение об ошибке: человек
        # видел «все строки» и не понимал, почему выбранный фильтр исчез.
        filter_error = f"неизвестный фильтр «{status_filter}» — показаны все строки"
        status_filter = ""
    offset = max(0, min(offset, 100_000))
    scope = rfq_scope(request)
    counts = store.review_counts(assignee=scope)
    total = counts[status_filter] if status_filter else counts["total"]
    if total and offset >= total:
        # Страница из старой ссылки после разбора очереди: показываем последнюю,
        # а не пустоту с подписью «показаны первые 0 из 0».
        offset = ((total - 1) // REVIEW_PAGE) * REVIEW_PAGE
    rows = store.review_lines(
        REVIEW_PAGE, status=status_filter or None, assignee=scope, offset=offset
    )
    # Подсказки только для строк очереди: полный прайс в каждой строке раздул
    # бы страницу на тысячах позиций.
    index = pipeline.price_index()
    for row in rows:
        row["candidates"] = index.top(row["raw_text"], 5)
    return page(
        "review.html",
        request,
        active_page="review",
        rows=rows,
        counts=counts,
        status_filter=status_filter,
        offset=offset,
        total=total,
        prev_offset=offset if offset > 0 else None,
        next_offset=offset + len(rows) if offset + len(rows) < total else None,
        flash=flash[:200],
        error=(error[:300] or filter_error),
    )


@app.post("/ui/review/{rfq_id}/{idx}/remember")
async def ui_review_remember(request: Request, rfq_id: str, idx: int):
    """Сохраняет строку и включает выученную пару сразу — без второго письма."""
    if not is_authenticated(request):
        return login_redirect(request)
    ensure_rfq_id(rfq_id)
    form = await verified_form(request)
    back_status = str(form.get("status", "")).strip()
    if back_status not in REVIEW_STATUSES:
        back_status = ""
    user = current_user(request)
    rfq = store.get_rfq(rfq_id)
    if rfq is None:
        raise HTTPException(status_code=404, detail="заявка не найдена")
    if user is not None and not user.is_admin and rfq.get("assignee") not in (None, "", user.id):
        raise HTTPException(status_code=403, detail="заявка закреплена за другим менеджером")
    # Очередь не показывает отправленные и отклонённые заявки, но старая
    # вкладка могла сохранить форму: «Запомнить» по ней возвращало отклонённую
    # заявку в работу, хотя строки уже зафиксированы решением человека.
    if rfq["status"] in (RfqStatus.SENT.value, RfqStatus.REJECTED.value):
        reason = "отправлена" if rfq["status"] == RfqStatus.SENT.value else "отклонена"
        return _review_back(
            back_status,
            f"заявка уже {reason} — строки зафиксированы, откройте карточку",
            error=True,
        )

    _rfq, lines = lines_from_db(rfq_id)
    target = next((line for line in lines if line.idx == idx), None)
    if target is None:
        return _review_back(
            back_status, "строка не найдена — обновите страницу", error=True
        )
    if target.status is LineStatus.OK:
        # Строку уже разобрали (другая вкладка, другой менеджер): повторное
        # «Запомнить» молча создавало новую версию КП и переучивало правило.
        return _review_back(
            back_status, "строка уже разобрана — обновите страницу", error=True
        )
    # idx — это номер по порядку, а не идентификатор: после удаления строки
    # номера сдвигаются, и старая вкладка попадала в чужую строку. Сверяем
    # текст, который был на экране, с тем, что лежит в базе.
    shown_raw = str(form.get("raw_text", "")).strip()
    if shown_raw and shown_raw != (target.raw_text or "").strip():
        return _review_back(
            back_status,
            "список устарел: строка изменилась — обновите страницу",
            error=True,
        )
    item = resolve_price_item(str(form.get("sku", "")).strip())
    if item is None:
        return _review_back(
            back_status,
            "выберите позицию из прайса — иначе запоминать нечего",
            error=True,
        )
    # Единица — часть позиции: «5 м» по цене за штуку нельзя молча превращать
    # в «5 шт» (ошибка в цене). Человек должен сделать это осознанно в карточке.
    if (
        target.unit
        and item.unit
        and target.unit.strip().casefold() != item.unit.strip().casefold()
    ):
        return _review_back(
            back_status,
            f"единица в письме «{target.unit}» не совпадает с прайсом «{item.unit}» — "
            "откройте карточку и укажите количество в единицах прайса",
            error=True,
        )

    raw_qty = str(form.get("qty", "")).strip()
    if raw_qty:
        qty = parse_qty(raw_qty)
        error = qty_error(qty)
        if error:
            return _review_back(back_status, error, error=True)
        try:
            target.qty = quantity(qty)
        except ValidationError as exc:
            return _review_back(back_status, str(exc), error=True)
    if target.qty is None or target.qty <= 0:
        return _review_back(
            back_status,
            "укажите количество — без него строка не войдёт в расчёт",
            error=True,
        )

    target.matched_sku = item.sku
    target.matched_name = item.name
    target.unit = item.unit
    target.match_score = 1.0
    target.status = LineStatus.OK
    target.note = ""
    was_approved = rfq["status"] == RfqStatus.APPROVED.value
    try:
        await run_in_threadpool(
            pipeline.apply_edits,
            rfq_id,
            lines,
            actor=actor_of(request),
            note=f"очередь разбора: строка {idx} → {item.sku}",
        )
    except PermissionError as exc:
        return _review_back(back_status, str(exc), error=True)
    except ValidationError as exc:
        return _review_back(back_status, str(exc), error=True)
    except KeyError:
        raise HTTPException(status_code=404, detail="заявка не найдена") from None

    key = pipeline.learn_key(target.raw_text)
    if key:
        store.learn_match(key, item.sku, activate=True)
        store.log(
            rfq_id,
            "learned_from_queue",
            actor_of(request),
            f"{key} → {item.sku}",
        )
        message = "строка сохранена, правило запомнено — следующее письмо разберётся само"
    else:
        message = "строка сохранена; формулировка слишком короткая для правила"
    if was_approved:
        # Правка строк меняет снимок КП: отправлять его без нового одобрения
        # нельзя, и человек должен узнать об этом сразу, а не на кнопке.
        message += "; заявка возвращена в работу — КП нужно одобрить заново"
    return _review_back(back_status, message)


# Тексты ошибок входа. Сообщение передаётся в адресе кодом, а не текстом:
# иначе через ссылку можно было бы подставить любой текст на нашу страницу.
LOGIN_ERRORS = {
    "bad": "неверный логин или пароль",
    "login": "нужен логин: введите почту пользователя (например admin@local) "
             "и пароль. Вход одним паролем отключён",
    "paused": "доступ клиента приостановлен — обратитесь к поставщику",
    # «blocked» — попытка, которая исчерпала серию и закрыла вход; «wait» —
    # попытка, которую не пустили, пока блокировка ещё идёт.
    "blocked": "неверный логин или пароль. Слишком много неудачных попыток — "
               "вход временно заблокирован.",
    "wait": "вход временно заблокирован: слишком много неудачных попыток.",
    # Сессия кончилась, пока страница была открыта: человек нажимает «Разобрать
    # письмо» или «Отправить», а его молча возвращает на вход (B-074).
    "expired": "сессия истекла — войдите заново. Если вы что-то отправляли "
               "(например, загружали файл), повторите это после входа: "
               "отправленное не сохранилось.",
}
# Почта для повторного заполнения формы: живёт две минуты и только на пути
# формы входа. В адрес её не кладём — там история браузера и журнал nginx.
LOGIN_EMAIL_COOKIE = "kpbot_login_email"


def _plural(number: int, one: str, few: str, many: str) -> str:
    """«1 минуту», «5 минут», «21 минуту» — без «минут» после единицы."""
    n10, n100 = number % 10, number % 100
    if n10 == 1 and n100 != 11:
        return one
    if 2 <= n10 <= 4 and not 12 <= n100 <= 14:
        return few
    return many


def _duration_text(seconds: int) -> str:
    if seconds < 90:
        return f"{seconds} {_plural(seconds, 'секунду', 'секунды', 'секунд')}"
    minutes = max(1, round(seconds / 60))
    return f"{minutes} {_plural(minutes, 'минуту', 'минуты', 'минут')}"


def login_error_redirect(code: str, email: str = "") -> RedirectResponse:
    """Неудачный вход — редирект на обычный GET, а не страница с кодом 401.

    Зачем не просто 200: браузер видит ответ именно на отправку пароля. Chrome
    в этом случае считает, что пароль сменили, и предлагает «Обновить пароль
    для …?» — одно нажатие затирает сохранённый верный пароль неверным, после
    чего человек не может войти и винит сервис. После редиректа итоговая
    страница получена обычным GET, отправки в ней нет, подсказка не появляется.
    Заодно F5 не переспрашивает «отправить форму повторно».

    Почта едет в короткоживущей куке, а не в адресе: адрес попадает в историю
    браузера и в журнал nginx, а почта человека — персональные данные.
    """
    response = RedirectResponse(f"/ui/login?e={code}", status_code=status.HTTP_303_SEE_OTHER)
    clean = "".join(char for char in (email or "") if char.isprintable()).strip()[:254]
    if clean:
        response.set_cookie(
            LOGIN_EMAIL_COOKIE,
            clean,
            httponly=True,
            samesite="lax",
            secure=settings.public_base_url.lower().startswith("https"),
            max_age=120,
            path="/ui/login",
        )
    return response


@app.get("/ui/login", response_class=HTMLResponse)
async def ui_login_form(request: Request):
    if is_authenticated(request):
        return RedirectResponse("/ui", status_code=status.HTTP_303_SEE_OTHER)
    code = (request.query_params.get("e") or "").strip()
    error = LOGIN_ERRORS.get(code, "")
    email = ""
    status_code = 200
    wait = 0
    if error:
        email = (request.cookies.get(LOGIN_EMAIL_COOKIE) or "").strip()[:254]
        # Сколько ждать, знает только счётчик: он живёт в памяти и меняется
        # между запросами. Поэтому текст блокировки собирается здесь, а не
        # передаётся в адресе.
        wait = login_guard.check(email, client_ip(request))
        if wait:
            error = LOGIN_ERRORS["wait"] if code not in ("blocked", "wait") else LOGIN_ERRORS[code]
            status_code = status.HTTP_429_TOO_MANY_REQUESTS
        elif code == "bad":
            left = login_guard.left(email, client_ip(request))
            if 0 < left <= 2:
                error += (
                    f". Осталось {left} "
                    f"{_plural(left, 'попытка', 'попытки', 'попыток')} до временной блокировки"
                )
    response = page(
        "login.html",
        request,
        code=status_code,
        error=error,
        email=email,
        # Секунды уходят в разметку, чтобы обратный отсчёт тикал в браузере.
        blocked_seconds=wait,
        blocked_text=_duration_text(wait) if wait else "",
    )
    if wait:
        response.headers["Retry-After"] = str(wait)
    if email and wait:
        # Пока идёт блокировка, почту держим: по ней счётчик находит аккаунт и
        # страница после F5 показывает тот же отсчёт. Раньше кука стиралась
        # сразу, и после обновления таймер исчезал — оставался только текст без
        # числа (B-068).
        response.set_cookie(
            LOGIN_EMAIL_COOKIE,
            email,
            httponly=True,
            samesite="lax",
            secure=settings.public_base_url.lower().startswith("https"),
            max_age=wait,
            path="/ui/login",
        )
    elif request.cookies.get(LOGIN_EMAIL_COOKIE):
        # Подставили один раз и забыли: иначе почта висела бы в поле после
        # любого следующего захода на форму.
        response.delete_cookie(LOGIN_EMAIL_COOKIE, path="/ui/login")
    return response


def _login_lookup(email: str, password: str) -> tuple[User | None, str | None, str]:
    """Проверка пароля вне event loop и поиск клиента по логину.

    PBKDF2 с 200 тысячами итераций — чистый CPU: в корутине он останавливает
    весь сервис, а при неудачном входе ещё и перебирает базы всех клиентов.
    Возвращает (пользователь, код клиента, причина отказа).
    """
    user = store.authenticate(email, password) if email else None
    if user is None and email:
        for tenant in registry.find_by_login(email):
            candidate = Store(Path(tenant["db_path"])).authenticate(email, password)
            if candidate is not None:
                if tenant["status"] != "active":
                    # Иначе кука выдаётся, middleware её тут же стирает и
                    # человек попадает в бесконечный цикл входа без причины.
                    return None, None, "paused"
                return candidate, tenant["id"], ""
    return user, None, ""


@app.post("/ui/login")
async def ui_login(request: Request):
    login_key = f"login:{client_ip(request)}"
    # Проверяем, но не записываем: квоту тратят только неудачные попытки.
    # Иначе пятнадцать сотрудников за одним адресом (NAT) в девять утра
    # получали «слишком много попыток» при верных паролях.
    if not limiter.check(login_key) or not login_limiter.check(login_key):
        response = page("login.html", request, code=429, error="слишком много попыток, подождите минуту")
        # Браузеру и прокси полезно знать, когда повторять; раньше заголовка не было.
        response.headers["Retry-After"] = "60"
        return response
    if not same_origin(request, settings.public_base_url, allow_opaque=True):
        log.warning(
            "вход с чужого Origin: %r (Sec-Fetch-Site: %r)",
            request.headers.get("origin"),
            request.headers.get("sec-fetch-site"),
        )
        return page("login.html", request, code=403, error="запрос пришёл с другого сайта")
    form = await request.form()
    email = str(form.get("email", "")).strip()
    password = str(form.get("password", ""))

    # Серия неудач: пока идёт блокировка, пароль даже не проверяем — иначе
    # смысла в блокировке нет, а CPU всё равно тратится на PBKDF2.
    wait = login_guard.check(email, client_ip(request))
    if wait:
        log.warning(
            "вход заблокирован: %s (%s), ещё %s с",
            client_ip(request), email or "без логина", wait,
        )
        return login_error_redirect("wait", email)

    user, tenant_id, problem = await run_in_threadpool(_login_lookup, email, password)
    if problem == "paused":
        return login_error_redirect("paused", email)
    if user is not None:
        # Сессия помнит, чьей базы этот человек: вход одного поставщика не должен
        # открывать админку другого даже при подменённой куке клиента.
        home = tenant_id or current_supplier_tenant(request)
        token = make_user_session(
            settings.session_secret, _session_sub(home, user.id), settings.session_ttl_seconds
        )
    elif not email and constant_time_equal(password, settings.ui_password):
        if not settings.shared_login_allowed:
            return login_error_redirect("login", email)
        # вход администратора общим паролем (обратная совместимость)
        token = make_session(settings.session_secret, settings.session_ttl_seconds)
        home = "default"
    else:
        log.warning("неудачный вход с %s (%s)", client_ip(request), email or "без логина")
        # Только неудачная попытка тратит квоту: успешные входы в офисе за одним
        # IP не должны упираться в лимит.
        limiter.hit(login_key)
        login_limiter.hit(login_key)
        seconds = login_guard.note_failure(email, client_ip(request))
        if seconds:
            log.warning(
                "вход заблокирован на %s с: %s (%s)",
                seconds, client_ip(request), email or "без логина",
            )
            return login_error_redirect("blocked", email)
        return login_error_redirect("bad", email)

    # Удачный вход снимает серию: человек вспомнил пароль, счётчик не копится.
    login_guard.note_success(email, client_ip(request))

    response = RedirectResponse("/ui", status_code=status.HTTP_303_SEE_OTHER)
    if home != "default":
        # Куку ставим по той базе, в которой выдан вход. Раньше её выставляли
        # только при входе по ссылке с ?t=: вход в базе клиента без ссылки
        # выдавал сессию на клиента, но куку удалял — и следующий же переход
        # отправлял человека на страницу входа («сам разлогинился»).
        response.set_cookie(
            TENANT_COOKIE,
            make_user_session(settings.session_secret, home, TENANT_SWITCH_TTL),
            httponly=True,
            samesite="lax",
            secure=settings.public_base_url.lower().startswith("https"),
            max_age=TENANT_SWITCH_TTL,
            path="/",
        )
    else:
        # Вход без клиента не должен унаследовать базу предыдущего клиента с этой машины.
        response.delete_cookie(TENANT_COOKIE, path="/")
    response.set_cookie(
        SESSION_COOKIE,
        token,
        httponly=True,
        samesite="lax",
        secure=settings.public_base_url.lower().startswith("https"),
        max_age=settings.session_ttl_seconds,
        path="/",
    )
    return response


@app.post("/ui/logout")
async def ui_logout(request: Request):
    if not is_authenticated(request):
        return login_redirect(request)
    form = await request.form()
    if not verify_csrf(settings.session_secret, session_of(request), str(form.get(CSRF_FIELD, ""))):
        return PlainTextResponse("csrf failed", status_code=403)
    response = RedirectResponse("/ui/login", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(TENANT_COOKIE, path="/")
    return response


@app.post("/ui/upload")
async def ui_upload(request: Request, file: UploadFile | None = None):
    if not is_authenticated(request):
        return login_redirect(request)
    form = await request.form()
    if not verify_csrf(settings.session_secret, session_of(request), str(form.get(CSRF_FIELD, ""))):
        return PlainTextResponse("csrf failed", status_code=403)
    if not limiter.allow(f"upload:{rate_key(request)}"):
        return PlainTextResponse("слишком много загрузок", status_code=429)

    # Поле необязательное на уровне маршрута: иначе FastAPI отвечал JSON-ошибкой
    # 422 вместо страницы. Пустое имя файла — это «файл не выбран», а не «не тот
    # формат»: браузер с отключённым JS и отправка формы Enter'ом шлют именно это.
    raw_name = (file.filename or "").strip() if file is not None else ""
    # В письмо и очередь попадает только имя файла без каталогов: клиент может
    # прислать «../../etc/passwd» или «C:\Users\…\заявка.eml» — это либо путь,
    # либо мусор в теме. Регистр сохраняем: «Заявка.txt» не должен стать строчным.
    display_name = raw_name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1][:200]
    filename = display_name.lower()
    if not filename:
        return _upload_error("выберите файл .eml или .txt")
    raw = await file.read(settings.max_upload_bytes + 1)
    if len(raw) > settings.max_upload_bytes:
        return _upload_error(_file_too_big())
    _kind, problem = check_upload(
        display_name, raw, allowed=("eml", "txt"), limit=settings.max_upload_bytes
    )
    if problem:
        return _upload_error(problem)
    try:
        result = await run_in_threadpool(
            pipeline.process_eml_bytes,
            raw,
            actor=actor_of(request),
            source_name=display_name,
        )
    except NotAnRfq:
        return _upload_error(
            "в письме не найдено ни одной позиции с количеством — это не заявка"
        )
    except ValueError as exc:
        return _upload_error(str(exc))

    target = f"/ui/rfq/{result.rfq_id}"
    flash = "письмо уже было обработано" if result.duplicate else "письмо разобрано"
    return RedirectResponse(f"{target}?flash={quote(flash)}", status_code=status.HTTP_303_SEE_OTHER)


async def apply_company_form(form) -> str:
    """Реквизиты, цвет и логотип — общая логика для настроек и визарда.

    Возвращает предупреждение для человека (пустая строка — всё в порядке).
    """
    allowed = (
        "name", "inn", "kpp", "address", "phone", "email", "signer", "signature", "kp_intro",
        "account", "bank", "bik", "corr_account",
    )
    # Только те поля, которые реально пришли в форме. Мастер «Подключение»
    # (шаг 1) не содержит банковских реквизитов и подписи письма, и запись всех
    # ключей подряд молча стирала их — вместе с реквизитами в счёте и УПД.
    # Пустое значение пришедшего поля по-прежнему означает «очистить».
    values = {
        f"company_{key}": str(form.get(key, "")).strip()[:500]
        for key in allowed
        if key in form
    }
    warnings: list[str] = []
    # Поле длиннее 500 символов обрезалось молча: человек видел «сохранено», а в
    # подписи письма и вводном тексте КП оставался обрывок.
    cut = [
        COMPANY_FIELD_LABELS.get(key, key)
        for key in allowed
        if key in form and len(str(form.get(key, "")).strip()) > 500
    ]
    if cut:
        warnings.append(
            "поля длиннее 500 символов сохранены обрезанными: " + ", ".join(cut)
        )
    # Название режется до 200 знаков (столько помещается в шапку КП). Раньше
    # обрезка была молчаливой: «сохранено», а в документе половина названия.
    if "name" in form and len(str(form.get("name", "")).strip()) > 200:
        warnings.append("название компании длиннее 200 символов — сохранено обрезанным")

    # Расчёт клиента: ставка, режим цен и доставка. Пишем только если поля пришли —
    # мастер подключения эти поля не отправляет и не должен сбрасывать настройки.
    # Пустое поле означает «как на сервере»: сохраняем пусто, расчёт возьмёт .env.
    if "vat_rate" in form:
        raw_rate = str(form.get("vat_rate", "")).strip().replace(",", ".")
        if not raw_rate:
            values["vat_rate"] = ""
        else:
            try:
                percent = Decimal(raw_rate)
                if 0 <= percent <= 100:
                    rate = (percent / 100).quantize(Decimal("0.0001"))
                    if rate in LEGAL_VAT_RATES:
                        values["vat_rate"] = str(rate)
                    else:
                        # 20% и 18% — ставки прошлых лет. С 2026 года основная
                        # 22% (ст. 164 НК РФ): сохранять незаконную ставку нельзя.
                        message = (
                            f"ставка НДС {percent:g}% не применяется с 01.01.2026 — "
                            "оставлена прежняя. Законные ставки: 22% (основная), 10%, 7%, 5%, 0%"
                        )
                        warnings.append(message)
                        log.error("настройки: %s", message)
                else:
                    # Молча проигнорированное поле — «сохранено», хотя не сохранилось.
                    message = (
                        f"ставка НДС {raw_rate[:20]} вне 0..100% — оставлена прежняя"
                    )
                    warnings.append(message)
                    log.warning("настройки: %s", message)
            except (InvalidOperation, ValueError):
                message = f"ставка НДС «{raw_rate[:20]}» не число — оставлена прежняя"
                warnings.append(message)
                log.warning("настройки: %s", message)
    if "delivery_price" in form:
        raw_delivery = str(form.get("delivery_price", "")).strip().replace(",", ".")
        if not raw_delivery:
            values["delivery_price"] = ""
        else:
            try:
                delivery = Decimal(raw_delivery)
                if delivery >= 0:
                    values["delivery_price"] = str(delivery.quantize(Decimal("0.01")))
                else:
                    message = f"доставка {raw_delivery[:20]} не может быть отрицательной — оставлена прежняя"
                    warnings.append(message)
                    log.warning("настройки: %s", message)
            except (InvalidOperation, ValueError):
                message = f"доставка «{raw_delivery[:20]}» не число — оставлена прежняя"
                warnings.append(message)
                log.warning("настройки: %s", message)
    if "prices_include_vat" in form or "vat_mode" in form:
        values["prices_include_vat"] = "1" if str(form.get("prices_include_vat", "")) else "0"

    color = str(form.get("color", "")).strip()
    if re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        values["company_color"] = color.lower()
    logo = form.get("logo")
    if isinstance(logo, StarletteUploadFile) and logo.filename:
        raw = await logo.read(settings.max_logo_bytes + 1)
        if len(raw) > settings.max_logo_bytes:
            log.warning("логотип больше %s байт — пропущен", settings.max_logo_bytes)
            # Молча пропущенный логотип — это «реквизиты сохранены» без логотипа:
            # человек уходит с мыслью, что всё загрузилось, и видит пустое место
            # в КП. Говорим вслух, как и о незаконной ставке НДС.
            warnings.append(
                f"логотип больше {settings.max_logo_bytes // 1024} КБ — не сохранён, уменьшите файл"
            )
        else:
            kind, problem = check_upload(
                logo.filename or "",
                raw,
                allowed=("png", "jpg", "jpeg", "webp", "svg"),
                limit=settings.max_logo_bytes,
            )
            if problem:
                warnings.append("логотип не сохранён: " + problem)
            else:
                mime = "svg+xml" if kind == "svg" else ("jpeg" if kind in ("jpg", "jpeg") else kind)
                values["company_logo"] = "data:image/%s;base64,%s" % (
                    mime,
                    base64.b64encode(raw).decode("ascii"),
                )

    # Реквизиты проверяем до записи: ИНН «78ывп7868768» раньше сохранялся и
    # уходил в счёт и УПД. Формат — ошибка (ValueError выше), контрольное
    # число — замечание: цифры сохранятся, но человек увидит подозрение на опечатку.
    values, field_warnings = check_company_values(values)
    warnings.extend(field_warnings)
    store.set_settings(values)
    return "; ".join(warnings)


@app.get("/ui/stats", response_class=HTMLResponse)
def ui_stats(request: Request, days: str = "30"):
    """Сводка живёт на главной: отдельная страница больше не нужна."""
    if not is_authenticated(request):
        return login_redirect(request)
    user = current_user(request)
    scope = rfq_scope(request)
    rfqs = _with_sender_names(store.list_rfqs(100, assignee=scope))
    return page(
        "inbox.html",
        request,
        active_page="inbox",
        rfqs=rfqs,
        users=store.users() if (user and user.is_admin) else [],
        report=store.report(safe_int(days, 30, 1, 365), assignee=scope),
    )


@app.get("/ui/report", response_class=HTMLResponse)
def ui_pilot_report(request: Request, days: str = "30"):
    """Отчёт пилота: цифры для клиента, без текстов писем и персональных данных."""
    if not is_authenticated(request):
        return login_redirect(request)
    period = safe_int(days, 30, 1, 365)
    company = store.get_settings().get("company_name") or settings.company_name
    user = current_user(request)
    # Менеджер видит отчёт только по своим заявкам: в таблице «что не нашли»
    # выводятся строки из писем, а это переписка клиентов.
    assignee = None if (user is None or user.is_admin) else user.id
    return HTMLResponse(
        build_pilot_report(store, days=period, company=company, assignee=assignee)
    )


@app.get("/ui/prices", response_class=HTMLResponse)
def ui_prices(request: Request, q: str = "", flash: str = "", error: str = "", warning: str = ""):
    """Прайс: сколько позиций, когда обновляли, поиск и загрузка файла."""
    if not is_authenticated(request):
        return login_redirect(request)
    items = store.price_items()
    # «ё» и «е» — одна буква для поиска: иначе «елка» не находит «Ёлку».
    # Длина ограничена как в очереди заявок: адрес с запросом на килобайты
    # раздувает ссылки пагинации и ничего не находит всё равно.
    query = q.strip()[:100].lower().replace("ё", "е")
    if query:
        items = [
            item
            for item in items
            if query in item.name.lower().replace("ё", "е") or query in item.sku.lower()
        ]
    # Ставка строки: своя из прайса или ставка клиента. Показываем действующую —
    # иначе при смешанных 22/10 менеджер не видит, чем отличается позиция.
    default_rate = pipeline.calc().vat_rate
    for index, item in enumerate(items):
        if item.vat_rate is None:
            items[index] = replace(item, vat_rate=default_rate)
    # Страницы: 100 позиций — читаемый размер и для 10 000 позиций не нужно
    # держать в разметке мегабайты.
    page_size = 100
    matched = len(items)
    pages = max(1, (matched + page_size - 1) // page_size)
    page_number = min(safe_int(request.query_params.get("page"), 1, 1, 10000), pages)
    start = (page_number - 1) * page_size
    shown_items = items[start : start + page_size]
    stock_rows = sorted(store.stock_map().values(), key=lambda row: str(row.get("sku") or ""))
    # Склад приходит из 1С ссылкой (иногда нулевой): показываем название, а
    # ссылку без названия — прочерком, как и остальные пустые поля (B-089).
    for row in stock_rows:
        row["warehouse"] = warehouse_label(row.get("warehouse"))
    # error — отказ (битый файл, чужая валюта, лимит), warning — замечание
    # (пропущенные строки прайса), flash — «готово». Раньше всё печаталось
    # зелёным «ok», и отказ выглядел как успех.
    return page(
        "prices.html",
        request,
        active_page="prices",
        items=shown_items,
        stock_rows=stock_rows[:200],
        stock_more=max(0, len(stock_rows) - 200),
        stock_count=store.stock_count(),
        stock_updated_at=store.stock_updated_at(),
        total=store.price_count(),
        matched=matched,
        shown=len(shown_items),
        page_number=page_number,
        pages=pages,
        query=q.strip()[:100],
        updated_at=store.price_updated_at(),
        can_edit=is_admin_request(request),
        one_c_configured=bool(settings.one_c_base_url),
        flash=flash[:200],
        error=error[:300],
        warning=warning[:300],
    )


# ---------- ручная правка прайса (CRUD) ----------
#
# Одна позиция за раз: артикул — идентификатор, поэтому при правке не меняется
# (переименовать = удалить и добавить заново). Ошибки формы возвращаются той же
# страницей с кодом 400 и введёнными значениями — в отличие от загрузки файла,
# пять полей перерисовать можно, а потерю ввода человек не прощает.


def _price_list_page(request: Request) -> int:
    return safe_int(request.query_params.get("page"), 1, 1, 10000)


def _price_list_url(q: str = "", page_number: int = 1) -> str:
    """Хвост адреса возврата на прайс: поиск и страница не теряются."""
    params = []
    if q:
        params.append(f"q={quote(q[:100])}")
    if page_number > 1:
        params.append(f"page={page_number}")
    return ("?" + "&".join(params)) if params else ""


def _vat_text(rate: Decimal | None) -> str:
    return "ставка клиента" if rate is None else f"{rate * 100:.0f}%"


def _price_text(value: Decimal) -> str:
    """Цена для поля формы: с запятой, как её пишет человек и показывает список."""
    return f"{value:.2f}".replace(".", ",")


def _price_values_from_item(item: PriceItem) -> dict[str, str]:
    return {
        "sku": item.sku,
        "name": item.name,
        "unit": item.unit,
        "price": _price_text(item.price),
        # `:g` на Decimal оставлял «10.0»: в select это не совпадало с «10»,
        # и форма показывала «10.0 % — не применяется» вместо выбранной ставки.
        "vat_rate": "" if item.vat_rate is None else f"{item.vat_rate * 100:.0f}",
    }


def _price_values_from_form(form) -> dict[str, str]:
    """Введённое человеком — обратно в форму после отказа (400), без потери причин.

    Пределы здесь щедрые и только от гигантского тела запроса: обрезать до
    `maxlength` нельзя — тогда «слишком длинный артикул» молча превращался бы в
    допустимый, и проверка не срабатывала.
    """
    return {
        "sku": str(form.get("sku") or "").strip()[:200],
        "name": str(form.get("name") or "")[:2000],
        "unit": str(form.get("unit") or "")[:200],
        "price": str(form.get("price") or "")[:200],
        "vat_rate": str(form.get("vat_rate") or "")[:32],
    }


def _price_form_page(
    request: Request,
    *,
    mode: str,
    action: str,
    values: dict[str, str],
    error: str = "",
    item: PriceItem | None = None,
    code: int = 200,
    q: str = "",
    list_page: int = 1,
    missing_sku: str = "",
    not_found: bool = False,
) -> HTMLResponse:
    return page(
        "price_item.html",
        request,
        code=code,
        active_page="prices",
        mode=mode,
        action=action,
        values=values,
        error=error,
        item=item,
        q=q,
        list_page=list_page,
        back=_price_list_url(q, list_page),
        missing_sku=missing_sku,
        not_found=not_found,
    )


def _price_changes(before: PriceItem, after: PriceItem) -> str:
    """Что именно изменилось — в журнал, а не «позиция обновлена» без подробностей."""
    parts = []
    if before.name != after.name:
        parts.append("название")
    if before.unit != after.unit:
        parts.append(f"единица {before.unit} → {after.unit}")
    if before.price != after.price:
        parts.append(f"цена {rub(before.price)} → {rub(after.price)}")
    if before.vat_rate != after.vat_rate:
        parts.append(f"НДС {_vat_text(before.vat_rate)} → {_vat_text(after.vat_rate)}")
    return "; ".join(parts)


def _price_edit_denied(request: Request):
    """Общая проверка входа для ручной правки: админ, затем CSRF и лимит.

    Порядок как у загрузки прайса: аноним — на вход, менеджер — 403, без
    токена — 403. Поэтому матрица ролей видит те же коды, что у `upload`.
    """
    if not is_authenticated(request):
        return login_redirect(request)
    if not is_admin_request(request):
        return PlainTextResponse("прайс меняет только администратор", status_code=403)
    return None


@app.get("/ui/prices/new", response_class=HTMLResponse)
def ui_prices_new(request: Request, q: str = ""):
    """Форма новой позиции. Пустой прайс — не причина отказывать."""
    denied = admin_only(request)
    if denied is not None:
        return denied
    return _price_form_page(
        request,
        mode="new",
        action="/ui/prices/new",
        values={"sku": "", "name": "", "unit": "", "price": "", "vat_rate": ""},
        q=q.strip()[:100],
        list_page=_price_list_page(request),
    )


@app.get("/ui/prices/edit", response_class=HTMLResponse)
def ui_prices_edit(request: Request, sku: str = "", q: str = ""):
    """Форма правки по точному артикулу; неизвестный — страница 404, не 500."""
    denied = admin_only(request)
    if denied is not None:
        return denied
    list_page = _price_list_page(request)
    item = store.price_item(sku)
    if item is None:
        return _price_form_page(
            request,
            mode="edit",
            action="/ui/prices/edit",
            values={"sku": sku[:64], "name": "", "unit": "", "price": "", "vat_rate": ""},
            code=404,
            q=q.strip()[:100],
            list_page=list_page,
            missing_sku=sku[:64],
            not_found=True,
        )
    return _price_form_page(
        request,
        mode="edit",
        action="/ui/prices/edit",
        values=_price_values_from_item(item),
        item=item,
        q=q.strip()[:100],
        list_page=list_page,
    )


@app.post("/ui/prices/new")
async def ui_prices_new_save(request: Request):
    denied = _price_edit_denied(request)
    if denied is not None:
        return denied
    form = await request.form()
    if not verify_csrf(settings.session_secret, session_of(request), str(form.get(CSRF_FIELD, ""))):
        return PlainTextResponse("csrf failed", status_code=403)
    if not limiter.allow(f"price_crud:{rate_key(request)}"):
        return PlainTextResponse("слишком много изменений прайса — подождите минуту", status_code=429)

    values = _price_values_from_form(form)
    q = str(form.get("q") or "").strip()[:100]
    list_page = safe_int(form.get("page"), 1, 1, 10000)
    try:
        item = price_item_from_form(
            sku=values["sku"],
            name=values["name"],
            unit=values["unit"],
            price=values["price"],
            vat_rate=values["vat_rate"],
        )
    except ValidationError as exc:
        return _price_form_page(
            request, mode="new", action="/ui/prices/new", values=values,
            error=str(exc), code=400, q=q, list_page=list_page,
        )
    if store.price_sku_taken(item.sku):
        return _price_form_page(
            request, mode="new", action="/ui/prices/new", values=values,
            error=(
                f"артикул «{item.sku}» уже есть в прайсе: артикул должен быть "
                "уникален без учёта регистра"
            ),
            code=400, q=q, list_page=list_page,
        )
    try:
        store.add_price_item(item)
    except sqlite3.IntegrityError:
        # Между проверкой выше и вставкой артикул мог занять второй админ:
        # PRIMARY KEY регистрочувствительный, но гонку не ловит — отвечаем как дубль.
        return _price_form_page(
            request, mode="new", action="/ui/prices/new", values=values,
            error=f"артикул «{item.sku}» уже есть в прайсе — обновите список",
            code=400, q=q, list_page=list_page,
        )
    store.log_event(
        "price_item_add",
        actor_of(request),
        f"{item.sku} · {item.name[:80]} · {rub(item.price)} · НДС {_vat_text(item.vat_rate)}",
    )
    return _prices_page(flash=f"позиция добавлена: {item.sku}", q=q, page_number=list_page)


@app.post("/ui/prices/edit")
async def ui_prices_edit_save(request: Request):
    denied = _price_edit_denied(request)
    if denied is not None:
        return denied
    form = await request.form()
    if not verify_csrf(settings.session_secret, session_of(request), str(form.get(CSRF_FIELD, ""))):
        return PlainTextResponse("csrf failed", status_code=403)
    if not limiter.allow(f"price_crud:{rate_key(request)}"):
        return PlainTextResponse("слишком много изменений прайса — подождите минуту", status_code=429)

    original = str(form.get("original_sku") or "").strip()
    values = _price_values_from_form(form)
    values["sku"] = original[:64]
    q = str(form.get("q") or "").strip()[:100]
    list_page = safe_int(form.get("page"), 1, 1, 10000)
    existing = store.price_item(original)
    if existing is None:
        # Позицию удалили во второй вкладке: не 500, а понятная страница.
        return _price_form_page(
            request, mode="edit", action="/ui/prices/edit", values=values,
            code=404, q=q, list_page=list_page,
            missing_sku=original[:64], not_found=True,
        )
    try:
        updated = price_item_from_form(
            sku=existing.sku,
            name=values["name"],
            unit=values["unit"],
            price=values["price"],
            vat_rate=values["vat_rate"],
            currency=existing.currency,
        )
    except ValidationError as exc:
        return _price_form_page(
            request, mode="edit", action="/ui/prices/edit", values=values,
            item=existing, error=str(exc), code=400, q=q, list_page=list_page,
        )
    changed = _price_changes(existing, updated)
    if not store.update_price_item(
        existing.sku,
        name=updated.name,
        unit=updated.unit,
        price=updated.price,
        currency=existing.currency,
        vat_rate=updated.vat_rate,
    ):
        return _price_form_page(
            request, mode="edit", action="/ui/prices/edit", values=values,
            code=404, q=q, list_page=list_page,
            missing_sku=existing.sku[:64], not_found=True,
        )
    store.log_event(
        "price_item_update", actor_of(request), f"{existing.sku} · {changed or 'без изменений'}"
    )
    return _prices_page(flash=f"позиция обновлена: {existing.sku}", q=q, page_number=list_page)


@app.post("/ui/prices/delete")
async def ui_prices_delete(request: Request):
    denied = _price_edit_denied(request)
    if denied is not None:
        return denied
    form = await request.form()
    if not verify_csrf(settings.session_secret, session_of(request), str(form.get(CSRF_FIELD, ""))):
        return PlainTextResponse("csrf failed", status_code=403)
    if not limiter.allow(f"price_crud:{rate_key(request)}"):
        return PlainTextResponse("слишком много изменений прайса — подождите минуту", status_code=429)

    sku = str(form.get("sku") or "").strip()[:64]
    q = str(form.get("q") or "").strip()[:100]
    list_page = safe_int(form.get("page"), 1, 1, 10000)
    if not sku:
        return _prices_page(error="артикул не указан — нечего удалять", q=q, page_number=list_page)
    if not store.delete_price_item(sku):
        # Уже удалили (вторая вкладка или повтор F5): говорим, а не 500.
        return _prices_page(
            error=f"позиция «{sku}» не найдена — возможно, её уже удалили",
            q=q, page_number=list_page,
        )
    store.log_event("price_item_delete", actor_of(request), sku)
    return _prices_page(flash=f"позиция удалена: {sku}", q=q, page_number=list_page)


@app.get("/ui/prices/export.xlsx")
async def ui_prices_export(request: Request):
    """Выгрузка текущего прайса в XLSX: править в Excel и загрузить обратно.

    Колонка «Ставка НДС» входит в файл, иначе экспорт-импорт терял бы ставки
    строк и подменял их ставкой клиента.
    """
    if not is_authenticated(request):
        return login_redirect(request)
    from .pricelist import write_xlsx

    temp_path = _upload_temp(".xlsx", "price-export")
    try:
        await run_in_threadpool(write_xlsx, temp_path, store.price_items())
        content = temp_path.read_bytes()
    finally:
        temp_path.unlink(missing_ok=True)
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="price-list.xlsx"'},
    )


@app.post("/ui/prices/upload")
async def ui_prices_upload(request: Request):
    """Загрузка прайса из файла 1С/Excel: заменяет весь список."""
    if not is_authenticated(request):
        return login_redirect(request)
    if not is_admin_request(request):
        return PlainTextResponse("прайс меняет только администратор", status_code=403)

    form = await request.form()
    if not verify_csrf(settings.session_secret, session_of(request), str(form.get(CSRF_FIELD, ""))):
        return PlainTextResponse("csrf failed", status_code=403)
    if not limiter.allow(f"upload:{rate_key(request)}"):
        return PlainTextResponse("слишком много загрузок", status_code=429)

    upload = form.get("file")
    if not isinstance(upload, StarletteUploadFile):
        return _prices_error("файл не выбран")

    filename = (upload.filename or "").lower()
    if not filename.endswith((".xlsx", ".csv")):
        return _prices_error("поддерживаются .xlsx и .csv")

    raw = await upload.read(settings.max_upload_bytes + 1)
    if len(raw) > settings.max_upload_bytes:
        return _prices_error(_file_too_big())
    suffix, problem = check_upload(
        filename, raw, allowed=("xlsx", "csv"), limit=settings.max_upload_bytes
    )
    if problem:
        return _prices_error(problem)
    suffix = "." + suffix
    temp_path = _upload_temp(suffix, "price")
    temp_path.write_bytes(raw)
    try:
        # Разбор XLSX на 10 000 строк — секунды. В общем потоке событий он
        # останавливал бы весь интерфейс, включая очередь на главной.
        report = await run_in_threadpool(
            load_price_items_report,
            temp_path,
            prices_include_vat=pipeline.calc().prices_include_vat,
        )
    except ValidationError as exc:
        temp_path.unlink(missing_ok=True)
        return _prices_error(str(exc))
    except Exception as exc:  # noqa: BLE001 - файл клиента может быть любым
        temp_path.unlink(missing_ok=True)
        log.warning("прайс не разобран: %s", exc)
        return _prices_error("файл не разобран: " + str(exc)[:120])

    try:
        count = store.replace_price_items(report.items)
    finally:
        # Файл удаляем и при сбое записи: иначе копия прайса остаётся в data/
        # навсегда и занимает место.
        temp_path.unlink(missing_ok=True)
    store.log_event("price_upload", actor_of(request), f"позиций {count}, файл {filename[:120]}")
    # Строки, которые не попали в прайс, называем вслух: иначе «обновлено: 54»
    # скрывает, что одна позиция исчезла и заявки по ней станут «не найдено».
    notes = []
    if report.duplicates:
        notes.append(
            f"повторяющихся артикулов: {report.duplicates} — оставлена последняя строка"
        )
    if report.skipped_prices:
        notes.append(f"строк с нечитаемой ценой пропущено: {report.skipped_prices}")
    if report.skipped_rows:
        notes.append(f"строк короче шапки пропущено: {report.skipped_rows}")
    if report.skipped_no_name:
        notes.append(f"строк без наименования пропущено: {report.skipped_no_name}")
    return _prices_page(
        flash=f"прайс обновлён: {count} позиций",
        warning="; ".join(notes),
    )


# ---------- админка ----------


def is_api_request(request: Request) -> bool:
    """Запрос API: ответы — JSON, а не страницы.

    Покрыты оба входа: `/api/v1/*` для клиентов и `/cabinet/api/1c/*` для 1С.
    """
    path = request.url.path
    return path.startswith("/api") or "/api/" in path


def admin_only(request: Request):
    """Пропускает только администратора; иначе — на вход."""
    if not is_authenticated(request):
        return login_redirect(request)
    if not is_admin_request(request):
        return PlainTextResponse("раздел только для администратора", status_code=403)
    return None


@app.get("/ui/settings", response_class=HTMLResponse)
async def ui_settings(request: Request, flash: str = "", warning: str = "", error: str = ""):
    """Реквизиты компании — вкладка в админке, отдельной страницы нет."""
    return await render_admin(request, tab="company", flash=flash, warning=warning, error=error)


@app.post("/ui/settings")
async def ui_settings_save(request: Request):
    denied = admin_only(request)
    if denied is not None:
        return denied
    form = await verified_form(request)
    # Обязательные поля проверяет сервер, а не только разметка: POST мимо формы
    # (и браузер без `required`) раньше стирал название компании — оно уходит в
    # шапку КП, счёт и УПД, — а страница при этом писала «настройки сохранены».
    name = str(form.get("name", "")).strip()
    email = str(form.get("email", "")).strip()
    if not name:
        return await render_admin(
            request, tab="company", code=400,
            error="название компании обязательно: без него шапка КП, счёт и УПД остаются без продавца",
        )
    if len(name) > 200:
        return await render_admin(
            request, tab="company", code=400,
            error=f"название компании длиннее 200 символов ({len(name)}) — сократите его",
        )
    if email and (len(email) > 320 or not EMAIL_RE.fullmatch(email)):
        return await render_admin(
            request, tab="company", code=400, error="почта компании выглядит некорректно"
        )
    try:
        warning = await apply_company_form(form)
    except ValueError as exc:
        return await render_admin(request, tab="company", code=400, error=str(exc))
    store.log_event("company_settings", actor_of(request), name[:120])
    if warning:
        # Замечание — жёлтым, а не зелёным «сохранено»: НДС или логотип могли
        # не сохраниться, и человек должен это увидеть (как в мастере /ui/setup).
        url = f"/ui/settings?warning={quote('настройки сохранены не полностью: ' + warning)}"
    else:
        url = f"/ui/settings?flash={quote('настройки сохранены')}"
    return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)

def mail_token_path() -> Path:
    """Файл OAuth-токена той базы, в которой работает администратор.

    У клиента свой токен рядом с его базой (`<id>.oauth.json`), у основной базы —
    общий `data/oauth_token.json`. Раньше страница «Подключение» всегда смотрела
    на общий .env и показывала клиенту чужой ящик.
    """
    db = Path(current_supplier_db(settings.db_path))
    if db.resolve() == settings.db_path.resolve():
        return settings.oauth_token_path
    return db.with_suffix(".oauth.json")


def mail_state() -> dict:
    """Что реально настроено для приёма и отправки почты в текущей базе.

    Приём (IMAP) и отправка (SMTP) — разные каналы: раньше «почта готова»
    означала только «SMTP включён», и мастер мог написать «можно принимать
    заявки», даже когда принимать их было нечем. Здесь они считаются отдельно.
    """
    saved = store.get_settings()
    host = saved.get("mail_imap_host") or settings.imap_host
    port = saved.get("mail_imap_port") or str(settings.imap_port)
    user = saved.get("mail_imap_user") or settings.imap_user
    folder = saved.get("mail_imap_folder") or settings.imap_folder
    password = bool(saved.get("mail_imap_password") or settings.imap_password)
    client_id = saved.get("oauth_client_id") or settings.oauth_client_id
    client_secret = bool(saved.get("oauth_client_secret") or settings.oauth_client_secret)
    token_ready = bool(client_id and client_secret and mail_token_path().exists())
    imap_ready = bool(host and user and (password or token_ready))

    smtp_ready = False
    if mailer.enabled:
        try:
            mailer.check()
            smtp_ready = True
        except MailError:
            smtp_ready = False

    return {
        "imap_ready": imap_ready,
        "imap_credential": "пароль приложения" if password else ("OAuth" if token_ready else "нет"),
        "imap_host": host,
        "imap_port": port,
        "imap_user": user,
        "imap_folder": folder,
        # Результат последней проверки: конфигурация может быть заполнена, а вход
        # на почте — не проходить. Показываем это отдельно от «настроено».
        "check_at": saved.get("mail_check_at", ""),
        "check_imap": saved.get("mail_check_imap", ""),
        "check_imap_error": saved.get("mail_check_imap_error", ""),
        "check_smtp": saved.get("mail_check_smtp", ""),
        "check_smtp_error": saved.get("mail_check_smtp_error", ""),
        "smtp_ready": smtp_ready,
        "smtp_host": settings.smtp_host,
        "smtp_port": settings.smtp_port,
        "smtp_user": settings.smtp_user,
        "smtp_from": mailer.from_addr,
        "mail_ready": imap_ready and smtp_ready,
    }


def setup_state() -> dict:
    """Три условия готовности: реквизиты, прайс, почта (приём и отправка)."""
    company = pipeline.company()
    price = store.price_count()
    mail = mail_state()
    # Реквизиты могут быть заданы в .env: мастер показывает их в полях, значит
    # и готовность должна считать их заполненными, а не только сохранённые в БД.
    # Но «ООО «Ромашка»» — не готовность: документы с ней помечаются «ДЕМО», и
    # мастер не должен писать «всё пройдено» (B-092). Готовность шага — по
    # названию (оно уходит в шапку КП); пустой ИНН не блокирует шаг, но
    # предупреждение о «ДЕМО» остаётся.
    name = (company.get("name") or "").strip()
    company_demo = demo_company(company)
    company_ready = bool(name) and name.casefold() not in DEMO_NAMES
    # «Готово» нельзя писать, когда последняя проверка почты провалилась: именно
    # так страница говорила «все три шага пройдены» при «Invalid login or password».
    # Требовать саму проверку нельзя: контракт (и тест) — готовность по обоим
    # настроенным каналам; вручную проверка остаётся рекомендацией в шаге 3.
    check_failed = mail.get("check_imap") == "fail" or mail.get("check_smtp") == "fail"
    return {
        "company_ready": company_ready,
        "company_demo": company_demo,
        "price_count": price,
        "done": company_ready and price > 0 and mail["mail_ready"] and not check_failed,
        "check_failed": check_failed,
        "company": company,
        **mail,
    }


def setup_error_page(request: Request, message: str, *, code: int = 400) -> HTMLResponse:
    """Ошибка шага мастера — красным на странице, а не зелёным «flash» в адресе."""
    return page(
        "setup.html", request, code=code, active_page="setup",
        state=setup_state(), error=message,
    )


@app.get("/ui/setup", response_class=HTMLResponse)
async def ui_setup(request: Request, flash: str = "", warning: str = ""):
    denied = admin_only(request)
    if denied is not None:
        return denied
    return page(
        "setup.html",
        request,
        active_page="setup",
        state=setup_state(),
        flash=flash[:200],
        warning=warning[:300],
    )


@app.post("/ui/setup/company")
async def ui_setup_company(request: Request):
    denied = admin_only(request)
    if denied is not None:
        return denied
    form = await verified_form(request)
    name = str(form.get("name", "")).strip()
    if not name:
        # Форма помечает поле обязательным, но сервер обязан проверить сам:
        # пустое название убирает подпись компании из КП.
        return page(
            "setup.html", request, code=400, active_page="setup",
            state=setup_state(), error="название компании обязательно",
        )
    email = str(form.get("email", "")).strip()
    if email and not EMAIL_RE.fullmatch(email):
        return page(
            "setup.html", request, code=400, active_page="setup",
            state=setup_state(), error="почта компании выглядит некорректно",
        )
    try:
        warning = await apply_company_form(form)
    except ValueError as exc:
        return page(
            "setup.html", request, code=400, active_page="setup",
            state=setup_state(), error=str(exc),
        )
    store.log_event("setup_company", actor_of(request), name[:120])
    url = f"/ui/setup?flash={quote('шаг 1 готов: реквизиты сохранены')}"
    if warning:
        # НДС и логотип могли не сохраниться — это не «готово», а замечание.
        url += f"&warning={quote(warning)}"
    return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)


@app.post("/ui/setup/price")
async def ui_setup_price(request: Request):
    denied = admin_only(request)
    if denied is not None:
        return denied
    form = await request.form()
    if not verify_csrf(settings.session_secret, session_of(request), str(form.get(CSRF_FIELD, ""))):
        return PlainTextResponse("csrf failed", status_code=403)
    upload = form.get("file")
    if not isinstance(upload, StarletteUploadFile):
        return setup_error_page(request, "файл не выбран")
    filename = (upload.filename or "").lower()
    if not filename.endswith((".xlsx", ".csv")):
        return setup_error_page(request, "нужен .xlsx или .csv")
    raw = await upload.read(settings.max_upload_bytes + 1)
    if len(raw) > settings.max_upload_bytes:
        return setup_error_page(request, _file_too_big(), code=413)
    suffix, problem = check_upload(
        filename, raw, allowed=("xlsx", "csv"), limit=settings.max_upload_bytes
    )
    if problem:
        return setup_error_page(request, problem)
    suffix = "." + suffix
    temp_path = _upload_temp(suffix, "price")
    temp_path.write_bytes(raw)
    try:
        # Разбор файла — тяжёлая синхронная работа; в общем потоке событий она
        # блокировала бы интерфейс на всё время чтения прайса.
        report = await run_in_threadpool(
            load_price_items_report,
            temp_path,
            prices_include_vat=pipeline.calc().prices_include_vat,
        )
    except ValidationError as exc:
        temp_path.unlink(missing_ok=True)
        return setup_error_page(request, str(exc))
    except Exception as exc:  # noqa: BLE001 - файл клиента может быть любым
        temp_path.unlink(missing_ok=True)
        log.warning("прайс в визарде не разобран: %s", exc)
        return setup_error_page(request, "файл не разобран: " + str(exc)[:120])
    try:
        count = store.replace_price_items(report.items)
    finally:
        temp_path.unlink(missing_ok=True)
    store.log_event("setup_price", actor_of(request), f"позиций {count}, файл {filename[:120]}")
    flash = f"шаг 2 готов: прайс {count} позиций"
    # Молча потерянные строки — это «заявка не найдена» на следующем шаге.
    notes = []
    if report.duplicates:
        notes.append(f"повторяющихся артикулов: {report.duplicates} (оставлена последняя строка)")
    if report.skipped_prices:
        notes.append(f"строк с нечитаемой ценой пропущено: {report.skipped_prices}")
    if report.skipped_rows:
        notes.append(f"строк короче шапки пропущено: {report.skipped_rows}")
    if report.skipped_no_name:
        notes.append(f"строк без наименования пропущено: {report.skipped_no_name}")
    url = f"/ui/setup?flash={quote(flash)}"
    if notes:
        # Замечание — жёлтым: «шаг 2 готов» и «строки пропущены» одновременно.
        url += f"&warning={quote('; '.join(notes))}"
    return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)


@app.post("/ui/setup/mail")
async def ui_setup_mail(request: Request):
    """Проверяет оба канала почты: приём (IMAP) и отправку (SMTP).

    Раньше кнопка проверяла только SMTP, а «почта готова» означала «отправка
    включена». Из-за этого мастер мог написать «можно принимать заявки» на
    сервисе, который не умеет их принимать. Теперь результат раздельный:
    что проверилось — то и написано.
    """
    denied = admin_only(request)
    if denied is not None:
        return denied
    await verified_form(request)
    if not limiter.allow(f"mailcheck:{rate_key(request)}"):
        return page(
            "setup.html", request, code=429, active_page="setup",
            state=setup_state(), error="слишком часто: подождите минуту",
        )

    from .cli import _mailbox  # общая сборка ящика: пароль, OAuth, папка клиента
    from .mailbox import MailError as ImapError
    from .mailer import MailError, check_connection

    prefs = store.get_settings()
    ok_parts: list[str] = []
    bad_parts: list[str] = []

    try:
        mailbox = await run_in_threadpool(_mailbox, prefs, mail_token_path())
        info = await run_in_threadpool(mailbox.check)
        ok_parts.append(
            f"приём: {info['folder']} — писем {info['total']}, "
            f"непрочитанных {info['unseen']} ({info['auth']})"
        )
    except ImapError as exc:
        bad_parts.append(f"приём: {exc}")
    except Exception as exc:  # noqa: BLE001 - OAuth/сеть не должны ронять страницу
        bad_parts.append(f"приём: {str(exc)[:160]}")

    if mailer.enabled:
        try:
            message = await run_in_threadpool(check_connection, settings)
            ok_parts.append("отправка: " + message)
        except MailError as exc:
            bad_parts.append("отправка: " + str(exc)[:200])
        except Exception as exc:  # noqa: BLE001
            bad_parts.append("отправка: " + str(exc)[:160])
    else:
        bad_parts.append("отправка: выключена (KPBOT_SMTP_ENABLED=false)")

    summary = " · ".join(ok_parts + bad_parts)
    # Результат проверки запоминаем: иначе страница продолжала писать «Готово —
    # все три шага пройдены», хотя приём только что ответил «Invalid login».
    imap_failed = any(part.startswith("приём:") for part in bad_parts)
    smtp_failed = any(part.startswith("отправка:") for part in bad_parts)

    def without_prefix(parts: list[str], prefix: str) -> str:
        found = next((part for part in parts if part.startswith(prefix)), "")
        return found[len(prefix) :].strip()[:300] if found else ""

    store.set_settings(
        {
            "mail_check_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "mail_check_imap": "fail" if imap_failed else "ok",
            "mail_check_imap_error": without_prefix(bad_parts, "приём:"),
            "mail_check_smtp": "fail" if smtp_failed else "ok",
            "mail_check_smtp_error": without_prefix(bad_parts, "отправка:"),
        }
    )
    store.log_event("setup_mail", actor_of(request), summary[:300])
    return page(
        "setup.html", request, code=200,
        active_page="setup", state=setup_state(),
        flash=" · ".join(ok_parts),
        error=" · ".join(bad_parts),
    )


def admin_context(request: Request) -> dict:
    """Всё, что нужно любой вкладке админки: одна выборка, один рендер."""
    # Размер базы — той, в которой работает администратор: у клиента своя база,
    # и цифра основной базы показывала бы ему чужой файл.
    db_path = current_supplier_db(settings.db_path)
    mail = mail_state()
    return {
        "users": store.users(),
        "blocked_users": store.blocked_users(),
        "events": store.list_events(100),
        "events_total": store.events_count(),
        "pairs": store.learned_pairs(300),
        "learned_total": store.learned_count(),
        "learned_active": store.learned_active_count(),
        "company": pipeline.company(),
        "calc": pipeline.calc(),
        "totals": store.stats(),
        "diagnostics": {
            "llm": bool(settings.llm_enabled and settings.llm_base_url),
            "llm_model": settings.llm_model or "—",
            "smtp": mail["smtp_ready"],
            "telegram": bool(settings.telegram_enabled and settings.telegram_bot_token),
            "max": bool(settings.max_enabled and settings.max_bot_token),
            "imap": mail["imap_user"] or "—",
            # Готовность приёма считается по наличию ящика И входа (пароль
            # приложения или OAuth), а не по одному логину: раньше «Состояние»
            # писало «подключена» там, где письма никто не получал.
            "imap_ready": mail["imap_ready"],
            "imap_credential": mail["imap_credential"],
            "imap_folder": mail["imap_folder"],
            "pdf": settings.pdf_enabled,
            "env": "боевой" if settings.is_production else "разработка",
            "db_mb": round(db_path.stat().st_size / 1024 / 1024, 2) if db_path.exists() else 0,
        },
    }


async def render_admin(
    request: Request,
    *,
    tab: str = "state",
    flash: str = "",
    warning: str = "",
    error: str = "",
    secret_once: str = "",
    code: int = 200,
):
    denied = admin_only(request)
    if denied is not None:
        return denied
    allowed = ("state", "users", "learned", "events", "company", "clients", "orders")
    tab = tab if tab in allowed else "state"
    context = admin_context(request)
    if tab == "clients":
        cabinet = CabinetStore(current_supplier_db(settings.db_path))
        companies = cabinet.list_companies()
        for company in companies:
            everyone = cabinet.list_users(company["id"], include_blocked=True)
            company["users"] = [user for user in everyone if not user.get("deleted_at")]
            company["blocked_users"] = [user for user in everyone if user.get("deleted_at")]
        context["clients"] = companies
    elif tab == "orders":
        cabinet = CabinetStore(current_supplier_db(settings.db_path))
        orders = cabinet.all_orders()
        context["orders_total"] = cabinet.orders_count()
        for order in orders:
            # В списке — только те статусы, в которые заказ действительно можно
            # перевести. Раньше в select лежали все четыре, и выбор запрещённого
            # (или уже текущего) заканчивался отказом сервера.
            allowed = ORDER_TRANSITIONS.get(order["status"], frozenset())
            order["next_statuses"] = [
                status for status in ORDER_STATUSES
                if status == order["status"] or status in allowed
            ]
        context["client_orders"] = orders
    context["order_labels"] = ORDER_STATUS_LABELS
    return page(
        "admin.html",
        request,
        code=code,
        active_page="admin",
        tab=tab,
        flash=flash[:200],
        warning=warning[:300],
        error=error[:300],
        # Пароль, который показывается один раз. Отдельным полем, а не в flash:
        # flash живёт в адресе и обрезается до 300 знаков — с длинным названием
        # компании или почтой пароль молча срезался, и клиент не мог войти.
        secret_once=secret_once[:400],
        **context,
    )


def _tenant_name() -> str:
    """Название текущего клиента — для шапки, чтобы не перепутать базы."""
    current = _tenant_db.get()
    if current is None:
        return ""
    for tenant in registry.list():
        if Path(tenant["db_path"]) == Path(current):
            return tenant["name"]
    return ""


def session_tenant(request: Request) -> str:
    """Код клиента, за который выдан вход (часть сессии до двоеточия).

    Нужен, чтобы отличить владельца сервиса от администратора клиента даже
    тогда, когда владелец временно смотрит базу клиента: сессия у него всё ещё
    выдана основной базой.
    """
    sub = user_from_session(
        settings.session_secret, session_of(request), settings.session_ttl_seconds
    )
    return sub.partition(":")[0] if sub else ""


def is_owner(request: Request) -> bool:
    """Владелец сервиса: администратор, чей вход выдан основной базой.

    Раньше проверялось «в какой базе я сейчас»: после перехода в базу клиента
    владелец терял доступ к разделу «Клиенты» и не мог вернуться — приходилось
    выходить и входить заново. Личность владельца от выбранной базы не зависит.
    """
    if not is_admin_request(request):
        return False
    user = current_user(request)
    if user is None:
        # общий пароль (демо): личности нет, работаем по текущей базе
        current = _tenant_db.get()
        return current is None or Path(current) == Path(settings.db_path)
    return session_tenant(request) == "default"


def _owner_log(request: Request, action: str, detail: str) -> None:
    """Событие владельца — всегда в основную базу, а не в базу клиента.

    Владелец может быть «внутри» клиента после /ui/ops/switch; журнал его
    действий не должен переезжать в чужую базу и пропадать вместе с ней.
    """
    Store(settings.db_path).log_event(action, actor_of(request), detail)


def _send_status_emails(recipients: list[str], subject: str, body: str) -> int:
    """Письма клиенту о статусе заказа. Сбой одного адреса не мешает остальным."""
    from email.message import EmailMessage

    sent = 0
    for address in recipients:
        message = EmailMessage()
        message["From"] = mailer.from_addr or settings.smtp_user or "no-reply@localhost"
        message["To"] = address
        message["Subject"] = subject
        message.set_content(body)
        try:
            mailer.send(message, to=address)
            sent += 1
        except MailError:
            log.warning("не удалось отправить уведомление клиенту %s", address)
    return sent


def _ops_tenants() -> list[dict]:
    """Список клиентов для панели владельца: с признаком «файл базы на месте».

    «Активен» без файла — это отказ в обслуживании: владелец должен увидеть это
    в списке, а не узнать от клиента.
    """
    registry.ensure_default()
    tenants = registry.list()
    for tenant in tenants:
        tenant["db_exists"] = Path(tenant["db_path"]).exists()
    return tenants


def _ops_keyed(tenants: list[dict]) -> dict[str, bool]:
    return {tenant["id"]: registry.has_key(tenant["id"]) for tenant in tenants}


def _safe_filename_part(value: str, limit: int = 64) -> str:
    """Имя из кода клиента: без слэшей и «..», чтобы бэкап не уехал из папки."""
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value or "")[:limit] or "client"


def _backup_before_tenant_delete(tenant: dict) -> str:
    """Копия базы клиента перед удалением: удаление не должно быть безвозвратным.

    Используем SQLite backup API, а не копирование файла: он учитывает WAL и
    даёт консистентный снимок, даже если клиент в этот момент работает.
    """
    source_path = Path(tenant["db_path"])
    if not source_path.exists():
        return ""
    backup_dir = settings.data_dir / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    target = backup_dir / (
        f"deleted-{_safe_filename_part(tenant['id'])}-"
        f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}.sqlite3"
    )
    src = sqlite3.connect(str(source_path))
    dst = sqlite3.connect(str(target))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return target.name


@app.post("/ui/ops/delete")
async def ui_ops_delete(request: Request):
    """Удаление клиента владельцем: реестр, ключ API, база и папка документов.

    Основную базу удалить нельзя: это вход владельца. Перед удалением остаётся
    копия базы в data/backups — «удалить» не значит «потерять безвозвратно».

    Границы удаления проверяются явно: только база внутри каталога клиентов,
    не символическая ссылка, не основная база (даже под другим id) и не файл,
    который делит ещё один клиент. Иначе ошибка в реестре могла бы удалить
    чужой файл.
    """
    if not is_owner(request):
        return PlainTextResponse("раздел владельца сервиса", status_code=403)
    form = await verified_form(request)
    tenant_id = str(form.get("tenant_id", "")).strip()
    tenant = registry.get(tenant_id)
    if tenant is None:
        return RedirectResponse(
            f"/ui/ops?error={quote('клиент не найден')}", status_code=status.HTTP_303_SEE_OTHER
        )
    db_path = Path(tenant["db_path"])
    try:
        db_resolved = db_path.resolve()
        main_resolved = Path(settings.db_path).resolve()
        tenants_root = settings.tenants_dir.resolve()
    except OSError:
        return RedirectResponse(
            f"/ui/ops?error={quote('не удалось определить путь базы — клиент не удалён')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if tenant_id in ("default", registry.ensure_default()) or db_resolved == main_resolved:
        return RedirectResponse(
            f"/ui/ops?error={quote('основную базу удалить нельзя')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if db_path.is_symlink():
        return RedirectResponse(
            f"/ui/ops?error={quote('база клиента — символическая ссылка; удалите вручную')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if not db_resolved.is_relative_to(tenants_root):
        return RedirectResponse(
            f"/ui/ops?error={quote('база клиента вне каталога клиентов; удалите вручную')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if db_resolved.exists() and not db_resolved.is_file():
        return RedirectResponse(
            f"/ui/ops?error={quote('база клиента — не файл; удалите вручную')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    shared: list[str] = []
    for other in registry.list():
        if other["id"] == tenant_id:
            continue
        try:
            other_resolved = Path(other["db_path"]).resolve()
        except OSError:
            continue
        if other_resolved == db_resolved:
            shared.append(other["id"])
    if shared:
        return RedirectResponse(
            f"/ui/ops?error={quote('эта база используется другим клиентом: ' + ', '.join(shared[:3]))}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    # Запоминаем до удаления: после registry.delete клиент уже не разрешается.
    was_current = current_supplier_tenant(request) == tenant_id
    try:
        backup_name = _backup_before_tenant_delete(tenant)
    except sqlite3.Error as exc:
        log.warning("копия базы клиента %s не сделана: %s", tenant_id, exc)
        return RedirectResponse(
            f"/ui/ops?error={quote('не удалось сделать копию базы — клиент не удалён')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    try:
        registry.delete(tenant_id)
    except (ValueError, sqlite3.Error) as exc:
        log.warning("клиент %s не удалён: %s", tenant_id, exc)
        return RedirectResponse(
            f"/ui/ops?error={quote('клиент не удалён: ' + str(exc)[:160])}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    # Документы клиента: только его папка внутри data/clients, не общий каталог.
    clients_root = (settings.data_dir / "clients").resolve()
    try:
        out_dir = tenant_out_dir(settings, db_path).resolve()
    except OSError:
        out_dir = clients_root
    if out_dir.is_relative_to(clients_root) and out_dir != clients_root:
        if out_dir.is_symlink() or out_dir.is_file():
            try:
                out_dir.unlink(missing_ok=True)
            except OSError as exc:
                log.warning("файл документов %s не удалён: %s", out_dir, exc)
        else:
            shutil.rmtree(out_dir, ignore_errors=True)
    for suffix in ("", "-wal", "-shm"):
        try:
            Path(str(db_path) + suffix).unlink(missing_ok=True)
        except OSError as exc:
            log.warning("файл %s клиента %s не удалён: %s", db_path, tenant_id, exc)

    _owner_log(request, "tenant_delete", f"{tenant_id} ({tenant['name']})")
    flash = f"клиент «{tenant['name']}» удалён"
    if backup_name:
        flash += f"; копия базы: backups/{backup_name}"
    response = RedirectResponse(
        f"/ui/ops?flash={quote(flash)}", status_code=status.HTTP_303_SEE_OTHER
    )
    if was_current:
        # Удалили базу, в которой сейчас работаем: возвращаемся в основную.
        response.delete_cookie(TENANT_COOKIE, path="/")
    return response


@app.get("/ui/ops", response_class=HTMLResponse)
def ui_ops(request: Request, flash: str = "", error: str = ""):
    if not is_authenticated(request):
        return login_redirect(request)
    if not is_owner(request):
        return PlainTextResponse("раздел владельца сервиса", status_code=403)
    tenants = _ops_tenants()
    return page(
        "ops.html",
        request,
        active_page="ops",
        tenants=tenants,
        keyed=_ops_keyed(tenants),
        current_tenant=current_supplier_tenant(request),
        flash=flash[:300],
        error=error[:300],
    )


@app.post("/ui/ops/create")
async def ui_ops_create(request: Request):
    if not is_owner(request):
        return PlainTextResponse("раздел владельца сервиса", status_code=403)
    form = await verified_form(request)
    name = str(form.get("name", "")).strip()[:120]
    email = normalize_email(str(form.get("email", "")))
    if not name:
        return RedirectResponse(
            f"/ui/ops?error={quote('нужно название клиента')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if len(email) > 320 or not EMAIL_RE.fullmatch(email):
        return RedirectResponse(
            f"/ui/ops?error={quote('нужна корректная почта администратора')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    # Логин ищется по всем базам при входе: два клиента с одной почтой означают,
    # что второй администратор не сможет войти — его найдёт база первого.
    taken = registry.find_by_login(email)
    if taken:
        return RedirectResponse(
            f"/ui/ops?error={quote('эта почта уже используется клиентом «' + taken[0]['name'] + '»')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    tenant_id = uuid.uuid4().hex[:12]
    path = settings.tenants_dir / f"{tenant_id}.sqlite3"
    while path.exists():  # совпадение имени файла не должно подсунуть чужую базу
        tenant_id = uuid.uuid4().hex[:12]
        path = settings.tenants_dir / f"{tenant_id}.sqlite3"
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        tenant = registry.create(name, path, tenant_id=tenant_id)
    except Exception as exc:  # noqa: BLE001 - реестр может быть занят
        log.warning("клиент не создан: %s", exc)
        return RedirectResponse(
            f"/ui/ops?error={quote('клиент не создан: ' + str(exc)[:120])}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    password = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(12))
    try:
        tenant_store = Store(path)
        tenant_store.init_schema()
        tenant_store.create_user(
            email=email, password=password, role=ROLE_ADMIN, name="Администратор"
        )
    except Exception as exc:  # noqa: BLE001 - показываем причину владельцу
        # Откат: клиент без входа — половина клиента. Раньше он оставался
        # в списке «приостановленным», и убрать его из интерфейса было нечем.
        try:
            registry.delete(tenant["id"])
        except Exception:  # noqa: BLE001 - реестр уже мог отказать
            log.warning("не удалось удалить запись клиента %s", tenant["id"], exc_info=True)
        for suffix in ("", "-wal", "-shm"):
            path.with_name(path.name + suffix).unlink(missing_ok=True)
        _owner_log(
            request, "tenant_create_failed", f"{name} / {email}: {exc}"[:300]
        )
        return RedirectResponse(
            f"/ui/ops?error={quote('клиент не создан: ' + str(exc)[:120])}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    _owner_log(request, "tenant_created", f"{name} · {tenant['id']} · {email}")
    flash = f"клиент «{name}»: вход {email} · пароль {password} (покажется один раз)"
    tenants = _ops_tenants()
    # Отвечаем страницей, а не редиректом: пароль не должен попадать в адресную
    # строку, историю браузера и логи reverse-proxy.
    return page(
        "ops.html", request, active_page="ops", tenants=tenants,
        keyed=_ops_keyed(tenants),
        current_tenant=current_supplier_tenant(request),
        flash=flash,
    )


@app.post("/ui/ops/switch")
async def ui_ops_switch(request: Request):
    if not is_owner(request):
        return PlainTextResponse("раздел владельца сервиса", status_code=403)
    form = await verified_form(request)
    tenant_id = str(form.get("tenant_id", "")).strip()
    tenant = registry.get(tenant_id)
    if tenant is None:
        return RedirectResponse(f"/ui/ops?error={quote('клиент не найден')}", status_code=status.HTTP_303_SEE_OTHER)
    if not Path(tenant["db_path"]).exists():
        return RedirectResponse(
            f"/ui/ops?error={quote('база клиента не найдена — восстановите её из бэкапа')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if tenant["id"] != "default" and tenant["status"] != "active":
        # Иначе кука выставляется, middleware видит приостановленного клиента и
        # выбрасывает владельца на вход — со стороны это «кнопка разлогинивает».
        return RedirectResponse(
            f"/ui/ops?error={quote('клиент приостановлен — сначала включите его')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    response = RedirectResponse("/ui", status_code=status.HTTP_303_SEE_OTHER)
    if tenant["id"] == registry.ensure_default():
        response.delete_cookie(TENANT_COOKIE, path="/")
    else:
        response.set_cookie(
            TENANT_COOKIE,
            make_user_session(settings.session_secret, tenant["id"], TENANT_SWITCH_TTL),
            httponly=True,
            samesite="lax",
            secure=settings.public_base_url.lower().startswith("https"),
            max_age=TENANT_SWITCH_TTL,
            path="/",
        )
    _owner_log(request, "tenant_switch", tenant["id"])
    return response


@app.post("/ui/ops/status")
async def ui_ops_status(request: Request):
    if not is_owner(request):
        return PlainTextResponse("раздел владельца сервиса", status_code=403)
    form = await verified_form(request)
    tenant_id = str(form.get("tenant_id", "")).strip()
    status_value = str(form.get("status", "")).strip()
    if status_value not in ("active", "paused"):
        return RedirectResponse(
            f"/ui/ops?error={quote('статус клиента: active или paused')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    tenant = registry.get(tenant_id)
    if tenant is None:
        return RedirectResponse(
            f"/ui/ops?error={quote('клиент не найден')}", status_code=status.HTTP_303_SEE_OTHER
        )
    if tenant["id"] == "default" and status_value == "paused":
        # Основная база — это вход владельца, а не клиент: «пауза» здесь ничего
        # не останавливает и только путает (статус в списке врёт).
        return RedirectResponse(
            f"/ui/ops?error={quote('основную базу нельзя приостановить')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    registry.set_status(tenant_id, status_value)
    _owner_log(request, "tenant_status", f"{tenant_id} → {status_value}")
    response = RedirectResponse(
        f"/ui/ops?flash={quote('статус обновлён')}", status_code=status.HTTP_303_SEE_OTHER
    )
    if status_value == "paused" and current_supplier_tenant(request) == tenant_id:
        # Приостановили базу, в которой сейчас работаем: возвращаемся в основную,
        # иначе следующий запрос с этой кукой — принудительный выход.
        response.delete_cookie(TENANT_COOKIE, path="/")
    return response


@app.post("/ui/ops/key")
async def ui_ops_key(request: Request):
    """Выпуск нового ключа API клиенту. Ключ показывается один раз."""
    if not is_owner(request):
        return PlainTextResponse("раздел владельца сервиса", status_code=403)
    form = await verified_form(request)
    tenant_id = str(form.get("tenant_id", "")).strip()
    tenant = registry.get(tenant_id)
    if tenant is None:
        return RedirectResponse(f"/ui/ops?error={quote('клиент не найден')}", status_code=status.HTTP_303_SEE_OTHER)
    key = registry.issue_key(tenant["id"])
    _owner_log(request, "tenant_key", tenant["id"])
    tenants = _ops_tenants()
    return page(
        "ops.html",
        request,
        active_page="ops",
        tenants=tenants,
        keyed=_ops_keyed(tenants),
        current_tenant=current_supplier_tenant(request),
        flash=f"Ключ API для «{tenant['name']}»: {key} — сохраните, больше не покажется",
        new_key=key,
    )


@app.get("/ui/admin", response_class=HTMLResponse)
async def ui_admin(request: Request, tab: str = "state", flash: str = ""):
    return await render_admin(request, tab=tab, flash=flash)


@app.get("/ui/admin/users", response_class=HTMLResponse)
async def ui_admin_users(request: Request, flash: str = ""):
    return await render_admin(request, tab="users", flash=flash)


@app.post("/ui/admin/users")
async def ui_admin_user_create(request: Request):
    denied = admin_only(request)
    if denied is not None:
        return denied
    form = await verified_form(request)
    email = normalize_email(str(form.get("email", "")))
    password = str(form.get("password", ""))
    role = str(form.get("role", "manager"))
    name = str(form.get("name", "")).strip()
    # Длина и формат — до записи: раньше в базу попадал логин на 5000 символов
    # и любой «@»-подобный мусор, а дубль e-mail показывался английским
    # «UNIQUE constraint failed: users.email» — технический текст вместо подсказки.
    if len(email) > 320 or not LOGIN_RE.fullmatch(email):
        return RedirectResponse(
            f"/ui/admin/users?flash={quote('нужна корректная почта')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if len(name) > 200:
        return RedirectResponse(
            f"/ui/admin/users?flash={quote('имя длиннее 200 символов')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    try:
        user = store.create_user(email=email, password=password, role=role, name=name)
    except sqlite3.IntegrityError:
        return RedirectResponse(
            f"/ui/admin/users?flash={quote('такой e-mail уже занят: ' + email[:80])}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except Exception as exc:  # noqa: BLE001 - причину показываем человеку
        return RedirectResponse(f"/ui/admin/users?flash={quote(str(exc)[:160])}", status_code=status.HTTP_303_SEE_OTHER)
    store.log_event("user_created", actor_of(request), f"{user.email} · {user.role}")
    return RedirectResponse(
        f"/ui/admin/users?flash={quote('создан ' + user.email)}", status_code=status.HTTP_303_SEE_OTHER
    )


@app.post("/ui/admin/users/{user_id}/role")
async def ui_admin_user_role(request: Request, user_id: str):
    denied = admin_only(request)
    if denied is not None:
        return denied
    form = await verified_form(request)
    # Роль проверяем здесь: раньше подменённое значение (или правка формы)
    # доходило до check_role и валило запрос в 500 вместо понятного сообщения.
    try:
        role = check_role(str(form.get("role", "")))
    except ValueError as exc:
        return RedirectResponse(f"/ui/admin/users?flash={quote(str(exc))}", status_code=303)
    current = store.user_by_id(user_id)
    if current is None:
        return RedirectResponse(f"/ui/admin/users?flash={quote('пользователь не найден')}", status_code=303)
    if current.role == ROLE_ADMIN and role != ROLE_ADMIN and store.admin_count() <= 1:
        return RedirectResponse(
            f"/ui/admin/users?flash={quote('нельзя снять роль с последнего администратора')}", status_code=303
        )
    store.set_user_role(user_id, role)
    store.log_event("user_role", actor_of(request), f"{current.email} → {role}")
    return RedirectResponse(f"/ui/admin/users?flash={quote('роль обновлена')}", status_code=303)


@app.post("/ui/admin/users/{user_id}/password")
async def ui_admin_user_password(request: Request, user_id: str):
    denied = admin_only(request)
    if denied is not None:
        return denied
    form = await verified_form(request)
    password = str(form.get("password", ""))
    current = store.user_by_id(user_id)
    if current is None:
        return RedirectResponse(f"/ui/admin/users?flash={quote('пользователь не найден')}", status_code=303)
    try:
        store.set_user_password(user_id, password)
    except ValueError as exc:
        return RedirectResponse(f"/ui/admin/users?flash={quote(str(exc))}", status_code=303)
    store.log_event("user_password", actor_of(request), current.email)
    return RedirectResponse(f"/ui/admin/users?flash={quote('пароль обновлён')}", status_code=303)


@app.post("/ui/admin/users/{user_id}/delete")
async def ui_admin_user_delete(request: Request, user_id: str):
    denied = admin_only(request)
    if denied is not None:
        return denied
    await verified_form(request)
    current = store.user_by_id(user_id)
    if current is None:
        return RedirectResponse(f"/ui/admin/users?flash={quote('пользователь не найден')}", status_code=303)
    me = current_user(request)
    if me is not None and me.id == user_id:
        return RedirectResponse(
            f"/ui/admin/users?flash={quote('нельзя заблокировать себя')}", status_code=303
        )
    if current.role == ROLE_ADMIN and store.admin_count() <= 1:
        return RedirectResponse(
            f"/ui/admin/users?flash={quote('нельзя удалить последнего администратора')}", status_code=303
        )
    store.delete_user(user_id)
    store.log_event("user_blocked", actor_of(request), current.email)
    return RedirectResponse(
        f"/ui/admin/users?flash={quote('пользователь заблокирован, история сохранена')}", status_code=303
    )


@app.post("/ui/admin/users/{user_id}/restore")
async def ui_admin_user_restore(request: Request, user_id: str):
    """Возвращает заблокированного: блокировка — мягкое удаление, а не приговор."""
    denied = admin_only(request)
    if denied is not None:
        return denied
    await verified_form(request)
    restored = store.restore_user(user_id)
    if restored is None:
        return RedirectResponse(
            f"/ui/admin/users?flash={quote('заблокированный пользователь не найден')}", status_code=303
        )
    store.log_event("user_restored", actor_of(request), restored.email)
    return RedirectResponse(
        f"/ui/admin/users?flash={quote('доступ вернули: ' + restored.email)}", status_code=303
    )


# ---------- ЛК клиента: управление из админки поставщика ----------


@app.post("/ui/admin/clients")
async def ui_admin_client_create(request: Request):
    """Поставщик создаёт компанию-покупателя и первого пользователя ЛК."""
    denied = admin_only(request)
    if denied is not None:
        return denied
    form = await verified_form(request)
    name = str(form.get("name", "")).strip()
    email = str(form.get("email", "")).strip().lower()
    role = str(form.get("role", "client_admin"))
    if not name or len(email) > 320 or not LOGIN_RE.fullmatch(email):
        return RedirectResponse(
            f"/ui/admin?tab=clients&flash={quote('нужны название компании и корректный e-mail')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if len(name) > 200:
        # Название печатается в счёте и УПД; 200 — предел поля в форме правки.
        return RedirectResponse(
            f"/ui/admin?tab=clients&flash={quote('название компании длиннее 200 символов')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    password = str(form.get("password", "")).strip() or secrets.token_urlsafe(9)
    cabinet = CabinetStore(current_supplier_db(settings.db_path))
    # Проверяем всё, что можно проверить без записи: иначе компания создавалась,
    # а пользователь — нет, и в списке оставался клиент, войти к которому некому.
    if role not in CLIENT_ROLES:
        return RedirectResponse(
            f"/ui/admin?tab=clients&flash={quote('роль: client_admin или client_manager')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if len(password) < 8:
        return RedirectResponse(
            f"/ui/admin?tab=clients&flash={quote('пароль короче 8 символов')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if cabinet.user_by_email(email) is not None:
        return RedirectResponse(
            f"/ui/admin?tab=clients&flash={quote('этот e-mail уже занят в личном кабинете')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    company = cabinet.create_company(
        name, inn=str(form.get("inn", "")).strip(), kpp=str(form.get("kpp", "")).strip()
    )
    try:
        cabinet.create_user(company["id"], email=email, password=password, role=role,
                            name=str(form.get("user_name", "")).strip())
    except sqlite3.IntegrityError:
        # Технический текст SQLite («UNIQUE constraint failed») человеку не нужен.
        cabinet.delete_company(company["id"])
        store.log_event("client_create_failed", actor_of(request), f"{name} / {email}: e-mail занят"[:300])
        return RedirectResponse(
            f"/ui/admin?tab=clients&flash={quote('этот e-mail уже занят в личном кабинете')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except ValueError as exc:
        # Откат: половина клиента хуже, чем ничего — иначе он висит в списке
        # без единого входа и его приходится чистить руками.
        cabinet.delete_company(company["id"])
        store.log_event("client_create_failed", actor_of(request), f"{name} / {email}: {exc}"[:300])
        return RedirectResponse(
            f"/ui/admin?tab=clients&flash={quote(str(exc)[:160])}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    store.log_event("client_created", actor_of(request), f"{name} / {email}")
    message = f"клиент «{name[:80]}» создан"
    secret = f"вход: {email} · пароль: {password}"
    # Пароль — в теле ответа, а не в адресе: иначе он остаётся в логах прокси.
    return await render_admin(
        request, tab="clients", flash=message[:300], secret_once=secret
    )


@app.post("/ui/admin/clients/{company_id}/requisites")
async def ui_admin_client_requisites(request: Request, company_id: str):
    """Исправление реквизитов клиента: они уходят в счёт и УПД.

    Без этого опечатка в ИНН, допущенная при создании клиента, оставалась в
    документах навсегда — поменять её было нечем.
    """
    denied = admin_only(request)
    if denied is not None:
        return denied
    form = await verified_form(request)
    cabinet = CabinetStore(current_supplier_db(settings.db_path))
    company = cabinet.company(company_id)
    if company is None:
        return RedirectResponse(
            f"/ui/admin?tab=clients&flash={quote('компания не найдена')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    try:
        cabinet.update_company(
            company_id,
            name=str(form.get("name", "")),
            inn=str(form.get("inn", "")),
            kpp=str(form.get("kpp", "")),
        )
    except ValueError as exc:
        return RedirectResponse(
            f"/ui/admin?tab=clients&flash={quote(str(exc))}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    store.log_event(
        "client_requisites", actor_of(request),
        f"{company['name']} → {form.get('name', '')} / ИНН {form.get('inn', '') or '—'}",
    )
    return RedirectResponse(
        f"/ui/admin?tab=clients&flash={quote('реквизиты клиента обновлены')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@app.post("/ui/admin/clients/{company_id}/status")
async def ui_admin_client_status(request: Request, company_id: str):
    denied = admin_only(request)
    if denied is not None:
        return denied
    form = await verified_form(request)
    new_status = str(form.get("status", "")).strip()
    # Статус проверяем до записи: set_company_status бросает ValueError,
    # и подменённое значение формы давало пустую страницу 500.
    if new_status not in ("active", "blocked"):
        return RedirectResponse(
            f"/ui/admin?tab=clients&flash={quote('статус компании: active или blocked')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    cabinet = CabinetStore(current_supplier_db(settings.db_path))
    if cabinet.company(company_id) is None:
        return RedirectResponse(
            f"/ui/admin?tab=clients&flash={quote('компания не найдена')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    cabinet.set_company_status(company_id, new_status)
    store.log_event("client_status", actor_of(request), f"{company_id}: {new_status}")
    return RedirectResponse(
        f"/ui/admin?tab=clients&flash={quote('статус компании обновлён')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@app.post("/ui/admin/clients/{company_id}/users")
async def ui_admin_client_user(request: Request, company_id: str):
    denied = admin_only(request)
    if denied is not None:
        return denied
    form = await verified_form(request)
    email = str(form.get("email", "")).strip().lower()
    password = str(form.get("password", "")).strip() or secrets.token_urlsafe(9)
    role = str(form.get("role", "client_manager"))
    cabinet = CabinetStore(current_supplier_db(settings.db_path))
    if len(email) > 320 or not LOGIN_RE.fullmatch(email):
        return RedirectResponse(
            f"/ui/admin?tab=clients&flash={quote('нужна корректная почта сотрудника')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if cabinet.company(company_id) is None:
        return RedirectResponse(
            f"/ui/admin?tab=clients&flash={quote('компания не найдена')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    try:
        cabinet.create_user(company_id, email=email, password=password, role=role,
                            name=str(form.get("name", "")).strip())
    except sqlite3.IntegrityError:
        return RedirectResponse(
            f"/ui/admin?tab=clients&flash={quote('такой e-mail уже занят в кабинете: ' + email[:80])}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    except ValueError as exc:
        return RedirectResponse(
            f"/ui/admin?tab=clients&flash={quote(str(exc)[:160])}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    store.log_event("client_user_created", actor_of(request), email)
    message = f"пользователь {email[:80]} создан"
    secret = f"вход: {email} · пароль: {password}"
    return await render_admin(
        request, tab="clients", flash=message[:300], secret_once=secret
    )


@app.post("/ui/admin/clients/{company_id}/users/{user_id}/password")
async def ui_admin_client_user_password(request: Request, company_id: str, user_id: str):
    """Сброс пароля клиентского пользователя: новый показывается один раз."""
    denied = admin_only(request)
    if denied is not None:
        return denied
    await verified_form(request)
    cabinet = CabinetStore(current_supplier_db(settings.db_path))
    user = cabinet.user_by_id(user_id)
    if user is None or user["company_id"] != company_id:
        return RedirectResponse(
            f"/ui/admin?tab=clients&flash={quote('пользователь не найден')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    password = secrets.token_urlsafe(9)
    cabinet.set_password(user_id, password)
    store.log_event("client_password_reset", actor_of(request), user["email"])
    message = f"новый пароль для {user['email'][:80]}"
    return await render_admin(
        request, tab="clients", flash=message[:300], secret_once=f"пароль: {password}"
    )


@app.post("/ui/admin/clients/{company_id}/users/{user_id}/block")
async def ui_admin_client_user_block(request: Request, company_id: str, user_id: str):
    """Отзывает доступ сотруднику клиента, не трогая остальных.

    Без этого уволенного сотрудника можно было отключить только вместе со всей
    компанией — то есть вместе с действующими людьми покупателя.
    """
    denied = admin_only(request)
    if denied is not None:
        return denied
    await verified_form(request)
    cabinet = CabinetStore(current_supplier_db(settings.db_path))
    user = cabinet.user_by_id(user_id)
    if user is None or user["company_id"] != company_id:
        return RedirectResponse(
            f"/ui/admin?tab=clients&flash={quote('пользователь не найден')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    cabinet.delete_user(user_id)
    store.log_event("client_user_blocked", actor_of(request), user["email"])
    return RedirectResponse(
        f"/ui/admin?tab=clients&flash={quote('доступ закрыт: ' + user['email'])}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@app.post("/ui/admin/clients/{company_id}/users/{user_id}/restore")
async def ui_admin_client_user_restore(request: Request, company_id: str, user_id: str):
    denied = admin_only(request)
    if denied is not None:
        return denied
    await verified_form(request)
    cabinet = CabinetStore(current_supplier_db(settings.db_path))
    # Сначала проверяем компанию, потом меняем данные: user_by_id не видит
    # заблокированных, поэтому ищем именно в списке этой компании.
    blocked = [
        user for user in cabinet.list_users(company_id, include_blocked=True)
        if user["id"] == user_id and user.get("deleted_at")
    ]
    if not blocked:
        return RedirectResponse(
            f"/ui/admin?tab=clients&flash={quote('заблокированный пользователь не найден')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    restored = cabinet.restore_user(user_id)
    if restored is None:
        return RedirectResponse(
            f"/ui/admin?tab=clients&flash={quote('заблокированный пользователь не найден')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    store.log_event("client_user_restored", actor_of(request), restored["email"])
    return RedirectResponse(
        f"/ui/admin?tab=clients&flash={quote('доступ вернули: ' + restored['email'])}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@app.post("/ui/admin/orders/{order_id}/status")
async def ui_admin_order_status(request: Request, order_id: str):
    denied = admin_only(request)
    if denied is not None:
        return denied
    form = await verified_form(request)
    new_status = str(form.get("status", "pending"))
    cabinet = CabinetStore(current_supplier_db(settings.db_path))
    order = cabinet.order(order_id)
    if order is None:
        return RedirectResponse(
            f"/ui/admin?tab=orders&flash={quote('заказ не найден')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if new_status == order["status"]:
        # Форма приходит с уже выбранным текущим статусом, поэтому «просто
        # нажал кнопку» — обычное дело. Это не ошибка и не повод писать клиенту
        # письмо и лишнее событие в историю заказа.
        label = ORDER_STATUS_LABELS.get(new_status, new_status)
        return RedirectResponse(
            f"/ui/admin?tab=orders&flash={quote(f'статус уже «{label}»')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    transition_error = order_transition_error(order["status"], new_status)
    if transition_error:
        return RedirectResponse(
            f"/ui/admin?tab=orders&flash={quote(transition_error)}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    cabinet.update_status(order_id, new_status)
    cabinet.log_order_event(order_id, order["company_id"], new_status)
    store.log_event("client_order_status", actor_of(request), f"{order_id}: {new_status}")

    # Клиент не должен узнавать о смене статуса только зайдя в кабинет.
    if settings.cabinet_notify_email and mailer.enabled and mailer.host:
        recipients = [user["email"] for user in cabinet.list_users(order["company_id"])]
        if recipients:
            label = ORDER_STATUS_LABELS.get(new_status, new_status)
            link = f"{settings.public_base_url.rstrip('/')}/cabinet/orders/{order_id}"
            subject = f"Заказ {order['number']}: {label}"
            body = (
                f"Здравствуйте!\n\n"
                f"Статус вашего заказа {order['number']} изменился: {label}.\n"
                f"Открыть заказ: {link}\n\n"
                f"— {pipeline.company().get('name') or settings.company_name}"
            )
            try:
                sent = await run_in_threadpool(_send_status_emails, recipients, subject, body)
                if sent:
                    store.log_event(
                        "client_order_notified", actor_of(request), f"{order['number']}: писем {sent}"
                    )
            except Exception as exc:  # noqa: BLE001 - уведомление не должно ломать действие
                log.warning("уведомление клиента не отправлено: %s", exc)

    return RedirectResponse(
        f"/ui/admin?tab=orders&flash={quote('статус заказа обновлён')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@app.get("/ui/admin/learned", response_class=HTMLResponse)
async def ui_admin_learned(request: Request, flash: str = ""):
    return await render_admin(request, tab="learned", flash=flash)


@app.post("/ui/admin/learned/forget")
async def ui_admin_learned_forget(request: Request):
    denied = admin_only(request)
    if denied is not None:
        return denied
    form = await verified_form(request)
    key = str(form.get("key", "")).strip()
    if "key" in form and not key:
        # «Удалить» у конкретной пары приходит с ключом. Пустой ключ без явного
        # «забыть всё» (эта форма поле key не отправляет) не должен стирать
        # всё обучение: одна опечатка в разметке — и сервис разучен.
        return RedirectResponse(
            f"/ui/admin/learned?flash={quote('пустой ключ пары — ничего не удалено')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    removed = store.forget_learned(key or None)
    store.log_event("learned_forget", actor_of(request), key or "всё обучение")
    flash = f"удалено пар: {removed}"
    return RedirectResponse(f"/ui/admin/learned?flash={quote(flash)}", status_code=status.HTTP_303_SEE_OTHER)


@app.get("/ui/admin/events", response_class=HTMLResponse)
async def ui_admin_events(request: Request):
    return await render_admin(request, tab="events")


@app.get("/ui/prices/search")
async def ui_prices_search(request: Request, q: str = "", limit: int = 20):
    """Подсказка по прайсу для карточки: вместо 10 000 <option> в каждой строке."""
    if not is_authenticated(request):
        return login_redirect(request)
    query = (q or "").strip()[:80]
    if len(query) < 2:
        return JSONResponse([])
    size = safe_int(limit, 20, 1, 50)

    def search() -> list[dict]:
        # Сборка индекса на 10 000 позиций — около секунды; в общем потоке
        # событий она подвешивала бы всю очередь, пока менеджер печатает.
        index = pipeline.price_index()
        # Поле в карточке обещает «артикул или название», а индекс ищет по
        # названию: «E-1» в подсказке не находило ничего, хотя сохранение того
        # же кода работало. Совпадение по коду добавляем сами — он точный.
        lowered = query.casefold()
        matches: list[tuple[object, float]] = []
        seen: set[str] = set()
        for item in index.items:
            code = item.sku.casefold()
            if code == lowered or code.startswith(lowered):
                matches.append((item, 1.0 if code == lowered else 0.9))
                seen.add(item.sku)
        # Часть слова: список на «Прайсе» ищет подстрокой, а подсказка в карточке
        # искала только целое слово — «угол» не находило «Уголок», хотя та же
        # строка есть в списке (B-087). Совпадение подстрокой — ниже точного кода
        # и словоформ, но выше пустого списка.
        folded = lowered.replace("ё", "е")
        for item in index.items:
            if item.sku in seen:
                continue
            if folded in item.name.casefold().replace("ё", "е"):
                matches.append((item, 0.7))
                seen.add(item.sku)
        for item, score in index.top(query, size):
            if item.sku not in seen:
                matches.append((item, score))
                seen.add(item.sku)
        matches.sort(key=lambda pair: -pair[1])
        return [
            {
                "sku": item.sku,
                "name": item.name,
                "unit": item.unit,
                # Цена в подсказке — как в карточке и прайсе: «34,50 ₽», а не
                # «34.5». Подсказка — это тоже деньги, которые человек читает.
                "price": f"{rub(item.price)} ₽",
            }
            for item, _score in matches[:size]
        ]

    return JSONResponse(await run_in_threadpool(search))


@app.post("/ui/prices/stock")
async def ui_prices_stock(request: Request):
    """Загрузка остатков из выгрузки 1С: подсказывает, чего не хватает."""
    if not is_authenticated(request):
        return login_redirect(request)
    if not is_admin_request(request):
        return PlainTextResponse("остатки загружает только администратор", status_code=403)

    form = await request.form()
    if not verify_csrf(settings.session_secret, session_of(request), str(form.get(CSRF_FIELD, ""))):
        return PlainTextResponse("csrf failed", status_code=403)

    upload = form.get("file")
    if not isinstance(upload, StarletteUploadFile) or not upload.filename:
        return _prices_error("файл не выбран")

    filename = (upload.filename or "").lower()
    if not filename.endswith((".xlsx", ".csv")):
        return _prices_error("нужен .xlsx или .csv")
    raw = await upload.read(settings.max_upload_bytes + 1)
    if len(raw) > settings.max_upload_bytes:
        return _prices_error(_file_too_big())
    suffix, problem = check_upload(
        filename, raw, allowed=("xlsx", "csv"), limit=settings.max_upload_bytes
    )
    if problem:
        return _prices_error(problem)
    suffix = "." + suffix
    temp_path = _upload_temp(suffix, "stock")
    temp_path.write_bytes(raw)
    try:
        items = await run_in_threadpool(load_stock_items, temp_path)
    except ValidationError as exc:
        temp_path.unlink(missing_ok=True)
        return _prices_error(str(exc))
    except Exception as exc:  # noqa: BLE001 - файл клиента может быть любым
        # Битый файл — не повод оставлять его копию в data/ навсегда.
        temp_path.unlink(missing_ok=True)
        log.warning("остатки не разобраны: %s", exc)
        return _prices_error("файл не разобран: " + str(exc)[:120])

    count = store.replace_stock(items)
    temp_path.unlink(missing_ok=True)
    store.log_event("stock_upload", actor_of(request), f"позиций {count}, файл {filename[:120]}")
    return _prices_flash(f"остатки обновлены: {count} позиций")


def _file_too_big() -> str:
    """Понятный текст про лимит: он настраивается, «2 МБ» — только значение по умолчанию."""
    megabytes = settings.max_upload_bytes / (1024 * 1024)
    return f"файл больше {megabytes:g} МБ — уменьшите файл"


def _prices_page(
    *, flash: str = "", error: str = "", warning: str = "", q: str = "", page_number: int = 1
) -> RedirectResponse:
    """Возврат на прайс: «готово» — зелёным, отказ — красным, замечание — жёлтым.

    `q`/`page` едут вместе с сообщением: правка из поиска на третьей странице
    возвращает туда же, а не в начало списка.
    """
    params = []
    if q:
        params.append(f"q={quote(q[:100])}")
    if page_number > 1:
        params.append(f"page={page_number}")
    if flash:
        params.append(f"flash={quote(flash[:300])}")
    if error:
        params.append(f"error={quote(error[:300])}")
    if warning:
        params.append(f"warning={quote(warning[:300])}")
    url = "/ui/prices" + ("?" + "&".join(params) if params else "")
    return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)


def _prices_flash(message: str) -> RedirectResponse:
    return _prices_page(flash=message)


def _one_c_error_text(exc: Exception) -> str:
    """Ошибка 1С для человека: сеть — адресом и туннелем, остальное — текстом 1С."""
    text = str(exc)
    lowered = text.lower()
    if any(
        marker in lowered
        for marker in ("connecterror", "timeout", "не установлено", "network", "connection")
    ):
        return (
            "1С недоступна: проверьте адрес KPBOT_ONE_C_BASE_URL и связь "
            "(VPN или SSH-туннель до базы 1С)"
        )
    return f"1С: {text}"


def _prices_error(message: str) -> RedirectResponse:
    return _prices_page(error=message)


@app.post("/ui/prices/from-1c")
async def ui_prices_from_1c(request: Request):
    """Цены из 1С по OData — без ручной выгрузки файла."""
    denied = admin_only(request)
    if denied is not None:
        return denied
    await verified_form(request)
    if not settings.one_c_base_url:
        return _prices_error("1С не настроена: заполните KPBOT_ONE_C_* в .env")
    try:
        incoming = await run_in_threadpool(lambda: client_from_settings(settings).prices())
    except OneCError as exc:
        return _prices_error(_one_c_error_text(exc))
    items, changed = merge_prices(store.price_items(), incoming)
    count = store.replace_price_items(items)
    store.log_event("price_from_1c", actor_of(request), f"изменено {changed}, всего {count}")
    return _prices_flash(f"цены из 1С: {len(incoming)} позиций, изменено {changed}, всего {count}")


@app.post("/ui/prices/stock-1c")
async def ui_prices_stock_1c(request: Request):
    """Остатки из 1С по OData: регистр или документы."""
    denied = admin_only(request)
    if denied is not None:
        return denied
    await verified_form(request)
    if not settings.one_c_base_url:
        return _prices_error("1С не настроена: заполните KPBOT_ONE_C_* в .env")
    try:
        rows = await run_in_threadpool(lambda: client_from_settings(settings).stock_auto())
    except OneCError as exc:
        return _prices_error(_one_c_error_text(exc))
    count = store.replace_stock(rows)
    store.log_event("stock_from_1c", actor_of(request), f"позиций {count}")
    return _prices_flash(f"остатки из 1С: {count} позиций")


def stock_for_lines(lines: list[dict], stock: dict, items) -> dict[int, dict]:
    """Остаток по строке заявки: сначала по артикулу, потом по наименованию.

    Отчёты 1С часто идут без артикула — тогда ключом в файле остатков
    становится наименование, а в заявке оно уже сопоставлено с прайсом.
    """
    by_name = {item.name.strip().lower(): item.sku for item in items}
    result: dict[int, dict] = {}
    for line in lines:
        sku = line.get("matched_sku")
        entry = stock.get(sku) if sku else None
        if entry is None:
            name = (line.get("matched_name") or "").strip().lower()
            if name:
                entry = stock.get(by_name.get(name, "")) or stock.get(name)
        result[line["idx"]] = entry or {}
    return result


def _send_recipient(detail: str) -> str:
    """Адрес получателя из записи журнала отправки.

    Успех пишется как «кому addr, вложений N», сбой — как «addr: причина».
    Раньше адрес выковыривал сам шаблон цепочкой split по тексту журнала:
    стоило поменять формулировку — и колонка «Кому» в истории молча пустела.
    """
    text = str(detail or "").strip()
    if text.startswith("кому "):
        text = text[len("кому ") :]
    return text.split(", ")[0].split(": ")[0].strip()[:200]


@app.get("/ui/rfq/{rfq_id}", response_class=HTMLResponse)
def ui_rfq(request: Request, rfq_id: str, flash: str = ""):
    if not is_authenticated(request):
        return login_redirect(request)
    ensure_rfq_id(rfq_id)
    user = current_user(request)
    admin_view = bool(user and user.is_admin)
    rfq = store.get_rfq(rfq_id)
    if rfq is None:
        return inbox_error_page(request, code=404, error="заявка не найдена")
    if not admin_view and user is not None and rfq.get("assignee") not in (None, "", user.id):
        return inbox_error_page(
            request,
            code=403,
            error="заявка закреплена за другим менеджером",
        )
    quote = store.get_quote(rfq_id)
    company = pipeline.company()
    # Реквизиты-заглушки: документы и письмо уходят с плашкой «ДЕМО», а на
    # карточке видно, почему реальному клиенту такое КП отправлять нельзя.
    demo = demo_company(company)
    reply_text = (
        build_reply_text_from_store(
            rfq, quote, rfq_id, company, valid_days=settings.quote_valid_days
        )
        if quote
        else ""
    )
    artifacts = {a["kind"] for a in store.artifacts(rfq_id)}
    status = str(rfq.get("status") or "")
    # Снимки, сделанные до 2026 года, хранят 20%: такой расчёт нельзя одобрить
    # и отправить, пока он не пересчитан по действующей ставке.
    stale_vat = legacy_vat_rates(quote) if quote else []
    # Что можно делать с заявкой в этом статусе. Правила — здесь, а не в шаблоне:
    # кнопка, которая заведомо кончается ошибкой, — это не «функция», а ловушка.
    can_edit = status != RfqStatus.SENT.value
    can_approve = status in (RfqStatus.DRAFT_READY.value, RfqStatus.HUMAN_REVIEW.value) and not stale_vat
    can_reject = status not in (RfqStatus.SENT.value, RfqStatus.REJECTED.value)
    can_send = status in (RfqStatus.APPROVED.value, RfqStatus.SENT.value) and not stale_vat
    # Итоги считает пайплайн — те же строки, что уходят клиенту в письме и КП.
    totals = pipeline.quote_totals(quote) if quote else []
    # В поле «Кому» — чистый адрес: отправитель может быть записан
    # как «ООО «Ромашка» <sales@example.ru>» (заказ из кабинета).
    # Если адреса в отправителе нет, поле пустое: иначе браузер не даст отправить
    # форму из-за собственной проверки type="email".
    to_addr = sender_address(str(rfq.get("sender") or ""))
    # После неудачной отправки возвращаемся с ?to=…: человек уже мог ввести
    # свой адрес, и подставлять обратно адрес из письма — значит стереть его ввод.
    draft_to = str(request.query_params.get("to") or "").strip()
    if draft_to and EMAIL_RE.fullmatch(draft_to.lower()):
        to_addr = draft_to
    if not EMAIL_RE.fullmatch(to_addr.lower()):
        to_addr = ""
    # Подсказки только для строк, где нужен человек: иначе страница с большим
    # прайсом снова распухнет. Для уверенных строк SKU уже известен.
    index = pipeline.price_index()
    candidates: dict[int, list] = {}
    for row in rfq["lines"]:
        if row["status"] != "ok" or not row["matched_sku"]:
            candidates[row["idx"]] = index.top(row["raw_text"], 5)
    sends = store.sent_history(rfq_id)
    for item in sends:
        item["to"] = _send_recipient(item.get("detail", ""))
    # Форма отправки после успеха прячется под «Отправить повторно»: синяя
    # кнопка в карточке отправленной заявки выглядела как основное действие и
    # приглашала отправить клиенту второе письмо. Если последняя попытка не
    # удалась, форму не прячем — человеку нужен повтор, а не раскрывашка.
    just_sent = bool(sends) and sends[0]["action"] == "sent"
    return page(
        "rfq.html",
        request,
        rfq=rfq,
        quote=quote,
        totals=totals,
        stale_vat=stale_vat,
        demo=demo,
        to_addr=to_addr,
        can_edit=can_edit,
        can_approve=can_approve,
        can_reject=can_reject,
        can_send=can_send,
        reply_text=reply_text,
        artifacts=artifacts,
        candidates=candidates,
        llm_usage=store.llm_usage_for(rfq_id),
        timing=store.rfq_timing(rfq_id),
        sends=sends,
        just_sent=just_sent,
        stock=stock_for_lines(rfq["lines"], store.stock_map(), store.price_items()),
        assignee=store.user_by_id(rfq["assignee"]) if rfq.get("assignee") else None,
        users=store.users() if admin_view else [],
        decisions=store.decisions(rfq_id),
        flash=flash[:200],
    )


@app.post("/ui/rfq/{rfq_id}/approve")
async def ui_approve(request: Request, rfq_id: str):
    if not is_authenticated(request):
        return login_redirect(request)
    ensure_rfq_id(rfq_id)
    form = await request.form()
    if not verify_csrf(settings.session_secret, session_of(request), str(form.get(CSRF_FIELD, ""))):
        return PlainTextResponse("csrf failed", status_code=403)
    user = current_user(request)
    if settings.approval_limit > 0 and (user is None or not user.is_admin):
        quote_data = store.get_quote(rfq_id) or {}
        total = Decimal(str(quote_data.get("total") or "0"))
        if total > settings.approval_limit:
            return back_to(
                rfq_id,
                f"сумма {total:.2f} ₽ выше лимита одобрения "
                f"({settings.approval_limit:.2f} ₽) — нужно одобрение администратора",
            )
    try:
        await run_in_threadpool(
            pipeline.approve,
            rfq_id,
            actor=actor_of(request),
            comment=str(form.get("comment", ""))[:500],
        )
    except KeyError:
        raise HTTPException(status_code=404, detail="заявка не найдена") from None
    except ValidationError as exc:
        return back_to(rfq_id, str(exc))
    return RedirectResponse(
        f"/ui/rfq/{rfq_id}?flash={quote('одобрено, черновик ответа в outbox')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@app.post("/ui/rfq/{rfq_id}/reject")
async def ui_reject(request: Request, rfq_id: str):
    if not is_authenticated(request):
        return login_redirect(request)
    ensure_rfq_id(rfq_id)
    form = await request.form()
    if not verify_csrf(settings.session_secret, session_of(request), str(form.get(CSRF_FIELD, ""))):
        return PlainTextResponse("csrf failed", status_code=403)
    try:
        pipeline.reject(rfq_id, actor=actor_of(request), reason=str(form.get("reason", ""))[:500])
    except KeyError:
        raise HTTPException(status_code=404, detail="заявка не найдена") from None
    except ValidationError as exc:
        return back_to(rfq_id, str(exc))
    return RedirectResponse(
        f"/ui/rfq/{rfq_id}?flash={quote('отклонено')}", status_code=status.HTTP_303_SEE_OTHER
    )


@app.get("/ui/rfq/{rfq_id}/kp.html")
async def ui_kp_html(request: Request, rfq_id: str):
    if not is_authenticated(request):
        return login_redirect(request)
    ensure_rfq_id(rfq_id)
    path = pipeline.out_dir() / f"{rfq_id}.html"
    if not path.exists():
        raise HTTPException(status_code=404, detail="КП ещё не сформировано")
    # КП для просмотра открывается в браузере, а не скачивается: с filename
    # Starlette ставит Content-Disposition: attachment, и вкладка оставалась
    # на прежней странице, а человек искал файл в «Загрузках».
    return FileResponse(
        path,
        media_type="text/html",
        filename=f"kp-{rfq_id[:8]}.html",
        content_disposition_type="inline",
    )


@app.get("/ui/rfq/{rfq_id}/kp.pdf")
async def ui_kp_pdf(request: Request, rfq_id: str):
    if not is_authenticated(request):
        return login_redirect(request)
    ensure_rfq_id(rfq_id)
    path = pipeline.out_dir() / f"{rfq_id}.pdf"
    if not path.exists():
        raise HTTPException(status_code=404, detail="PDF не сформирован — смотрите HTML или DOCX")
    return FileResponse(path, media_type="application/pdf", filename=f"kp-{rfq_id[:8]}.pdf")


@app.get("/ui/rfq/{rfq_id}/kp.docx")
@app.get("/ui/rfq/{rfq_id}/kp-office", include_in_schema=False)
async def ui_kp_docx(request: Request, rfq_id: str):
    if not is_authenticated(request):
        return login_redirect(request)
    ensure_rfq_id(rfq_id)
    path = pipeline.out_dir() / f"{rfq_id}.docx"
    if not path.exists():
        raise HTTPException(status_code=404, detail="DOCX не сформирован")
    # без расширения в пути и с потоком байтов: CDN-ы придерживают офисные файлы
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=f"kp-{rfq_id[:8]}.docx",
    )


# ---------- правка строк ----------


def lines_from_db(rfq_id: str) -> tuple[dict, list[RfqLine]]:
    rfq = store.get_rfq(rfq_id)
    if rfq is None:
        raise HTTPException(status_code=404, detail="заявка не найдена")
    return rfq, rfq_lines(rfq)


async def verified_form(request: Request):
    form = await request.form()
    if not verify_csrf(settings.session_secret, session_of(request), str(form.get(CSRF_FIELD, ""))):
        raise HTTPException(status_code=403, detail="csrf failed")
    return form


def back_to(rfq_id: str, message: str, *, to: str = "") -> RedirectResponse:
    """Возврат в карточку; to сохраняет введённый получатель после ошибки."""
    url = f"/ui/rfq/{rfq_id}?flash={quote(message)}"
    if to:
        url += f"&to={quote(to)}"
    return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)


def _review_back(
    status_filter: str, message: str, *, error: bool = False
) -> RedirectResponse:
    """Возврат в очередь разбора с сохранением выбранного фильтра.

    error=True — красная плашка. Раньше все отказы («строка не найдена»,
    «некорректное количество») шли в `flash`, а он рисуется зелёным: человек
    читал отказ как подтверждение и уходил с мыслью, что строка разобрана.
    """
    key = "error" if error else "flash"
    url = f"/ui/review?{key}={quote(message)}"
    if status_filter:
        url += f"&status={quote(status_filter)}"
    return RedirectResponse(url, status_code=status.HTTP_303_SEE_OTHER)


async def save_edits(rfq_id: str, lines: list[RfqLine], actor: str, note: str) -> RedirectResponse:
    try:
        await run_in_threadpool(pipeline.apply_edits, rfq_id, lines, actor=actor, note=note)
    except PermissionError as exc:
        return back_to(rfq_id, str(exc))
    except KeyError:
        raise HTTPException(status_code=404, detail="заявка не найдена") from None
    except ValidationError as exc:
        return back_to(rfq_id, str(exc))
    return back_to(rfq_id, "строки сохранены, КП пересчитано")


def parse_qty(raw: str) -> Decimal | None:
    """Количество из формы: положительное конечное число или None.

    «Infinity», «NaN» и «1e999» — валидные с точки зрения Decimal строки, но не
    количество: раньше они доходили до округления и роняли запрос в 500.
    """
    value = raw.replace(",", ".").replace(" ", "").strip()
    if not value:
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        return None
    if not number.is_finite() or number <= 0:
        return None
    return number


def qty_error(qty: Decimal | None) -> str:
    """Понятный текст ошибки для количества (пустой — количество принято)."""
    if qty is None:
        return "некорректное количество: нужно положительное число"
    if qty > settings.max_qty:
        return f"количество больше допустимого ({settings.max_qty:f}) — проверьте единицы"
    return ""


def resolve_price_item(value: str):
    """Позиция прайса по артикулу или по точному названию.

    Поле в карточке обещает «артикул или название», а сервер раньше принимал
    только артикул: набранное название отклонялось, хотя подсказка его находила.
    Название принимаем только при однозначном совпадении — угадывать позицию
    по неточному названию нельзя, цена считается по прайсу.
    """
    key = (value or "").strip()
    if not key:
        return None
    items = store.price_items()
    for item in items:
        if item.sku == key:
            return item
    lowered = key.casefold()
    matches = [item for item in items if item.name.strip().casefold() == lowered]
    return matches[0] if len(matches) == 1 else None


@app.post("/ui/rfq/{rfq_id}/lines/{idx}/confirm")
async def ui_line_confirm(request: Request, rfq_id: str, idx: int):
    if not is_authenticated(request):
        return login_redirect(request)
    ensure_rfq_id(rfq_id)
    form = await verified_form(request)
    _rfq, lines = lines_from_db(rfq_id)
    target = next((line for line in lines if line.idx == idx), None)
    if target is None:
        return back_to(rfq_id, "строка не найдена")
    if not target.matched_sku:
        return back_to(rfq_id, "у строки нет подобранной позиции — выберите её вручную")
    # «Подтвердить» стоит в той же форме, что артикул и количество: человек мог
    # заменить позицию и нажать зелёную кнопку. Раньше применялось только
    # количество, и подтверждалась старая позиция — правка терялась молча.
    # Прайс могли и заменить: подтверждение строки, которой в нём уже нет, дало
    # бы статус «в прайсе» и строку, молча выброшенную из расчёта.
    raw_sku = str(form.get("sku", "")).strip() or target.matched_sku
    item = resolve_price_item(raw_sku)
    if item is None:
        return back_to(
            rfq_id,
            "этой позиции нет в прайсе — выберите её заново или удалите строку",
        )
    if raw_sku != target.matched_sku:
        target.match_score = 1.0
    target.matched_sku = item.sku
    target.matched_name = item.name
    target.unit = item.unit
    # «Подтвердить» стоит в той же форме, что количество и артикул: человек мог
    # поправить их и нажать именно эту кнопку. Раньше правка молча терялась.
    raw_qty = str(form.get("qty", "")).strip()
    if raw_qty:
        qty = parse_qty(raw_qty)
        error = qty_error(qty)
        if error:
            return back_to(rfq_id, error)
        try:
            target.qty = quantity(qty)
        except ValidationError as exc:
            return back_to(rfq_id, str(exc))
    if target.qty is None or target.qty <= 0:
        # Без количества строка не попадает в расчёт, но выглядела бы как
        # подтверждённая («в прайсе») — человек считал бы её учтённой.
        return back_to(rfq_id, "сначала укажите количество — без него строка не войдёт в расчёт")
    target.status = LineStatus.OK
    target.note = ""
    return await save_edits(rfq_id, lines, actor_of(request), f"подтверждена строка {idx}")


@app.post("/ui/rfq/{rfq_id}/lines/{idx}/update")
async def ui_line_update(request: Request, rfq_id: str, idx: int):
    if not is_authenticated(request):
        return login_redirect(request)
    ensure_rfq_id(rfq_id)
    form = await verified_form(request)

    raw_qty = str(form.get("qty", ""))
    qty = parse_qty(raw_qty)
    error = qty_error(qty)
    if error:
        return back_to(rfq_id, error)
    sku = str(form.get("sku", "")).strip()

    _rfq, lines = lines_from_db(rfq_id)
    target = next((line for line in lines if line.idx == idx), None)
    if target is None:
        return back_to(rfq_id, "строка не найдена")

    try:
        target.qty = quantity(qty)
    except ValidationError as exc:
        return back_to(rfq_id, str(exc))
    if sku:
        item = resolve_price_item(sku)
        if item is None:
            return back_to(rfq_id, "такой позиции нет в прайс-листе — выберите её из подсказок")
        target.matched_sku = item.sku
        target.matched_name = item.name
        target.unit = item.unit
        target.status = LineStatus.OK
        target.note = ""
        target.match_score = 1.0
    return await save_edits(rfq_id, lines, actor_of(request), f"изменена строка {idx}")


@app.post("/ui/rfq/{rfq_id}/lines/{idx}/delete")
async def ui_line_delete(request: Request, rfq_id: str, idx: int):
    if not is_authenticated(request):
        return login_redirect(request)
    ensure_rfq_id(rfq_id)
    await verified_form(request)
    _rfq, lines = lines_from_db(rfq_id)
    remaining = [line for line in lines if line.idx != idx]
    if len(remaining) == len(lines):
        return back_to(rfq_id, "строка не найдена")
    return await save_edits(rfq_id, remaining, actor_of(request), f"удалена строка {idx}")


@app.post("/ui/rfq/{rfq_id}/lines/add")
async def ui_line_add(request: Request, rfq_id: str):
    if not is_authenticated(request):
        return login_redirect(request)
    ensure_rfq_id(rfq_id)
    form = await verified_form(request)

    sku = str(form.get("sku", "")).strip()
    raw_qty = str(form.get("qty", ""))
    qty = parse_qty(raw_qty)
    error = qty_error(qty)
    if not sku:
        return back_to(rfq_id, "выберите позицию из прайса")
    if error:
        return back_to(rfq_id, error)

    item = resolve_price_item(sku)
    if item is None:
        return back_to(rfq_id, "такой позиции нет в прайс-листе — выберите её из подсказок")

    _rfq, lines = lines_from_db(rfq_id)
    if len(lines) >= settings.max_rfq_lines:
        return back_to(
            rfq_id, f"в заявке уже {len(lines)} строк — больше {settings.max_rfq_lines} нельзя"
        )
    try:
        added_qty = quantity(qty)
    except ValidationError as exc:
        return back_to(rfq_id, str(exc))
    lines.append(
        RfqLine(
            idx=len(lines) + 1,
            raw_text=f"{item.name} — {added_qty} {item.unit} (добавлено вручную)",
            qty=added_qty,
            unit=item.unit,
            matched_sku=item.sku,
            matched_name=item.name,
            match_score=1.0,
            status=LineStatus.OK,
            note="",
        )
    )
    return await save_edits(rfq_id, lines, actor_of(request), f"добавлена позиция {item.sku}")


@app.post("/ui/rfq/{rfq_id}/reprice")
async def ui_rfq_reprice(request: Request, rfq_id: str):
    """Пересчитывает расчёт по действующей ставке (снимки со старыми 20/18%)."""
    if not is_authenticated(request):
        return login_redirect(request)
    ensure_rfq_id(rfq_id)
    form = await verified_form(request)
    # force=1 — исправление уже отправленного документа: заявка вернётся в
    # работу, чтобы выпустить корректное КП. Без него отправленную не трогаем.
    force = str(form.get("force", "")).strip() == "1"
    rfq = store.get_rfq(rfq_id)
    if rfq is None:
        raise HTTPException(status_code=404, detail="заявка не найдена")
    if rfq["status"] == RfqStatus.SENT.value and not force:
        return back_to(
            rfq_id, "заявка уже отправлена — пересчёт изменил бы отправленный документ"
        )
    _rfq, lines = lines_from_db(rfq_id)
    if not lines:
        return back_to(rfq_id, "в заявке нет строк — пересчитывать нечего")
    # Позиции, которой уже нет в прайсе, в новом расчёте не будет — молча
    # выбрасывать строку из документа нельзя, пусть человек заменит или удалит.
    price_skus = {item.sku for item in store.price_items()}
    missing = sorted(
        {
            line.matched_sku
            for line in lines
            if line.status is LineStatus.OK and line.matched_sku and line.matched_sku not in price_skus
        }
    )
    if missing:
        return back_to(
            rfq_id,
            f"в прайсе нет позиции {', '.join(missing[:3])} — замените или удалите строку",
        )
    try:
        await run_in_threadpool(
            pipeline.apply_edits,
            rfq_id,
            lines,
            actor=actor_of(request),
            note="пересчёт по действующей ставке НДС",
            allow_sent=force,
        )
    except PermissionError as exc:
        return back_to(rfq_id, str(exc))
    except ValidationError as exc:
        return back_to(rfq_id, str(exc))
    store.log(
        rfq_id,
        "reprice_vat",
        actor_of(request),
        "снимок пересчитан по действующей ставке"
        + ("; отправленная возвращена в работу" if force else ""),
    )
    if force:
        return back_to(
            rfq_id, "расчёт исправлен и возвращён в работу — проверьте и отправьте заново"
        )
    return back_to(rfq_id, "расчёт пересчитан по текущему прайсу и действующей ставке")


@app.post("/ui/rfq/{rfq_id}/send")
async def ui_rfq_send(request: Request, rfq_id: str):
    """Отправляет готовое КП клиенту письмом с PDF и DOCX."""
    if not is_authenticated(request):
        return login_redirect(request)
    ensure_rfq_id(rfq_id)
    form = await verified_form(request)
    if not limiter.allow(f"send:{rate_key(request)}"):
        return back_to(rfq_id, "слишком часто: подождите минуту")
    rfq = store.get_rfq(rfq_id)
    if rfq is None:
        raise HTTPException(status_code=404, detail="заявка не найдена")
    if rfq["status"] == RfqStatus.REJECTED.value:
        return back_to(rfq_id, "заявка отклонена — отправка невозможна")
    if rfq["status"] not in (RfqStatus.APPROVED.value, RfqStatus.SENT.value):
        # README обещает «письмо уходит только после одобрения», а проверял это
        # только интерфейс: из карточки можно было отправить непроверенный расчёт.
        return back_to(rfq_id, "сначала одобрите КП — без проверки человеком не отправляем")

    to = sender_address(
        str(form.get("to", "")).strip() or str(rfq.get("sender", ""))
    ).lower()
    if not EMAIL_RE.fullmatch(to):
        return back_to(rfq_id, "нужен корректный адрес получателя")

    # Двойной клик «Отправить»: два запроса проходят проверку статуса и оба
    # отправляют письмо. Клиент получает два КП, а журнал — две «отправки».
    recent = store.last_successful_send_seconds(rfq_id)
    if recent is not None and recent < 30:
        return back_to(
            rfq_id,
            "КП только что отправлено — повторите через минуту, "
            "если нужно отправить ещё раз",
        )

    quote = store.get_quote(rfq_id)
    if quote is None:
        return back_to(rfq_id, "КП ещё не рассчитано")
    # Старый снимок с 20%/18%: UI кнопку отправки не рисует, но POST можно
    # собрать руками — документ по незаконной ставке не должен уйти клиенту.
    stale = legacy_vat_rates(quote)
    if stale:
        rates = ", ".join(f"{rate * 100:.0f}%" for rate in stale)
        return back_to(
            rfq_id,
            f"расчёт сделан по ставке {rates}: с 01.01.2026 она не применяется — "
            "пересчитайте заявку перед отправкой",
        )

    # Письмо хранится в очереди и уходит как есть: много мегабайт текста в
    # письме — это не заявка, а ошибка вставки. Ограничение то же, что на
    # разбор входящего письма.
    company = pipeline.company()
    body = str(form.get("body", "")).strip()[: settings.max_email_text_chars] or build_reply_text_from_store(
        rfq, quote, rfq_id, company, valid_days=settings.quote_valid_days
    )
    subject = reply_subject(str(rfq.get("subject", "")))
    if demo_company(company):
        # Плашка «ДЕМО» в теме и первом абзаце: получатель видит её до вложений.
        # Текст мог быть отредактирован в форме — плашку возвращаем, если её убрали.
        subject = f"[ДЕМО] {subject}"
        if DEMO_NOTE not in body:
            body = f"{DEMO_NOTE}\n\n{body}"
    attachments = load_attachments(pipeline.out_dir(), rfq_id, short=rfq_id[:8])
    if not attachments:
        # Старые заказы ЛК создавались без документов (или файлы потеряны при
        # переезде). Пересобираем по снимку из базы, а не отправляем человека
        # «обновлять карточку» — обновление ничего не пересобирало.
        try:
            await run_in_threadpool(pipeline.render_existing, rfq_id)
        except Exception:  # noqa: BLE001 - ниже честно скажем, что вложений нет
            log.warning("не удалось пересобрать КП по заявке %s", rfq_id, exc_info=True)
        attachments = load_attachments(pipeline.out_dir(), rfq_id, short=rfq_id[:8])
    if not attachments:
        # Письмо говорит «КП во вложении»: без файла клиент получит пустое
        # письмо. Лучше честно остановиться и попросить пересобрать документы.
        return back_to(rfq_id, "к письму нечего приложить: КП не собралось — обновите карточку")
    try:
        message = build_kp_message(
            sender=to,
            from_addr=mailer.from_addr or settings.smtp_user or "no-reply@localhost",
            subject=subject,
            body=body,
            attachments=attachments,
            reply_to=settings.smtp_user or "",
        )
    except ValueError:
        # Заголовки письма не принимают перевод строки: это попытка подставить
        # скрытого получателя, а не «необычный адрес».
        return back_to(rfq_id, "некорректный адрес получателя")
    with _sending_guard:
        if rfq_id in _sending:
            return back_to(rfq_id, "КП уже отправляется — дождитесь результата")
        _sending.add(rfq_id)
    try:
        try:
            await run_in_threadpool(mailer.send, message, to=to)
        except MailError as exc:
            store.enqueue_message(
                rfq_id=rfq_id,
                to_addr=to,
                subject=str(message["Subject"]),
                body=body,
                error=str(exc),
            )
            # Письмо не ушло — заявка остаётся одобренной и ждёт повтора, а не
            # «отправленной». Но если она уже была отправлена раньше (повторная
            # отправка не удалась), статус sent не откатываем: клиент письмо получил.
            current = (store.get_rfq(rfq_id) or {}).get("status")
            if current != RfqStatus.SENT.value:
                store.set_status(rfq_id, RfqStatus.APPROVED.value, force=True)
            store.log(rfq_id, "send_failed", actor_of(request), f"{to}: {exc}"[:300])
            if mailer.enabled:
                return back_to(
                    rfq_id,
                    f"не отправлено: {exc}. Письмо в очереди, повторю автоматически",
                    to=to,
                )
            return back_to(
                rfq_id,
                f"не отправлено: {exc}. Письмо в очереди; включите SMTP — и оно уйдёт при повторе",
                to=to,
            )

        store.set_status(rfq_id, RfqStatus.SENT.value, force=True)
        store.log(
            rfq_id,
            "sent",
            actor_of(request),
            f"кому {to}, вложений {len(attachments)}",
        )
        return back_to(rfq_id, f"КП отправлено на {to}")
    finally:
        with _sending_guard:
            _sending.discard(rfq_id)


@app.post("/ui/rfq/{rfq_id}/assign")
async def ui_rfq_assign(request: Request, rfq_id: str):
    """Менеджер берёт свободную заявку себе; администратор назначает любому."""
    if not is_authenticated(request):
        return login_redirect(request)
    ensure_rfq_id(rfq_id)
    form = await verified_form(request)
    user = current_user(request)
    rfq = store.get_rfq(rfq_id)
    if rfq is None:
        raise HTTPException(status_code=404, detail="заявка не найдена")

    target = str(form.get("user_id", "")).strip() or (user.id if user else "")
    if not target:
        # Вход общим паролем: личности нет, и «взять себе» некому.
        return back_to(rfq_id, "войдите под своей учётной записью, чтобы взять заявку")
    if user is None or (not user.is_admin and rfq.get("assignee") not in (None, "", user.id)):
        return back_to(rfq_id, "эту заявку ведёт другой менеджер")
    if not user.is_admin and target != user.id:
        # Роль «менеджер берёт себе, админ назначает любому» раньше не держалась:
        # можно было передать заявку произвольной строке, и она «пропадала».
        return back_to(rfq_id, "менеджер может взять заявку только себе")
    if store.user_by_id(target) is None:
        return back_to(rfq_id, "такого сотрудника нет")

    store.set_assignee(rfq_id, target)
    store.log(rfq_id, "assigned", actor_of(request), f"исполнитель {target[:8]}")
    return back_to(rfq_id, "исполнитель назначен")


@app.get("/ui/rfq/{rfq_id}/export.xlsx")
async def ui_export_xlsx(request: Request, rfq_id: str):
    if not is_authenticated(request):
        return login_redirect(request)
    ensure_rfq_id(rfq_id)
    rfq = store.get_rfq(rfq_id)
    if rfq is None:
        raise HTTPException(status_code=404, detail="заявка не найдена")
    content = build_rfq_xlsx(rfq, store.get_quote(rfq_id), stock=store.stock_map())
    # Та же проверка, что в CLI: дубли артикулов и пустые поля до 1С доходить не должны.
    problems = check_1c_sheet(content)
    if problems:
        log.warning("выгрузка для 1С по заявке %s: %s", rfq_id, "; ".join(problems[:5]))
    return Response(
        content=content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="zayavka-{rfq_id[:8]}.xlsx"'},
    )


# ---------- API ----------


class RfqIn(BaseModel):
    model_config = {"extra": "forbid", "str_strip_whitespace": True}

    sender: str = Field(min_length=3, max_length=320)
    subject: str = Field(min_length=1, max_length=500)
    text: str = Field(min_length=1, max_length=200_000)
    message_id: str | None = Field(default=None, max_length=500)

    @field_validator("sender")
    @classmethod
    def sender_must_look_like_email(cls, value: str) -> str:
        if "@" not in value:
            raise ValueError("sender должен содержать @")
        return value

    @field_validator("sender", "subject")
    @classmethod
    def no_header_breaks(cls, value: str) -> str:
        # Перевод строки в заголовке письма — попытка подставить лишние поля
        # (Bcc и т.п.). Ловим на входе, а не 500 при сборке письма.
        if "\r" in value or "\n" in value:
            raise ValueError("перевод строки в заголовке недопустим")
        return value


def api_auth(request: Request) -> None:
    if not _api_key_ok(request):
        raise HTTPException(status_code=401, detail="invalid api key")
    # X-Tenant с чужим (или общим) ключом не должен молча уехать в основную базу:
    # клиент просил одну базу, а записал бы в другую — это потеря данных.
    if (request.headers.get("x-tenant") or "").strip() and request_tenant_path(request) is None:
        raise HTTPException(status_code=401, detail="ключ не подходит к этому клиенту")


@app.get("/api/v1/health")
async def health() -> dict:
    return {"status": "ok", "price_items": store.price_count()}


@app.post("/api/v1/rfqs", dependencies=[Depends(api_auth)])
async def api_create_rfq(request: Request, payload: RfqIn) -> JSONResponse:
    # Лимит — на клиента, а не один на весь сервис: иначе шумный клиент
    # выбирает квоту у всех и получает 429 за чужие письма.
    tenant_key = (request.headers.get("x-tenant") or "").strip() or "default"
    if not limiter.allow(f"api:rfqs:{tenant_key}"):
        raise HTTPException(status_code=429, detail="rate limit")
    # Идемпотентность: клиент может прислать message_id или Idempotency-Key.
    # Без них повтор создаёт новую заявку — это явный запрос, а не случайный
    # дубль; выдумывать ключ из текста нельзя (одинаковые недельные заказы).
    idempotency = (request.headers.get("idempotency-key") or "").strip()[:200]
    message_id = payload.message_id or (
        f"api-{idempotency}" if idempotency else f"api-{uuid.uuid4().hex}"
    )
    try:
        result = await run_in_threadpool(pipeline.process_text, 
            payload.text,
            sender=payload.sender,
            subject=payload.subject,
            message_id=message_id,
            actor="api",
        )
    except NotAnRfq:
        raise HTTPException(
            status_code=422,
            detail="в письме нет позиций с количеством — это не заявка",
        ) from None
    return JSONResponse(
        {
            "rfq_id": result.rfq_id,
            "status": result.status,
            "lines": result.lines,
            "matched": result.matched,
            "duplicate": result.duplicate,
            "total": result.total,
            "kp_html": f"/ui/rfq/{result.rfq_id}/kp.html",
        },
        status_code=200 if result.duplicate else 201,
    )


@app.get("/api/v1/rfqs/{rfq_id}", dependencies=[Depends(api_auth)])
async def api_get_rfq(rfq_id: str) -> dict:
    ensure_rfq_id(rfq_id)
    rfq = store.get_rfq(rfq_id)
    if rfq is None:
        raise HTTPException(status_code=404, detail="заявка не найдена")
    return {"rfq": rfq, "quote": store.get_quote(rfq_id)}


@app.post("/api/v1/rfqs/{rfq_id}/approve", dependencies=[Depends(api_auth)])
async def api_approve(rfq_id: str) -> dict:
    ensure_rfq_id(rfq_id)
    try:
        result = await run_in_threadpool(pipeline.approve, rfq_id, actor="api")
    except KeyError:
        raise HTTPException(status_code=404, detail="заявка не найдена") from None
    except ValidationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"rfq_id": result.rfq_id, "status": result.status}


@app.get("/api/v1/stats", dependencies=[Depends(api_auth)])
async def api_stats() -> dict:
    return store.stats()





