"""CLI: наполнить демо-данными, прогнать сквозной сценарий, поднять сервер."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid
from pathlib import Path

from .config import settings
from .domain import RfqStatus, price_quote, status_for
from .logs import mask
from .mailbox import ImapConfig, ImapMailbox, MailError
from .mailparse import parse_eml
from .matching import match_lines
from .oauth import OAuthError, TokenStore, ensure_access_token, run_local_flow
from .pipeline import NotAnRfq, Pipeline
from .pricelist import default_price_items, write_csv, write_xlsx
from .store import Store
from .secrets_box import SecretError

SAMPLES: tuple[dict, str] = (
    (
        {
            "name": "01_clean.eml",
            "sender": "Снабжение ООО «СтройМонтаж» <zakaz@stroymontazh.example>",
            "subject": "Заявка на материалы для отделки",
            "body": """Добрый день!

Прошу рассчитать стоимость следующих материалов:

1. Уголок 50х50 — 200 шт
2. Кабель ВВГ 3х2.5 — 150 м
3. Труба ППР 25 — 60 м
4. Саморез по дереву 4.2х75 — 10 уп
5. Цемент М500 — 40 мешков
6. Грунтовка глубокого проникновения — 5 канистр

Доставка нужна на объект: г. Москва, ул. Строителей, 15.
Оплата по счёту, отсрочка 5 дней.
""",
        }
    ),
    (
        {
            "name": "02_messy.eml",
            "sender": "Ирина <irina.p@remont-plus.example>",
            "subject": "нужен расчёт срочно",
            "body": """Здравствуйте, нужен расчёт.

- кабель ВВГнг 3х1.5 – 300 м;
- автомат 16А – 4 шт;
- подрозетник 68 мм – 20 шт;
- гофра 20 – 100 м;
- стяжка нейлоновая 200х4.8 – 3 уп

Подрозетник нужен срочно, остальное до конца недели.
Прошу выставить счёт.
""",
        }
    ),
    (
        {
            "name": "03_oneline.eml",
            "sender": "Виктор <v.kuznetsov@master76.example>",
            "subject": "Материалы на объект",
            "body": """Добрый день. Нужно 5 листов гипсокартона 12.5, 10 шт профиль ПН-27/28, 2 мешка штукатурки гипсовой, 10 уп саморез по металлу 3.5х25, 1 шт унитаз-компакт. Срок — до пятницы.
