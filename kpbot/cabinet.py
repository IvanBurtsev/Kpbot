"""Личный кабинет клиента (B2B-портал покупателя).

Отдельный от админки поставщика вход и сессия: клиент видит только свой каталог,
корзину и заказы. Мультитенантность — база поставщика на клиента (tenant) плюс
жёсткая фильтрация по company_id из сессии.

Заказ из корзины превращается в обычную заявку поставщика (RFQ) с готовым
расчётом, поэтому попадает в ту же очередь, что и письма.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
import sqlite3
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

from fastapi import APIRouter, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool
from urllib.parse import quote, urlencode

from .cabinet_store import (
    ORDER_STATUS_LABELS,
    ORDER_STATUSES,
    CabinetStore,
    local_today,
)
from .config import settings
from .domain import LineStatus, PriceItem, Quote, RfqLine, ValidationError, money, price_quote
from .pipeline import Pipeline, calc_settings, tenant_out_dir
from .mailer import MailError, Mailer
from .mailparse import ParsedEmail
from .messages import MESSAGE_PARAMS, is_signed
from .render import date_local, html_to_pdf, render_template
from .security import (
    RateLimiter,
    client_ip as resolve_client_ip,
    constant_time_equal,
    csrf_for,
    make_user_session,
    same_origin,
    session_issued_at,
    user_from_session,
    verify_csrf,
)
from .store import Store
from .tenancy import get_registry
from .tenant_ctx import CLIENT_TENANT_COOKIE, current_client_db

router = APIRouter(prefix="/cabinet", tags=["cabinet"])
CLIENT_COOKIE = "kpbot_client_session"
CSRF_FIELD = "csrf_token"
# Заказ — uuid4().hex: только 32 hex. Значение из адреса идёт в имя файла
# документа, поэтому формат проверяется до любой работы с диском.
ORDER_ID_RE = re.compile(r"^[0-9a-f]{32}$")

log = logging.getLogger("kpbot.cabinet")

_limiter = RateLimiter(settings.rate_limit_per_minute)
_login_limiter = RateLimiter(settings.login_rate_limit_per_minute)


class OrderError(ValueError):
    """Заказ нельзя оформить: причина показывается покупателю."""


def cabinet_store() -> CabinetStore:
    """Данные кабинета живут в базе поставщика (тенанта), а не в основной."""
    store = CabinetStore(current_client_db(settings.db_path))
    store.init_schema()
    return store


def supplier_store() -> Store:
    """Прайс, остатки и реквизиты — из той же базы поставщика, что и кабинет."""
    return Store(current_client_db(settings.db_path))


# ---------- сессия и контекст ----------


def _session(request: Request) -> str | None:
    return request.cookies.get(CLIENT_COOKIE)


def _client_tenant_id(request: Request) -> str:
    """Код поставщика, в чей кабинет вошёл покупатель (для привязки сессии)."""
    code = user_from_session(
        settings.session_secret, request.cookies.get(CLIENT_TENANT_COOKIE), 86400 * 30
    )
    if code and _resolve_tenant(code):
        return code
    return "default"


def _changed_ts(value: object) -> float:
    """ISO-время смены пароля → epoch; пустое/битое — 0."""
    text = str(value or "")
    if not text:
        return 0.0
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _user(request: Request) -> dict | None:
    token = _session(request)
    sub = user_from_session(settings.session_secret, token, settings.session_ttl_seconds)
    if not sub:
        return None
    # Вход покупателя привязан к поставщику: сессия одного кабинета не действует
    # в базе другого, даже если подменить куку клиента.
    tenant_id, _, user_id = sub.partition(":")
    if not user_id or tenant_id != _client_tenant_id(request):
        return None
    user = cabinet_store().user_by_id(user_id)
    if user is None:
        return None
    # Компания могла быть заблокирована после входа. Сессия живёт 8 часов, а
    # «отключить клиента» должно действовать сразу: иначе уволенный сотрудник
    # или должник продолжает видеть персональные цены, заказы и документы.
    company = cabinet_store().company(user["company_id"])
    if company is None or company["status"] != "active":
        return None
    changed = _changed_ts(user.get("password_changed_at"))
    if changed:
        issued = session_issued_at(settings.session_secret, token, settings.session_ttl_seconds)
        if issued is None or issued + 1 < changed:
            return None
    return user


def _company(request: Request, user: dict) -> dict | None:
    return cabinet_store().company(user["company_id"])


def _login_redirect(request: Request) -> RedirectResponse:
    """На вход кабинета. Если кука была, а сессия кончилась — говорим об этом.

    Как и в админке (B-074): молчаливый переход на форму входа выглядел как
    «меня выкинуло» посреди работы.
    """
    code = "?e=expired" if request.cookies.get(CLIENT_COOKIE) else ""
    return RedirectResponse(f"/cabinet/login{code}", status_code=status.HTTP_303_SEE_OTHER)


def _csrf(request: Request) -> str:
    return csrf_for(settings.session_secret, _session(request))


def _page(request: Request, template: str, *, code: int = 200, **context) -> HTMLResponse:
    user = context.pop("user", None) or _user(request)
    company = context.pop("company", None)
    if company is None and user:
        company = _company(request, user)
    # То же правило, что в админке: плашка показывается только из подписанного
    # адреса, иначе ссылкой можно нарисовать клиенту любой текст (B-070).
    if not is_signed(request.url.path, list(request.query_params.multi_items()), settings.session_secret):
        for key in MESSAGE_PARAMS:
            if key in context:
                context[key] = ""
    # Подсветка текущего пункта меню: без неё клиент не понимает, где он.
    active = ""
    for name in ("catalog", "cart", "orders", "password"):
        if request.url.path.startswith(f"/cabinet/{name}"):
            active = name
            break
    body = render_template(
        template,
        request=request,
        user=user,
        company=company,
        csrf_token=_csrf(request),
        is_admin=bool(user and user["role"] == "client_admin"),
        active=context.pop("active", active),
        **context,
    )
    return HTMLResponse(body, status_code=code)


def _check_csrf(request: Request, form) -> bool:
    return verify_csrf(settings.session_secret, _session(request), str(form.get(CSRF_FIELD, "")))


def _seller(source: Store | None = None) -> dict:
    """Реквизиты поставщика для документов: интерфейс важнее .env, но .env — запасной.

    source нужен API 1С: там база выбирается заголовком X-Tenant, а не кукой
    браузера — иначе письмо об отгрузке уходило бы от имени другого поставщика.
    """
    saved = (source or supplier_store()).get_settings()
    defaults = {
        "company_name": settings.company_name,
        "company_inn": settings.company_inn,
        "company_kpp": settings.company_kpp,
        "company_address": settings.company_address,
        "company_phone": settings.company_phone,
        "company_email": settings.company_email,
        "company_signer": settings.company_signer,
        "company_account": settings.company_account,
        "company_bank": settings.company_bank,
        "company_bik": settings.company_bik,
        "company_corr_account": settings.company_corr_account,
    }
    return {key: saved.get(key) or value for key, value in defaults.items()}


def _fmt(value: object) -> Decimal:
    try:
        return Decimal(str(value or "0"))
    except (InvalidOperation, ValueError):
        return Decimal(0)


# ---------- вход ----------


def _tenant_by_code(code: str) -> dict | None:
    code = (code or "").strip()
    if not code:
        return None
    return get_registry(settings).get(code)


def _paused_tenant(code: str) -> dict | None:
    """Существующий, но приостановленный клиент: для него нужен 403, не 404.

    404 оставляем только для неизвестного кода: приостановленный кабинет — это
    не «страница не найдена», человеку нужно сказать, что доступ выключен
    поставщиком, иначе он ищет ошибку в ссылке.
    """
    tenant = _tenant_by_code(code)
    if tenant and tenant["status"] != "active" and Path(tenant["db_path"]).exists():
        return tenant
    return None


def _resolve_tenant(code: str) -> dict | None:
    """Клиент поставщика по коду из ссылки `/cabinet/login?t=<код>`."""
    tenant = _tenant_by_code(code)
    if not tenant or tenant["status"] != "active":
        return None
    path = Path(tenant["db_path"])
    return tenant if path.exists() else None


def _cabinet_db_for_code(code: str) -> tuple[Path, str]:
    """База кабинета: по коду поставщика из ссылки или текущая по куке."""
    tenant = _resolve_tenant(code)
    if tenant is not None:
        return Path(tenant["db_path"]), tenant["id"]
    return current_client_db(settings.db_path), ""


def _find_cabinet_user(email: str, code: str = "") -> tuple[Path, str, dict | None, bool]:
    """Ищет пользователя кабинета: указанный поставщик, текущий, затем все клиенты.

    Письмо со сбросом пароля открывают на телефоне или в другом браузере, где
    куки кабинета нет. Раньше в этом случае токен искали в основной базе и
    отвечали «ссылка недействительна» — восстановление доступа у клиентов
    поставщика (то есть в обычной мультитенантной установке) не работало.

    Четвёртое значение — «адрес есть у нескольких поставщиков». Один и тот же
    покупатель может закупаться у двух поставщиков; молча выбрать первую базу
    значит сменить пароль не там, где человек работает.
    """
    path, tenant_code = _cabinet_db_for_code(code)
    user = CabinetStore(path).user_by_email(email) if email else None
    if user is not None or code:
        return path, tenant_code, user, False
    matches: list[tuple[Path, str, dict]] = []
    for tenant in get_registry(settings).list():
        if tenant.get("status") != "active":
            continue
        candidate = Path(tenant["db_path"])
        if not candidate.exists() or candidate == path:
            continue
        try:
            found = CabinetStore(candidate).user_by_email(email)
        except Exception:  # noqa: BLE001 - битая база клиента не должна ронять запрос
            continue
        if found is not None:
            matches.append((candidate, tenant["id"], found))
    if len(matches) == 1:
        return matches[0][0], matches[0][1], matches[0][2], False
    if len(matches) > 1:
        return path, tenant_code, None, True
    return path, tenant_code, None, False


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request, flash: str = "", t: str = "", e: str = ""):
    if _user(request) is not None:
        return RedirectResponse("/cabinet", status_code=status.HTTP_303_SEE_OTHER)
    tenant = _resolve_tenant(t) if t else None
    paused = _paused_tenant(t) if (t and tenant is None) else None
    if paused:
        error = "доступ клиента приостановлен, обратитесь к поставщику"
    elif t and tenant is None:
        error = "кабинет не найден"
    elif e == "expired":
        error = "сессия истекла — войдите заново."
    else:
        error = ""
    return _page(
        request,
        "cabinet/login.html",
        code=403 if paused else (404 if (t and tenant is None) else 200),
        flash=flash[:200],
        user=None,
        company=None,
        tenant_code=tenant["id"] if tenant else "",
        tenant_name=(tenant or paused)["name"] if (tenant or paused) else "",
        error=error,
    )


@router.post("/login")
async def login(request: Request):
    if not _limiter.allow(
        f"cabinet-login:{resolve_client_ip(request, settings.trusted_proxy_set)}"
    ) or not _login_limiter.allow(
        f"cabinet-login:{resolve_client_ip(request, settings.trusted_proxy_set)}"
    ):
        return _page(request, "cabinet/login.html", code=429,
                     error="слишком много попыток, подождите минуту", user=None, company=None,
                     tenant_code="", tenant_name="")
    if not same_origin(request, settings.public_base_url, allow_opaque=True):
        return _page(request, "cabinet/login.html", code=403,
                     error="запрос пришёл с другого сайта", user=None, company=None,
                     tenant_code="", tenant_name="")
    form = await request.form()
    email = str(form.get("email", "")).strip()
    password = str(form.get("password", ""))
    tenant_code = str(form.get("tenant", "")).strip()
    tenant = _resolve_tenant(tenant_code) if tenant_code else None
    if tenant_code and tenant is None:
        paused = _paused_tenant(tenant_code)
        return _page(
            request,
            "cabinet/login.html",
            code=403 if paused else 404,
            error=(
                "доступ клиента приостановлен, обратитесь к поставщику"
                if paused
                else "кабинет не найден"
            ),
            user=None,
            company=None,
            tenant_code="",
            tenant_name=paused["name"] if paused else "",
        )

    # Код из ссылки важнее куки: поставщик мог прислать вход в другой кабинет.
    db_path = Path(tenant["db_path"]) if tenant else current_client_db(settings.db_path)
    if tenant is None and not tenant_code:
        # Без ссылки поставщика человек вводит только e-mail. Раньше вход
        # проверял лишь основную базу, и клиент поставщика с отдельной базой
        # получал «неверный логин или пароль», хотя забытый пароль для того же
        # адреса уже искался по всем базам. Ищем кабинет так же, как в /forgot.
        found_path, found_code, found_user, ambiguous = _find_cabinet_user(email)
        if ambiguous:
            return _page(
                request,
                "cabinet/login.html",
                code=409,
                error="этот адрес есть у нескольких поставщиков — откройте вход по ссылке своего поставщика",
                user=None,
                company=None,
                tenant_code="",
                tenant_name="",
            )
        if found_user is not None:
            db_path = Path(found_path)
            # «default» — основная база, а не отдельный кабинет: куку клиента
            # для неё не ставим, иначе вход в основную базу оставляет чужой
            # tenant-контекст от предыдущей сессии.
            if found_code and found_code != "default":
                tenant = _resolve_tenant(found_code)
                if tenant is None:
                    return _page(
                        request, "cabinet/login.html", code=403,
                        error="доступ клиента приостановлен, обратитесь к поставщику",
                        user=None, company=None, tenant_code="", tenant_name="",
                    )
        # Основная база не обязана быть в реестре (в тестах и на старых
        # установках её там нет). Проверяем её явно: иначе вход в основную
        # базу при оставшейся tenant-куке снова отвечает «неверный пароль».
        default_user = CabinetStore(settings.db_path).user_by_email(email)
        if found_user is not None and default_user is not None and Path(found_path) != Path(settings.db_path):
            return _page(
                request, "cabinet/login.html", code=409,
                error="этот адрес есть и в основной базе, и у поставщика — откройте вход по ссылке поставщика",
                user=None, company=None, tenant_code="", tenant_name="",
            )
        if found_user is None and default_user is not None:
            db_path = Path(settings.db_path)
    store = CabinetStore(db_path)
    store.init_schema()
    user = await run_in_threadpool(store.authenticate, email, password)
    if user is None:
        return _page(request, "cabinet/login.html", code=401,
                     error="неверный логин или пароль", user=None, company=None,
                     tenant_code=tenant["id"] if tenant else "", tenant_name=tenant["name"] if tenant else "")
    company = store.company(user["company_id"])
    if company is None or company["status"] != "active":
        return _page(request, "cabinet/login.html", code=403,
                     error="доступ компании приостановлен, обратитесь к поставщику",
                     user=None, company=None,
                     tenant_code=tenant["id"] if tenant else "", tenant_name=tenant["name"] if tenant else "")
    # Для основной базы tenant-контекст всегда пустой, даже если в браузере
    # осталась кука прошлого клиента: иначе сессия подписывается старым
    # tenant id, кука удаляется, и следующий запрос уже не находит сессию.
    session_tenant = (
        tenant["id"] if tenant
        else ("default" if db_path == settings.db_path else _client_tenant_id(request))
    )
    token = make_user_session(
        settings.session_secret,
        f"{session_tenant}:{user['id']}",
        settings.session_ttl_seconds,
    )
    response = RedirectResponse("/cabinet", status_code=status.HTTP_303_SEE_OTHER)
    if tenant is not None:
        response.set_cookie(
            CLIENT_TENANT_COOKIE,
            make_user_session(settings.session_secret, tenant["id"], 86400 * 30),
            httponly=True,
            samesite="lax",
            secure=settings.public_base_url.lower().startswith("https"),
            max_age=86400 * 30,
            path="/",
        )
    elif db_path == settings.db_path:
        response.delete_cookie(CLIENT_TENANT_COOKIE, path="/")
    response.set_cookie(
        CLIENT_COOKIE, token, httponly=True, samesite="lax",
        secure=settings.public_base_url.lower().startswith("https"),
        max_age=settings.session_ttl_seconds, path="/",
    )
    return response


@router.post("/logout")
async def logout(request: Request):
    form = await request.form()
    if not _check_csrf(request, form):
        return PlainTextResponse("csrf failed", status_code=403)
    response = RedirectResponse("/cabinet/login", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(CLIENT_COOKIE, path="/")
    response.delete_cookie(CLIENT_TENANT_COOKIE, path="/")
    return response


def _send_reset_email(address: str, link: str) -> bool:
    """Письмо со ссылкой сброса. Без SMTP просто не отправляем."""
    mailer = Mailer(settings)
    if not (mailer.enabled and mailer.host):
        log.warning("SMTP не настроен — ссылка сброса пароля не отправлена")
        return False
    from email.message import EmailMessage

    message = EmailMessage()
    message["From"] = mailer.from_addr or settings.smtp_user or "no-reply@localhost"
    message["To"] = address
    message["Subject"] = "Восстановление пароля в кабинете kpbot"
    message.set_content(
        "Здравствуйте!\n\n"
        "Чтобы задать новый пароль, перейдите по ссылке (действует 60 минут):\n"
        f"{link}\n\n"
        "Если вы не запрашивали сброс — просто проигнорируйте это письмо.\n"
    )
    try:
        mailer.send(message, to=address)
        return True
    except MailError as exc:
        log.warning("письмо со сбросом пароля не ушло на %s: %s", address, exc)
        return False


@router.get("/forgot", response_class=HTMLResponse)
def forgot_form(request: Request, flash: str = "", error: str = "", t: str = ""):
    tenant = _resolve_tenant(t) if t else None
    return _page(
        request, "cabinet/forgot.html", user=None, company=None,
        flash=flash[:200], error=error[:200],
        tenant_code=tenant["id"] if tenant else (t.strip() if t else ""),
        tenant_name=tenant["name"] if tenant else "",
    )


@router.post("/forgot")
async def forgot(request: Request):
    """Запрос ссылки сброса. Ответ одинаковый: адрес не подтверждаем."""
    if not same_origin(request, settings.public_base_url, allow_opaque=True):
        return _page(
            request, "cabinet/forgot.html", code=403, user=None, company=None,
            error="запрос пришёл с другого сайта",
        )
    ip = resolve_client_ip(request, settings.trusted_proxy_set)
    if not _limiter.allow(f"cabinet-forgot:{ip}"):
        return _page(
            request, "cabinet/forgot.html", code=429, user=None, company=None,
            error="слишком много запросов, подождите минуту",
        )
    form = await request.form()
    email = str(form.get("email", "")).strip().lower()[:200]
    code = str(form.get("tenant", "")).strip()[:64]
    path, tenant_code, user, ambiguous = _find_cabinet_user(email, code)
    if ambiguous:
        # Один адрес заведён у двух поставщиков: менять пароль в первой попавшейся
        # базе нельзя — человек работает с другим кабинетом.
        return _page(
            request, "cabinet/forgot.html", code=409, user=None, company=None,
            tenant_code=code,
            error="этот адрес есть у нескольких поставщиков — откройте вход по ссылке "
                  "своего поставщика и запросите сброс оттуда",
        )
    if user:
        token = CabinetStore(path).create_password_reset(user["id"])
        link = f"{settings.public_base_url.rstrip('/')}/cabinet/reset?t={token}"
        if tenant_code:
            # Код поставщика в ссылке: иначе письмо, открытое без куки, ищет
            # токен не в той базе и отвечает «ссылка недействительна».
            link += f"&c={quote(tenant_code)}"
        # SMTP — блокирующий вызов: в async-обработчике он останавливает весь
        # сервер на время ответа почтового сервера.
        await run_in_threadpool(_send_reset_email, user["email"], link)
    return _page(
        request, "cabinet/forgot.html", user=None, company=None,
        tenant_code=tenant_code or code,
        flash="Если такой адрес есть в системе, письмо со ссылкой отправлено. Проверьте почту.",
    )


@router.get("/reset", response_class=HTMLResponse)
def reset_form(request: Request, t: str = "", c: str = "", error: str = ""):
    token = t[:200]
    path, tenant_code = _cabinet_db_for_code(c)
    store = CabinetStore(path)
    store.init_schema()
    if token and not store.password_reset_valid(token):
        return _page(
            request, "cabinet/reset.html", code=400, user=None, company=None,
            token="", tenant_code=c[:64],
            error="ссылка недействительна или истекла — запросите новую",
        )
    # Куку выбора кабинета здесь не ставим: GET без CSRF и без токена не должен
    # переключать чужую сессию. После успешной смены пароля куку выставит вход
    # по ссылке с кодом поставщика.
    return _page(
        request, "cabinet/reset.html", user=None, company=None,
        token=token, tenant_code=tenant_code or c[:64], error=error[:200],
    )


@router.post("/reset")
async def reset_password(request: Request):
    form = await request.form()
    # CSRF проверяется как на любом POST: без токена сторонняя страница могла
    # отправить форму на смену пароля от имени того, кто открыл ссылку из письма.
    if not _check_csrf(request, form):
        return _page(
            request, "cabinet/reset.html", code=403, user=None, company=None,
            token="", tenant_code="",
            error="запрос пришёл не с формы кабинета — откройте ссылку из письма заново",
        )
    token = str(form.get("token", ""))[:200]
    code = str(form.get("tenant", "")).strip()[:64]
    path, tenant_code = _cabinet_db_for_code(code)
    store = CabinetStore(path)
    store.init_schema()
    new = str(form.get("new", ""))
    repeat = str(form.get("repeat", ""))
    if len(new) < 8:
        return _page(
            request, "cabinet/reset.html", code=400, user=None, company=None,
            token=token, tenant_code=tenant_code or code, error="пароль короче 8 символов",
        )
    if new != repeat:
        return _page(
            request, "cabinet/reset.html", code=400, user=None, company=None,
            token=token, tenant_code=tenant_code or code, error="пароли не совпадают",
        )
    user_id = store.consume_password_reset(token)
    if not user_id:
        return _page(
            request, "cabinet/reset.html", code=400, user=None, company=None,
            token="", tenant_code=tenant_code or code,
            error="ссылка недействительна или истекла — запросите новую",
        )
    store.set_password(user_id, new)
    params = [f"flash={quote('пароль изменён — войдите с новым')}"]
    if tenant_code:
        params.insert(0, f"t={quote(tenant_code)}")
    return RedirectResponse(
        "/cabinet/login?" + "&".join(params), status_code=status.HTTP_303_SEE_OTHER
    )


@router.get("/password", response_class=HTMLResponse)
def password_form(request: Request, flash: str = "", error: str = ""):
    user = _user(request)
    if user is None:
        return _login_redirect(request)
    return _page(
        request,
        "cabinet/password.html",
        user=user,
        company=_company(request, user),
        flash=flash[:200],
        error=error[:300],
    )


@router.post("/password")
async def password_change(request: Request):
    """Смена своего пароля. После неё старая сессия недействительна."""
    user = _user(request)
    if user is None:
        return _login_redirect(request)
    form = await request.form()
    if not _check_csrf(request, form):
        return PlainTextResponse("csrf failed", status_code=403)
    company = _company(request, user)
    current = str(form.get("current", ""))
    new = str(form.get("new", ""))
    repeat = str(form.get("repeat", ""))
    if new != repeat:
        return _page(
            request, "cabinet/password.html", code=400, user=user, company=company,
            error="новые пароли не совпадают",
        )
    if await run_in_threadpool(cabinet_store().authenticate, user["email"], current) is None:
        return _page(
            request, "cabinet/password.html", code=400, user=user, company=company,
            error="текущий пароль неверен",
        )
    try:
        cabinet_store().set_password(user["id"], new)
    except ValueError as exc:
        return _page(
            request, "cabinet/password.html", code=400, user=user, company=company, error=str(exc)
        )
    response = RedirectResponse(
        f"/cabinet/login?flash={quote('пароль изменён — войдите заново')}",
        status_code=status.HTTP_303_SEE_OTHER,
    )
    response.delete_cookie(CLIENT_COOKIE, path="/")
    return response


# ---------- дашборд ----------


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    user = _user(request)
    if user is None:
        return _login_redirect(request)
    company = _company(request, user)
    if company is None:
        return _login_redirect(request)
    orders = cabinet_store().list_orders(company["id"], limit=3)
    events = cabinet_store().recent_order_events(company["id"], 10)
    return _page(
        request, "cabinet/dashboard.html", user=user, company=company,
        orders=orders,
        events=events,
        debt=_fmt(company["debt"]),
        balance=_fmt(company["balance"]),
        credit=_fmt(company["credit_limit"]),
        available=_fmt(company["credit_limit"]) - _fmt(company["debt"]),
    )


# ---------- каталог ----------


def _catalog(company_id: str, query: str = "") -> list[dict]:
    supplier = supplier_store()
    cabinet = cabinet_store()
    personal = cabinet.price_map(company_id)
    packs = cabinet.pack_map()
    stock = supplier.stock_map()
    needle = (query or "").strip().lower()
    items: list[dict] = []
    has_stock = bool(stock)
    for item in supplier.price_items():
        if needle and needle not in item.name.lower() and needle not in item.sku.lower():
            continue
        price = _fmt(personal.get(item.sku, item.price))
        stock_row = stock.get(item.sku) or {}
        available = _fmt(stock_row.get("qty")) if stock_row else None
        pack = int(packs.get(item.sku, 1) or 1)
        items.append({
            "sku": item.sku,
            "name": item.name,
            "unit": item.unit,
            "price": price,
            "base_price": _fmt(item.price),
            "personal": item.sku in personal,
            "pack": pack,
            "available": available,
            # Если файл остатков загружен, он — источник правды. Позиция, которой
            # в нём нет, не «доступна без ограничений»: оформление такую строку
            # отклонит, и кнопка «В корзину» не должна обещать обратное.
            "can_order": (not has_stock) or (available is not None and available >= pack),
        })
    return items


@router.get("/catalog", response_class=HTMLResponse)
def catalog(request: Request, q: str = "", page: str = "1", flash: str = ""):
    user = _user(request)
    if user is None:
        return _login_redirect(request)
    company = _company(request, user)
    query = (q or "").strip()[:100]
    found = _catalog(company["id"], query)
    per_page = 50
    try:
        requested_page = max(1, min(int(page or 1), 1000))
    except (TypeError, ValueError):
        requested_page = 1
    pages = max(1, (len(found) + per_page - 1) // per_page)
    # Страница за концом списка — это не «ничего не найдено»: показываем
    # последнюю и говорим об этом, иначе клиент думает, что каталог пуст.
    page_number = min(requested_page, pages)
    start = (page_number - 1) * per_page
    items = found[start : start + per_page]
    cart_positions = len(cabinet_store().cart_items(user["id"]))
    return _page(
        request,
        "cabinet/catalog.html",
        user=user,
        company=company,
        items=items,
        query=query,
        flash=flash[:200],
        cart_count=cart_positions,
        total=len(found),
        page_number=page_number,
        requested_page=requested_page,
        page_clamped=requested_page > pages and bool(found),
        has_next=start + per_page < len(found),
    )


# ---------- корзина ----------


def _max_qty_int() -> int:
    """Верхняя граница количества из настроек (Decimal → int, не меньше 1)."""
    try:
        value = int(settings.max_qty)
    except (TypeError, ValueError, OverflowError):
        value = 1_000_000
    return max(1, value)


def _qty_int(raw: object, default: int = 0) -> int:
    """Количество из формы: только целое в допустимом диапазоне.

    Раньше в корзину можно было положить 2 000 000 (или 10^19): страница
    корзины падала с ValidationError/OverflowError, и клиент «ломал» себе
    корзину, не понимая причины.
    """
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return max(0, min(value, _max_qty_int()))


def _cart_context(request: Request, user: dict, company: dict) -> dict:
    supplier = supplier_store()
    cabinet = cabinet_store()
    by_sku = {item.sku: item for item in supplier.price_items()}
    personal = cabinet.price_map(company["id"])
    packs = cabinet.pack_map()
    stock = supplier.stock_map()
    rows: list[dict] = []
    for entry in cabinet.cart_items(user["id"]):
        item = by_sku.get(entry["sku"])
        if item is None:
            cabinet.set_cart_qty(user["id"], entry["sku"], 0)
            continue
        qty = int(entry["qty"])
        if qty > _max_qty_int():
            # Старая корзина могла сохранить невероятное количество: лечим
            # строку, а не показываем 500 на каждом открытии.
            qty = _max_qty_int()
            cabinet.set_cart_qty(user["id"], entry["sku"], qty)
        if qty <= 0:
            cabinet.set_cart_qty(user["id"], entry["sku"], 0)
            continue
        price = _fmt(personal.get(item.sku, item.price))
        amount = price * qty
        stock_row = stock.get(item.sku) or {}
        rows.append({
            "sku": item.sku, "name": item.name, "unit": item.unit,
            "qty": qty, "price": price, "amount": amount,
            "pack": int(packs.get(item.sku, 1) or 1),
            "available": _fmt(stock_row.get("qty")) if stock_row else None,
            "vat_rate": item.vat_rate,
        })

    # Корзина считает те же деньги, что и заказ/КП: при ценах «с НДС» нельзя
    # начислять НДС повторно, а доставка должна быть видна до оформления.
    blocked = ""
    try:
        lines = [
            RfqLine(
                idx=index, raw_text=f"{row['name']} — {row['qty']} {row['unit']}",
                qty=Decimal(str(row["qty"])), unit=row["unit"],
                matched_sku=row["sku"], match_score=1.0, matched_name=row["name"],
                status=LineStatus.OK,
            )
            for index, row in enumerate(rows, start=1)
        ]
        catalogue = {
            row["sku"]: PriceItem(
                sku=row["sku"], name=row["name"], unit=row["unit"], price=row["price"],
                vat_rate=row.get("vat_rate"),
            )
            for row in rows
        }
        quote = price_quote(lines, catalogue, **calc_settings(supplier, settings).as_kwargs())
    except (ValidationError, ValueError, InvalidOperation, ArithmeticError) as exc:
        # Неверная цена или количество в данных поставщика: проверка цены живёт
        # в PriceItem и срабатывает ещё до расчёта. Раньше это была пустая
        # страница 500 на штатном действии «открыть корзину» — человек должен
        # увидеть, что позиция не считается, и убрать её.
        log.warning("корзина: расчёт не удался: %s", exc)
        return {
            "rows": rows,
            "blocked": (
                "одна из позиций не рассчитывается — цена или количество заданы неверно. "
                "Уберите её из корзины и сообщите поставщику."
            ),
        }
    return {
        "rows": rows,
        "blocked": blocked,
        "subtotal": quote.subtotal,
        "vat": quote.vat,
        "delivery": quote.delivery,
        "delivery_vat": quote.delivery_vat,
        "total": quote.total,
        "prices_include_vat": quote.prices_include_vat,
    }


@router.get("/cart", response_class=HTMLResponse)
def cart(request: Request, flash: str = "", error: str = ""):
    user = _user(request)
    if user is None:
        return _login_redirect(request)
    company = _company(request, user)
    context = _cart_context(request, user, company)
    return _page(
        request, "cabinet/cart.html", user=user, company=company,
        flash=flash[:200], error=(context.get("blocked") or error)[:300], **context,
    )


@router.post("/cart/add")
async def cart_add(request: Request):
    user = _user(request)
    if user is None:
        return _login_redirect(request)
    form = await request.form()
    if not _check_csrf(request, form):
        return PlainTextResponse("csrf failed", status_code=403)
    sku = str(form.get("sku", "")).strip()[:200]
    if not sku or not any(item.sku == sku for item in supplier_store().price_items()):
        # Артикул из формы — не доверенные данные: в корзину попадает только
        # позиция из прайса, иначе она «висит» до открытия корзины.
        return RedirectResponse(
            f"/cabinet/cart?error={quote('такой позиции нет в прайсе')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    qty = _qty_int(form.get("qty", "1"), default=0)
    cabinet = cabinet_store()
    pack = int(cabinet.pack_map().get(sku, 1) or 1)
    if qty <= 0:
        qty = pack
    qty = max(pack, ((qty + pack - 1) // pack) * pack)
    qty = min(qty, _max_qty_int())
    current = cabinet.cart_qty(user["id"], sku)
    cabinet.set_cart_qty(user["id"], sku, min(current + qty, _max_qty_int()))
    # Возвращаем человека на ту же страницу каталога с тем же поиском: иначе
    # «В корзину» на второй странице молча открывает первую без фильтра.
    params = {"flash": "добавлено в корзину"}
    query = str(form.get("q", "")).strip()[:100]
    page_number = str(form.get("page", "")).strip()
    if query:
        params["q"] = query
    if page_number.isdigit() and page_number != "1":
        params["page"] = page_number
    return RedirectResponse(f"/cabinet/catalog?{urlencode(params)}",
                            status_code=status.HTTP_303_SEE_OTHER)


@router.post("/cart/qty")
async def cart_qty(request: Request):
    user = _user(request)
    if user is None:
        return _login_redirect(request)
    form = await request.form()
    if not _check_csrf(request, form):
        return PlainTextResponse("csrf failed", status_code=403)
    sku = str(form.get("sku", "")).strip()[:200]
    if not sku or not any(item.sku == sku for item in supplier_store().price_items()):
        return RedirectResponse(
            f"/cabinet/cart?error={quote('такой позиции нет в прайсе')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    qty = _qty_int(form.get("qty", "0"), default=0)
    if qty > 0:
        # Кратность — правило заказа; в корзине её тоже надо держать, иначе
        # «20» превращается в отказ на оформлении.
        pack = int(cabinet_store().pack_map().get(sku, 1) or 1)
        qty = max(pack, ((qty + pack - 1) // pack) * pack)
    cabinet_store().set_cart_qty(user["id"], sku, qty)
    return RedirectResponse("/cabinet/cart", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/cart/remove")
async def cart_remove(request: Request):
    user = _user(request)
    if user is None:
        return _login_redirect(request)
    form = await request.form()
    if not _check_csrf(request, form):
        return PlainTextResponse("csrf failed", status_code=403)
    cabinet_store().set_cart_qty(user["id"], str(form.get("sku", "")), 0)
    return RedirectResponse("/cabinet/cart", status_code=status.HTTP_303_SEE_OTHER)


# ---------- оформление заказа ----------


def _validate_order(user: dict, company: dict) -> tuple[list[dict], Quote]:
    supplier = supplier_store()
    cabinet = cabinet_store()
    by_sku = {item.sku: item for item in supplier.price_items()}
    personal = cabinet.price_map(company["id"])
    packs = cabinet.pack_map()
    stock = supplier.stock_map()
    rows: list[dict] = []
    for entry in cabinet.cart_items(user["id"]):
        sku, qty = entry["sku"], int(entry["qty"])
        item = by_sku.get(sku)
        if item is None:
            raise OrderError(f"позиция {sku} больше не в прайсе — удалите её из корзины")
        pack = int(packs.get(sku, 1) or 1)
        if qty > settings.max_qty:
            # иначе расчёт падает внутри, и клиент видит 500 вместо объяснения
            raise OrderError(
                f"{item.name}: количество больше допустимого ({settings.max_qty:g} {item.unit})"
            )
        if qty <= 0 or qty % pack:
            raise OrderError(f"{item.name}: заказ кратен {pack} {item.unit}")
        if stock:
            if sku not in stock:
                raise OrderError(f"{item.name}: нет на складе")
            available = _fmt(stock[sku].get("qty"))
            if qty > available:
                raise OrderError(f"{item.name}: на складе только {available:g} {item.unit}")
        rows.append({
            "sku": sku, "name": item.name, "unit": item.unit, "qty": qty,
            "price": _fmt(personal.get(sku, item.price)), "amount": Decimal(0),
            "vat_rate": item.vat_rate,
        })
    if not rows:
        raise OrderError("корзина пуста")

    # Считаем заказ тем же price_quote, что и КП поставщика: иначе кабинет
    # показывал сумму без доставки и начислял НДС повторно при ценах «с НДС».
    lines = [
        RfqLine(
            idx=index, raw_text=f"{row['name']} — {row['qty']} {row['unit']}",
            qty=Decimal(str(row["qty"])), unit=row["unit"],
            matched_sku=row["sku"], match_score=1.0, matched_name=row["name"],
            status=LineStatus.OK,
        )
        for index, row in enumerate(rows, start=1)
    ]
    catalogue = {
        row["sku"]: PriceItem(
            sku=row["sku"], name=row["name"], unit=row["unit"], price=row["price"],
            vat_rate=row.get("vat_rate"),
        )
        for row in rows
    }
    quote = price_quote(lines, catalogue, **calc_settings(supplier, settings).as_kwargs())
    if len(quote.lines) != len(rows):
        raise OrderError("не все позиции корзины удалось рассчитать — обновите корзину")

    priced_rows = [
        {
            "sku": line.sku, "name": line.name, "unit": line.unit, "qty": line.qty,
            "price": line.price, "amount": line.amount,
        }
        for line in quote.lines
    ]
    return priced_rows, quote


def _rfq_from_order(
    user: dict,
    company: dict,
    rows: list[dict],
    order_number: str,
    quote: Quote,
    comment: str = "",
) -> tuple[str, str]:
    """Заказ ЛК → обычная заявка поставщика с готовым расчётом.

    Возвращает (id заявки, id снимка расчёта): снимок закрепляется за заказом,
    чтобы документы клиента не менялись, если поставщик потом правит заявку.
    """
    store = supplier_store()
    rfq_id = uuid.uuid4().hex
    lines = [
        RfqLine(
            idx=index, raw_text=f"{row['name']} — {row['qty']} {row['unit']}",
            qty=Decimal(str(row["qty"])), unit=row["unit"],
            matched_sku=row["sku"], match_score=1.0, matched_name=row["name"],
            status=LineStatus.OK,
        )
        for index, row in enumerate(rows, start=1)
    ]
    raw_text = "\n".join(line.raw_text for line in lines)
    if comment:
        # Комментарий клиента («нужна доставка до 12:00») — часть заказа, а не
        # примечание в кабинете: поставщик должен видеть его в карточке заявки.
        raw_text = f"{raw_text}\n\nКомментарий клиента: {comment}"
    store.save_rfq(
        rfq_id=rfq_id,
        message_id=f"cabinet:{uuid.uuid4().hex}",
        sender=f"{company['name']} <{user['email']}>",
        subject=f"Заказ из ЛК {order_number}",
        received_at=datetime.now(timezone.utc).isoformat(),
        status="draft_ready",
        raw_text=raw_text,
        lines=lines,
    )
    quote_id = uuid.uuid4().hex
    try:
        store.save_quote(quote_id, rfq_id, quote)
        store.log(rfq_id, "cabinet_order", f"client:{user['id']}", order_number)
        # Заказ из ЛК не проходит обычный путь приёма письма, поэтому документы
        # КП собираем здесь: иначе кнопка «Отправить КП» не находит вложений и
        # заявка навсегда остаётся без HTML/DOCX/PDF.
        parsed = ParsedEmail(
            sender=f"{company['name']} <{user['email']}>",
            subject=f"Заказ из ЛК {order_number}",
            message_id=f"cabinet:{rfq_id}",
            received_at=datetime.now(timezone.utc).isoformat(),
            text=raw_text,
        )
        Pipeline(store, settings).render_snapshot(rfq_id, parsed, lines, quote)
    except Exception:
        # Заявка уже вставлена, а расчёта нет: поставщик увидел бы в очереди
        # карточку без сумм. Убираем её, чтобы не оставлять половину заказа.
        store.delete_rfq(rfq_id)
        raise
    return rfq_id, quote_id


@router.post("/orders")
async def create_order(request: Request):
    user = _user(request)
    if user is None:
        return _login_redirect(request)
    company = _company(request, user)
    if company is None or company["status"] != "active":
        return RedirectResponse(f"/cabinet/cart?error={quote('компания заблокирована')}",
                                status_code=status.HTTP_303_SEE_OTHER)
    form = await request.form()
    if not _check_csrf(request, form):
        return PlainTextResponse("csrf failed", status_code=403)
    comment = str(form.get("comment", "")).strip()[:500]
    try:
        rows, order_quote = _validate_order(user, company)
    except OrderError as exc:
        return RedirectResponse(f"/cabinet/cart?error={quote(str(exc))}",
                                status_code=status.HTTP_303_SEE_OTHER)
    except ValidationError as exc:
        # Сумма/ставка/количество — последний рубеж расчёта: клиент должен
        # увидеть причину, а не 500.
        return RedirectResponse(f"/cabinet/cart?error={quote(str(exc)[:300])}",
                                status_code=status.HTTP_303_SEE_OTHER)
    except Exception as exc:  # noqa: BLE001 - прайс/база могут быть недоступны
        log.warning("заказ ЛК: расчёт не удался: %s", exc)
        return RedirectResponse(
            f"/cabinet/cart?error={quote('не удалось рассчитать заказ, попробуйте ещё раз')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    cabinet = cabinet_store()
    # Номер «ЛК-…» выдаётся по максимуму существующих, но два одновременных
    # заказа всё равно могут получить один номер. Тогда INSERT отбивается
    # UNIQUE-индексом: пробуем следующий номер, а не отдаём клиенту 500.
    order: dict = {}
    for _attempt in range(3):
        number = cabinet.next_number()
        try:
            # Заказ создаём первым, а заявку — после: если заявка не создастся,
            # откатываем заказ. Обратный порядок оставлял «сиротскую» заявку
            # в очереди поставщика, о которой клиент ничего не знал.
            order = cabinet.create_order(
                company_id=company["id"], created_by=user["id"], number=number,
                comment=comment, total=str(order_quote.total),
                lines=[
                    {**row, "qty": str(row["qty"]), "price": str(row["price"]), "amount": str(row["amount"])}
                    for row in rows
                ],
            )
            break
        except sqlite3.IntegrityError:
            log.warning("номер заказа %s уже занят — пробую следующий", number)
            continue
        except Exception as exc:  # noqa: BLE001 - база может быть занята
            log.warning("заказ ЛК: запись не удалась: %s", exc)
            return RedirectResponse(
                f"/cabinet/cart?error={quote('не удалось оформить заказ, попробуйте ещё раз')}",
                status_code=status.HTTP_303_SEE_OTHER,
            )
    if not order:
        return RedirectResponse(
            f"/cabinet/cart?error={quote('не удалось оформить заказ, попробуйте ещё раз')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    try:
        rfq_id, quote_id = _rfq_from_order(
            user, company, rows, number, order_quote, comment=comment
        )
    except ValidationError as exc:
        # расчёт — последний рубеж: клиент должен увидеть причину, а не 500
        cabinet.delete_order(order["id"])
        return RedirectResponse(
            f"/cabinet/cart?error={quote(str(exc))}", status_code=status.HTTP_303_SEE_OTHER
        )
    except Exception as exc:  # noqa: BLE001 - база поставщика может быть недоступна
        cabinet.delete_order(order["id"])
        log.warning("заказ ЛК %s: заявка не создана: %s", number, exc)
        return RedirectResponse(
            f"/cabinet/cart?error={quote('не удалось передать заявку поставщику, попробуйте ещё раз')}",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    cabinet.attach_rfq(order["id"], rfq_id=rfq_id, quote_id=quote_id)
    cabinet.clear_cart(user["id"])
    return RedirectResponse(f"/cabinet/orders/{order['id']}?flash={quote('заявка отправлена поставщику')}",
                            status_code=status.HTTP_303_SEE_OTHER)


# ---------- заказы ----------


@router.get("/orders", response_class=HTMLResponse)
def orders(request: Request, page: str = "1", flash: str = ""):
    user = _user(request)
    if user is None:
        return _login_redirect(request)
    company = _company(request, user)
    per_page = 50
    try:
        page_number = max(1, min(int(page or 1), 1000))
    except (TypeError, ValueError):
        page_number = 1
    # +1 строка — чтобы знать, есть ли следующая, без COUNT(*).
    rows = cabinet_store().list_orders(
        company["id"], per_page + 1, offset=(page_number - 1) * per_page
    )
    has_next = len(rows) > per_page
    return _page(
        request, "cabinet/orders.html", user=user, company=company,
        orders=rows[:per_page],
        page_number=page_number,
        has_next=has_next,
        flash=flash[:200],
    )


RFQ_STATUS_LABELS = {
    "received": "получена",
    "parsed": "разобрана",
    "priced": "рассчитана",
    "draft_ready": "КП готово",
    "human_review": "на проверке у поставщика",
    "approved": "КП одобрено",
    "sent": "КП отправлено",
    "rejected": "отклонена поставщиком",
}

# Допустимые переходы статуса заказа. «Отгружен» и «отменён» — терминальные:
# вернуть отгруженный заказ в «ожидает» нельзя, иначе документы (счёт, УПД)
# и история начинают противоречить друг другу. Пока статус приходил из 1С
# без проверки, отменённый заказ можно было «отгрузить» задним числом.
ORDER_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"processing", "shipped", "cancelled"}),
    "processing": frozenset({"shipped", "cancelled"}),
    "shipped": frozenset(),
    "cancelled": frozenset(),
}


def order_transition_error(current: str, new: str) -> str:
    """Пустая строка — переход допустим; иначе текст для человека."""
    allowed = ORDER_TRANSITIONS.get(current)
    if allowed is None:
        return f"неизвестный текущий статус заказа: {current}"
    if new not in allowed:
        return (
            f"нельзя перевести заказ из «{ORDER_STATUS_LABELS.get(current, current)}» "
            f"в «{ORDER_STATUS_LABELS.get(new, new)}»"
        )
    return ""


def _send_order_status_email(cabinet: CabinetStore, order: dict, new_status: str, *, store) -> int:
    """Письмо клиенту о смене статуса. Сбой не ломает смену статуса."""
    mailer = Mailer(settings)
    if not (settings.cabinet_notify_email and mailer.enabled and mailer.host):
        return 0
    recipients = [user["email"] for user in cabinet.list_users(order["company_id"])]
    if not recipients:
        return 0
    label = ORDER_STATUS_LABELS.get(new_status, new_status)
    link = f"{settings.public_base_url.rstrip('/')}/cabinet/orders/{order['id']}"
    message = (
        f"Здравствуйте!\n\n"
        f"Статус вашего заказа {order['number']} изменился: {label}.\n"
        f"Открыть заказ: {link}\n\n"
        f"— {_seller(store).get('company_name')}"
    )
    sent = 0
    for address in recipients:
        from email.message import EmailMessage

        mail = EmailMessage()
        mail["From"] = mailer.from_addr or settings.smtp_user or "no-reply@localhost"
        mail["To"] = address
        mail["Subject"] = f"Заказ {order['number']}: {label}"
        mail.set_content(message)
        try:
            mailer.send(mail, to=address)
            sent += 1
        except MailError as exc:
            log.warning("письмо о статусе заказа %s не ушло на %s: %s", order["number"], address, exc)
    if sent:
        store.log_event("client_order_notified", "1c", f"{order['number']}: писем {sent}")
    return sent


@router.get("/orders/{order_id}", response_class=HTMLResponse)
def order_page(request: Request, order_id: str, flash: str = ""):
    user = _user(request)
    if user is None:
        return _login_redirect(request)
    company = _company(request, user)
    if not ORDER_ID_RE.fullmatch(order_id or ""):
        return _page(request, "cabinet/orders.html", code=404, user=user, company=company,
                     orders=cabinet_store().list_orders(company["id"]), error="заказ не найден", flash="")
    order = cabinet_store().order(order_id)
    if order is None or order["company_id"] != company["id"]:
        return _page(request, "cabinet/orders.html", code=404, user=user, company=company,
                     orders=cabinet_store().list_orders(company["id"]), error="заказ не найден",
                     flash="")
    # Старые заказы хранят строки без единицы измерения (колонка появилась
    # позже). Подставляем её из прайса, чтобы карточка и документы не теряли «м»/«шт».
    units = {item.sku: item.unit for item in supplier_store().price_items()}
    for line in order["lines"]:
        if not line.get("unit"):
            line["unit"] = units.get(line.get("sku", ""), "")
    # Статус заказа в ЛК и статус заявки у поставщика живут отдельно: клиенту
    # важно видеть оба, иначе «Ожидает» висит даже после отправки КП.
    rfq = None
    quote = None
    if order.get("rfq_id"):
        rfq = supplier_store().get_rfq(order["rfq_id"])
        quote = supplier_store().get_quote_by_id(order.get("quote_id") or "")
        if quote is None:
            quote = supplier_store().get_quote(order["rfq_id"])
    rfq_status = (rfq or {}).get("status", "")
    # «Итого» включает доставку и НДС: показываем их отдельными строками,
    # иначе таблица позиций не складывается в итог и выглядит как переплата.
    totals = {
        "vat": _fmt((quote or {}).get("vat")),
        "delivery": _fmt((quote or {}).get("delivery")),
        "include_vat": bool(int((quote or {}).get("prices_include_vat") or 0)),
    }
    return _page(request, "cabinet/order.html", user=user, company=company,
                 order=order, flash=flash[:200], seller=_seller(),
                 totals=totals,
                 rfq_status=rfq_status,
                 rfq_status_label=RFQ_STATUS_LABELS.get(rfq_status, ""))


DOC_TITLES = {
    "invoice": "Счёт на оплату",
    "kp": "Коммерческое предложение",
    "upd": "Универсальный передаточный документ",
}


def _doc_pdf_path(html_path: Path, digest: str) -> Path:
    """Имя PDF зависит от содержимого документа, а не от времени файла."""
    return html_path.with_name(f"{html_path.stem}-{digest}.pdf")


@router.get("/orders/{order_id}/doc/{kind}")
def order_doc(request: Request, order_id: str, kind: str):
    user = _user(request)
    if user is None:
        return _login_redirect(request)
    company = _company(request, user)
    if not ORDER_ID_RE.fullmatch(order_id or ""):
        return PlainTextResponse("заказ не найден", status_code=404)
    order = cabinet_store().order(order_id)
    if order is None or order["company_id"] != company["id"]:
        return PlainTextResponse("заказ не найден", status_code=404)
    if kind not in DOC_TITLES:
        # Опечатка в адресе не должна молча выдавать счёт вместо УПД.
        return PlainTextResponse("документ не найден", status_code=404)
    # Счёт и УПД — финансовые документы: закупщик (client_manager) работает
    # с каталогом и заказами, но не с деньгами компании. Раньше он открывал
    # счёт по прямой ссылке, хотя акт сверки ему уже был закрыт.
    if kind in ("invoice", "upd") and user["role"] != "client_admin":
        return PlainTextResponse(
            "счёт и УПД доступны администратору компании", status_code=403
        )
    seller = _seller()
    supplier = supplier_store()
    units = {item.sku: item.unit for item in supplier.price_items()}
    # Снимок расчёта, закреплённый за заказом. У заказов, созданных до появления
    # поля, берём последний — иначе документ остался бы без итогов вовсе.
    quote = supplier.get_quote_by_id(order.get("quote_id") or "")
    if quote is None and order.get("rfq_id"):
        quote = supplier.get_quote(order["rfq_id"])
    rate = calc_settings(supplier, settings).vat_rate
    lines = order["lines"]
    breakdown: list[tuple[Decimal, Decimal, Decimal]] = []
    if quote:
        # Документ берёт итоги и построчный НДС из снимка КП. Строки заказа —
        # снимок на момент заказа, поэтому сумма строк, НДС и «Итого» сходятся
        # до копейки и не меняются после правок заявки поставщиком.
        rate = _fmt(quote.get("vat_rate") or rate)
        inclusive = bool(int(quote.get("prices_include_vat") or 0))
        delivery = _fmt(quote.get("delivery"))
        delivery_vat = _fmt(quote.get("delivery_vat"))
        snapshot = {line["sku"]: line for line in quote.get("lines", [])}
        built: list[dict] = []
        for line in order["lines"]:
            snap = snapshot.get(line["sku"])
            net = vat = Decimal("0")
            net_price = _fmt(line.get("price"))
            # Ставка именно этой строки: в одном счёте могут быть 22% и 10%.
            # Делить цену на ставку клиента нельзя — строка с 10% получит
            # заниженную цену без НДС (документ перестанет сходиться).
            line_rate = (
                _fmt(snap.get("vat_rate"))
                if snap is not None and snap.get("vat_rate") not in (None, "")
                else rate
            )
            if snap is not None:
                amount = _fmt(snap.get("amount"))
                net = _fmt(snap.get("net"))
                vat = _fmt(snap.get("vat"))
                if net == 0 and amount != 0 and not (line_rate == 0 and vat == 0):
                    # снимок старого формата: построчного НДС в нём нет
                    if inclusive and line_rate:
                        net = (amount / (Decimal("1") + line_rate)).quantize(
                            Decimal("0.01"), rounding=ROUND_HALF_UP
                        )
                        vat = amount - net
                    else:
                        net = amount
                        vat = (net * line_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                net_price = _fmt(snap.get("price"))
                if inclusive and line_rate:
                    net_price = (net_price / (Decimal("1") + line_rate)).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
            else:
                # заказ без снимка расчёта (старые данные)
                amount = _fmt(line.get("amount"))
                if inclusive and rate:
                    net = (amount / (Decimal("1") + rate)).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                    vat = amount - net
                    net_price = (net_price / (Decimal("1") + rate)).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                else:
                    net = amount
                    vat = (net * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            built.append({
                **line,
                "unit": line.get("unit") or (snap or {}).get("unit") or units.get(line.get("sku", ""), ""),
                "price": net_price,
                "amount": net,
                "net": net,
                "vat": vat,
                "gross": net + vat,
                "vat_rate": line_rate,
            })
        lines = built
        if delivery:
            if inclusive and rate:
                delivery_net = delivery - delivery_vat
            else:
                delivery_net = delivery
            lines.append({
                "sku": "", "name": "Доставка", "unit": "", "qty": 1,
                "price": delivery_net, "amount": delivery_net,
                "net": delivery_net, "vat": delivery_vat,
                "gross": delivery_net + delivery_vat, "vat_rate": rate,
            })
        net_total = _fmt(quote.get("subtotal")) + (delivery - delivery_vat if inclusive else delivery)
        vat_total = _fmt(quote.get("vat"))
        total = _fmt(quote.get("total"))
        buckets: dict[Decimal, list[Decimal]] = {}
        for line in lines:
            line_rate = _fmt(line.get("vat_rate")) if line.get("vat_rate") not in (None, "") else rate
            bucket = buckets.setdefault(line_rate, [Decimal("0"), Decimal("0")])
            bucket[0] += _fmt(line.get("net"))
            bucket[1] += _fmt(line.get("vat"))
        breakdown = [
            (line_rate, values[0], values[1])
            for line_rate, values in sorted(buckets.items(), key=lambda pair: pair[0], reverse=True)
            if values[1]
        ]
    else:
        # Заказ без снимка КП (старые данные или заказ, созданный напрямую).
        # Строкам нужны те же поля, что и в снимке: без vat_rate/net шаблон
        # падал с UndefinedError и счёт/УПД отдавали 500.
        lines = []
        for line in order["lines"]:
            amount = _fmt(line.get("amount"))
            net = amount
            vat = (net * rate).quantize(Decimal("0.01")) if rate else Decimal("0")
            lines.append({
                **line,
                "unit": line.get("unit") or units.get(line.get("sku", ""), ""),
                "net": net,
                "vat": vat,
                "gross": net + vat,
                "vat_rate": rate,
            })
        net_total = sum((_fmt(line["amount"]) for line in order["lines"]), Decimal(0))
        total = _fmt(order["total"])
        vat_total = total - net_total
    order = {**order, "lines": lines}
    issued_local = date_local(order.get("created_at"))
    try:
        issued_date = datetime.strptime(issued_local, "%d.%m.%Y").date()
    except ValueError:
        issued_date = local_today()
    valid_until = (issued_date + timedelta(days=settings.quote_valid_days)).strftime("%d.%m.%Y")
    body = render_template(
        "cabinet/doc.html",
        order=order,
        company=company,
        seller=seller,
        title=DOC_TITLES[kind],
        kind=kind,
        net_total=net_total,
        vat_total=vat_total,
        total=total,
        vat_rate=rate,
        breakdown=breakdown,
        valid_until=valid_until,
    )
    html_path = tenant_out_dir(settings, supplier_store().db_path) / f"cabinet-{order_id}-{kind}.html"
    html_path.parent.mkdir(parents=True, exist_ok=True)
    # Кэш PDF — по содержимому документа. Раньше свежесть определялась временем
    # файла и `order.updated_at`: правка реквизитов поставщика (название, ИНН,
    # расчётный счёт) или покупателя не меняла заказ, и клиент получал счёт,
    # УПД и КП со старыми реквизитами. Печать headless-браузером — процесс на
    # десятки мегабайт, поэтому готовый файл всё равно переиспользуется, но
    # только для ровно того же содержимого.
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:12]
    html_path.write_text(body, encoding="utf-8")
    pdf_path = _doc_pdf_path(html_path, digest)
    if pdf_path.exists() and pdf_path.stat().st_size > 1024:
        return Response(content=pdf_path.read_bytes(), media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{kind}-{order_id[:8]}.pdf"'})
    ok, _reason = html_to_pdf(html_path, pdf_path) if settings.pdf_enabled else (False, "off")
    if ok and pdf_path.exists():
        for stale in html_path.parent.glob(f"{html_path.stem}-*.pdf"):
            if stale != pdf_path:
                # Прошлые версии этого документа больше не нужны: их место на диске.
                stale.unlink(missing_ok=True)
        return Response(content=pdf_path.read_bytes(), media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="{kind}-{order_id[:8]}.pdf"'})
    return HTMLResponse(body, headers={"Content-Disposition": f'inline; filename="{kind}-{order_id[:8]}.html"'})


@router.get("/documents/act")
def reconciliation_act(request: Request, start: str = "", end: str = ""):
    """Акт сверки за период — для client_admin."""
    user = _user(request)
    if user is None:
        return _login_redirect(request)
    company = _company(request, user)
    if user["role"] != "client_admin":
        return PlainTextResponse("акт сверки доступен администратору компании", status_code=403)
    today = local_today()

    def parse_period(value: str, fallback: date) -> date:
        text = (value or "").strip()[:10]
        if not text:
            return fallback
        try:
            return date.fromisoformat(text)
        except ValueError:
            return fallback

    period_start_date = parse_period(start, date(today.year, 1, 1))
    period_end_date = parse_period(end, today)
    note = ""
    if period_start_date > period_end_date:
        period_start_date, period_end_date = period_end_date, period_start_date
        note = "даты переставлены: начало периода было позже конца"
    period_start = period_start_date.isoformat()
    period_end = period_end_date.isoformat()
    all_orders = cabinet_store().orders_between(company["id"], period_start, period_end)
    # Акт сверки — про отгруженные товары: заказы «в обработке» и отменённые
    # в оборот не входят. Иначе покупатель сверяет ещё не отгруженное.
    cancelled = [order for order in all_orders if order["status"] == "cancelled"]
    not_shipped = [
        order for order in all_orders if order["status"] not in ("shipped", "cancelled")
    ]
    orders = [order for order in all_orders if order["status"] == "shipped"]
    turnover = sum((_fmt(order["total"]) for order in orders), Decimal(0))
    body = render_template(
        "cabinet/act.html",
        company=company,
        orders=orders,
        seller=_seller(),
        total=turnover,
        turnover=turnover,
        period_start=period_start,
        period_end=period_end,
        note=note,
        excluded=len(cancelled),
        not_shipped=len(not_shipped),
        balance=_fmt(company.get("balance")),
        debt=_fmt(company.get("debt")),
        credit_limit=_fmt(company.get("credit_limit")),
    )
    return HTMLResponse(body, headers={"Content-Disposition": 'inline; filename="act.html"'})


@router.post("/orders/{order_id}/repeat")
async def repeat_order(request: Request, order_id: str):
    """Повторить заказ: позиции возвращаются в корзину."""
    user = _user(request)
    if user is None:
        return _login_redirect(request)
    form = await request.form()
    if not _check_csrf(request, form):
        return PlainTextResponse("csrf failed", status_code=403)
    company = _company(request, user)
    if not ORDER_ID_RE.fullmatch(order_id or ""):
        return RedirectResponse("/cabinet/orders", status_code=status.HTTP_303_SEE_OTHER)
    order = cabinet_store().order(order_id)
    if order is None or order["company_id"] != company["id"]:
        return RedirectResponse("/cabinet/orders", status_code=status.HTTP_303_SEE_OTHER)
    cabinet = cabinet_store()
    packs = cabinet.pack_map()
    price_skus = {item.sku for item in supplier_store().price_items()}
    added = 0
    missing = 0
    for line in order["lines"]:
        if line["sku"] not in price_skus:
            # Позицию убрали из прайса: молча «потерять» её нельзя — клиент
            # прочитает «позиции в корзине» и не поймёт, почему их меньше.
            missing += 1
            continue
        step = max(1, int(packs.get(line["sku"], 1) or 1))
        qty = int(line["qty"])
        qty = max(step, ((qty + step - 1) // step) * step)
        cabinet.set_cart_qty(user["id"], line["sku"], cabinet.cart_qty(user["id"], line["sku"]) + qty)
        added += 1
    message = f"позиции последнего заказа в корзине: {added}"
    if missing:
        message += f"; {missing} больше нет в прайсе — уточните у поставщика"
    return RedirectResponse(
        f"/cabinet/cart?flash={quote(message)}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


# ---------- API для 1С: остатки, цены, заказы, статусы, финансы ----------


def _api_allowed(request: Request) -> bool:
    """Ключ владельца или ключ конкретного клиента (вместе с X-Tenant).

    Если запрос адресован клиенту (X-Tenant), принимается только ключ этого
    клиента. Общий ключ владельца сюда не подставляется: иначе его утечка
    открывала бы заказы и финансы всех клиентов, а не одну базу.
    """
    key = request.headers.get("X-API-Key", "")
    if not key:
        return False
    code = (request.headers.get("X-Tenant") or "").strip()
    if code:
        tenant = _resolve_tenant(code)
        return bool(tenant and get_registry(settings).verify_key(tenant["id"], key))
    return constant_time_equal(key, settings.api_key)


def _api_tenant_path(request: Request) -> Path | None:
    """База из заголовка `X-Tenant`; без заголовка — текущая/основная."""
    code = (request.headers.get("X-Tenant") or "").strip()
    if not code:
        return current_client_db(settings.db_path)
    tenant = _resolve_tenant(code)
    return Path(tenant["db_path"]) if tenant else None


def _api_error(status_code: int, message: str) -> JSONResponse:
    """Ошибка API — JSON, как и успешный ответ.

    Раньше 401 и 404 отдавались голым текстом («unauthorized», «tenant not
    found»): интеграция, разбирающая ответ как JSON, падала на разборе ошибки
    вместо того, чтобы прочитать причину.
    """
    return JSONResponse({"ok": False, "error": message}, status_code=status_code)


def _api_int(value: str, default: int, low: int, high: int) -> int:
    """Целое из адреса в диапазоне; мусор — значения по умолчанию, без 500."""
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(low, min(number, high))


@router.get("/api/1c/stock")
def api_stock(request: Request):
    if not _api_allowed(request):
        return _api_error(401, "нужен ключ API")
    path = _api_tenant_path(request)
    if path is None:
        return _api_error(404, "клиент не найден")
    stock = Store(path).stock_map()
    return JSONResponse([{"sku": sku, **row} for sku, row in stock.items()])


@router.get("/api/1c/prices")
def api_prices(request: Request):
    if not _api_allowed(request):
        return _api_error(401, "нужен ключ API")
    path = _api_tenant_path(request)
    if path is None:
        return _api_error(404, "клиент не найден")
    items = Store(path).price_items()
    return JSONResponse([{"sku": i.sku, "name": i.name, "unit": i.unit, "price": str(i.price)} for i in items])


@router.get("/api/1c/orders")
def api_orders(request: Request, limit: str = "", offset: str = ""):
    """Заказы страницами: без страниц 1С видела только 200 последних.

    Ответ остаётся массивом (так его читает 1С), а сколько всего заказов и есть
    ли следующая страница — в заголовках `X-Total-Count` и `X-Has-More`.
    По умолчанию — те же 200, что и раньше, но теперь обрезка видна.
    """
    if not _api_allowed(request):
        return _api_error(401, "нужен ключ API")
    path = _api_tenant_path(request)
    if path is None:
        return _api_error(404, "клиент не найден")
    cabinet = CabinetStore(path)
    cabinet.init_schema()
    size = _api_int(limit, 200, 1, 500)
    start = _api_int(offset, 0, 0, 1_000_000)
    orders = cabinet.all_orders(limit=size, offset=start)
    total = cabinet.orders_count()
    return JSONResponse(
        [
            {"id": order["id"], "number": order["number"], "company": order["company_name"],
             "status": order["status"], "total": order["total"], "created_at": order["created_at"]}
            for order in orders
        ],
        headers={
            "X-Total-Count": str(total),
            "X-Limit": str(size),
            "X-Offset": str(start),
            "X-Has-More": "true" if start + len(orders) < total else "false",
        },
    )


@router.post("/api/1c/orders/{order_id}/status")
async def api_order_status(request: Request, order_id: str):
    if not _api_allowed(request):
        return _api_error(401, "нужен ключ API")
    new_status = ""
    if "application/json" in request.headers.get("content-type", ""):
        try:
            payload = await request.json()
            new_status = str(payload.get("status", ""))
        except Exception:  # noqa: BLE001
            new_status = ""
    else:
        form = await request.form()
        new_status = str(form.get("status", "")) if form else ""
    if new_status not in ORDER_STATUSES:
        return JSONResponse({"ok": False, "error": "неизвестный статус"}, status_code=422)
    path = _api_tenant_path(request)
    if path is None:
        return _api_error(404, "клиент не найден")
    cabinet = CabinetStore(path)
    cabinet.init_schema()
    order = cabinet.order(order_id)
    if order is None:
        return JSONResponse({"ok": False, "error": "заказ не найден"}, status_code=404)
    if order["status"] == new_status:
        # Повторная выгрузка того же статуса из 1С — не конфликт: интеграция
        # должна уметь повторить запрос, не получая 409 и не плодя события.
        return JSONResponse({"ok": True, "status": new_status, "notified": 0, "unchanged": True})
    error = order_transition_error(order["status"], new_status)
    if error:
        return JSONResponse({"ok": False, "error": error}, status_code=409)
    cabinet.update_status(order_id, new_status)
    cabinet.log_order_event(order_id, order["company_id"], new_status)
    # Клиент должен узнать об отгрузке так же, как при смене статуса в админке.
    sent = 0
    try:
        sent = await run_in_threadpool(
            _send_order_status_email, cabinet, order, new_status, store=Store(path)
        )
    except Exception as exc:  # noqa: BLE001 - уведомление не должно ломать статус
        log.warning("уведомление о статусе заказа %s не отправлено: %s", order_id, exc)
    return JSONResponse({"ok": True, "status": new_status, "notified": sent})


@router.post("/api/1c/settlements")
async def api_settlements(request: Request):
    if not _api_allowed(request):
        return _api_error(401, "нужен ключ API")
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "нужен JSON"}, status_code=422)
    company_id = str(payload.get("company_id", ""))[:64]
    if not company_id:
        return JSONResponse({"ok": False, "error": "нужен company_id"}, status_code=422)
    path = _api_tenant_path(request)
    if path is None:
        return _api_error(404, "клиент не найден")
    store = CabinetStore(path)
    store.init_schema()
    if store.company(company_id) is None:
        return JSONResponse({"ok": False, "error": "компания не найдена"}, status_code=404)

    # Финансы из 1С — деньги: «много», NaN и бесконечность не должны тихо
    # превращаться в 0 (раньше _number() делал именно это).
    values: dict[str, str] = {}
    for key in ("balance", "credit_limit", "debt"):
        if key not in payload or payload[key] is None:
            continue
        try:
            values[key] = str(money(payload[key]))
        except ValidationError:
            return JSONResponse(
                {"ok": False, "error": f"{key}: нужно число"}, status_code=422
            )
    status = payload.get("status")
    if status is not None and status not in ("active", "blocked"):
        return JSONResponse(
            {"ok": False, "error": "status: active или blocked"}, status_code=422
        )
    store.update_finance(company_id, status=status, **values)
    return JSONResponse({"ok": True, **values})
