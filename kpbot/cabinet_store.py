"""Данные личного кабинета клиента (B2B-портал покупателя).

Живёт в базе поставщика (tenant): у каждой установки/клиента поставщика своя
база, поэтому данные покупателей физически разделены. Внутри базы доступ
всегда ограничен company_id из сессии.

Покупатель (компания) — тот, кто закупается у поставщика. У компании несколько
пользователей: client_admin (финансы) и client_manager (каталог и заказы).
"""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import threading
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .users import check_role, hash_password, verify_password
from .validate import check_inn, check_kpp


def local_today():
    """Сегодняшняя дата по часовому поясу интерфейса (МСК), а не по UTC.

    Номер заказа «ЛК-ГГГГММДД-NNN» и акт сверки — документы для человека:
    вечерний заказ по UTC не должен попадать во вчерашний день.
    """
    from .config import settings

    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo(settings.timezone or "Europe/Moscow")).date()
    except Exception:  # noqa: BLE001 - нет tzdata/опечатка: UTC лучше падения
        return datetime.now(timezone.utc).date()


def local_date(value: object) -> str:
    """Дата ISO-времени из базы по часовому поясу интерфейса: «2026-11-29»."""
    text = str(value or "")
    if not text:
        return ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text[:10]
    if parsed.tzinfo is None:
        return parsed.date().isoformat()
    try:
        from zoneinfo import ZoneInfo

        from .config import settings

        return parsed.astimezone(ZoneInfo(settings.timezone or "Europe/Moscow")).date().isoformat()
    except Exception:  # noqa: BLE001
        return parsed.astimezone(timezone.utc).date().isoformat()