""",
        }
    ),
)


def _build_eml(sample: dict, index: int) -> bytes:
    msg = EmailMessage()
    msg["From"] = sample["sender"]
    msg["To"] = settings.company_email
    msg["Subject"] = sample["subject"]
    sent = datetime(2026, 11, 20, 9, 30, tzinfo=timezone.utc) + timedelta(hours=index * 7)
    msg["Date"] = format_datetime(sent)
    msg["Message-ID"] = make_msgid(domain="example.com")
    msg.set_content(sample["body"], charset="utf-8")
    return msg.as_bytes()


def cmd_seed(args: argparse.Namespace) -> int:
    settings.ensure_dirs()
    items = default_price_items()
    xlsx = write_xlsx(settings.data_dir / "price_list.xlsx", items)
    csv_path = write_csv(settings.data_dir / "price_list.csv", items)
    print(f"прайс: {xlsx} ({len(items)} позиций)")
    print(f"прайс: {csv_path}")

    for index, sample in enumerate(SAMPLES, start=1):
        path = settings.samples_dir / sample["name"]
        path.write_bytes(_build_eml(sample, index))
        print(f"письмо: {path}")
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    settings.ensure_dirs()
    db_path = settings.db_path
    if args.fresh and db_path.exists():
        db_path.unlink()
        for old in settings.out_dir.glob("*.*"):
            old.unlink()

    if not (settings.samples_dir / SAMPLES[0]["name"]).exists():
        cmd_seed(args)

    store = Store(db_path)
    pipeline = Pipeline(store, settings)
    count = pipeline.ensure_price_list()
    print(f"прайс: {count} позиций\n")

    rows = []
    for sample in SAMPLES:
        raw = (settings.samples_dir / sample["name"]).read_bytes()
        result = pipeline.process_eml_bytes(raw, actor="cli")
        rows.append(result)
        print(f"--- {sample['name']}")
        print(f"    заявка {result.rfq_id[:8]} · статус {result.status} · "
              f"строк {result.lines} · в расчёте {result.matched} · итого {result.total} ₽")
        for item in result.excluded:
            print(f"    ! не в расчёте: {item}")
        print(f"    КП: {result.html_path}")
        if result.docx_path:
            print(f"    DOCX: {result.docx_path}")
        if result.pdf_path:
            print(f"    PDF: {result.pdf_path}")
        elif result.pdf_error:
            print(f"    PDF: недоступен ({result.pdf_error})")
        print()

    if rows:
        pipeline.approve(rows[0].rfq_id, actor="cli", comment="демо: одобрено автоматически для примера")
        print(f"пример одобрения: outbox -> {settings.out_dir / 'sent'}")
    print(f"\nитого заявок в базе: {store.stats()}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    print(f"UI:  http://127.0.0.1:{args.port}/ui   (пароль из KPBOT_UI_PASSWORD)")
    print(f"API: http://127.0.0.1:{args.port}/api/docs   (ключ из KPBOT_API_KEY)")
    uvicorn.run("kpbot.web:app", host=args.host, port=args.port, log_level="info")
    return 0


def cmd_price(args: argparse.Namespace) -> int:
    store = Store(settings.db_path)
    path = Path(args.path) if args.path else settings.data_dir / "price_list.xlsx"
    if not path.exists():
        path = settings.data_dir / "price_list.csv"
    count = Pipeline(store, settings).reload_price_list(path)
    print(f"загружено {count} позиций из {path}")
    return 0


def _tenant_token_path(db_path: Path) -> Path:
    """Токен клиента лежит рядом с его базой: data/tenants/<id>.oauth.json."""
    return db_path.with_suffix(".oauth.json")


def _mailbox(overrides: dict[str, str] | None = None, token_path: Path | None = None) -> ImapMailbox:
    """Ящик клиента: его настройки из базы приоритетнее общих из .env.

    Пароль расшифровывается ключом из `.env`; если пароля нет — пробуем OAuth
    (у клиента может быть свой OAuth-клиент и свой файл токена).
    """
    from .secrets_box import decrypt

    mail = overrides or {}
    password = settings.imap_password
    if mail.get("mail_imap_password"):
        password = decrypt(mail["mail_imap_password"], settings.secrets_key)

    client_id = mail.get("oauth_client_id") or settings.oauth_client_id
    client_secret = mail.get("oauth_client_secret") or settings.oauth_client_secret
    if client_secret:
        client_secret = decrypt(client_secret, settings.secrets_key)

    access_token = ""
    if not password and client_id and client_secret:
        try:
            access_token = ensure_access_token(
                TokenStore(token_path or settings.oauth_token_path),
                client_id,
                client_secret,
            )
        except OAuthError as exc:
            print(f"OAuth: {exc}")

    return ImapMailbox(
        ImapConfig(
            host=mail.get("mail_imap_host") or settings.imap_host,
            port=int(mail.get("mail_imap_port") or settings.imap_port),
            user=mail.get("mail_imap_user") or settings.imap_user,
            password=password,
            access_token=access_token,
            folder=mail.get("mail_imap_folder") or settings.imap_folder,
        )
    )


def cmd_oauth_login(args: argparse.Namespace) -> int:
    """Получает refresh-токен: общий или отдельный для клиента (--tenant)."""
    from .secrets_box import decrypt
    from .tenancy import TenantRegistry

    tenant_id = getattr(args, "tenant", "") or ""
    client_id = settings.oauth_client_id
    client_secret = settings.oauth_client_secret
    token_path = settings.oauth_token_path
    label = "основная база"

    if tenant_id:
        registry = TenantRegistry(settings.tenants_db_path, settings.db_path)
        tenant = registry.get(tenant_id)
        if tenant is None:
            print(f"клиент {tenant_id} не найден в реестре")
            return 2
        db_path = Path(tenant["db_path"])
        prefs = Store(db_path).get_settings()
        client_id = prefs.get("oauth_client_id") or client_id
        if prefs.get("oauth_client_secret"):
            client_secret = decrypt(prefs["oauth_client_secret"], settings.secrets_key)
        token_path = _tenant_token_path(db_path)
        label = f"{tenant['name']} ({tenant['id']})"

    if not client_id or not client_secret:
        print("нужен OAuth-клиент: создайте «Desktop app» в Google Cloud, включите Gmail API")
        print("и заполните KPBOT_OAUTH_CLIENT_ID / KPBOT_OAUTH_CLIENT_SECRET в .env")
        print("или передайте клиенту через mail-setup --oauth-client-id/--oauth-client-secret")
        return 2
    try:
        token = run_local_flow(
            client_id,
            client_secret,
            TokenStore(token_path),
            port=args.port,
            open_browser=not args.no_browser,
        )
    except OAuthError as exc:
        print(f"не вышло: {exc}")
        return 2
    scope = "получен" if token.refresh_token else "НЕ получен"
    print(f"refresh-токен {scope} и сохранён в {token_path} ({label})")
    return 0

def cmd_mail_status(args: argparse.Namespace) -> int:
    """Диагностика без сети: что настроено, чего не хватает, что делать дальше."""
    print(f"почтовый ящик: {settings.imap_user or '— не задан KPBOT_IMAP_USER'}")
    print(f"сервер:        {settings.imap_host}:{settings.imap_port} / {settings.imap_folder}")

    client_ok = bool(settings.oauth_client_id and settings.oauth_client_secret)
    id_hint = ""
    if settings.oauth_client_id:
        id_hint = " (похоже на верный)" if settings.oauth_client_id.endswith(".apps.googleusercontent.com") else \
                  " (не похоже: ожидается вид 1234-abc.apps.googleusercontent.com)"
    print(f"OAuth-клиент:  {'задан' if client_ok else 'НЕ задан'}{id_hint}")

    store = TokenStore(settings.oauth_token_path)
    token = store.load()
    if token.refresh_token:
        state = "просрочен, обновится сам" if token.expired else "активен"
        print(f"токен:         есть ({state}) — {settings.oauth_token_path}")
    else:
        print(f"токен:         нет — нужен `python -m kpbot.cli oauth-login`")

    print(f"пароль прил.:  {'задан' if settings.imap_password else 'нет'}")
    llm_state = "включена" if settings.llm_enabled else "выключена"
    print(f"LLM:           {llm_state} · модель {settings.llm_model or '—'} · ключ {mask(settings.llm_api_key)}")
    print(f"PDF:           {'включён' if settings.pdf_enabled else 'выключен'}")
    print(f"БД:            {settings.db_path} ({'есть' if settings.db_path.exists() else 'будет создана'})")

    if not client_ok and not settings.imap_password:
        print("\nДальше: создайте OAuth-клиент (Desktop app) в Google Cloud и заполните .env,")
        print("затем `python -m kpbot.cli oauth-login`. Подробности — README, раздел «Почта».")
        return 2
    if client_ok and not token.refresh_token:
        print("\nДальше: `python -m kpbot.cli oauth-login`")
        return 1
    print("\nВсё настроено: `python -m kpbot.cli mail-check`")
    return 0


def cmd_mail_setup(args: argparse.Namespace) -> int:
    """Сохраняет ящик в базе клиента: ключи mail_imap_* читает poll --all-tenants."""
    import getpass

    from .tenancy import TenantRegistry

    if args.tenant:
        registry = TenantRegistry(settings.tenants_db_path, settings.db_path)
        tenant = registry.get(args.tenant)
        if tenant is None:
            print(f"клиент {args.tenant} не найден в реестре")
            return 2
        db_path = Path(tenant["db_path"])
        label = f"{tenant['name']} ({tenant['id']})"
    else:
        db_path = settings.db_path
        label = "основная база"

    password = args.password or getpass.getpass(f"пароль приложения для {args.user}: ")
    from .secrets_box import encrypt

    values = {
        "mail_imap_host": args.host,
        "mail_imap_port": str(args.port),
        "mail_imap_user": args.user,
        "mail_imap_folder": args.folder,
    }
    if password:
        values["mail_imap_password"] = encrypt(password, settings.secrets_key)
    if args.oauth_client_id:
        values["oauth_client_id"] = args.oauth_client_id
    if args.oauth_client_secret:
        values["oauth_client_secret"] = encrypt(args.oauth_client_secret, settings.secrets_key)

    store = Store(db_path)
    store.set_settings(values)
    store.log_event("mail_setup", "cli", f"{args.user} @ {args.host}:{args.port}")

    print(f"ящик сохранён: {label} · {args.user} @ {args.host}:{args.port} / {args.folder}")
    print("пароль зашифрован ключом из .env; без KPBOT_SECRET_KEY/SESSION_SECRET он не читается")

    try:
        info = _mailbox(store.get_settings()).check()
    except MailError as exc:
        print(f"проверка не прошла: {exc}")
        return 1
    print(f"связь есть ({info['auth']}): писем {info['total']}, непрочитанных {info['unseen']}")
    return 0


def cmd_mail_check(args: argparse.Namespace) -> int:
    try:
        mailbox = _mailbox()
        info = mailbox.check()
    except MailError as exc:
        print(f"почта недоступна: {exc}")
        return 2
    print(f"подключение ок ({info['auth']}): {settings.imap_user} / {info['folder']} — "
          f"писем {info['total']}, непрочитанных {info['unseen']}")
    return 0


def cmd_poll(args: argparse.Namespace) -> int:
    """Опрашивает почту: одна база или все клиенты (--all-tenants)."""
    if getattr(args, "all_tenants", False):
        return _poll_all_tenants(args)
    store = Store(settings.db_path)
    pipeline = Pipeline(store, settings)
    pipeline.ensure_price_list()
    try:
        mailbox = _mailbox()
    except MailError as exc:
        print(f"почта недоступна: {exc}")
        return 2
    return _poll_mailbox(pipeline, mailbox, args)


def _poll_all_tenants(args: argparse.Namespace) -> int:
    """Свой ящик у каждого клиента: настройки лежат в его базе (mail_imap_*)."""
    status = 0
    polled = 0
    for tenant_id, name, store in tenant_stores():
        overrides = store.get_settings()
        if not (overrides.get("mail_imap_user") or settings.imap_user):
            print(f"{name} ({tenant_id}): почта не настроена — пропуск")
            continue
        token_path = (
            settings.oauth_token_path
            if tenant_id == "default"
            else _tenant_token_path(Path(store.db_path))
        )
        try:
            mailbox = _mailbox(overrides, token_path)
        except (MailError, SecretError) as exc:
            print(f"{name}: почта недоступна: {exc}")
            status = 2
            continue
        pipeline = Pipeline(store, settings)
        if store.price_count() == 0:
            if tenant_id == "default":
                pipeline.ensure_price_list()
            else:
                print(f"{name}: прайса нет — строки уйдут человеку на проверку")
        print(f"\n== {name} ({tenant_id})")
        status = max(status, _poll_mailbox(pipeline, mailbox, args))
        polled += 1
    if not polled:
        print("нечего опрашивать: ни у одного клиента не настроена почта")
    return status


def _mark_seen_quiet(mailbox, uids: list[str], what: str) -> bool:
    """Пометка \\Seen не должна валить опрос: письма уже разобраны.

    Обрыв на mark_seen раньше давал Traceback и exit 1 у таймера, хотя заявки
    созданы. Повторный опрос безопасен: дубль отсекается по Message-ID.
    """
    if not uids:
        return True
    try:
        mailbox.mark_seen(uids)
        return True
    except (MailError, OSError) as exc:
        print(
            f"не удалось отметить прочитанными ({what}): {exc} — "
            "повторный опрос не создаст дубль (дедупликация по Message-ID)"
        )
        return False


def _poll_mailbox(pipeline: Pipeline, mailbox: ImapMailbox, args: argparse.Namespace) -> int:
    try:
        info = mailbox.check()
        print(f"ящик: {info['folder']} · писем {info['total']} · непрочитанных {info['unseen']}")
        if args.dry_run:
            print("режим проверки: письма не забирались")
            return 0
        messages = mailbox.fetch_unseen(limit=args.limit)
        if not messages:
            # фильтр почты мог пометить письма прочитанными — смотрим последние
            # в папке и опираемся на дедупликацию по message_id
            messages = mailbox.fetch_recent(args.limit, unseen_only=False, readonly=False)
            if messages:
                print("непрочитанных нет — проверяю последние письма в папке")
    except MailError as exc:
        print(f"почта недоступна: {exc}")
        return 2
    except OSError as exc:  # таймаут сокета, не обёрнутый в MailError
        print(f"почта недоступна: связь прервалась: {exc}")
        return 2

    if not messages:
        print("новых писем нет")
        return 0

    processed: list[str] = []
    skipped: list[dict[str, str]] = []
    failed: list[dict[str, str]] = []
    for uid, raw in messages:
        try:
            result = pipeline.process_eml_bytes(raw, actor="imap")
        except NotAnRfq as exc:
            subject, sender = _peek_subject(raw)
            reason = str(exc) or "ни одной позиции"
            skipped.append({"uid": uid, "sender": sender, "subject": subject, "reason": reason})
            print(f"  uid {uid}: пропущено — {reason} — {subject[:60]}")
            continue
        except ValueError as exc:
            skipped.append({"uid": uid, "sender": "", "subject": "", "reason": str(exc)})
            print(f"  uid {uid}: пропущено — {exc}")
            continue
        except Exception as exc:  # noqa: BLE001 - одно письмо не должно ронять весь опрос
            # Неожиданный сбой — не «не заявка». Раньше такие письма попадали
            # в skipped и помечались прочитанными, и заявка терялась навсегда.
            # README обещает обратное: «если что-то упало — письмо останется
            # непрочитанным». Держим письмо непрочитанным и пишем failed.jsonl,
            # чтобы сбой был виден и повторился в следующем опросе.
            failed.append(
                {"uid": uid, "sender": "", "subject": "", "reason": f"сбой обработки: {exc}"}
            )
            print(f"  uid {uid}: сбой обработки — {exc} (письмо осталось непрочитанным)")
            continue
        processed.append(uid)
        print(f"  uid {uid}: заявка {result.rfq_id[:8]} · {result.status} · "
              f"строк {result.lines} · в расчёте {result.matched} · итого {result.total} ₽")

    if settings.imap_mark_seen and processed:
        if _mark_seen_quiet(mailbox, processed, "обработанные"):
            print(f"помечено прочитанными: {len(processed)}")

    if skipped:
        _log_skipped(skipped, pipeline.out_dir())
        print(f"не заявки: {len(skipped)} — записаны в {pipeline.out_dir() / 'skipped.jsonl'}")
        if settings.imap_mark_seen and settings.imap_mark_skipped:
            if _mark_seen_quiet(mailbox, [item["uid"] for item in skipped], "не заявки"):
                print("не заявки помечены прочитанными, чтобы не разбирать их повторно")

    status = 0
    if failed:
        _log_skipped(failed, pipeline.out_dir(), name="failed.jsonl")
        print(
            f"сбоев обработки: {len(failed)} — письма НЕ помечены прочитанными, "
            f"подробности в {pipeline.out_dir() / 'failed.jsonl'}"
        )
        status = 1
    return status

def _peek_subject(raw: bytes) -> tuple[str, str]:
    try:
        parsed = parse_eml(raw)
    except ValueError:
        return "", ""
    return parsed.subject[:200], parsed.sender[:200]


def _log_skipped(
    items: list[dict[str, str]], out_dir: Path | None = None, *, name: str = "skipped.jsonl"
) -> None:
    import json

    # Пропущенные письма содержат отправителя и тему (ПДн): пишем в папку клиента.
    path = (out_dir or settings.out_dir) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for item in items:
            fh.write(json.dumps({**item, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
                                ensure_ascii=False) + "\n")


def _telegram_config():
    from .notify import TelegramConfig

    return TelegramConfig(
        token=settings.telegram_bot_token,
        chat_id=settings.telegram_chat_id,
        api_base=settings.telegram_api_base,
        ip_override=settings.telegram_ip_override,
    )


def cmd_telegram_info(args: argparse.Namespace) -> int:
    """Показывает бота и чаты, которые ему писали. С --save записывает chat_id в .env."""
    import re
    from pathlib import Path

    from .notify import NotifyError, bot_username, load_chat_id

    config = _telegram_config()
    try:
        username = bot_username(config)
        chats = load_chat_id(config)
    except NotifyError as exc:
        print(f"Telegram недоступен: {exc}")
        return 2

    print(f"бот: @{username}")
    if not chats:
        print("чатов нет: откройте бота в Telegram и нажмите «Start» (или отправьте любое сообщение)")
        return 1

    for chat_id, title in chats:
        print(f"  chat_id: {chat_id} ({title})")

    if args.save and len(chats) == 1:
        chat_id = chats[0][0]
        env_path = Path(".env")
        text = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
        pattern = re.compile(r"^KPBOT_TELEGRAM_CHAT_ID=.*$", re.M)
        line = f"KPBOT_TELEGRAM_CHAT_ID={chat_id}"
        text = pattern.sub(line, text) if pattern.search(text) else text.rstrip() + "\n" + line + "\n"
        env_path.write_text(text, encoding="utf-8")
        print(f"chat_id {chat_id} записан в .env")
    return 0


def cmd_telegram_test(args: argparse.Namespace) -> int:
    from .notify import NotifyError, send_telegram

    config = _telegram_config()
    if not config.chat_id:
        print("не задан KPBOT_TELEGRAM_CHAT_ID — выполните: python -m kpbot.cli telegram-info --save")
        return 2
    try:
        send_telegram(config, "kpbot: проверка уведомлений. Это тестовое сообщение.")
    except NotifyError as exc:
        print(f"не отправлено: {exc}")
        return 2
    print("тестовое сообщение отправлено")
    return 0


def _max_config():
    from .notify import MaxConfig

    return MaxConfig(
        token=settings.max_bot_token,
        user_id=settings.max_user_id,
        chat_id=settings.max_chat_id,
        api_base=settings.max_api_base,
    )


def cmd_max_info(args: argparse.Namespace) -> int:
    """Показывает бота MAX и тех, кто ему писал. С --save пишет user_id в .env."""
    import re
    from pathlib import Path

    from .notify import NotifyError, load_max_user_ids, max_bot_info

    config = _max_config()
    try:
        info = max_bot_info(config)
        users = load_max_user_ids(config)
    except NotifyError as exc:
        print(f"MAX недоступен: {exc}")
        return 2

    print(f"бот: {info.get('name') or info.get('first_name')} (@{info.get('username', '—')})")
    if not users:
        print("сообщений боту нет: напишите боту в MAX любое сообщение")
        return 1
    for user_id, name in users:
        print(f"  user_id: {user_id} ({name})")
    if args.save and len(users) == 1:
        user_id = users[0][0]
        env_path = Path(".env")
        text = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
        pattern = re.compile(r"^KPBOT_MAX_USER_ID=.*$", re.M)
        line = f"KPBOT_MAX_USER_ID={user_id}"
        text = pattern.sub(line, text) if pattern.search(text) else text.rstrip() + "\n" + line + "\n"
        env_path.write_text(text, encoding="utf-8")
        print(f"user_id {user_id} записан в .env")
    return 0


def cmd_max_test(args: argparse.Namespace) -> int:
    from .notify import NotifyError, send_max

    config = _max_config()
    if not config.addressed:
        print("не задан KPBOT_MAX_USER_ID — выполните: python -m kpbot.cli max-info --save")
        return 2
    try:
        send_max(config, "kpbot: проверка уведомлений в MAX. Это тестовое сообщение.")
    except NotifyError as exc:
        print(f"не отправлено: {exc}")
        return 2
    print("тестовое сообщение в MAX отправлено")
    return 0


def cmd_export_1c(args: argparse.Namespace) -> int:
    """Выгружает заявку в файл для 1С и сразу проверяет его формат."""
    from .export import build_rfq_xlsx, check_1c_sheet

    store = Store(settings.db_path)
    rfq = store.get_rfq(args.rfq_id) if args.rfq_id else None
    if rfq is None:
        rows = store.list_rfqs(1)
        rfq = store.get_rfq(rows[0]["id"]) if rows else None
    if rfq is None:
        print("заявок нет — выгружать нечего")
        return 2

    if args.csv:
        from .export import build_rfq_csv

        files = build_rfq_csv(
            rfq, store.get_quote(rfq["id"]), settings.out_dir, stock=store.stock_map()
        )
        for path in files:
            print(f"файл: {path} ({path.stat().st_size} байт)")
        print("CSV: разделитель «;», десятичная запятая, кодировка UTF-8 с BOM")
        return 0

    content = build_rfq_xlsx(rfq, store.get_quote(rfq["id"]), stock=store.stock_map())
    target = Path(args.out) if args.out else settings.out_dir / f"1c-{rfq['id'][:8]}.xlsx"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)

    problems = check_1c_sheet(content)
    print(f"файл: {target} ({len(content)} байт) · заявка {rfq['id'][:8]}")
    if problems:
        print("проблемы:")
        for problem in problems:
            print("  -", problem)
        return 1
    print("формат для 1С в порядке: колонки, типы и суммы на месте")
    return 0


def cmd_send_kp(args: argparse.Namespace) -> int:
    """Отправляет готовое КП клиенту тем же путём, что и кнопка в интерфейсе."""
    from .mailer import MailError, Mailer, build_kp_message, load_attachments, reply_subject
    from .mailparse import sender_address
    from .pipeline import build_reply_text_from_store

    store = Store(settings.db_path)
    rfq = store.get_rfq(args.rfq_id) if args.rfq_id else None
    if rfq is None:
        print("заявка не найдена")
        return 2
    quote = store.get_quote(rfq["id"])
    if quote is None:
        print("КП ещё не рассчитано")
        return 2

    # В поле «кому» бывает «Иван <ivan@example.ru>»: в RCPT TO нужен только адрес.
    to = sender_address(args.to or str(rfq.get("sender", "")))
    if not to or "@" not in to or any(ch in to for ch in "<>\r\n,;"):
        print("нужен корректный адрес получателя")
        return 2

    if rfq["status"] not in ("approved", "sent"):
        # То же правило, что в интерфейсе: без проверки человеком не отправляем.
        print("сначала одобрите КП — без проверки человеком не отправляем")
        return 2

    mailer = Mailer(settings)
    attachments = load_attachments(settings.out_dir, rfq["id"], short=rfq["id"][:8])
    if not attachments:
        print("к письму нечего приложить: КП не собралось — обновите карточку")
        return 2
    body = args.body or build_reply_text_from_store(rfq, quote, rfq["id"])
    message = build_kp_message(
        sender=to,
        from_addr=mailer.from_addr or settings.smtp_user or "no-reply@localhost",
        subject=reply_subject(str(rfq.get("subject", ""))),
        body=body,
        attachments=attachments,
        reply_to=settings.smtp_user or "",
    )
    try:
        mailer.send(message, to=to)
    except MailError as exc:
        # Как и в веб-пути: неудачная отправка не теряет письмо, а ставит его
        # в очередь — retry-outbox повторит, когда SMTP заработает.
        store.enqueue_message(
            rfq_id=rfq["id"], to_addr=to, subject=str(message["Subject"]),
            body=body, error=str(exc),
        )
        store.log(rfq["id"], "send_failed", "cli", f"{to}: {exc}"[:300])
        print(f"не отправлено: {exc}. Письмо в очереди, повтор: retry-outbox")
        return 1
    store.log(rfq["id"], "sent", "cli", f"кому {to}, вложений {len(attachments)}")
    # «Отправлено» ставит только фактическая отправка: раньше CLI писал в журнал
    # sent, а статус заявки оставался approved, и карточка врала о состоянии.
    store.set_status(rfq["id"], "sent", force=True)
    print(f"отправлено: {to} · вложений {len(attachments)}")
    return 0


def cmd_smtp_check(args: argparse.Namespace) -> int:
    """Проверяет почтовые настройки, ничего не отправляя."""
    from .mailer import MailError, check_connection

    try:
        print(check_connection(settings))
    except MailError as exc:
        print(f"не настроено: {exc}")
        return 1
    return 0


def cmd_demo_stand(args: argparse.Namespace) -> int:
    """Демо-стенд на номенклатуре клиента: прайс из 1С + сгенерированные заявки."""
    from .demo import build_letters, sender_address
    from .pricelist import load_price_items

    settings.ensure_dirs()
    store = Store(settings.db_path)

    if args.price:
        path = Path(args.price)
        items = load_price_items(path, prices_include_vat=settings.prices_include_vat)
        count = store.replace_price_items(items)
        print(f"прайс: {count} позиций из {path.name}")
    else:
        count = store.price_count()
        if not count:
            print("прайса нет: укажите --price файл из 1С или запустите seed")
            return 2
        print(f"прайс: {count} позиций (уже загружен)")
        items = store.price_items()

    if args.reset:
        removed = store.purge_demo_rfqs()
        print(f"удалено старых демо-заявок: {removed}")

    pipeline = Pipeline(store, settings)
    letters = build_letters(items, count=args.letters, seed=args.seed)
    print(f"заявок: {len(letters)}\n")
    total = 0.0
    for letter in letters:
        result = pipeline.process_text(letter.body, sender=letter.sender, subject=letter.subject)
        total += float(result.total)
        print(f"--- {letter.subject} · {sender_address(letter.sender)}")
        print(f"    {result.rfq_id[:8]} · {result.status} · строк {result.lines} · "
              f"в расчёте {result.matched} · итого {result.total} ₽")
        if result.excluded:
            print(f"    ! вне расчёта: {', '.join(result.excluded)}")
    print(f"\nитого по стенду: {total:.2f} ₽, заявок {len(letters)}")
    if settings.public_base_url:
        print(f"смотреть: {settings.public_base_url.rstrip('/')}/ui")
    return 0


def cmd_smtp_setup(args: argparse.Namespace) -> int:
    """Прописывает SMTP в .env, пароль спрашивает скрыто и никуда не печатает."""
    import getpass
    import re

    env_path = Path(args.env) if args.env else Path(".env")
    if not env_path.exists():
        print(f"нет файла {env_path}")
        return 2

    password = getpass.getpass("Пароль почты (не отображается): ")
    if not password:
        print("пароль не введён")
        return 2

    values = {
        "KPBOT_SMTP_ENABLED": "true",
        "KPBOT_SMTP_HOST": args.host,
        "KPBOT_SMTP_PORT": str(args.port),
        "KPBOT_SMTP_SECURITY": args.security,
        "KPBOT_SMTP_USER": args.user,
        "KPBOT_SMTP_PASSWORD": password,
        "KPBOT_SMTP_FROM": args.sender or args.user,
    }
    text = env_path.read_text(encoding="utf-8")
    for key, value in values.items():
        line = f"{key}={value}"
        if re.search(rf"^{key}=", text, flags=re.M):
            text = re.sub(rf"^{key}=.*$", line, text, flags=re.M)
        else:
            text = text.rstrip() + "\n" + line + "\n"
    env_path.write_text(text, encoding="utf-8")

    print(f"записано в {env_path}: {args.user} через {args.host}:{args.port} ({args.security})")
    print("пароль в вывод не попал; перезапустите сервис и выполните smtp-check")
    return 0


def _retry_one(store: Store, mailer, limit: int, *, verbose: bool = False) -> tuple[int, int, int]:
    """Повтор отправки в одной базе: (отправлено, не удалось, снято с очереди).

    Перед отправкой проверяем, что заявка всё ещё одобрена и что к письму есть
    вложение: письмо в очереди относится к тому расчёту, который человек видел.
    Раньше повтор уходил и по отклонённой заявке, и по расчёту, изменённому
    после сбоя, — клиент получал КП, которого никто не одобрял.
    """
    from .mailer import MailError, build_kp_message, load_attachments, reply_subject
    from .pipeline import tenant_out_dir

    sent = failed = cancelled = 0
    for item in store.pending_messages(limit):
        rfq = store.get_rfq(item["rfq_id"])
        if rfq is None:
            store.cancel_message(item["id"], "заявка удалена — письмо снято")
            cancelled += 1
            continue
        if rfq.get("status") not in (RfqStatus.APPROVED.value, RfqStatus.SENT.value):
            reason = f"заявка в статусе «{rfq.get('status')}» — отправка отменена"
            store.cancel_message(item["id"], reason)
            store.log(item["rfq_id"], "outbox_cancelled", "cli", reason)
            if verbose:
                print(f"  снято: {item['to_addr']} — {reason}")
            cancelled += 1
            continue
        attachments = load_attachments(
            tenant_out_dir(settings, store.db_path), item["rfq_id"], short=item["rfq_id"][:8]
        )
        if not attachments:
            store.cancel_message(item["id"], "КП не собрано: к письму нечего приложить")
            store.log(item["rfq_id"], "outbox_cancelled", "cli", "нет вложений КП")
            if verbose:
                print(f"  снято: {item['to_addr']} — нет вложений КП")
            cancelled += 1
            continue
        try:
            message = build_kp_message(
                sender=item["to_addr"],
                from_addr=mailer.from_addr or settings.smtp_user or "no-reply@localhost",
                subject=item["subject"] or reply_subject(str(rfq.get("subject", ""))),
                body=item["body"],
                attachments=attachments,
                reply_to=settings.smtp_user or "",
            )
        except ValueError as exc:
            # Адрес в старой строке очереди может быть негодным: письмо не
            # собрать, автоматически оно уже не уйдёт — снимаем и пишем причину.
            store.cancel_message(item["id"], f"письмо не собрать: {exc}"[:300])
            cancelled += 1
            continue
        try:
            mailer.send(message, to=item["to_addr"])
        except MailError as exc:
            store.mark_attempt_failed(item["id"], str(exc))
            store.log(item["rfq_id"], "send_retry_failed", "cli", f"{item['to_addr']}: {exc}"[:300])
            if verbose:
                print(f"  не ушло: {item['to_addr']} — {exc}")
            failed += 1
            continue
        store.mark_sent(item["id"])
        store.set_status(item["rfq_id"], RfqStatus.SENT.value, force=True)
        store.log(item["rfq_id"], "sent", "cli:retry", f"кому {item['to_addr']}, вложений {len(attachments)}")
        if verbose:
            print(f"  отправлено: {item['to_addr']}")
        sent += 1
    return sent, failed, cancelled


def cmd_retry_outbox(args: argparse.Namespace) -> int:
    """Повторяет отправку писем, которые не ушли с первого раза."""
    from .mailer import Mailer

    mailer = Mailer(settings)
    if getattr(args, "all", False):
        total_sent = total_failed = total_cancelled = 0
        for tenant_id, name, tenant_store in tenant_stores():
            sent, failed, cancelled = _retry_one(tenant_store, mailer, args.limit)
            stats = tenant_store.outbox_stats()
            print(
                f"  {name}: отправлено {sent}, не удалось {failed}, снято {cancelled},"
                f" в очереди {stats['pending']}"
            )
            total_sent += sent
            total_failed += failed
            total_cancelled += cancelled
        print(
            f"итог по клиентам: отправлено {total_sent}, не удалось {total_failed},"
            f" снято {total_cancelled}"
        )
        return 0 if total_failed == 0 else 1

    store = Store(settings.db_path)
    if not store.pending_messages(args.limit):
        print("очередь пуста")
        return 0
    sent, failed, cancelled = _retry_one(store, mailer, args.limit, verbose=True)
    stats = store.outbox_stats()
    print(
        f"итог: отправлено {sent}, не удалось {failed}, снято {cancelled},"
        f" в очереди осталось {stats['pending']}"
    )
    return 0 if failed == 0 else 1


def cmd_alert(args: argparse.Namespace) -> int:
    """Отправляет служебное сообщение в подключённые каналы (сторож, cron, деплой)."""
    from .notify import MaxConfig, NotifyError, TelegramConfig, send_max, send_telegram

    text = (args.text or "").strip()[:900] or "kpbot: служебное сообщение"
    text = "kpbot\n" + text
    sent = 0
    if settings.telegram_enabled and settings.telegram_bot_token and settings.telegram_chat_id:
        try:
            send_telegram(
                TelegramConfig(
                    token=settings.telegram_bot_token,
                    chat_id=settings.telegram_chat_id,
                    api_base=settings.telegram_api_base,
                    ip_override=settings.telegram_ip_override,
                ),
                text,
            )
            sent += 1
        except NotifyError as exc:
            print(f"telegram: {exc}")
    if settings.max_enabled and settings.max_bot_token and (settings.max_user_id or settings.max_chat_id):
        try:
            send_max(
                MaxConfig(
                    token=settings.max_bot_token,
                    user_id=settings.max_user_id,
                    chat_id=settings.max_chat_id,
                    api_base=settings.max_api_base,
                ),
                text,
            )
            sent += 1
        except NotifyError as exc:
            print(f"max: {exc}")
    print(f"отправлено каналов: {sent}")
    return 0 if sent else 1


def cmd_user_add(args: argparse.Namespace) -> int:
    """Добавить менеджера или администратора. Пароль спрашиваем скрыто."""
    import getpass

    store = Store(settings.db_path)
    password = args.password or getpass.getpass("Пароль (мин. 8 символов): ")
    if password != (args.password or getpass.getpass("Повторите пароль: ")) and not args.password:
        print("пароли не совпадают")
        return 2
    try:
        user = store.create_user(email=args.email, password=password, role=args.role, name=args.name or "")
    except (ValueError, Exception) as exc:  # noqa: BLE001 - показываем причину человеку
        print(f"не создан: {exc}")
        return 2
    print(f"создан: {user.email} · {user.role} · {user.id[:8]}")
    return 0


def cmd_users(args: argparse.Namespace) -> int:
    store = Store(settings.db_path)
    rows = store.users()
    if not rows:
        print("пользователей нет")
        return 0
    for user in rows:
        print(f"  {user.email:28} {user.role:8} {user.name or '—'}")
    return 0


def cmd_costs(args: argparse.Namespace) -> int:
    """Сколько токенов и рублей съел разбор писем, и за сколько он их разбирает."""
    store = Store(settings.db_path)
    totals = store.llm_totals()
    timing = store.timing_stats()

    if timing["median_seconds"] is not None:
        print(f"разбор письма: медиана {timing['median_seconds']:.1f} с, "
              f"максимум {timing['max_seconds']:.1f} с (заявок: {timing['count']})")
        if timing.get("median_wait_seconds") is not None:
            print(f"ожидание в очереди: медиана {timing['median_wait_seconds']:.0f} с "
                  f"— уменьшается частотой опроса почты")

    print(f"модель:        {settings.llm_model or '—'}")
    print(f"вызовов LLM:   {totals['calls']} (заявок: {totals['rfqs']})")
    print(f"токены:        {totals['prompt_tokens']} на вход, {totals['completion_tokens']} на ответ")
    if totals["calls"]:
        per_call = (totals["prompt_tokens"] + totals["completion_tokens"]) / totals["calls"]
        print(f"в среднем:     {per_call:.0f} токенов на письмо")

    prices_set = settings.llm_price_input_rub_per_1m or settings.llm_price_output_rub_per_1m
    if totals["cost_rub"] or prices_set:
        if prices_set and not totals["cost_rub"]:
            print(f"тариф:         {settings.llm_price_input_rub_per_1m} ₽/1М вход, "
                  f"{settings.llm_price_output_rub_per_1m} ₽/1М ответ")
        print(f"расход:        {totals['cost_rub']:.4f} ₽ всего · {totals['today_cost_rub']:.4f} ₽ сегодня")
        if totals["rfqs"]:
            print(f"на заявку:     {totals['cost_rub'] / totals['rfqs']:.4f} ₽")
        if totals.get("balance_rub") is not None:
            print(f"баланс:        {totals['balance_rub']:.2f} ₽ (последний известный)")
    else:
        print("расход:        провайдер не вернул стоимость и тариф не задан")
        print("               заполните KPBOT_LLM_PRICE_INPUT_RUB_PER_1M / _OUTPUT_RUB_PER_1M")
    return 0


def cmd_eval(args: argparse.Namespace) -> int:
    """Замер качества на размеченном наборе писем."""
    from .evalkit import evaluate, format_report

    store = Store(settings.db_path)
    pipeline = Pipeline(store, settings)
    pipeline.ensure_price_list()
    print(format_report(evaluate(pipeline), verbose=args.verbose))
    return 0


def _copy_db(source: Path, target: Path) -> None:
    """Консистентная копия SQLite через backup API (учитывает WAL)."""
    import contextlib
    import sqlite3

    with contextlib.closing(sqlite3.connect(str(source))) as src, contextlib.closing(
        sqlite3.connect(str(target))
    ) as dst:
        src.backup(dst)


def _integrity(path: Path) -> str:
    import sqlite3

    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
            row = conn.execute("PRAGMA integrity_check").fetchone()
    except sqlite3.Error as exc:
        return f"не читается: {exc}"
    return str(row[0]) if row else "пусто"


def _backup_one(source: Path, keep: int, suffix: str = "") -> str:
    """Копия одной базы с ротацией и проверкой целостности."""
    if not source.exists():
        return f"нет базы {source}"
    target_dir = settings.data_dir / "backups"
    target_dir.mkdir(parents=True, exist_ok=True)
    name_part = f"kpbot-{suffix}-" if suffix else "kpbot-"
    target = target_dir / f"{name_part}{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.sqlite3"
    _copy_db(source, target)

    integrity = _integrity(target)
    # Ротация — только внутри своей семьи файлов. Раньше шаблон
    # «kpbot-*.sqlite3» захватывал и копии клиентов (kpbot-<id>-…), и сама
    # свежая копия сортировалась раньше них: при >keep файлов она удалялась
    # сразу после создания, а команда падала на stat. Теперь семья — это
    # ровно «kpbot-<метка времени>.sqlite3» (основная) или
    # «kpbot-<клиент>-<метка>.sqlite3», и только она участвует в ротации.
    stamp = r"\d{8}-\d{6}-\d{6}\.sqlite3"
    family = re.compile(
        rf"^kpbot-{re.escape(suffix)}-{stamp}$" if suffix else rf"^kpbot-{stamp}$"
    )
    copies = sorted(
        (path for path in target_dir.glob("kpbot-*.sqlite3")
         if path != target and family.match(path.name)),
        key=lambda path: path.name,
    )
    # keep считает и только что созданную копию: она самая свежая и не удаляется.
    excess = max(0, len(copies) + 1 - max(1, keep))
    removed = 0
    for old in copies[:excess]:
        try:
            old.unlink()
            removed += 1
        except OSError:
            pass
    size_kb = target.stat().st_size // 1024
    status = "целостность ok" if integrity == "ok" else f"ВНИМАНИЕ: {integrity[:120]}"
    return f"{target.name} ({size_kb} КБ, {status}), удалено старых: {removed}"


def tenant_stores():
    """Пары (код, название, Store) по всем активным клиентам.

    Если реестра нет — работает одна основная база, как раньше.
    """
    from .tenancy import TenantRegistry

    registry = TenantRegistry(settings.tenants_db_path, settings.db_path)
    tenants = registry.list()
    if not tenants:
        yield "default", "Основной", Store(settings.db_path)
        return
    for tenant in tenants:
        if tenant["status"] != "active":
            continue
        path = Path(tenant["db_path"])
        if path.exists():
            yield tenant["id"], tenant["name"], Store(path)


def _one_c_client():
    from .one_c import OneCError, client_from_settings

    try:
        return client_from_settings(settings)
    except OneCError as exc:
        raise SystemExit(str(exc)) from exc


def _save_one_c_env(values: dict[str, str], path: Path | None = None) -> Path:
    """Записывает настройки 1С в .env, не трогая остальные строки."""
    target = path or (Path(__file__).resolve().parent.parent / ".env")
    lines = target.read_text(encoding="utf-8").splitlines() if target.exists() else []
    for key, value in values.items():
        for index, line in enumerate(lines):
            if line.startswith(f"{key}="):
                lines[index] = f"{key}={value}"
                break
        else:
            lines.append(f"{key}={value}")
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def cmd_one_c_setup(args: argparse.Namespace) -> int:
    """Мастер подключения к 1С: определить конфигурацию и сохранить настройки.

    Ввод спрашивается только в терминале. Раньше `1c-setup --json` в
    неинтерактивном запуске молча ждал строку (25 минут простоя в смене
    01.12.2026) или падал `EOFError`; теперь такой запуск сразу говорит, чего
    не хватает, и возвращает 2.
    """
    import getpass
    import json

    from .one_c import OneCClient, OneCError
    from .one_c_profiles import FEATURE_LABELS

    interactive = sys.stdin is not None and sys.stdin.isatty()

    def asked(prompt: str, value: str) -> str:
        value = (value or "").strip()
        if value or not interactive:
            return value
        return input(prompt).strip()

    url = asked("Адрес базы 1С (https://...): ", args.url)
    user = asked("Пользователь OData: ", args.user)
    password = args.password or os.environ.get("KPBOT_ONE_C_PASSWORD", "")
    if not password and interactive:
        password = getpass.getpass("Пароль: ")
    if not (url and user and password):
        missing = [
            flag
            for flag, value in (("--url", url), ("--user", user), ("--password", password))
            if not value
        ]
        if interactive:
            hint = "Заполните пропущенные поля мастера."
        else:
            hint = (
                "В неинтерактивном запуске (cron, ssh без tty, --json) мастер не "
                "спрашивает ввод: передайте флаги или пароль в KPBOT_ONE_C_PASSWORD."
            )
        print(f"1С: не хватает {', '.join(missing)}. {hint}", file=sys.stderr)
        return 2

    client = OneCClient(
        url, user, password, timeout=float(getattr(args, "timeout", 60.0)),
        service_url=(args.service_url or settings.one_c_service_url),
    )
    try:
        report = client.diagnose(
            progress=lambda step: print(f"1С: {step}…", file=sys.stderr, flush=True)
        )
    except OneCError as exc:
        print(f"1С: {exc}")
        return 1

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"база: {url}")
        print(f"сущностей: {report['entities_total']}")
        print(f"конфигурация: {report['configuration']}")
        print(f"  {report['note']}")
        print("\nвозможности:")
        for name, available in report["features"].items():
            print(f"  {'✓' if available else '—'} {FEATURE_LABELS.get(name, name)}")
        print("\nчтение:")
        for name, result in report["reads"].items():
            mark = "✓" if result["ok"] else "—"
            print(f"  {mark} {FEATURE_LABELS.get(name, name)}: {result['detail']}")
        print(f"\nHTTP-сервис для записи: {'настроен' if report['write_via_service'] else 'не настроен'}")
        if not report["features"]["stock_register"]:
            print("подсказка: остатков нет — опубликуйте регистр или загрузите файл")
        if not report["features"]["orders"] and report["features"]["invoice"]:
            print("подсказка: для Бухгалтерии запись — счёт через HTTP-сервис (deploy/1c)")

    if args.save:
        values = {
            "KPBOT_ONE_C_BASE_URL": url,
            "KPBOT_ONE_C_USER": user,
            "KPBOT_ONE_C_PASSWORD": password,
        }
        if args.service_url:
            values["KPBOT_ONE_C_SERVICE_URL"] = args.service_url
        target = _save_one_c_env(values)
        print(f"\nсохранено в {target}")
        print("в файле лежит пароль — не передавайте .env и держите права 600")
    return 0


def cmd_one_c_check(args: argparse.Namespace) -> int:
    """Проверяет доступ к 1С по OData."""
    from .one_c import OneCError

    try:
        print(_one_c_client().check())
    except (OneCError, SystemExit) as exc:
        print(f"1С: {exc}")
        return 1
    return 0


def cmd_one_c_stock(args: argparse.Namespace) -> int:
    """Забирает остатки из 1С и кладёт в базу: дальше они видны в заявке.

    Источник: регистр остатков, а если он не опубликован — приход минус расход
    по документам (--source documents).
    """
    from .one_c import OneCError

    client = _one_c_client()
    try:
        if args.source == "register":
            rows = client.stock(limit=args.limit)
        elif args.source == "documents":
            rows = client.stock_from_documents(limit=args.limit)
        else:
            rows = client.stock_auto(limit=args.limit)
    except (OneCError, SystemExit) as exc:
        print(f"1С: {exc}")
        return 1
    store = Store(settings.db_path)
    count = store.replace_stock(rows)
    zero = sum(1 for _, qty, _, _ in rows if qty in ("0", "0.0", "0.00"))
    print(f"остатков из 1С: {count} | в нуле: {zero} | источник: {args.source}")
    print("кэш обновлён: страницы заявок читают остатки из базы, 1С повторно не опрашивается")
    return 0


def cmd_one_c_order(args: argparse.Namespace) -> int:
    """Создаёт «Заказ клиента» в 1С по подтверждённому расчёту заявки."""
    from .one_c import OneCError

    store = Store(settings.db_path)
    rfq = store.get_rfq(args.rfq_id) if args.rfq_id else None
    if rfq is None:
        rows = store.list_rfqs(1)
        rfq = store.get_rfq(rows[0]["id"]) if rows else None
    if rfq is None:
        print("заявок нет — создавать заказ не из чего")
        return 2

    quote = store.get_quote(rfq["id"])
    if not quote or not quote.get("lines"):
        print("в заявке нет расчёта: сначала подтвердите строки в интерфейсе")
        return 2

    lines = [(line["sku"], line["qty"], line["price"]) for line in quote["lines"]]
    delivery = Decimal(str(quote.get("delivery") or "0"))
    if delivery > 0:
        print(
            "в КП есть доставка: в «Заказ клиента» 1С она не выгружается (нет номенклатуры "
            f"услуги). Сумма заказа будет меньше КП на {delivery:.2f} ₽ — добавьте доставку в 1С"
        )
        return 2
    try:
        result = _one_c_client().create_order(
            lines, counterparty_key=args.counterparty, post=args.post
        )
    except (OneCError, SystemExit) as exc:
        print(f"1С: {exc}")
        return 1
    store.log(rfq["id"], "order_1c", "cli", str(result)[:200])
    print(f"заказ создан в 1С: {result} · заявка {rfq['id'][:8]}")
    print("проверьте документ в 1С: реквизиты, которые сервис не знает, заполняет сама 1С")
    return 0


def cmd_one_c_price(args: argparse.Namespace) -> int:
    """Забирает цены из 1С в прайс: без ручной выгрузки в Excel."""
    from .one_c import OneCError
    from .pricelist import merge_prices

    try:
        incoming = _one_c_client().prices(limit=args.limit)
    except (OneCError, SystemExit) as exc:
        print(f"1С: {exc}")
        return 1

    print(f"цен из 1С: {len(incoming)}")
    if not args.apply:
        for row in incoming[:10]:
            print(f"  {row['sku']}: {row['price']} — {row['name'][:50]}")
        print("--apply — записать в прайс (названия и единицы сохраняются)")
        return 0

    store = Store(settings.db_path)
    items, changed = merge_prices(store.price_items(), incoming)
    count = store.replace_price_items(items)
    store.log_event("price_from_1c", "cli", f"изменено {changed}, всего {count}")
    print(f"прайс обновлён: {count} позиций, изменено {changed}")
    return 0


def cmd_one_c_invoice(args: argparse.Namespace) -> int:
    """Создаёт «Счёт на оплату покупателю» по подтверждённому расчёту заявки."""
    from .one_c import OneCError

    store = Store(settings.db_path)
    rfq = store.get_rfq(args.rfq_id) if args.rfq_id else None
    if rfq is None:
        rows = store.list_rfqs(1)
        rfq = store.get_rfq(rows[0]["id"]) if rows else None
    if rfq is None:
        print("заявок нет — создавать счёт не из чего")
        return 2

    quote = store.get_quote(rfq["id"])
    if not quote or not quote.get("lines"):
        print("в заявке нет расчёта: сначала подтвердите строки в интерфейсе")
        return 2
    if not args.counterparty:
        print("нужен --counterparty (Ref_Key контрагента из 1С)")
        return 2
    delivery = Decimal(str(quote.get("delivery") or "0"))
    if delivery > 0:
        print(
            "в КП есть доставка: в счёт 1С она не выгружается (нет номенклатуры услуги). "
            "Добавьте доставку в 1С вручную или уберите её из КП, иначе сумма счёта "
            f"будет меньше КП на {delivery:.2f} ₽"
        )
        return 2

    marker = store.last_decision(rfq["id"], "invoice_1c")
    if marker and not args.force:
        print(f"счёт уже выгружен: {marker['detail']} ({marker['created_at']})")
        print("--force — создать ещё один документ")
        return 0

    lines = [(line["sku"], line["qty"], line["price"]) for line in quote["lines"]]
    # В старых снимках КП нет построчного НДС: тогда пусть 1С считает по ставке
    # и режиму цен, а не получает нулевой НДС из пустых полей.
    has_split = all(
        Decimal(str(line.get("net") or "0")) != 0
        or Decimal(str(line.get("vat") or "0")) != 0
        or Decimal(str(line.get("amount") or "0")) == 0
        for line in quote["lines"]
    )
    line_vats = (
        [Decimal(str(line.get("vat") or "0")) for line in quote["lines"]]
        if has_split
        else None
    )
    line_rates = [
        Decimal(str(line.get("vat_rate") or quote.get("vat_rate") or "0"))
        for line in quote["lines"]
    ]
    client = _one_c_client()
    # Ставка и режим цен — из снимка КП, а не из текущих настроек: если клиент
    # поменял ставку после выпуска КП, счёт в 1С обязан совпасть с КП.
    vat_rate = Decimal(str(quote.get("vat_rate") or settings.vat_rate))
    prices_include_vat = bool(int(quote.get("prices_include_vat") or 0))
    use_service = args.via == "service" or (
        args.via == "auto" and bool(settings.one_c_service_url)
    )
    try:
        if use_service:
            result = client.create_invoice_via_service(
                counterparty=args.counterparty,
                lines=lines,
                vat_rate=vat_rate,
                line_vats=line_vats,
                line_rates=line_rates,
                prices_include_vat=prices_include_vat,
            )
        else:
            result = client.create_invoice(
                counterparty=args.counterparty,
                lines=lines,
                vat_rate=vat_rate,
                line_vats=line_vats,
                line_rates=line_rates,
                prices_include_vat=prices_include_vat,
                post=args.post,
            )
    except (OneCError, SystemExit) as exc:
        print(f"1С: {exc}")
        return 1
    store.log(rfq["id"], "invoice_1c", "cli", str(result)[:200])
    way = "HTTP-сервис" if use_service else "OData"
    posted = " · проведён" if args.post else ""
    print(f"счёт создан в 1С ({way}): {result}{posted} · заявка {rfq['id'][:8]}")
    print("проверьте документ в 1С: часть реквизитов заполняет сама 1С")
    return 0


def cmd_one_c_post(args: argparse.Namespace) -> int:
    """Проведение документа по Ref_Key: OData-метод Post()."""
    from .one_c import OneCError

    try:
        _one_c_client().post_document(args.entity, args.ref)
    except OneCError as exc:
        print(f"1С: {exc}")
        return 1
    print(f"проведено: {args.entity} {args.ref}")
    return 0


def cmd_one_c_unpost(args: argparse.Namespace) -> int:
    """Отмена проведения документа по Ref_Key: OData-метод Unpost()."""
    from .one_c import OneCError

    try:
        _one_c_client().unpost_document(args.entity, args.ref)
    except OneCError as exc:
        print(f"1С: {exc}")
        return 1
    print(f"проведение отменено: {args.entity} {args.ref}")
    return 0


def cmd_one_c_delete(args: argparse.Namespace) -> int:
    """Удаление объекта 1С по Ref_Key. Требует --yes: удаление необратимо."""
    from .one_c import OneCError

    if not args.yes:
        print("удаление необратимо: повторите с --yes")
        return 2
    try:
        _one_c_client().delete_entity(args.entity, args.ref)
    except OneCError as exc:
        print(f"1С: {exc}")
        return 1
    print(f"удалено: {args.entity} {args.ref}")
    return 0


def cmd_one_c_show(args: argparse.Namespace) -> int:
    """Показать объект 1С по Ref_Key (для проверки после записи)."""
    import json as json_module

    from .one_c import OneCError

    try:
        data = _one_c_client().get_entity(args.entity, args.ref, select=args.select)
    except OneCError as exc:
        print(f"1С: {exc}")
        return 1
    print(json_module.dumps(data, ensure_ascii=False, indent=2))
    return 0


def cmd_cabinet_demo(args: argparse.Namespace) -> int:
    """Демо-клиент ЛК: компания, два пользователя, персональные цены и кратность."""
    from .cabinet_store import CabinetStore

    supplier = Store(settings.db_path)
    builder = Pipeline(supplier, settings)
    builder.ensure_price_list()
    cabinet = CabinetStore(settings.db_path)
    company = cabinet.create_company("ООО Гарант-Строй", inn="2634000000", kpp="263401001")
    admin_password = "client-admin-1"
    manager_password = "client-manager-1"
    cabinet.create_user(company["id"], email="director@garant-stroy.example",
                        password=admin_password, role="client_admin", name="Директор")
    cabinet.create_user(company["id"], email="zakupki@garant-stroy.example",
                        password=manager_password, role="client_manager", name="Закупщик")
    items = supplier.price_items()[:10]
    for item in items:
        cabinet.set_pack(item.sku, 10)
        cabinet.set_price(company["id"], item.sku,
                          str((item.price * Decimal("0.95")).quantize(Decimal("0.01"))))
    if supplier.stock_count() == 0:
        supplier.replace_stock([(item.sku, "100", item.unit, "Основной склад") for item in items])
    print(f"клиент: {company['name']} ({company['id']})")
    print(f"  client_admin:   director@garant-stroy.example / {admin_password}")
    print(f"  client_manager: zakupki@garant-stroy.example / {manager_password}")
    print(f"  цены: скидка 5% на {len(items)} позиций, кратность 10")
    print("  вход: http://127.0.0.1:8000/cabinet/login")
    return 0


def cmd_pilot_report(args: argparse.Namespace) -> int:
    """HTML-отчёт пилота: заявки, авто-строки, время, что требует уточнения."""
    from .report import build_pilot_report
    from .tenancy import TenantRegistry

    store = Store(settings.db_path)
    if args.tenant:
        registry = TenantRegistry(settings.tenants_db_path, settings.db_path)
        tenant = registry.get(args.tenant)
        if tenant is None:
            print(f"клиент не найден: {args.tenant}")
            return 2
        store = Store(Path(tenant["db_path"]))

    html = build_pilot_report(
        store,
        days=max(1, min(int(args.days), 365)),
        company=store.get_settings().get("company_name") or settings.company_name,
    )
    target = Path(args.out) if args.out else settings.out_dir / f"pilot-report-{args.days}d.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(html, encoding="utf-8")
    print(f"отчёт: {target}")
    return 0


def cmd_purge(args: argparse.Namespace) -> int:
    """Удаление старых заявок и их файлов: обещание «данные удаляются» из пилота."""
    from .tenancy import TenantRegistry

    days = max(1, int(args.days))
    targets: list[tuple[str, Store]] = []
    if args.tenant:
        registry = TenantRegistry(settings.tenants_db_path, settings.db_path)
        tenant = registry.get(args.tenant)
        if tenant is None:
            print(f"клиент не найден: {args.tenant}")
            return 2
        targets.append((tenant["name"], Store(Path(tenant["db_path"]))))
    elif args.all:
        targets = [(name, store) for _code, name, store in tenant_stores()]
    else:
        targets = [("Основной", Store(settings.db_path))]

    dry_run = not args.yes
    total = 0
    for name, store in targets:
        result = store.purge_older_than(days, dry_run=dry_run)
        count = int(result["rfqs"])
        total += count
        print(f"  {name}: заявок старше {days} дн. — {count}, файлов — {len(result['artifacts'])}")
        if not dry_run:
            for raw_path in result["artifacts"]:
                Path(raw_path).unlink(missing_ok=True)
    if total and dry_run:
        print("это предпросмотр. Повторите с --yes, чтобы удалить безвозвратно")
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    """Консистентная копия базы через sqlite backup API + ротация старых копий."""
    import contextlib
    import sqlite3

    if getattr(args, "all", False):
        total = 0
        for tenant_id, name, tenant_store in tenant_stores():
            result = _backup_one(tenant_store.db_path, args.keep, suffix=tenant_id)
            print(f"  {name} ({tenant_id}): {result}")
            total += 1
        print(f"клиентов в бэкапе: {total}")
        return 0

    source = settings.db_path
    if not source.exists():
        print(f"базы нет: {source}")
        return 2
    print(f"бэкап: {_backup_one(source, args.keep)}")
    return 0


def _merge_same_sku(lines: list) -> tuple[list, int]:
    """Склеивает строки с одним артикулом: две строки «уголок 2 шт» и «уголок 3 шт»
    по одной цене — это 5 шт, а не повод отказать в пересчёте.

    Нужно старым заявкам: дубль артикула появился до проверки на дубли, и
    пересчёт такого снимка падал с «позиция уже есть в КП».
    """
    first_by_sku: dict[str, object] = {}
    result: list = []
    merged = 0
    for line in lines:
        sku = getattr(line, "matched_sku", None)
        is_ok = getattr(getattr(line, "status", None), "value", "") == "ok"
        if not (sku and is_ok):
            result.append(line)
            continue
        first = first_by_sku.get(sku)
        if first is None:
            first_by_sku[sku] = line
            result.append(line)
            continue
        first.qty = (first.qty or 0) + (line.qty or 0)
        first.raw_text = f"{first.raw_text}; {line.raw_text}"
        merged += 1
    return result, merged


def cmd_reprice_legacy(args: argparse.Namespace) -> int:
    """Пересчитывает снимки КП с незаконной ставкой (20%, 18%) по действующей.

    Снимок — это документ. Менять его задним числом нельзя, поэтому по умолчанию
    отправленные заявки пропускаются: у клиента на руках другой файл. С
    --include-sent они возвращаются в работу, чтобы выпустить исправленное КП.
    """
    from .pipeline import Pipeline, legacy_vat_rates, rfq_lines

    targets: list[tuple[str, Store]] = []
    if args.all:
        for tenant_id, name, tenant_store in tenant_stores():
            targets.append((f"{name} ({tenant_id})", tenant_store))
    else:
        targets.append(("Основной", Store(settings.db_path)))

    total = fixed = skipped_sent = skipped_missing = errors = 0
    for label, tenant_store in targets:
        pipeline = Pipeline(tenant_store, settings)
        price_skus = {item.sku for item in tenant_store.price_items()}
        offset = 0
        print(f"== {label}")
        while True:
            rows = tenant_store.list_rfqs(200, offset=offset)
            if not rows:
                break
            offset += len(rows)
            for row in rows:
                rfq = tenant_store.get_rfq(row["id"])
                if rfq is None:
                    continue
                quote = tenant_store.get_quote(row["id"])
                if not quote or not legacy_vat_rates(quote):
                    continue
                total += 1
                title = f"{row['id'][:8]} · {str(rfq.get('subject') or '')[:40]}"
                if rfq["status"] == RfqStatus.SENT.value and not args.include_sent:
                    skipped_sent += 1
                    print(f"  пропуск (отправлена): {title}")
                    continue
                lines = rfq_lines(rfq)
                missing = sorted(
                    {
                        line.matched_sku
                        for line in lines
                        if line.status.value == "ok" and line.matched_sku not in price_skus
                    }
                )
                if missing:
                    # Пересчёт молча выбросил бы эти строки из расчёта: лучше
                    # оставить старый снимок и показать, чего не хватает в прайсе.
                    skipped_missing += 1
                    print(f"  пропуск (нет в прайсе: {', '.join(missing[:3])}): {title}")
                    continue
                lines, merged = _merge_same_sku(lines)
                if args.dry_run:
                    fixed += 1
                    extra = f", дублей склеено: {merged}" if merged else ""
                    print(f"  будет пересчитана: {title}{extra}")
                    continue
                try:
                    pipeline.apply_edits(
                        row["id"],
                        lines,
                        actor="cli:reprice",
                        note="пересчёт по действующей ставке",
                        allow_sent=args.include_sent,
                    )
                    fixed += 1
                    print(f"  пересчитана: {title}")
                except Exception as exc:  # noqa: BLE001 - один сбой не должен останавливать остальные
                    errors += 1
                    print(f"  ОШИБКА {title}: {exc}")
    print(
        f"\nснимков со старой ставкой: {total}; пересчитано: {fixed}; "
        f"отправленных пропущено: {skipped_sent}; без позиций в прайсе: {skipped_missing}; "
        f"ошибок: {errors}"
    )
    return 1 if errors else 0


def cmd_restore(args: argparse.Namespace) -> int:
    """Восстановление базы из копии. Требует остановленного сервиса и --yes."""
    from .tenancy import TenantRegistry

    source = Path(args.file)
    if not source.exists():
        print(f"файла нет: {source}")
        return 2
    integrity = _integrity(source)
    if integrity != "ok":
        print(f"копия повреждена: {integrity[:200]}")
        return 2

    target = settings.db_path
    if args.tenant:
        registry = TenantRegistry(settings.tenants_db_path, settings.db_path)
        tenant = registry.get(args.tenant)
        if tenant is None:
            print(f"клиент не найден: {args.tenant}")
            return 2
        target = Path(tenant["db_path"])

    print(f"копия:   {source}")
    print(f"цель:    {target}")
    if not args.yes:
        print("проверка пройдена. Остановите сервис и повторите с --yes")
        return 2

    if target.exists():
        safety = target.with_name(f"{target.stem}.before-restore-{datetime.now():%Y%m%d-%H%M%S}.sqlite3")
        _copy_db(target, safety)
        print(f"страховочная копия: {safety}")
    for suffix in ("-wal", "-shm"):
        Path(str(target) + suffix).unlink(missing_ok=True)

    _copy_db(source, target)
    check = _integrity(target)
    if check != "ok":
        print(f"ВНИМАНИЕ: после восстановления integrity_check = {check[:200]}")
        return 1
    print("восстановлено, целостность ok")
    return 0



def cmd_mail_seed(args: argparse.Namespace) -> int:
    """Кладёт демо-заявки в отдельную папку ящика. Входящие не затрагиваются."""
    from .demo_letters import LETTERS, build_raws

    raws = build_raws(settings.imap_user)
    try:
        mailbox = _mailbox()
        mailbox.ensure_folder(args.folder)
        added = mailbox.append(args.folder, raws)
    except MailError as exc:
        print(f"почта недоступна: {exc}")
        return 2

    print(f"в папку {args.folder} добавлено {added} писем (входящие не тронуты)")
    for letter in LETTERS:
        print(f"  · {letter['subject']} — {letter['sender'][:40]}")
    print(f"\nдальше: KPBOT_IMAP_FOLDER='{args.folder}' python -m kpbot.cli poll --limit 5")
    return 0


def cmd_mail_preview(args: argparse.Namespace) -> int:
    """Показывает, что бот увидит в письмах. Ничего не пишет в БД и не меняет ящик."""
    store = Store(settings.db_path)
    pipeline = Pipeline(store, settings)
    pipeline.ensure_price_list()
    pipeline.price_index()  # прогреваем кэш индекса

    try:
        messages = _mailbox().fetch_recent(
            args.limit, unseen_only=args.unseen, readonly=True, subject_contains=args.search
        )
    except MailError as exc:
        print(f"почта недоступна: {exc}")
        return 2

    if not messages:
        print("писем не найдено")
        return 0

    print(f"просмотр {len(messages)} писем · ящик только для чтения · в базу ничего не пишется\n")
    for uid, raw in messages:
        try:
            parsed = parse_eml(raw)
        except ValueError as exc:
            print(f"· uid {uid}: пропущено — {exc}\n")
            continue

        lines, quote, is_request = pipeline.analyze(parsed.text)
        print(f"· uid {uid} · {(parsed.sender or '—')[:45]}")
        print(f"  тема: {(parsed.subject or '—')[:70]}")
        if not is_request:
            print("  не заявка: ни одной позиции из прайса\n")
            continue
        if not lines:
            print("  заявка без количества: разобрать не удалось, нужно человеку\n")
            continue

        print(f"  строк найдено: {len(lines)} · в расчёте: {len(quote.lines)} · "
              f"сумма: {quote.total} ₽ · статус: {status_for(quote).value}")
        for line in lines[:8]:
            quantity = f"{line.qty} {line.unit}" if line.qty is not None else "—"
            print(f"    - {line.raw_text[:44]!r} × {quantity} "
                  f"→ {line.status.value} ({line.match_score:.2f})")
        if len(lines) > 8:
            print(f"    … ещё {len(lines) - 8}")
        print()
    return 0


def main(argv: list[str] | None = None) -> int:
    from .logs import register_settings_secrets, setup_logging

    # Консоль Windows не умеет часть символов (→, ≥): не падаем на --help.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(errors="replace")

    setup_logging()
    register_settings_secrets(settings)
    parser = argparse.ArgumentParser(prog="kpbot", description="заявка из письма → КП")
    sub = parser.add_subparsers(dest="command", required=True)

    seed = sub.add_parser("seed", help="создать демо-прайс и письма")
    seed.set_defaults(func=cmd_seed)

    cabinet_demo = sub.add_parser("cabinet-demo", help="создать демо-клиента личного кабинета")
    cabinet_demo.set_defaults(func=cmd_cabinet_demo)

    demo_stand = sub.add_parser("demo-stand", help="демо-стенд на номенклатуре клиента")
    demo_stand.add_argument("--price", default="", help="файл выгрузки из 1С (xlsx/csv)")
    demo_stand.add_argument("--letters", type=int, default=6)
    demo_stand.add_argument("--seed", type=int, default=42)
    demo_stand.add_argument("--reset", action="store_true", help="удалить прежние демо-заявки")
    demo_stand.set_defaults(func=cmd_demo_stand)

    demo = sub.add_parser("demo", help="прогнать сквозной сценарий на демо-письмах")
    demo.add_argument("--fresh", action="store_true", help="удалить базу и артефакты перед прогоном")
    demo.set_defaults(func=cmd_demo)

    serve = sub.add_parser("serve", help="поднять веб-интерфейс и API")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.set_defaults(func=cmd_serve)

    price = sub.add_parser("price", help="перезагрузить прайс из файла")
    price.add_argument("path", nargs="?", default="")
    price.set_defaults(func=cmd_price)

    mail_check = sub.add_parser("mail-check", help="проверить доступ к почте (только чтение)")
    mail_check.set_defaults(func=cmd_mail_check)

    mail_status = sub.add_parser("mail-status", help="диагностика настроек почты без сети")
    mail_status.set_defaults(func=cmd_mail_status)

    oauth_login = sub.add_parser("oauth-login", help="получить OAuth-токен Gmail (XOAUTH2)")
    oauth_login.add_argument("--port", type=int, default=settings.oauth_redirect_port)
    oauth_login.add_argument("--no-browser", action="store_true", help="не открывать браузер")
    oauth_login.add_argument("--tenant", default="", help="код клиента: свой OAuth-клиент и свой токен")
    oauth_login.set_defaults(func=cmd_oauth_login)

    poll = sub.add_parser("poll", help="забрать новые письма из почты и разобрать их")
    poll.add_argument("--limit", type=int, default=settings.imap_limit)
    poll.add_argument("--dry-run", action="store_true", help="только показать состояние ящика")
    poll.add_argument(
        "--all-tenants",
        action="store_true",
        help="обойти все активные базы клиентов: у каждого свой ящик из его настроек",
    )
    poll.set_defaults(func=cmd_poll)

    mail_setup = sub.add_parser("mail-setup", help="сохранить ящик клиента (mail_imap_*) в его базе")
    mail_setup.add_argument("--tenant", default="", help="код клиента; без него — основная база")
    mail_setup.add_argument("--host", required=True)
    mail_setup.add_argument("--port", type=int, default=993)
    mail_setup.add_argument("--user", required=True)
    mail_setup.add_argument("--folder", default="INBOX")
    mail_setup.add_argument("--password", default="", help="без флага спросим скрыто")
    mail_setup.add_argument("--oauth-client-id", default="", help="OAuth-клиент клиента (Desktop app)")
    mail_setup.add_argument("--oauth-client-secret", default="", help="секрет клиента; хранится зашифрованным")
    mail_setup.set_defaults(func=cmd_mail_setup)

    preview = sub.add_parser("mail-preview", help="показать разбор писем без записи в базу")
    preview.add_argument("--limit", type=int, default=3)
    preview.add_argument("--unseen", action="store_true", help="только непрочитанные")
    preview.add_argument("--search", default="", help='фильтр по теме письма, например "Заявка"')
    preview.set_defaults(func=cmd_mail_preview)

    mail_seed = sub.add_parser("mail-seed", help="положить демо-заявки в отдельную папку ящика")
    mail_seed.add_argument("--folder", default="kpbot-test")
    mail_seed.set_defaults(func=cmd_mail_seed)

    one_c_check = sub.add_parser("1c-check", help="проверить доступ к 1С по OData")
    one_c_check.set_defaults(func=cmd_one_c_check)

    one_c_setup = sub.add_parser("1c-setup", help="мастер подключения к 1С: диагностика и запись настроек")
    one_c_setup.add_argument("--url", default="", help="адрес базы, например https://host/base")
    one_c_setup.add_argument("--user", default="", help="пользователь OData")
    one_c_setup.add_argument("--password", default="", help="пароль; без флага спросим скрыто")
    one_c_setup.add_argument("--service-url", default="", help="адрес HTTP-сервиса для записи")
    one_c_setup.add_argument("--save", action="store_true", help="записать настройки в .env")
    one_c_setup.add_argument("--json", action="store_true", help="отчёт в JSON")
    one_c_setup.add_argument(
        "--timeout", type=float, default=60.0, help="таймаут одного запроса к 1С, секунд"
    )
    one_c_setup.set_defaults(func=cmd_one_c_setup)

    one_c_stock = sub.add_parser("1c-stock", help="забрать остатки из 1С в базу")
    one_c_stock.add_argument("--limit", type=int, default=1000)
    one_c_stock.add_argument(
        "--source",
        choices=("auto", "register", "documents"),
        default="auto",
        help="auto — регистр, при отказе документы (по умолчанию); register — только регистр; "
             "documents — приход минус расход по документам",
    )
    one_c_stock.set_defaults(func=cmd_one_c_stock)

    one_c_order = sub.add_parser("1c-order", help="создать «Заказ клиента» в 1С по расчёту заявки")
    one_c_order.add_argument("--rfq", dest="rfq_id", default="", help="id заявки; по умолчанию последняя")
    one_c_order.add_argument("--counterparty", default="", help="Ref_Key контрагента (необязательно)")
    one_c_order.add_argument("--post", action="store_true", help="провести документ после записи")
    one_c_order.set_defaults(func=cmd_one_c_order)

    one_c_invoice = sub.add_parser("1c-invoice", help="создать «Счёт на оплату» в 1С по расчёту")
    one_c_invoice.add_argument("--rfq", dest="rfq_id", default="", help="id заявки; по умолчанию последняя")
    one_c_invoice.add_argument("--counterparty", default="", help="Ref_Key контрагента из 1С")
    one_c_invoice.add_argument("--force", action="store_true", help="выгрузить повторно, если счёт уже создан")
    one_c_invoice.add_argument("--post", action="store_true", help="провести документ после записи")
    one_c_invoice.add_argument(
        "--via",
        choices=("auto", "service", "odata"),
        default="auto",
        help="auto — HTTP-сервис, если задан KPBOT_ONE_C_SERVICE_URL, иначе OData",
    )
    one_c_invoice.set_defaults(func=cmd_one_c_invoice)

    for name, func, help_text in (
        ("1c-post", cmd_one_c_post, "провести документ 1С по Ref_Key"),
        ("1c-unpost", cmd_one_c_unpost, "отменить проведение документа 1С"),
    ):
        command = sub.add_parser(name, help=help_text)
        command.add_argument("--ref", required=True, help="Ref_Key документа")
        command.add_argument(
            "--entity",
            default="Document_СчетНаОплатуПокупателю",
            help="имя сущности OData",
        )
        command.set_defaults(func=func)

    one_c_show = sub.add_parser("1c-show", help="показать объект 1С по Ref_Key")
    one_c_show.add_argument("--ref", required=True)
    one_c_show.add_argument("--entity", default="Document_СчетНаОплатуПокупателю")
    one_c_show.add_argument("--select", default="", help="список полей через запятую")
    one_c_show.set_defaults(func=cmd_one_c_show)

    one_c_delete = sub.add_parser("1c-delete", help="удалить объект 1С по Ref_Key")
    one_c_delete.add_argument("--ref", required=True)
    one_c_delete.add_argument("--entity", default="Document_СчетНаОплатуПокупателю")
    one_c_delete.add_argument("--yes", action="store_true", help="подтвердить удаление")
    one_c_delete.set_defaults(func=cmd_one_c_delete)

    one_c_price = sub.add_parser("1c-price", help="забрать цены из 1С в прайс")
    one_c_price.add_argument("--limit", type=int, default=5000)
    one_c_price.add_argument("--apply", action="store_true", help="записать в прайс, иначе только показать")
    one_c_price.set_defaults(func=cmd_one_c_price)

    backup = sub.add_parser("backup", help="сделать копию базы и удалить старые")
    backup.add_argument("--keep", type=int, default=7, help="сколько копий хранить")
    backup.add_argument("--all", action="store_true", help="все клиенты, не только основная база")
    backup.set_defaults(func=cmd_backup)

    reprice = sub.add_parser(
        "reprice-legacy", help="пересчитать снимки КП со ставкой 20/18%% по действующей"
    )
    reprice.add_argument("--all", action="store_true", help="все клиенты, не только основная база")
    reprice.add_argument(
        "--include-sent", action="store_true", help="включая отправленные (вернутся в работу)"
    )
    reprice.add_argument("--dry-run", action="store_true", help="только показать, ничего не менять")
    reprice.set_defaults(func=cmd_reprice_legacy)

    restore = sub.add_parser("restore", help="восстановить базу из копии (сервис остановить)")
    restore.add_argument("--file", required=True, help="путь к копии .sqlite3")
    restore.add_argument("--tenant", default="", help="код клиента; пусто — основная база")
    restore.add_argument("--yes", action="store_true", help="подтвердить замену базы")
    restore.set_defaults(func=cmd_restore)

    report = sub.add_parser("pilot-report", help="HTML-отчёт пилота для клиента")
    report.add_argument("--days", type=int, default=30)
    report.add_argument("--tenant", default="", help="код клиента; пусто — основная база")
    report.add_argument("--out", default="", help="куда сохранить HTML")
    report.set_defaults(func=cmd_pilot_report)

    purge = sub.add_parser("purge", help="удалить заявки старше срока хранения")
    purge.add_argument("--days", type=int, default=90)
    purge.add_argument("--tenant", default="", help="код клиента; пусто — основная база")
    purge.add_argument("--all", action="store_true", help="все клиенты")
    purge.add_argument("--yes", action="store_true", help="действительно удалить")
    purge.set_defaults(func=cmd_purge)

    evaluate_cmd = sub.add_parser("eval", help="замерить качество разбора на размеченных письмах")
    evaluate_cmd.add_argument("--verbose", "-v", action="store_true")
    evaluate_cmd.set_defaults(func=cmd_eval)

    tg_info = sub.add_parser("telegram-info", help="показать бота и чаты, писавшие ему")
    tg_info.add_argument("--save", action="store_true", help="записать chat_id в .env")
    tg_info.set_defaults(func=cmd_telegram_info)

    tg_test = sub.add_parser("telegram-test", help="отправить тестовое уведомление")
    tg_test.set_defaults(func=cmd_telegram_test)

    max_info = sub.add_parser("max-info", help="показать бота MAX и тех, кто ему писал")
    max_info.add_argument("--save", action="store_true", help="записать user_id в .env")
    max_info.set_defaults(func=cmd_max_info)

    max_test = sub.add_parser("max-test", help="отправить тестовое уведомление в MAX")
    max_test.set_defaults(func=cmd_max_test)

    costs = sub.add_parser("costs", help="расход токенов и рублей на разбор писем")
    costs.set_defaults(func=cmd_costs)

    user_add = sub.add_parser("user-add", help="добавить пользователя (менеджера или админа)")
    user_add.add_argument("--email", required=True)
    user_add.add_argument("--role", default="manager", choices=("manager", "admin"))
    user_add.add_argument("--name", default="")
    user_add.add_argument("--password", default="", help="необязательно: иначе спросим скрыто")
    user_add.set_defaults(func=cmd_user_add)

    retry = sub.add_parser("retry-outbox", help="повторить отправку писем из очереди")
    retry.add_argument("--limit", type=int, default=20)
    retry.add_argument("--all", action="store_true", help="обойти все базы клиентов")
    retry.set_defaults(func=cmd_retry_outbox)

    alert = sub.add_parser("alert", help="служебное сообщение в Telegram и MAX")
    alert.add_argument("--text", default="")
    alert.set_defaults(func=cmd_alert)

    users_cmd = sub.add_parser("users", help="список пользователей")
    users_cmd.set_defaults(func=cmd_users)

    export_1c = sub.add_parser("export-1c", help="выгрузить заявку в файл для 1С и проверить формат")
    export_1c.add_argument("rfq_id", nargs="?", default="")
    export_1c.add_argument("--out", default="")
    export_1c.add_argument("--csv", action="store_true", help="выгрузить CSV вместо Excel")
    export_1c.set_defaults(func=cmd_export_1c)

    send_kp = sub.add_parser("send-kp", help="отправить готовое КП клиенту письмом")
    send_kp.add_argument("rfq_id")
    send_kp.add_argument("--to", default="")
    send_kp.add_argument("--body", default="")
    send_kp.set_defaults(func=cmd_send_kp)

    smtp_setup = sub.add_parser("smtp-setup", help="прописать SMTP в .env (пароль спрашивается скрыто)")
    smtp_setup.add_argument("--user", required=True, help="полный адрес почты")
    smtp_setup.add_argument("--host", default="smtp.rambler.ru")
    smtp_setup.add_argument("--port", type=int, default=465)
    smtp_setup.add_argument("--security", default="ssl", choices=("ssl", "starttls", "none"))
    smtp_setup.add_argument("--sender", default="")
    smtp_setup.add_argument("--env", default="")
    smtp_setup.set_defaults(func=cmd_smtp_setup)

    smtp_check = sub.add_parser("smtp-check", help="проверить настройки отправки почты")
    smtp_check.set_defaults(func=cmd_smtp_check)

    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