CLIENT_ROLES = ("client_admin", "client_manager")
ORDER_STATUSES = ("pending", "processing", "shipped", "cancelled")
ORDER_STATUS_LABELS = {
    "pending": "Ожидает",
    "processing": "В обработке",
    "shipped": "Отгружен",
    "cancelled": "Отменён",
}

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS cabinet_companies(
    id                TEXT PRIMARY KEY,
    name              TEXT NOT NULL,
    inn               TEXT NOT NULL DEFAULT '',
    kpp               TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'active',
    balance           TEXT NOT NULL DEFAULT '0',
    credit_limit      TEXT NOT NULL DEFAULT '0',
    debt              TEXT NOT NULL DEFAULT '0',
    finance_updated_at TEXT,
    created_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cabinet_users(
    id            TEXT PRIMARY KEY,
    company_id    TEXT NOT NULL,
    email         TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL DEFAULT '',
    role          TEXT NOT NULL DEFAULT 'client_manager',
    salt          TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    deleted_at    TEXT,
    password_changed_at TEXT,
    FOREIGN KEY(company_id) REFERENCES cabinet_companies(id)
);

CREATE TABLE IF NOT EXISTS cabinet_prices(
    company_id TEXT NOT NULL,
    sku        TEXT NOT NULL,
    price      TEXT NOT NULL,
    PRIMARY KEY(company_id, sku)
);

CREATE TABLE IF NOT EXISTS cabinet_packs(
    sku      TEXT PRIMARY KEY,
    pack_qty INTEGER NOT NULL DEFAULT 1
);

-- Одноразовые ссылки «забыли пароль»: в базе только хеш токена
CREATE TABLE IF NOT EXISTS cabinet_password_resets(
    token_hash TEXT PRIMARY KEY,
    user_id    TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at    TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(user_id) REFERENCES cabinet_users(id)
);

CREATE TABLE IF NOT EXISTS cabinet_order_events(
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id   TEXT NOT NULL,
    company_id TEXT NOT NULL,
    status     TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_order_events_company ON cabinet_order_events(company_id, id);

CREATE TABLE IF NOT EXISTS cabinet_cart(
    user_id    TEXT NOT NULL,
    sku        TEXT NOT NULL,
    qty        INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(user_id, sku)
);

CREATE TABLE IF NOT EXISTS cabinet_orders(
    id         TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    created_by TEXT NOT NULL,
    number     TEXT NOT NULL UNIQUE,
    status     TEXT NOT NULL DEFAULT 'pending',
    comment    TEXT NOT NULL DEFAULT '',
    total      TEXT NOT NULL DEFAULT '0',
    rfq_id     TEXT,
    quote_id   TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(company_id) REFERENCES cabinet_companies(id)
);

CREATE TABLE IF NOT EXISTS cabinet_order_lines(
    order_id TEXT NOT NULL,
    sku      TEXT NOT NULL,
    name     TEXT NOT NULL,
    unit     TEXT NOT NULL DEFAULT '',
    qty      INTEGER NOT NULL,
    price    TEXT NOT NULL,
    amount   TEXT NOT NULL,
    FOREIGN KEY(order_id) REFERENCES cabinet_orders(id)
);

CREATE INDEX IF NOT EXISTS cabinet_orders_company ON cabinet_orders(company_id, created_at);
"""


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _number(value: object, default: str = "0") -> str:
    try:
        return format(Decimal(str(value)).normalize(), "f")
    except (InvalidOperation, ValueError, TypeError):
        return default


# Схема на файл — один раз за жизнь процесса (см. CabinetStore.init_schema).
_INIT_LOCK = threading.Lock()
_INITIALIZED: set[str] = set()


class CabinetStore:
    """SQLite-хранилище ЛК: компании, пользователи, корзина, заказы."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def init_schema(self) -> None:
        # Схема на файл применяется один раз за жизнь процесса. Без этого
        # каждый вызов (а их на страницу несколько) гонял весь DDL и ALTER,
        # брал блокировку записи и мог дать «database is locked» под нагрузкой.
        key = str(self.path.resolve())
        with _INIT_LOCK:
            if key in _INITIALIZED and self.path.exists():
                return
            _INITIALIZED.discard(key)
            with closing(self._connect()) as conn, conn:
                conn.executescript(SCHEMA)
                # базы, созданные до появления поля, получают его мягкой миграцией
                try:
                    conn.execute("ALTER TABLE cabinet_users ADD COLUMN password_changed_at TEXT")
                except sqlite3.OperationalError:
                    pass
                try:
                    conn.execute("ALTER TABLE cabinet_orders ADD COLUMN quote_id TEXT")
                except sqlite3.OperationalError:
                    pass
                # единица измерения нужна в счёте/УПД: без неё документ формально
                # неполный, а старая схема её не хранила
                try:
                    conn.execute(
                        "ALTER TABLE cabinet_order_lines ADD COLUMN unit TEXT NOT NULL DEFAULT ''"
                    )
                except sqlite3.OperationalError:
                    pass
            _INITIALIZED.add(key)

    # ---------- компании ----------

    def create_company(self, name: str, *, inn: str = "", kpp: str = "", status: str = "active") -> dict:
        self.init_schema()
        # ИНН и КПП покупателя печатаются в счёте и УПД: формат проверяем здесь,
        # чтобы «77000000» или «ИНН-нет» не уехали клиенту в документе.
        inn_value, _ = check_inn(inn)
        kpp_value = check_kpp(kpp)
        company_id = uuid.uuid4().hex
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO cabinet_companies(id, name, inn, kpp, status, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (company_id, name.strip() or "Клиент", inn_value, kpp_value, status, _utcnow()),
            )
        return self.company(company_id) or {}

    def company(self, company_id: str) -> dict | None:
        self.init_schema()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM cabinet_companies WHERE id = ?", (company_id,)
            ).fetchone()
        return dict(row) if row else None

    def list_companies(self) -> list[dict]:
        self.init_schema()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM cabinet_companies ORDER BY created_at DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def update_finance(
        self,
        company_id: str,
        *,
        balance: object | None = None,
        credit_limit: object | None = None,
        debt: object | None = None,
        status: str | None = None,
    ) -> None:
        values: dict[str, object] = {}
        if balance is not None:
            values["balance"] = _number(balance)
        if credit_limit is not None:
            values["credit_limit"] = _number(credit_limit)
        if debt is not None:
            values["debt"] = _number(debt)
        if status in ("active", "blocked"):
            values["status"] = status
        if not values:
            return
        values["finance_updated_at"] = _utcnow()
        assignments = ", ".join(f"{key} = ?" for key in values)
        with closing(self._connect()) as conn, conn:
            conn.execute(
                f"UPDATE cabinet_companies SET {assignments} WHERE id = ?",
                (*values.values(), company_id),
            )

    def update_company(
        self, company_id: str, *, name: str | None = None,
        inn: str | None = None, kpp: str | None = None,
    ) -> None:
        """Правит реквизиты клиента.

        Нужно, потому что реквизиты уходят в счёт и УПД: опечатка в ИНН,
        допущенная при создании клиента, иначе остаётся в документах навсегда.
        Пустое значение не переданного поля сохраняется как есть.
        """
        values: dict[str, object] = {}
        if name is not None:
            cleaned = name.strip()
            if not cleaned:
                raise ValueError("название компании не может быть пустым")
            values["name"] = cleaned[:200]
        if inn is not None:
            values["inn"], _ = check_inn(inn)
        if kpp is not None:
            values["kpp"] = check_kpp(kpp)
        if not values:
            return
        assignments = ", ".join(f"{key} = ?" for key in values)
        with closing(self._connect()) as conn, conn:
            conn.execute(
                f"UPDATE cabinet_companies SET {assignments} WHERE id = ?",
                (*values.values(), company_id),
            )

    def set_company_status(self, company_id: str, status: str) -> None:
        if status not in ("active", "blocked"):
            raise ValueError("статус компании: active или blocked")
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE cabinet_companies SET status = ?, finance_updated_at = ? WHERE id = ?",
                (status, _utcnow(), company_id),
            )

    def delete_company(self, company_id: str) -> None:
        """Удаляет компанию вместе с её пользователями.

        Нужно только для отката неудачного создания: админка создаёт компанию и
        первого пользователя двумя записями, и если вторая падает, компания без
        единого входа остаётся в списке. Компанию с заказами не трогаем — это уже
        история, её удаляют осознанно, а не как побочный эффект ошибки.
        """
        with closing(self._connect()) as conn, conn:
            orders = conn.execute(
                "SELECT COUNT(*) AS c FROM cabinet_orders WHERE company_id = ?", (company_id,)
            ).fetchone()["c"]
            if orders:
                raise ValueError("у компании есть заказы — удаление отменено")
            conn.execute("DELETE FROM cabinet_users WHERE company_id = ?", (company_id,))
            conn.execute("DELETE FROM cabinet_companies WHERE id = ?", (company_id,))

    # ---------- пользователи ЛК ----------

    def create_user(
        self,
        company_id: str,
        *,
        email: str,
        password: str,
        role: str = "client_manager",
        name: str = "",
    ) -> dict:
        self.init_schema()
        email = (email or "").strip().lower()
        if "@" not in email:
            raise ValueError("нужен корректный e-mail")
        if len(password or "") < 8:
            raise ValueError("пароль короче 8 символов")
        if role not in CLIENT_ROLES:
            raise ValueError("роль: client_admin или client_manager")
        salt, digest = hash_password(password)
        user_id = uuid.uuid4().hex
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO cabinet_users(id, company_id, email, name, role, salt,"
                " password_hash, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (user_id, company_id, email, name.strip(), role, salt, digest, _utcnow()),
            )
        return self.user_by_id(user_id) or {}

    def authenticate(self, email: str, password: str) -> dict | None:
        self.init_schema()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM cabinet_users WHERE email = ? AND deleted_at IS NULL",
                ((email or "").strip().lower(),),
            ).fetchone()
        if row is None:
            # Тайминг-выравнивание: неизвестный email не должен отвечать быстрее
            # существующего с неверным паролем, иначе логин выдаёт наличие учётки.
            verify_password(password, "0" * 32, "0" * 64)
            return None
        if not verify_password(password, row["salt"], row["password_hash"]):
            return None
        user = dict(row)
        user.pop("salt", None)
        user.pop("password_hash", None)
        return user

    def user_by_email(self, email: str) -> dict | None:
        self.init_schema()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM cabinet_users WHERE email = ? AND deleted_at IS NULL",
                ((email or "").strip().lower(),),
            ).fetchone()
        if row is None:
            return None
        user = dict(row)
        user.pop("salt", None)
        user.pop("password_hash", None)
        return user

    def create_password_reset(self, user_id: str, ttl_minutes: int = 60) -> str:
        """Одноразовая ссылка «забыли пароль». В базе хранится только хеш."""
        token = secrets.token_urlsafe(32)
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        expires = (
            datetime.now(timezone.utc) + timedelta(minutes=max(5, int(ttl_minutes)))
        ).isoformat()
        self.init_schema()
        with closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM cabinet_password_resets WHERE user_id = ?", (user_id,))
            conn.execute(
                "INSERT INTO cabinet_password_resets(token_hash, user_id, expires_at, created_at)"
                " VALUES (?, ?, ?, ?)",
                (digest, user_id, expires, _utcnow()),
            )
        return token

    def password_reset_valid(self, token: str) -> bool:
        """Ссылка ещё жива? Нужно, чтобы не показывать форму по битой ссылке."""
        if not token:
            return False
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        self.init_schema()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT 1 FROM cabinet_password_resets"
                " WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?",
                (digest, _utcnow()),
            ).fetchone()
        return row is not None

    def consume_password_reset(self, token: str) -> str | None:
        """Проверяет токен и гасит его. Возвращает id пользователя или None."""
        if not token:
            return None
        digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        self.init_schema()
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT user_id FROM cabinet_password_resets"
                " WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?",
                (digest, _utcnow()),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE cabinet_password_resets SET used_at = ? WHERE token_hash = ?",
                (_utcnow(), digest),
            )
            return row["user_id"]

    def set_password(self, user_id: str, password: str) -> None:
        """Меняет пароль и обрывает ранее выданные cookie (password_changed_at)."""
        if len(password or "") < 8:
            raise ValueError("пароль короче 8 символов")
        salt, digest = hash_password(password)
        self.init_schema()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE cabinet_users SET salt = ?, password_hash = ?, password_changed_at = ?"
                " WHERE id = ?",
                (salt, digest, _utcnow(), user_id),
            )

    def user_by_id(self, user_id: str) -> dict | None:
        self.init_schema()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM cabinet_users WHERE id = ? AND deleted_at IS NULL", (user_id,)
            ).fetchone()
        if row is None:
            return None
        user = dict(row)
        user.pop("salt", None)
        user.pop("password_hash", None)
        return user

    def list_users(self, company_id: str, include_blocked: bool = False) -> list[dict]:
        """Пользователи компании. include_blocked — вместе с заблокированными.

        Админке нужны обе половины: активных она показывает с кнопкой
        «Заблокировать», а заблокированных — с «Вернуть». Без второго списка
        блокировка необратима (и уволенный по ошибке остаётся без доступа навсегда).
        """
        self.init_schema()
        sql = (
            "SELECT id, email, name, role, created_at, deleted_at FROM cabinet_users"
            " WHERE company_id = ?"
        )
        if not include_blocked:
            sql += " AND deleted_at IS NULL"
        sql += " ORDER BY role, email"
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, (company_id,)).fetchall()
        return [dict(row) for row in rows]

    def delete_user(self, user_id: str) -> None:
        """Блокирует пользователя кабинета: вход закрывается, история заказов остаётся."""
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE cabinet_users SET deleted_at = ? WHERE id = ?", (_utcnow(), user_id))

    def restore_user(self, user_id: str) -> dict | None:
        """Возвращает заблокированного пользователя кабинета (или None)."""
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT id, email, name, role, company_id FROM cabinet_users"
                " WHERE id = ? AND deleted_at IS NOT NULL",
                (user_id,),
            ).fetchone()
            if row is None:
                return None
            conn.execute("UPDATE cabinet_users SET deleted_at = NULL WHERE id = ?", (user_id,))
        return dict(row)

    # ---------- персональные цены и кратность ----------

    def set_price(self, company_id: str, sku: str, price: object) -> None:
        """Персональная цена: пустая, отрицательная и «не число» не сохраняются.

        Раньше в таблицу попадало что угодно, а корзина клиента считала сумму этим
        значением и падала страницей 500 — то есть ошибка поставщика выключала
        покупателю оформление заказа.
        """
        value_in = str(price if price is not None else "").strip()
        try:
            amount = Decimal(value_in)
        except (InvalidOperation, ValueError) as exc:
            raise ValueError(f"цена «{value_in[:20]}» — не число") from exc
        if not amount.is_finite():
            raise ValueError(f"цена «{value_in[:20]}» — не конечное число")
        if amount < 0:
            raise ValueError(f"цена {amount} не может быть отрицательной")
        value = format(amount.normalize(), "f")
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO cabinet_prices(company_id, sku, price) VALUES (?, ?, ?)"
                " ON CONFLICT(company_id, sku) DO UPDATE SET price = excluded.price",
                (company_id, sku, value),
            )

    def price_map(self, company_id: str) -> dict[str, str]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT sku, price FROM cabinet_prices WHERE company_id = ?", (company_id,)
            ).fetchall()
        return {row["sku"]: row["price"] for row in rows}

    def set_pack(self, sku: str, qty: int) -> None:
        qty = max(1, int(qty))
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO cabinet_packs(sku, pack_qty) VALUES (?, ?)"
                " ON CONFLICT(sku) DO UPDATE SET pack_qty = excluded.pack_qty",
                (sku, qty),
            )

    def pack_map(self) -> dict[str, int]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT sku, pack_qty FROM cabinet_packs").fetchall()
        return {row["sku"]: int(row["pack_qty"]) for row in rows}

    # ---------- корзина ----------

    def cart_items(self, user_id: str) -> list[dict]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT sku, qty FROM cabinet_cart WHERE user_id = ? ORDER BY created_at", (user_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def cart_qty(self, user_id: str, sku: str) -> int:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT qty FROM cabinet_cart WHERE user_id = ? AND sku = ?", (user_id, sku)
            ).fetchone()
        return int(row["qty"]) if row else 0

    def set_cart_qty(self, user_id: str, sku: str, qty: int) -> None:
        qty = int(qty)
        with closing(self._connect()) as conn, conn:
            if qty <= 0:
                conn.execute(
                    "DELETE FROM cabinet_cart WHERE user_id = ? AND sku = ?", (user_id, sku)
                )
            else:
                conn.execute(
                    "INSERT INTO cabinet_cart(user_id, sku, qty, created_at) VALUES (?, ?, ?, ?)"
                    " ON CONFLICT(user_id, sku) DO UPDATE SET qty = excluded.qty",
                    (user_id, sku, qty, _utcnow()),
                )

    def clear_cart(self, user_id: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM cabinet_cart WHERE user_id = ?", (user_id,))

    # ---------- заказы ----------

    def next_number(self) -> str:
        """Следующий номер «ЛК-ГГГГММДД-NNN».

        Считаем по максимальному уже выданному, а не по COUNT(*): удаление
        заказа не должно приводить к повторной выдаче его номера. Дата в номере
        — по часовому поясу интерфейса, иначе вечерний заказ получал вчерашнюю.
        """
        day = local_today().strftime("%Y%m%d")
        prefix = f"ЛК-{day}-"
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT number FROM cabinet_orders WHERE number LIKE ?", (f"{prefix}%",)
            ).fetchall()
        last = 0
        for row in rows:
            suffix = str(row["number"])[len(prefix):]
            if suffix.isdigit():
                last = max(last, int(suffix))
        return f"{prefix}{last + 1:03d}"

    def create_order(
        self,
        *,
        company_id: str,
        created_by: str,
        number: str,
        comment: str,
        total: str,
        lines: list[dict],
        rfq_id: str = "",
        quote_id: str = "",
    ) -> dict:
        order_id = uuid.uuid4().hex
        now = _utcnow()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO cabinet_orders(id, company_id, created_by, number, status, comment,"
                " total, rfq_id, quote_id, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)",
                (order_id, company_id, created_by, number, comment, total, rfq_id, quote_id, now, now),
            )
            conn.executemany(
                "INSERT INTO cabinet_order_lines(order_id, sku, name, unit, qty, price, amount)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        order_id,
                        line["sku"],
                        line["name"],
                        str(line.get("unit") or "")[:40],
                        line["qty"],
                        line["price"],
                        line["amount"],
                    )
                    for line in lines
                ],
            )
        return self.order(order_id) or {}

    def attach_rfq(self, order_id: str, *, rfq_id: str, quote_id: str) -> None:
        """Связывает заказ с заявкой поставщика и снимком расчёта.

        Нужно, чтобы документы клиента (счёт, УПД) брали итоги из того расчёта,
        который был на момент заказа, а не из последней правки заявки.
        """
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE cabinet_orders SET rfq_id = ?, quote_id = ?, updated_at = ? WHERE id = ?",
                (rfq_id, quote_id, _utcnow(), order_id),
            )

    def delete_order(self, order_id: str) -> None:
        """Откат только что созданного заказа, если заявку создать не удалось."""
        with closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM cabinet_order_lines WHERE order_id = ?", (order_id,))
            conn.execute("DELETE FROM cabinet_orders WHERE id = ?", (order_id,))

    def order(self, order_id: str) -> dict | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM cabinet_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if row is None:
                return None
            lines = conn.execute(
                "SELECT sku, name, unit, qty, price, amount FROM cabinet_order_lines"
                " WHERE order_id = ? ORDER BY rowid",
                (order_id,),
            ).fetchall()
        order = dict(row)
        order["lines"] = [dict(line) for line in lines]
        order["status_label"] = ORDER_STATUS_LABELS.get(order["status"], order["status"])
        return order

    def list_orders(self, company_id: str, limit: int = 100, offset: int = 0) -> list[dict]:
        """Заказы компании, новые первыми. offset — для страниц истории."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT o.*, (SELECT COUNT(*) FROM cabinet_order_lines l WHERE l.order_id = o.id)"
                " AS line_count FROM cabinet_orders o WHERE o.company_id = ?"
                " ORDER BY o.created_at DESC, o.id DESC LIMIT ? OFFSET ?",
                (
                    company_id,
                    max(1, min(int(limit), 500)),
                    max(0, int(offset)),
                ),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["status_label"] = ORDER_STATUS_LABELS.get(item["status"], item["status"])
            result.append(item)
        return result

    def orders_count(self) -> int:
        with closing(self._connect()) as conn:
            return int(conn.execute("SELECT COUNT(*) AS c FROM cabinet_orders").fetchone()["c"])

    def all_orders(self, limit: int = 200, offset: int = 0) -> list[dict]:
        """Заказы всех компаний — для админки поставщика и выгрузки в 1С.

        `offset` нужен выгрузке: без страниц 1С получала только 200 последних
        заказов и о более старых не узнавала никак.
        """
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT o.*, c.name AS company_name,"
                " (SELECT COUNT(*) FROM cabinet_order_lines l WHERE l.order_id = o.id) AS line_count"
                " FROM cabinet_orders o JOIN cabinet_companies c ON c.id = o.company_id"
                " ORDER BY o.created_at DESC, o.id DESC LIMIT ? OFFSET ?",
                (max(1, min(int(limit), 500)), max(0, int(offset))),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["status_label"] = ORDER_STATUS_LABELS.get(item["status"], item["status"])
            result.append(item)
        return result

    def orders_between(
        self, company_id: str, start: str, end: str, *, limit: int = 20_000
    ) -> list[dict]:
        """Заказы компании за период — без «последних 500».

        Акт сверки считался по списку из 500 последних заказов, и у активного
        клиента «Оборот за период» молча занижался. Здесь период выбирает SQL.

        Дата заказа в акте — по часовому поясу интерфейса: `created_at` хранится
        в UTC, и вечерний заказ по UTC попадал бы во вчерашний день. Поэтому
        фильтр по дате делается после перевода в местную дату, а не `substr`.
        """
        start = (start or "")[:10]
        end = (end or "")[:10]
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM cabinet_orders WHERE company_id = ? ORDER BY created_at",
                (company_id,),
            ).fetchall()
        result = []
        for row in rows:
            day = local_date(row["created_at"])
            if day and start and end and not (start <= day <= end):
                continue
            item = dict(row)
            item["status_label"] = ORDER_STATUS_LABELS.get(item["status"], item["status"])
            result.append(item)
            if len(result) >= max(1, min(int(limit), 100_000)):
                break
        return result

    def update_status(self, order_id: str, status: str) -> None:
        if status not in ORDER_STATUSES:
            raise ValueError("неизвестный статус заказа")
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE cabinet_orders SET status = ?, updated_at = ? WHERE id = ?",
                (status, _utcnow(), order_id),
            )

    def log_order_event(self, order_id: str, company_id: str, status: str) -> None:
        """Событие для клиента: «заказ такой-то стал отгружен»."""
        self.init_schema()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO cabinet_order_events(order_id, company_id, status, created_at)"
                " VALUES (?, ?, ?, ?)",
                (order_id, company_id, status, _utcnow()),
            )

    def recent_order_events(self, company_id: str, limit: int = 10) -> list[dict]:
        self.init_schema()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT e.*, o.number FROM cabinet_order_events e"
                " JOIN cabinet_orders o ON o.id = e.order_id"
                " WHERE e.company_id = ? ORDER BY e.id DESC LIMIT ?",
                (company_id, max(1, min(int(limit), 50))),
            ).fetchall()
        result: list[dict] = []
        for row in rows:
            item = dict(row)
            item["status_label"] = ORDER_STATUS_LABELS.get(item["status"], item["status"])
            result.append(item)
        return result
