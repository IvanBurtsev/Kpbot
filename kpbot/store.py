"""Хранилище на SQLite. Все запросы — параметризованные (?), без склейки строк."""

from __future__ import annotations

import hashlib
import logging
import sqlite3
import threading
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from .domain import (
    LEGAL_VAT_RATES,
    PriceItem,
    Quote,
    QuoteLine,
    RfqLine,
    RfqStatus,
    ValidationError,
    check_transition,
)
from .users import ROLE_ADMIN, User, check_role, hash_password, normalize_email, verify_password

log = logging.getLogger("kpbot.store")

# Предупреждение о старой ставке — один раз на позицию, а не на каждое чтение прайса.
_legacy_rate_warned: set[str] = set()

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS price_items(
    sku         TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    unit        TEXT NOT NULL,
    price       TEXT NOT NULL,
    currency    TEXT NOT NULL DEFAULT 'RUB',
    vat_rate    TEXT,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS price_meta(
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rfqs(
    id          TEXT PRIMARY KEY,
    message_id  TEXT NOT NULL,
    sender      TEXT NOT NULL,
    subject     TEXT NOT NULL,
    received_at TEXT NOT NULL,
    status      TEXT NOT NULL,
    raw_text    TEXT NOT NULL,
    created_at  TEXT NOT NULL,
    -- Поиск по теме и отправителю без учёта регистра. SQLite LIKE понимает
    -- регистр только для латиницы, поэтому нормализованную строку готовит Python
    -- (casefold), а запрос сравнивает её: иначе «заявка» не находила «Заявку».
    search_text TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_rfqs_message ON rfqs(message_id);

CREATE TABLE IF NOT EXISTS rfq_lines(
    rfq_id       TEXT NOT NULL REFERENCES rfqs(id) ON DELETE CASCADE,
    idx          INTEGER NOT NULL,
    raw_text     TEXT NOT NULL,
    qty          TEXT,
    unit         TEXT,
    matched_sku  TEXT,
    matched_name TEXT NOT NULL DEFAULT '',
    score        REAL NOT NULL DEFAULT 0,
    status       TEXT NOT NULL,
    note         TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (rfq_id, idx)
);

CREATE TABLE IF NOT EXISTS quotes(
    id              TEXT PRIMARY KEY,
    rfq_id          TEXT NOT NULL REFERENCES rfqs(id) ON DELETE CASCADE,
    number          INTEGER,
    subtotal        TEXT NOT NULL,
    vat             TEXT NOT NULL,
    delivery        TEXT NOT NULL,
    total           TEXT NOT NULL,
    vat_rate        TEXT NOT NULL,
    -- Снимок должен помнить режим НДС и НДС с доставки: иначе письмо и
    -- документ, пересобранные из базы, считают итог иначе, чем при создании.
    prices_include_vat INTEGER NOT NULL DEFAULT 0,
    delivery_vat    TEXT NOT NULL DEFAULT '0.00',
    requires_review INTEGER NOT NULL,
    unmatched       INTEGER NOT NULL,
    duration_ms     INTEGER,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_quotes_rfq ON quotes(rfq_id);

CREATE TABLE IF NOT EXISTS quote_lines(
    quote_id TEXT NOT NULL REFERENCES quotes(id) ON DELETE CASCADE,
    idx      INTEGER NOT NULL,
    sku      TEXT NOT NULL,
    name     TEXT NOT NULL,
    unit     TEXT NOT NULL,
    qty      TEXT NOT NULL,
    price    TEXT NOT NULL,
    amount   TEXT NOT NULL,
    net      TEXT NOT NULL DEFAULT '0.00',
    vat      TEXT NOT NULL DEFAULT '0.00',
    vat_rate TEXT,
    PRIMARY KEY (quote_id, idx)
);

CREATE TABLE IF NOT EXISTS artifacts(
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    rfq_id     TEXT NOT NULL REFERENCES rfqs(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL,
    path       TEXT NOT NULL,
    sha256     TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decisions(
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    rfq_id     TEXT NOT NULL REFERENCES rfqs(id) ON DELETE CASCADE,
    action     TEXT NOT NULL,
    actor      TEXT NOT NULL,
    detail     TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users(
    id            TEXT PRIMARY KEY,
    email         TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL DEFAULT '',
    role          TEXT NOT NULL DEFAULT 'manager',
    salt          TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    created_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stock(
    sku        TEXT PRIMARY KEY,
    qty        TEXT NOT NULL,
    unit       TEXT NOT NULL DEFAULT '',
    warehouse  TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outbox(
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    rfq_id     TEXT NOT NULL,
    to_addr    TEXT NOT NULL,
    subject    TEXT NOT NULL,
    body       TEXT NOT NULL,
    attempts   INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    sent_at    TEXT,
    -- Письмо снято с отправки: заявку отклонили или расчёт изменили. Без этой
    -- отметки очередь нельзя отличить от «ещё не отправлено», и повтор уходил
    -- клиенту по устаревшему КП.
    cancelled_at TEXT
);

CREATE TABLE IF NOT EXISTS learned(
    key        TEXT PRIMARY KEY,
    sku        TEXT NOT NULL,
    hits       INTEGER NOT NULL DEFAULT 0,
    misses     INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings(
    k TEXT PRIMARY KEY,
    v TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events(
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    action     TEXT NOT NULL,
    actor      TEXT NOT NULL DEFAULT '',
    detail     TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_usage(
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    rfq_id            TEXT NOT NULL REFERENCES rfqs(id) ON DELETE CASCADE,
    model             TEXT NOT NULL,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cost_rub          TEXT NOT NULL DEFAULT '0',
    balance_rub       TEXT,
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_llm_usage_rfq ON llm_usage(rfq_id);
-- Карточка заявки читает артефакты, журнал и очередь по rfq_id на каждое
-- открытие. Без индексов это полный просмотр таблиц, который растёт с каждой
-- правкой строки (журнал пишется на каждый пересчёт).
CREATE INDEX IF NOT EXISTS ix_artifacts_rfq ON artifacts(rfq_id);
CREATE INDEX IF NOT EXISTS ix_decisions_rfq ON decisions(rfq_id);
CREATE INDEX IF NOT EXISTS ix_outbox_rfq ON outbox(rfq_id);
"""


def utcnow() -> str:
    """Время с микросекундами: секундной точности не хватает для метрики «письмо → КП»."""
    return datetime.now(timezone.utc).isoformat()


def search_text(subject: object, sender: object) -> str:
    """Нормализованный текст для поиска: тема и отправитель, без регистра.

    Нужен потому, что SQLite `LIKE` не знает регистра кириллицы: «заявка»
    не совпадала с «Заявка», и поиск по русским темам работал только при
    точном совпадении регистра. `casefold` в Python, в отличие от SQL `lower`,
    обрабатывает Unicode.
    """
    return f"{subject or ''} {sender or ''}".casefold()


def escape_like(value: str) -> str:
    """Экранирует шаблонные символы LIKE: «%» и «_» — часть запроса, а не маска."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _touch_price_meta(conn, now: str) -> None:
    """Дата «обновлён» на странице прайса читается из `price_meta`, не из строк.

    `price_updated_at()` смотрит только в `price_meta`: правка одной позиции без
    этой записи оставила бы старую дату, и человек решил бы, что ничего не вышло.
    """
    conn.execute(
        "INSERT INTO price_meta(k, v) VALUES ('updated_at', ?)"
        " ON CONFLICT(k) DO UPDATE SET v=excluded.v",
        (now,),
    )


def _price_item_from_row(row) -> PriceItem:
    """Строка `price_items` → `PriceItem` с той же защитой от старых ставок.

    Один разбор на всё: страница прайса, правка одной позиции и подсказка в
    карточке обязаны видеть 20 % одинаково — как «ставка клиента» с записью в
    журнал, а не как законную ставку.
    """
    raw_rate = row["vat_rate"]
    rate = Decimal(str(raw_rate)) if raw_rate not in (None, "") else None
    if rate is not None and rate not in LEGAL_VAT_RATES:
        # Старый прайс с 20% не должен выпускать документы с 20%:
        # ставка строки заменяется ставкой клиента (законной).
        if row["sku"] not in _legacy_rate_warned:
            _legacy_rate_warned.add(row["sku"])
            log.warning(
                "позиция %s: ставка НДС %.0f%% не применяется с 01.01.2026 — "
                "беру ставку клиента",
                row["sku"],
                rate * 100,
            )
        rate = None
    return PriceItem(
        sku=row["sku"],
        name=row["name"],
        unit=row["unit"],
        price=Decimal(row["price"]),
        currency=row["currency"],
        vat_rate=rate,
    )


# Сколько подтверждений нужно паре «формулировка → артикул», чтобы разбор начал
# ей доверять. Правило одно на всех: им пользуются и разбор письма (learned_sku),
# и вкладка «Обучение» в админке, иначе интерфейс показывает одно, а код делает другое.
LEARNED_MIN_HITS = 2

# Статусы строк, которые не вошли в расчёт и требуют человека. Один список на
# запрос очереди и на счётчики: иначе фильтр и цифры расходятся.
REVIEW_STATUSES = ("ambiguous", "no_match", "invalid")


def pair_is_active(hits: object, misses: object) -> bool:
    """Пара работает: подтверждений не меньше двух и они перевешивают правки."""
    try:
        confirmed, corrections = int(hits), int(misses)
    except (TypeError, ValueError):
        return False
    return confirmed >= LEARNED_MIN_HITS and confirmed >= corrections + LEARNED_MIN_HITS


# Схема на файл применяется один раз за жизнь процесса: иначе каждый Store()
# (а их на страницу десятки) гоняет весь DDL и четыре ALTER.
_INIT_LOCK = threading.Lock()
_INITIALIZED: set[str] = set()


class Store:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def init_schema(self) -> None:
        key = str(self.db_path.resolve())
        with _INIT_LOCK:
            # Файл могли удалить и создать заново (тесты, восстановление из бэкапа):
            # тогда схему нужно применить снова.
            if key in _INITIALIZED and self.db_path.exists():
                return
            _INITIALIZED.discard(key)
            with closing(self._connect()) as conn, conn:
                conn.executescript(SCHEMA)
                # мягкая миграция для баз, созданных до появления поля
                try:
                    conn.execute("ALTER TABLE llm_usage ADD COLUMN balance_rub TEXT")
                except sqlite3.OperationalError:
                    pass
                try:
                    conn.execute("ALTER TABLE quotes ADD COLUMN duration_ms INTEGER")
                except sqlite3.OperationalError:
                    pass
                try:
                    conn.execute("ALTER TABLE quotes ADD COLUMN number INTEGER")
                except sqlite3.OperationalError:
                    pass
                try:
                    conn.execute(
                        "ALTER TABLE quotes ADD COLUMN prices_include_vat INTEGER NOT NULL DEFAULT 0"
                    )
                except sqlite3.OperationalError:
                    pass
                try:
                    conn.execute(
                        "ALTER TABLE quotes ADD COLUMN delivery_vat TEXT NOT NULL DEFAULT '0.00'"
                    )
                except sqlite3.OperationalError:
                    pass
                try:
                    conn.execute("ALTER TABLE quote_lines ADD COLUMN net TEXT NOT NULL DEFAULT '0.00'")
                except sqlite3.OperationalError:
                    pass
                try:
                    conn.execute("ALTER TABLE quote_lines ADD COLUMN vat TEXT NOT NULL DEFAULT '0.00'")
                except sqlite3.OperationalError:
                    pass
                try:
                    conn.execute("ALTER TABLE quote_lines ADD COLUMN vat_rate TEXT")
                except sqlite3.OperationalError:
                    pass
                try:
                    conn.execute("ALTER TABLE price_items ADD COLUMN vat_rate TEXT")
                except sqlite3.OperationalError:
                    pass
                try:
                    conn.execute("ALTER TABLE rfqs ADD COLUMN assignee TEXT")
                except sqlite3.OperationalError:
                    pass
                # мягкое удаление пользователей: история заявок и журнал остаются
                try:
                    conn.execute("ALTER TABLE users ADD COLUMN deleted_at TEXT")
                except sqlite3.OperationalError:
                    pass
                # версия сессии: после смены пароля старые cookie должны умереть
                try:
                    conn.execute("ALTER TABLE users ADD COLUMN password_changed_at TEXT")
                except sqlite3.OperationalError:
                    pass
                # поиск без учёта регистра: колонка появилась позже, у старых баз
                # её нет, а без заполнения поиск не найдёт ни одной старой заявки
                try:
                    conn.execute(
                        "ALTER TABLE rfqs ADD COLUMN search_text TEXT NOT NULL DEFAULT ''"
                    )
                except sqlite3.OperationalError:
                    pass
                # письмо снимается с отправки, когда заявку отклонили или
                # пересчитали: иначе повтор ушёл бы клиенту по старому КП
                try:
                    conn.execute("ALTER TABLE outbox ADD COLUMN cancelled_at TEXT")
                except sqlite3.OperationalError:
                    pass
                self._backfill_search_text(conn)
                self._dedupe_outbox(conn)
                self._retire_dead_outbox(conn)
            _INITIALIZED.add(key)

    @staticmethod
    def _dedupe_outbox(conn: sqlite3.Connection) -> None:
        """Снимает старые копии одного письма, накопленные до этой версии.

        Очередь раньше пополнялась на каждое нажатие «Отправить»: в боевой базе
        на одну заявку могло лежать несколько одинаковых писем, и после
        включения SMTP клиент получил бы их все. Оставляем последнюю копию.
        Повторный запуск ничего не находит — условие уже не совпадает.
        """
        try:
            conn.execute(
                "UPDATE outbox SET cancelled_at = ?, last_error = 'старая копия письма снята'"
                " WHERE sent_at IS NULL AND cancelled_at IS NULL AND id NOT IN ("
                "   SELECT MAX(id) FROM outbox WHERE sent_at IS NULL AND cancelled_at IS NULL"
                "   GROUP BY rfq_id"
                " )",
                (utcnow(),),
            )
        except sqlite3.OperationalError:
            # База старше колонки cancelled_at: ALTER выше мог не примениться.
            pass

    @staticmethod
    def _retire_dead_outbox(conn: sqlite3.Connection) -> None:
        """Снимает письма, исчерпавшие пять попыток, при старте.

        `pending_messages()` такие письма уже не отдаёт, но в `outbox_stats()`
        они навсегда оставались `pending` и выглядели как «очередь не пуста».
        Здесь закрываем старые базы, где такие строки успели накопиться.
        """
        try:
            conn.execute(
                "UPDATE outbox SET cancelled_at = ?,"
                " last_error = CASE WHEN last_error = '' THEN ? ELSE last_error || ? END"
                " WHERE sent_at IS NULL AND cancelled_at IS NULL AND attempts >= 5",
                (utcnow(), "снято при запуске: 5 неудачных попыток", " — снято: 5 попыток"),
            )
        except sqlite3.OperationalError:
            # База старше колонки cancelled_at: ALTER выше мог не примениться.
            pass

    @staticmethod
    def _backfill_search_text(conn: sqlite3.Connection) -> None:
        """Заполняет search_text у заявок, созданных до появления колонки.

        Однократно на базу: после заполнения условие `= ''` не находит строк.
        Нормализацию делает Python — SQL lower() кириллицу не переводит.
        """
        rows = conn.execute(
            "SELECT id, subject, sender FROM rfqs WHERE search_text = ''"
        ).fetchall()
        if not rows:
            return
        conn.executemany(
            "UPDATE rfqs SET search_text = ? WHERE id = ?",
            [(search_text(row["subject"], row["sender"]), row["id"]) for row in rows],
        )

    # ---------- прайс ----------

    def replace_price_items(self, items: list[PriceItem]) -> int:
        now = utcnow()
        with closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM price_items")
            conn.executemany(
                "INSERT INTO price_items(sku, name, unit, price, currency, vat_rate, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        i.sku, i.name, i.unit, str(i.price), i.currency,
                        str(i.vat_rate) if i.vat_rate is not None else None,
                        now,
                    )
                    for i in items
                ],
            )
            conn.execute(
                "INSERT INTO price_meta(k, v) VALUES ('updated_at', ?)"
                " ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                (now,),
            )
        # Прайс заменён: предупреждения о старых ставках относились к прошлым
        # артикулам. Без очистки набор рос бы вместе с числом уникальных SKU
        # за всю историю загрузок — медленная утечка памяти в долгом процессе.
        _legacy_rate_warned.clear()
        return len(items)

    def price_items(self) -> list[PriceItem]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT sku, name, unit, price, currency, vat_rate FROM price_items ORDER BY sku"
            ).fetchall()
        return [_price_item_from_row(row) for row in rows]

    def price_item(self, sku: str) -> PriceItem | None:
        """Позиция по артикулу — точное совпадение, регистр важен.

        Артикул в форме правки/удаления приходит скрытым полем. Сравнивать его
        без учёта регистра нельзя: в легаси-прайсе могут лежать `KR-001` и
        `kr-001` двумя строками, и запрос «kr-001» стал бы неоднозначным.
        """
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT sku, name, unit, price, currency, vat_rate FROM price_items"
                " WHERE sku = ?",
                (sku,),
            ).fetchone()
        return _price_item_from_row(row) if row else None

    def price_sku_taken(self, sku: str) -> bool:
        """Занят ли артикул — без учёта регистра.

        На `PRIMARY KEY` полагаться нельзя: в SQLite он сравнивает побайтно, а
        кириллический `lower()` в SQL не работает вовсе. Поэтому сравнение —
        в Python через `casefold`.
        """
        target = str(sku).casefold()
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT sku FROM price_items").fetchall()
        return any(str(row["sku"]).casefold() == target for row in rows)

    def add_price_item(self, item: PriceItem) -> None:
        now = utcnow()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO price_items(sku, name, unit, price, currency, vat_rate, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    item.sku,
                    item.name,
                    item.unit,
                    str(item.price),
                    item.currency,
                    str(item.vat_rate) if item.vat_rate is not None else None,
                    now,
                ),
            )
            _touch_price_meta(conn, now)

    def update_price_item(
        self,
        sku: str,
        *,
        name: str,
        unit: str,
        price: Decimal,
        currency: str,
        vat_rate: Decimal | None,
    ) -> bool:
        """Меняет поля позиции; артикул и валюта остаются как были.

        Возврат `False` — позиции уже нет (её удалили во второй вкладке),
        обработчик покажет это человеку, а не 500.
        """
        now = utcnow()
        with closing(self._connect()) as conn, conn:
            changed = conn.execute(
                "UPDATE price_items SET name = ?, unit = ?, price = ?, currency = ?,"
                " vat_rate = ?, updated_at = ? WHERE sku = ?",
                (name, unit, str(price), currency,
                 str(vat_rate) if vat_rate is not None else None, now, sku),
            ).rowcount
            if not changed:
                return False
            _touch_price_meta(conn, now)
        return True

    def delete_price_item(self, sku: str) -> bool:
        """Удаляет позицию; `False` — её уже нет (повтор или чужая вкладка)."""
        now = utcnow()
        with closing(self._connect()) as conn, conn:
            changed = conn.execute("DELETE FROM price_items WHERE sku = ?", (sku,)).rowcount
            if not changed:
                return False
            _touch_price_meta(conn, now)
        return True

    def price_count(self) -> int:
        with closing(self._connect()) as conn:
            return int(conn.execute("SELECT COUNT(*) AS c FROM price_items").fetchone()["c"])

    def price_updated_at(self) -> str:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT v FROM price_meta WHERE k = 'updated_at'").fetchone()
        return row["v"] if row else ""

    # ---------- заявки ----------

    def find_rfq_by_message(self, message_id: str) -> str | None:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT id FROM rfqs WHERE message_id = ?", (message_id,)).fetchone()
        return row["id"] if row else None

    def save_rfq(
        self,
        *,
        rfq_id: str,
        message_id: str,
        sender: str,
        subject: str,
        received_at: str,
        status: str,
        raw_text: str,
        lines: list[RfqLine],
    ) -> str:
        created = utcnow()
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO rfqs(id, message_id, sender, subject, received_at, status,"
                " raw_text, created_at, search_text)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    rfq_id, message_id, sender, subject, received_at, status,
                    raw_text, created, search_text(subject, sender),
                ),
            )
            self._insert_lines(conn, rfq_id, lines)
        return rfq_id

    @staticmethod
    def _insert_lines(conn: sqlite3.Connection, rfq_id: str, lines: list[RfqLine]) -> None:
        conn.executemany(
            "INSERT INTO rfq_lines(rfq_id, idx, raw_text, qty, unit, matched_sku, matched_name, score, status, note)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    rfq_id,
                    line.idx,
                    line.raw_text,
                    str(line.qty) if line.qty is not None else None,
                    line.unit,
                    line.matched_sku,
                    line.matched_name,
                    float(line.match_score),
                    line.status.value,
                    line.note,
                )
                for line in lines
            ],
        )

    def replace_lines(self, rfq_id: str, lines: list[RfqLine]) -> None:
        """Полная замена строк заявки — после правок человека."""
        with closing(self._connect()) as conn, conn:
            exists = conn.execute("SELECT 1 FROM rfqs WHERE id = ?", (rfq_id,)).fetchone()
            if not exists:
                raise KeyError(rfq_id)
            conn.execute("DELETE FROM rfq_lines WHERE rfq_id = ?", (rfq_id,))
            self._insert_lines(conn, rfq_id, lines)

    def delete_rfq(self, rfq_id: str) -> None:
        """Удаляет заявку со строками, снимками и журналом.

        Нужно для отката: заказ из кабинета сначала создаёт заявку, потом
        снимок расчёта. Если снимок не сохранился, «сиротская» заявка без
        расчёта осталась бы в очереди поставщика, и клиент о ней не знал бы.
        """
        with closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM outbox WHERE rfq_id = ?", (rfq_id,))
            conn.execute("DELETE FROM rfqs WHERE id = ?", (rfq_id,))

    def get_rfq(self, rfq_id: str) -> dict | None:
        with closing(self._connect()) as conn:
            head = conn.execute("SELECT * FROM rfqs WHERE id = ?", (rfq_id,)).fetchone()
            if head is None:
                return None
            lines = conn.execute(
                "SELECT * FROM rfq_lines WHERE rfq_id = ? ORDER BY idx", (rfq_id,)
            ).fetchall()
        return {**dict(head), "lines": [dict(row) for row in lines]}

    def compare_and_set_status(self, rfq_id: str, expected: str, new: str) -> bool:
        """Атомарно меняет статус, только если он всё ещё ожидаемый.

        Два одновременных одобрения проходили проверку перехода оба: журнал
        получал четыре записи «approved» и четыре черновика письма на одно
        нажатие. Условный UPDATE выигрывает ровно один запрос.
        """
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "UPDATE rfqs SET status = ? WHERE id = ? AND status = ?",
                (new, rfq_id, expected),
            )
            return (cursor.rowcount or 0) == 1

    def set_status(self, rfq_id: str, status: str, *, force: bool = False) -> None:
        """Меняет статус, проверяя допустимость перехода.

        force=True — только для служебных путей (повтор уже отправленного письма),
        которые обязаны довести заявку до sent, даже если статус разошёлся с данными.
        """
        new_status = RfqStatus(status)
        with closing(self._connect()) as conn, conn:
            # SELECT и UPDATE должны быть одной транзакцией: иначе между
            # проверкой перехода и записью другой запрос успевает отправить
            # письмо, а «Отклонить» затирает статус sent на rejected.
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status FROM rfqs WHERE id = ?", (rfq_id,)).fetchone()
            if row is None:
                raise KeyError(rfq_id)
            if not force:
                check_transition(row["status"], new_status)
            cursor = conn.execute(
                "UPDATE rfqs SET status = ? WHERE id = ? AND status = ?",
                (new_status.value, rfq_id, row["status"]),
            )
            if (cursor.rowcount or 0) != 1:
                raise ValidationError(
                    "статус заявки уже изменился другим действием — обновите страницу"
                )

    def _rfq_where(
        self,
        *,
        assignee: str | None,
        include_unassigned: bool,
        only_unassigned: bool,
        query: str | None,
        status: str | None,
        after: tuple[str, str] | None = None,
    ) -> tuple[str, list[object]]:
        """WHERE очереди заявок — общий для списка и для счётчика «пришло ещё N».

        assignee=None — без фильтра (админ). Иначе свои и/или свободные.
        only_unassigned=True — только свободные (фильтр «свободные»).
        after=(created_at, id) — строго новее курсора: id нужен, потому что у
        двух писем бывает одна секунда (метка времени с микросекундами, но
        сортировка идёт по строке, и равные значения не должны теряться).
        """
        clauses: list[str] = []
        params: list[object] = []
        if only_unassigned:
            clauses.append("r.assignee IS NULL")
        elif assignee is not None:
            if include_unassigned:
                clauses.append("(r.assignee = ? OR r.assignee IS NULL)")
            else:
                clauses.append("r.assignee = ?")
            params.append(assignee)
        if status == "issues":
            clauses.append(
                "EXISTS (SELECT 1 FROM rfq_lines l WHERE l.rfq_id = r.id AND l.status <> 'ok')"
            )
        elif status:
            clauses.append("r.status = ?")
            params.append(status)
        if query:
            # Поиск по нормализованной строке (Python casefold), а не по исходной:
            # SQLite LIKE не различает регистр кириллицы. Шаблонные символы
            # экранируются, иначе запрос «100%» находил бы всё подряд.
            like = f"%{escape_like(query.strip()[:100].casefold())}%"
            clauses.append("r.search_text LIKE ? ESCAPE '\\'")
            params.append(like)
        if after is not None:
            created_at, cursor_id = after
            clauses.append("(r.created_at > ? OR (r.created_at = ? AND r.id > ?))")
            params.extend((created_at, created_at, cursor_id))
        where = "WHERE " + " AND ".join(clauses) if clauses else ""
        return where, params

    def list_rfqs(
        self,
        limit: int = 100,
        *,
        assignee: str | None = None,
        include_unassigned: bool = True,
        only_unassigned: bool = False,
        query: str | None = None,
        status: str | None = None,
        offset: int = 0,
    ) -> list[dict]:
        """Очередь заявок: фильтры, поиск и пагинация.

        assignee=None — без фильтра (админ). Иначе только свои и свободные.
        status="issues" — только заявки, где есть строки для человека.
        """
        limit = max(1, min(int(limit), 500))
        offset = max(0, int(offset))
        where, params = self._rfq_where(
            assignee=assignee,
            include_unassigned=include_unassigned,
            only_unassigned=only_unassigned,
            query=query,
            status=status,
        )
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT r.id, r.sender, r.subject, r.received_at, r.status, r.created_at,
                       r.assignee,
                       (SELECT COUNT(*) FROM rfq_lines l WHERE l.rfq_id = r.id) AS line_count,
                       (SELECT COUNT(*) FROM rfq_lines l WHERE l.rfq_id = r.id AND l.status <> 'ok') AS line_issues,
                       (SELECT COUNT(*) FROM rfq_lines l WHERE l.rfq_id = r.id AND l.status = 'ambiguous') AS line_ambiguous,
                       (SELECT COUNT(*) FROM rfq_lines l WHERE l.rfq_id = r.id AND l.status = 'no_match') AS line_no_match,
                       (SELECT COUNT(*) FROM rfq_lines l WHERE l.rfq_id = r.id AND l.status = 'invalid') AS line_invalid,
                       (SELECT q.total FROM quotes q WHERE q.rfq_id = r.id ORDER BY q.rowid DESC LIMIT 1) AS total
                FROM rfqs r
                {where}
                ORDER BY r.created_at DESC, r.id DESC
                LIMIT ? OFFSET ?
                """,
                (*params, limit, offset),
            ).fetchall()
        return [dict(row) for row in rows]

    def count_rfqs(
        self,
        *,
        assignee: str | None = None,
        include_unassigned: bool = True,
        only_unassigned: bool = False,
        query: str | None = None,
        status: str | None = None,
        after: tuple[str, str] | None = None,
    ) -> int:
        """Сколько заявок в очереди — те же фильтры, что у списка.

        Нужен для счётчика «пришло ещё N»: страница не обновляется сама, а
        тянуть весь список ради числа незачем (B-075).
        """
        where, params = self._rfq_where(
            assignee=assignee,
            include_unassigned=include_unassigned,
            only_unassigned=only_unassigned,
            query=query,
            status=status,
            after=after,
        )
        with closing(self._connect()) as conn:
            row = conn.execute(f"SELECT COUNT(*) AS c FROM rfqs r {where}", params).fetchone()
        return int(row["c"])

    def review_lines(
        self,
        limit: int = 100,
        *,
        status: str | None = None,
        assignee: str | None = None,
        offset: int = 0,
    ) -> list[dict]:
        """Строки, которые не вошли в расчёт: очередь «не разобралось».

        sent/rejected не показываем: их строки уже зафиксированы в отправленном
        документе, и «запомнить» по ним всё равно откажет. assignee=None — все
        (админ), иначе свои и свободные — как в очереди заявок.
        """
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        clauses = [
            "l.status IN ('ambiguous', 'no_match', 'invalid')",
            "r.status NOT IN ('sent', 'rejected')",
        ]
        params: list[object] = []
        if status:
            if status not in REVIEW_STATUSES:
                raise ValueError(f"неизвестный статус строки: {status}")
            clauses.append("l.status = ?")
            params.append(status)
        if assignee is not None:
            clauses.append("(r.assignee = ? OR r.assignee IS NULL)")
            params.append(assignee)
        where = " AND ".join(clauses)
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT l.rfq_id, l.idx, l.raw_text, l.qty, l.unit, l.matched_sku,
                       l.matched_name, l.score, l.status, l.note,
                       r.subject, r.sender, r.created_at, r.assignee
                FROM rfq_lines l JOIN rfqs r ON r.id = l.rfq_id
                WHERE {where}
                ORDER BY r.created_at DESC, l.rfq_id DESC, l.idx
                LIMIT ? OFFSET ?
                """,
                (*params, limit, offset),
            ).fetchall()
        return [dict(row) for row in rows]

    def review_counts(self, *, assignee: str | None = None) -> dict[str, int]:
        """Сколько строк в очереди по статусам — для карточек и фильтров."""
        clauses = [
            "l.status IN ('ambiguous', 'no_match', 'invalid')",
            "r.status NOT IN ('sent', 'rejected')",
        ]
        params: list[object] = []
        if assignee is not None:
            clauses.append("(r.assignee = ? OR r.assignee IS NULL)")
            params.append(assignee)
        where = " AND ".join(clauses)
        counts = {status: 0 for status in REVIEW_STATUSES}
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT l.status, COUNT(*) AS n
                FROM rfq_lines l JOIN rfqs r ON r.id = l.rfq_id
                WHERE {where}
                GROUP BY l.status
                """,
                params,
            ).fetchall()
        for row in rows:
            counts[str(row["status"])] = int(row["n"])
        counts["total"] = sum(counts[status] for status in REVIEW_STATUSES)
        return counts

    # ---------- КП ----------

    def save_quote(self, quote_id: str, rfq_id: str, quote: Quote, *, duration_ms: int | None = None) -> int:
        """Сохраняет снимок КП. Номер закрепляется за заявкой и не меняется.

        Номер — это то, на что клиент ссылается в переписке («КП № 12»).
        Правка строк создаёт новую версию расчёта, но номер у неё тот же:
        иначе клиент и менеджер видят разные номера одного документа.
        """
        with closing(self._connect()) as conn, conn:
            # Номер КП выдаётся под блокировкой записи: два параллельных
            # сохранения иначе читают один MAX и получают одинаковый «КП № 6».
            # BEGIN IMMEDIATE сериализует выдачу номера до конца транзакции.
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT number FROM quotes WHERE rfq_id = ? ORDER BY rowid LIMIT 1",
                (rfq_id,),
            ).fetchone()
            if existing is not None and existing["number"] is not None:
                number = int(existing["number"])
            else:
                # Счётчик хранится отдельно и не уменьшается: purge старой
                # заявки не должен «освобождать» номер и выдавать его снова.
                last_row = conn.execute(
                    "SELECT v FROM app_settings WHERE k = 'quote_number_seq'"
                ).fetchone()
                try:
                    last = int(last_row["v"]) if last_row else 0
                except (TypeError, ValueError):
                    last = 0
                row = conn.execute(
                    "SELECT COALESCE(MAX(number), 0) AS n FROM quotes"
                ).fetchone()
                number = max(last, int(row["n"])) + 1
                conn.execute(
                    "INSERT INTO app_settings(k, v) VALUES ('quote_number_seq', ?)"
                    " ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                    (str(number),),
                )
            quote.number = number
            conn.execute(
                "INSERT INTO quotes(id, rfq_id, number, subtotal, vat, delivery, total, vat_rate,"
                " prices_include_vat, delivery_vat, requires_review, unmatched, duration_ms, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    quote_id,
                    rfq_id,
                    number,
                    str(quote.subtotal),
                    str(quote.vat),
                    str(quote.delivery),
                    str(quote.total),
                    str(quote.vat_rate),
                    int(quote.prices_include_vat),
                    str(quote.delivery_vat),
                    int(quote.requires_review),
                    int(quote.unmatched),
                    duration_ms,
                    utcnow(),
                ),
            )
            conn.executemany(
                "INSERT INTO quote_lines(quote_id, idx, sku, name, unit, qty, price, amount, net, vat, vat_rate)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        quote_id,
                        idx,
                        line.sku,
                        line.name,
                        line.unit,
                        str(line.qty),
                        str(line.price),
                        str(line.amount),
                        str(line.net),
                        str(line.vat),
                        str(line.vat_rate) if line.vat_rate is not None else None,
                    )
                    for idx, line in enumerate(quote.lines, start=1)
                ],
            )
        return number

    def get_quote(self, rfq_id: str) -> dict | None:
        with closing(self._connect()) as conn:
            head = conn.execute(
                "SELECT * FROM quotes WHERE rfq_id = ? ORDER BY rowid DESC LIMIT 1", (rfq_id,)
            ).fetchone()
            if head is None:
                return None
            lines = conn.execute(
                "SELECT * FROM quote_lines WHERE quote_id = ? ORDER BY idx", (head["id"],)
            ).fetchall()
        return {**dict(head), "lines": [dict(row) for row in lines]}

    def get_quote_by_id(self, quote_id: str) -> dict | None:
        """Конкретный снимок КП.

        Нужен кабинету: заказ помнит свой расчёт, и документы клиента (счёт,
        УПД) не должны пересчитываться по последней правке заявки поставщиком —
        иначе строки в документе относятся к одной сумме, а «Итого» к другой.
        """
        if not quote_id:
            return None
        with closing(self._connect()) as conn:
            head = conn.execute("SELECT * FROM quotes WHERE id = ?", (quote_id,)).fetchone()
            if head is None:
                return None
            lines = conn.execute(
                "SELECT * FROM quote_lines WHERE quote_id = ? ORDER BY idx", (quote_id,)
            ).fetchall()
        return {**dict(head), "lines": [dict(row) for row in lines]}

    # ---------- артефакты и журнал ----------

    def add_artifact(self, rfq_id: str, kind: str, path: Path, sha256: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO artifacts(rfq_id, kind, path, sha256, created_at) VALUES (?, ?, ?, ?, ?)",
                (rfq_id, kind, str(path), sha256, utcnow()),
            )

    def artifacts(self, rfq_id: str) -> list[dict]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM artifacts WHERE rfq_id = ? ORDER BY id", (rfq_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def log_event(self, action: str, actor: str = "", detail: str = "") -> None:
        """События вне заявок: загрузка прайса, вход, действия администратора."""
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO events(action, actor, detail, created_at) VALUES (?, ?, ?, ?)",
                (action, actor, detail, utcnow()),
            )

    def log(self, rfq_id: str, action: str, actor: str, detail: str = "") -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO decisions(rfq_id, action, actor, detail, created_at) VALUES (?, ?, ?, ?, ?)",
                (rfq_id, action, actor, detail[:2000], utcnow()),
            )

    def decisions(self, rfq_id: str) -> list[dict]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM decisions WHERE rfq_id = ? ORDER BY id", (rfq_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def last_decision(self, rfq_id: str, action: str) -> dict | None:
        """Последнее событие заданного типа: нужно, чтобы не выгружать счёт дважды."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM decisions WHERE rfq_id = ? AND action = ? ORDER BY id DESC LIMIT 1",
                (rfq_id, action),
            ).fetchone()
        return dict(row) if row else None

    # ---------- расход на LLM ----------

    def add_llm_usage(
        self,
        rfq_id: str,
        *,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cost_rub: str = "0",
        balance_rub: str | None = None,
    ) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO llm_usage(rfq_id, model, prompt_tokens, completion_tokens,"
                " cost_rub, balance_rub, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (rfq_id, model, int(prompt_tokens), int(completion_tokens), str(cost_rub),
                 balance_rub, utcnow()),
            )

    def llm_usage_for(self, rfq_id: str) -> dict:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS calls, COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,"
                " COALESCE(SUM(completion_tokens), 0) AS completion_tokens"
                " FROM llm_usage WHERE rfq_id = ?",
                (rfq_id,),
            ).fetchone()
            cost_row = conn.execute(
                "SELECT COALESCE(SUM(CAST(cost_rub AS REAL)), 0) AS cost FROM llm_usage WHERE rfq_id = ?",
                (rfq_id,),
            ).fetchone()
        return {
            "calls": int(row["calls"] or 0),
            "prompt_tokens": int(row["prompt_tokens"] or 0),
            "completion_tokens": int(row["completion_tokens"] or 0),
            "cost_rub": round(float(cost_row["cost"] or 0), 4),
        }

    def llm_totals(self) -> dict:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS calls, COUNT(DISTINCT rfq_id) AS rfqs,"
                " COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,"
                " COALESCE(SUM(completion_tokens), 0) AS completion_tokens,"
                " COALESCE(SUM(CAST(cost_rub AS REAL)), 0) AS cost"
                " FROM llm_usage"
            ).fetchone()
            today = conn.execute(
                "SELECT COUNT(*) AS calls, COALESCE(SUM(CAST(cost_rub AS REAL)), 0) AS cost"
                " FROM llm_usage WHERE substr(created_at, 1, 10) = substr(?, 1, 10)",
                (utcnow(),),
            ).fetchone()
            balance = conn.execute(
                "SELECT balance_rub FROM llm_usage WHERE balance_rub IS NOT NULL"
                " ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return {
            "calls": int(row["calls"] or 0),
            "rfqs": int(row["rfqs"] or 0),
            "prompt_tokens": int(row["prompt_tokens"] or 0),
            "completion_tokens": int(row["completion_tokens"] or 0),
            "cost_rub": round(float(row["cost"] or 0), 4),
            "today_calls": int(today["calls"] or 0),
            "today_cost_rub": round(float(today["cost"] or 0), 4),
            "balance_rub": (round(float(balance["balance_rub"]), 2) if balance else None),
        }

    def report(
        self, days: int = 30, *, assignee: str | None = None, include_unassigned: bool = True
    ) -> dict:
        """Сводка для разговора с клиентом: сколько, на какую сумму, за какое время.

        assignee ограничивает сводку заявками менеджера — теми же, что он видит
        в очереди (свои и свободные). Раньше главная показывала менеджеру суммы
        и число заявок всей компании: цифры не совпадали с его списком, а суммы
        чужих сделок были видны без права на них.
        """
        since = (datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))).isoformat()
        scope = ""
        scope_params: list[object] = []
        if assignee:
            if include_unassigned:
                scope = " AND (r.assignee = ? OR r.assignee IS NULL)"
            else:
                scope = " AND r.assignee = ?"
            scope_params.append(assignee)
        scope_sql = (since, *scope_params)
        with closing(self._connect()) as conn:
            head = conn.execute(
                f"""
                SELECT COUNT(DISTINCT r.id) AS rfqs,
                       COUNT(q.id) AS quotes,
                       COALESCE(SUM(CAST(q.total AS REAL)), 0) AS total_sum
                FROM rfqs r
                LEFT JOIN quotes q ON q.id = (
                    SELECT id FROM quotes WHERE rfq_id = r.id ORDER BY rowid DESC LIMIT 1
                )
                WHERE r.created_at >= ?{scope}
                """,
                scope_sql,
            ).fetchone()
            lines = conn.execute(
                f"""
                SELECT COUNT(*) AS lines,
                       SUM(CASE WHEN l.status = 'ok' THEN 1 ELSE 0 END) AS auto_lines
                FROM rfq_lines l JOIN rfqs r ON r.id = l.rfq_id
                WHERE r.created_at >= ?{scope}
                """,
                scope_sql,
            ).fetchone()
            cost = conn.execute(
                "SELECT COALESCE(SUM(CAST(u.cost_rub AS REAL)), 0) AS cost"
                " FROM llm_usage u JOIN rfqs r ON r.id = u.rfq_id"
                f" WHERE u.created_at >= ?{scope}",
                scope_sql,
            ).fetchone()
            statuses = conn.execute(
                f"SELECT r.status AS status, COUNT(*) AS n FROM rfqs r"
                f" WHERE r.created_at >= ?{scope} GROUP BY r.status",
                scope_sql,
            ).fetchall()
        timing = self.timing_stats(assignee=assignee, include_unassigned=include_unassigned)
        total_lines = int(lines["lines"] or 0)
        auto_lines = int(lines["auto_lines"] or 0)
        return {
            "days": int(days),
            "rfqs": int(head["rfqs"] or 0),
            "quotes": int(head["quotes"] or 0),
            "total_sum": round(float(head["total_sum"] or 0), 2),
            "lines": total_lines,
            "auto_lines": auto_lines,
            "auto_share": round(auto_lines / total_lines * 100, 1) if total_lines else 0.0,
            "llm_cost": round(float(cost["cost"] or 0), 4),
            "statuses": {row["status"]: int(row["n"]) for row in statuses},
            "median_seconds": timing.get("median_seconds"),
            "median_wait_seconds": timing.get("median_wait_seconds"),
        }

    def unmatched_report(
        self,
        days: int = 30,
        limit: int = 10,
        *,
        assignee: str | None = None,
        include_unassigned: bool = True,
    ) -> list[dict]:
        """Что чаще всего не сопоставилось: подсказка клиенту, чего нет в прайсе.

        assignee ограничивает отчёт заявками одного менеджера: текст строк — это
        содержимое писем, и менеджер не должен видеть переписку коллег.
        `include_unassigned` учитывает свободные заявки: менеджер видит их в
        очереди и в счёте заявок отчёта — значит, и строки из них должны попадать
        сюда, иначе «заявок 1», а «что уточнить» пусто.
        """
        since = (datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))).isoformat()
        scope = ""
        params: list[object] = [since]
        if assignee:
            if include_unassigned:
                scope = "AND (r.assignee = ? OR r.assignee IS NULL)"
            else:
                scope = "AND r.assignee = ?"
            params.append(assignee)
        params.append(max(1, min(int(limit), 50)))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT l.raw_text AS text, COUNT(*) AS n
                FROM rfq_lines l JOIN rfqs r ON r.id = l.rfq_id
                WHERE r.created_at >= ? AND l.status IN ('no_match', 'ambiguous', 'invalid')
                {scope}
                GROUP BY lower(l.raw_text)
                ORDER BY n DESC, l.raw_text
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [{"text": row["text"], "count": int(row["n"])} for row in rows]

    def purge_older_than(self, days: int, *, dry_run: bool = True) -> dict:
        """Удаляет заявки старше срока хранения вместе со строками и журналом.

        Возвращает список файлов артефактов: их удаляет вызывающий, чтобы Store
        не занимался файловой системой. dry_run ничего не меняет.
        """
        since = (datetime.now(timezone.utc) - timedelta(days=max(1, int(days)))).isoformat()
        with closing(self._connect()) as conn, conn:
            # Заказы кабинета хранят ссылку на заявку и снимок расчёта. Если
            # удалить заявку, счёт/УПД старого заказа потеряют строки и НДС:
            # документ начнёт противоречить сам себе. Такие заявки — часть
            # бухгалтерского документа, а не «старая переписка».
            has_orders = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'cabinet_orders'"
            ).fetchone()
            sql = "SELECT id FROM rfqs WHERE created_at < ?"
            if has_orders:
                sql += (
                    " AND NOT EXISTS ("
                    "   SELECT 1 FROM cabinet_orders o WHERE o.rfq_id = rfqs.id"
                    " )"
                )
            ids = [row["id"] for row in conn.execute(sql, (since,)).fetchall()]
            if not ids:
                return {"rfqs": 0, "artifacts": [], "dry_run": dry_run}
            placeholders = ",".join("?" for _ in ids)
            paths = [row["path"] for row in conn.execute(
                f"SELECT path FROM artifacts WHERE rfq_id IN ({placeholders})", ids
            ).fetchall()]
            if dry_run:
                return {"rfqs": len(ids), "artifacts": paths, "dry_run": True}
            conn.execute(f"DELETE FROM outbox WHERE rfq_id IN ({placeholders})", ids)
            conn.execute(f"DELETE FROM rfqs WHERE id IN ({placeholders})", ids)
        return {"rfqs": len(ids), "artifacts": paths, "dry_run": False}

    def purge_demo_rfqs(self) -> int:
        """Удаляет заявки демо-стенда (адреса @demo.local), не трогая настоящие."""
        with closing(self._connect()) as conn, conn:
            ids = [row["id"] for row in conn.execute(
                "SELECT id FROM rfqs WHERE sender LIKE '%@demo.local%' OR sender LIKE '%demo.local>%'"
            ).fetchall()]
            for rfq_id in ids:
                conn.execute("DELETE FROM artifacts WHERE rfq_id = ?", (rfq_id,))
                conn.execute("DELETE FROM rfqs WHERE id = ?", (rfq_id,))
        return len(ids)

    def get_settings(self) -> dict[str, str]:
        """Настройки компании, которые правятся из интерфейса (перекрывают .env)."""
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT k, v FROM app_settings").fetchall()
        return {row["k"]: row["v"] for row in rows}

    def set_settings(self, values: dict[str, str]) -> None:
        with closing(self._connect()) as conn, conn:
            for key, value in values.items():
                conn.execute(
                    "INSERT INTO app_settings(k, v) VALUES (?, ?)"
                    " ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                    (key, str(value)),
                )

    def stats(self) -> dict:
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT (SELECT COUNT(*) FROM rfqs) AS rfqs,
                       (SELECT COUNT(*) FROM quotes) AS quotes,
                       (SELECT COUNT(*) FROM price_items) AS price_items,
                       (SELECT COUNT(*) FROM decisions) AS decisions
                """
            ).fetchone()
        return dict(row)


    def set_quote_duration(self, quote_id: str, duration_ms: int) -> None:
        """Сколько занял разбор вместе с подготовкой документов."""
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE quotes SET duration_ms = ? WHERE id = ?", (int(duration_ms), quote_id)
            )

    def sent_history(self, rfq_id: str, limit: int = 20) -> list[dict]:
        """История отправок КП: что ушло, кому и когда."""
        limit = max(1, min(int(limit), 100))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT action, actor, detail, created_at FROM decisions"
                " WHERE rfq_id = ? AND action IN ('sent', 'send_failed')"
                " ORDER BY id DESC LIMIT ?",
                (rfq_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    # ---------- остатки ----------

    def replace_stock(self, items: list[tuple[str, str, str, str]]) -> int:
        """Заменяет остатки: (артикул, количество, единица, склад)."""
        now = utcnow()
        with closing(self._connect()) as conn, conn:
            conn.execute("DELETE FROM stock")
            conn.executemany(
                "INSERT INTO stock(sku, qty, unit, warehouse, updated_at) VALUES (?, ?, ?, ?, ?)",
                [(sku, qty, unit, warehouse, now) for sku, qty, unit, warehouse in items],
            )
        return len(items)

    def stock_map(self) -> dict[str, dict]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT sku, qty, unit, warehouse, updated_at FROM stock").fetchall()
        return {row["sku"]: dict(row) for row in rows}

    def stock_count(self) -> int:
        with closing(self._connect()) as conn:
            return int(conn.execute("SELECT COUNT(*) AS c FROM stock").fetchone()["c"])

    def stock_updated_at(self) -> str:
        with closing(self._connect()) as conn:
            row = conn.execute("SELECT MAX(updated_at) AS t FROM stock").fetchone()
        return row["t"] or ""

    # ---------- очередь отправки ----------

    def enqueue_message(self, *, rfq_id: str, to_addr: str, subject: str, body: str, error: str = "") -> int:
        """Письмо, которое не ушло: сохраняем, чтобы не потерять, и пробуем позже.

        На одну заявку в очереди не больше одного письма. Раньше каждое нажатие
        «Отправить» при недоступной почте добавляло новую строку: три попытки —
        три одинаковых письма, и после включения SMTP клиент получал их все.
        Повтор обновляет текст и адрес, а не плодит копии.
        """
        with closing(self._connect()) as conn, conn:
            existing = conn.execute(
                "SELECT id FROM outbox WHERE rfq_id = ? AND sent_at IS NULL"
                " AND cancelled_at IS NULL ORDER BY id LIMIT 1",
                (rfq_id,),
            ).fetchone()
            if existing is not None:
                # attempts=1: ручная попытка — новый шанс, а не продолжение
                # старой серии из пяти автоматических.
                conn.execute(
                    "UPDATE outbox SET to_addr = ?, subject = ?, body = ?, attempts = 1,"
                    " last_error = ?, created_at = ? WHERE id = ?",
                    (to_addr, subject[:300], body, error[:300], utcnow(), existing["id"]),
                )
                return int(existing["id"])
            cursor = conn.execute(
                "INSERT INTO outbox(rfq_id, to_addr, subject, body, attempts, last_error, created_at)"
                " VALUES (?, ?, ?, ?, 1, ?, ?)",
                (rfq_id, to_addr, subject[:300], body, error[:300], utcnow()),
            )
            return int(cursor.lastrowid)

    def pending_messages(self, limit: int = 20) -> list[dict]:
        limit = max(1, min(int(limit), 100))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM outbox WHERE sent_at IS NULL AND cancelled_at IS NULL"
                " AND attempts < 5 ORDER BY id LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def cancel_message(self, message_id: int, reason: str) -> None:
        """Снимает письмо с отправки: причина видна в очереди и в журнале."""
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE outbox SET cancelled_at = ?, last_error = ?"
                " WHERE id = ? AND sent_at IS NULL",
                (utcnow(), reason[:300], message_id),
            )

    def cancel_pending_messages(self, rfq_id: str, reason: str) -> int:
        """Снимает все неотправленные письма заявки (расчёт изменился, отказ)."""
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "UPDATE outbox SET cancelled_at = ?, last_error = ?"
                " WHERE rfq_id = ? AND sent_at IS NULL AND cancelled_at IS NULL",
                (utcnow(), reason[:300], rfq_id),
            )
            return int(cursor.rowcount or 0)

    def last_successful_send_seconds(self, rfq_id: str) -> float | None:
        """Сколько секунд назад клиенту ушло КП (None — не отправляли).

        Нужно против двойного клика «Отправить»: два одновременных запроса
        проходят проверку статуса и оба отправляют письмо.
        """
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT created_at FROM decisions WHERE rfq_id = ? AND action = 'sent'"
                " ORDER BY id DESC LIMIT 1",
                (rfq_id,),
            ).fetchone()
        if row is None:
            return None
        try:
            created = datetime.fromisoformat(str(row["created_at"]).replace("Z", "+00:00"))
        except ValueError:
            return None
        delta = (datetime.now(timezone.utc) - created).total_seconds()
        return max(0.0, delta)

    def mark_sent(self, message_id: int) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE outbox SET sent_at = ? WHERE id = ?", (utcnow(), message_id))

    def mark_attempt_failed(self, message_id: int, error: str) -> None:
        """Считает неудачную попытку; исчерпание пяти снимает письмо с очереди.

        Раньше после пятой попытки письмо просто переставало попадать в
        `pending_messages()`, но оставалось `pending` в статистике навсегда:
        «зомби», которое никто не отправит и никто не снимет.
        """
        detail = error[:240]
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE outbox SET attempts = attempts + 1,"
                " last_error = CASE WHEN attempts + 1 >= 5 THEN ? ELSE ? END,"
                " cancelled_at = CASE WHEN attempts + 1 >= 5 THEN ? ELSE cancelled_at END"
                " WHERE id = ? AND sent_at IS NULL AND cancelled_at IS NULL",
                (
                    f"{detail} — 5 попыток, снято автоматически",
                    detail,
                    utcnow(),
                    message_id,
                ),
            )

    def outbox_stats(self) -> dict:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS total,"
                " SUM(CASE WHEN sent_at IS NULL AND cancelled_at IS NULL THEN 1 ELSE 0 END)"
                " AS pending,"
                " SUM(CASE WHEN cancelled_at IS NOT NULL THEN 1 ELSE 0 END) AS cancelled"
                " FROM outbox"
            ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "pending": int(row["pending"] or 0),
            "cancelled": int(row["cancelled"] or 0),
        }

    # ---------- обучение на правках ----------

    def learn_match(self, key: str, sku: str, *, activate: bool = False) -> None:
        """Человек подтвердил соответствие: «эта формулировка = этот артикул».

        activate=True — явное «запомнить» в очереди разбора: пара начинает
        работать сразу, без второго подтверждения. Обычная правка копит hits,
        чтобы одна случайная замена не переучила разбор.
        """
        if not key or not sku:
            return
        with closing(self._connect()) as conn, conn:
            if activate:
                conn.execute(
                    "INSERT INTO learned(key, sku, hits, misses, updated_at)"
                    " VALUES (?, ?, ?, 0, ?)"
                    " ON CONFLICT(key) DO UPDATE SET hits = MAX(hits, excluded.hits),"
                    " misses = 0, sku = excluded.sku, updated_at = excluded.updated_at",
                    (key, sku, LEARNED_MIN_HITS, utcnow()),
                )
                return
            conn.execute(
                "INSERT INTO learned(key, sku, hits, misses, updated_at) VALUES (?, ?, 1, 0, ?)"
                " ON CONFLICT(key) DO UPDATE SET hits = hits + 1, sku = excluded.sku,"
                " updated_at = excluded.updated_at",
                (key, sku, utcnow()),
            )

    def learn_miss(self, key: str, sku: str | None = None) -> None:
        """Человек убрал или заменил совпадение: доверие к паре падает."""
        if not key:
            return
        with closing(self._connect()) as conn, conn:
            if sku:
                conn.execute(
                    "UPDATE learned SET misses = misses + 1, updated_at = ? WHERE key = ? AND sku = ?",
                    (utcnow(), key, sku),
                )
            else:
                conn.execute(
                    "UPDATE learned SET misses = misses + 1, updated_at = ? WHERE key = ?",
                    (utcnow(), key),
                )

    def learned_sku(self, key: str) -> str | None:
        """Пара считается выученной, если подтверждений минимум два и они перевешивают правки."""
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT sku, hits, misses FROM learned WHERE key = ?", (key,)
            ).fetchone()
        if row is None or not pair_is_active(row["hits"], row["misses"]):
            return None
        return row["sku"]

    def learned_pairs(self, limit: int = 200) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT key, sku, hits, misses, updated_at FROM learned"
                " ORDER BY hits - misses DESC, updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        items = [dict(row) for row in rows]
        # Админке нужно видеть, какие пары реально работают: иначе «Обучение»
        # показывает строки, которые разбор уже игнорирует, и человек не понимает,
        # почему формулировка не подхватывается.
        for item in items:
            item["active"] = pair_is_active(item["hits"], item["misses"])
        return items

    def learned_active_count(self) -> int:
        """Сколько пар действительно влияет на разбор (то же правило, что в learned_sku)."""
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT hits, misses FROM learned").fetchall()
        return sum(1 for row in rows if pair_is_active(row["hits"], row["misses"]))

    def learned_count(self) -> int:
        with closing(self._connect()) as conn:
            return int(conn.execute("SELECT COUNT(*) AS c FROM learned").fetchone()["c"])

    def forget_learned(self, key: str | None = None) -> int:
        with closing(self._connect()) as conn, conn:
            if key:
                cur = conn.execute("DELETE FROM learned WHERE key = ?", (key,))
            else:
                cur = conn.execute("DELETE FROM learned")
            return cur.rowcount

    # ---------- пользователи ----------

    def create_user(self, *, email: str, password: str, role: str = "manager", name: str = "") -> User:
        email = normalize_email(email)
        if not email or "@" not in email:
            raise ValueError("нужен корректный e-mail")
        if len(password or "") < 8:
            raise ValueError("пароль короче 8 символов")
        salt, digest = hash_password(password)
        user = User(id=uuid.uuid4().hex, email=email, role=check_role(role), name=name.strip())
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO users(id, email, name, role, salt, password_hash, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (user.id, user.email, user.name, user.role, salt, digest, utcnow()),
            )
        return user

    def set_user_role(self, user_id: str, role: str) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE users SET role = ? WHERE id = ?", (check_role(role), user_id))

    def set_user_password(self, user_id: str, password: str) -> None:
        if len(password or "") < 8:
            raise ValueError("пароль короче 8 символов")
        salt, digest = hash_password(password)
        with closing(self._connect()) as conn, conn:
            # Время смены пароля обрывает все выданные ранее cookie этого человека.
            conn.execute(
                "UPDATE users SET salt = ?, password_hash = ?, password_changed_at = ? WHERE id = ?",
                (salt, digest, utcnow(), user_id),
            )

    def delete_user(self, user_id: str) -> None:
        """Мягкое удаление: пользователь блокируется, история и журнал остаются."""
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE rfqs SET assignee = NULL WHERE assignee = ?", (user_id,))
            conn.execute("UPDATE users SET deleted_at = ? WHERE id = ?", (utcnow(), user_id))

    def restore_user(self, user_id: str) -> User | None:
        """Возвращает заблокированного человека.

        Блокировка — это мягкое удаление, и она должна быть обратимой: иначе
        ошибка в одном нажатии требует новую учётку, а заявки остаются на старой.
        Возвращает пользователя для журнала или None, если блокировки не было.
        """
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT id, email, role, name FROM users WHERE id = ? AND deleted_at IS NOT NULL",
                (user_id,),
            ).fetchone()
            if row is None:
                return None
            conn.execute("UPDATE users SET deleted_at = NULL WHERE id = ?", (user_id,))
        return User(id=row["id"], email=row["email"], role=row["role"], name=row["name"])

    def blocked_users(self) -> list[User]:
        """Кого заблокировали: без этого списка блокировка необратима из интерфейса."""
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id, email, role, name FROM users WHERE deleted_at IS NOT NULL"
                " ORDER BY role, email"
            ).fetchall()
        return [User(id=r["id"], email=r["email"], role=r["role"], name=r["name"]) for r in rows]

    def admin_count(self) -> int:
        with closing(self._connect()) as conn:
            return int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM users WHERE role = 'admin' AND deleted_at IS NULL"
                ).fetchone()["c"]
            )

    def events_count(self) -> int:
        with closing(self._connect()) as conn:
            return int(conn.execute("SELECT COUNT(*) AS c FROM events").fetchone()["c"])

    def list_events(self, limit: int = 100) -> list[dict]:
        limit = max(1, min(int(limit), 500))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT action, actor, detail, created_at FROM events ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def users(self) -> list[User]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT id, email, role, name FROM users WHERE deleted_at IS NULL ORDER BY role, email"
            ).fetchall()
        return [User(id=r["id"], email=r["email"], role=r["role"], name=r["name"]) for r in rows]

    def user_count(self) -> int:
        with closing(self._connect()) as conn:
            return int(
                conn.execute("SELECT COUNT(*) AS c FROM users WHERE deleted_at IS NULL").fetchone()["c"]
            )

    def authenticate(self, email: str, password: str) -> User | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT id, email, role, name, salt, password_hash FROM users"
                " WHERE email = ? AND deleted_at IS NULL",
                (normalize_email(email),),
            ).fetchone()
        if row is None:
            # Тайминг-выравнивание: неизвестный email не должен отвечать быстрее
            # существующего с неверным паролем, иначе логин выдаёт наличие учётки.
            verify_password(password, "0" * 32, "0" * 64)
            return None
        if not verify_password(password, row["salt"], row["password_hash"]):
            return None
        return User(id=row["id"], email=row["email"], role=row["role"], name=row["name"])

    def user_by_id(self, user_id: str) -> User | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT id, email, role, name, password_changed_at FROM users"
                " WHERE id = ? AND deleted_at IS NULL",
                (user_id,),
            ).fetchone()
        if row is None:
            return None
        return User(
            id=row["id"],
            email=row["email"],
            role=row["role"],
            name=row["name"],
            password_changed_at=row["password_changed_at"] or "",
        )

    def set_assignee(self, rfq_id: str, user_id: str | None) -> None:
        with closing(self._connect()) as conn, conn:
            conn.execute("UPDATE rfqs SET assignee = ? WHERE id = ?", (user_id, rfq_id))

    def ensure_default_admin(self, password: str, email: str = "admin@local") -> User | None:
        """Первый запуск: создаём администратора из пароля в конфигурации."""
        if self.user_count() > 0:
            return None
        return self.create_user(email=email, password=password, role=ROLE_ADMIN, name="Администратор")

    # ---------- метрики времени ----------

    def rfq_timing(self, rfq_id: str) -> dict:
        """Два разных числа: сколько шёл разбор и сколько письмо ждало в очереди.

        Отсчёт — от момента, когда сервис принял письмо (`created_at`), а не от
        заголовка Date: у письма может быть старая/неверная дата (пересылка,
        ручная загрузка демо-письма), и тогда «ожидание» превращалось в дни.
        """
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT r.created_at AS received, r.received_at AS mail_date,"
                " q.created_at AS quoted, q.duration_ms AS duration_ms"
                " FROM rfqs r LEFT JOIN quotes q ON q.rfq_id = r.id"
                " WHERE r.id = ? ORDER BY q.rowid LIMIT 1",
                (rfq_id,),
            ).fetchone()
        if row is None:
            return {}
        total = _seconds_between(row["received"], row["quoted"]) if row["quoted"] else None
        duration = (row["duration_ms"] / 1000) if row["duration_ms"] is not None else None
        wait = round(max(total - duration, 0.0), 1) if (total is not None and duration is not None) else None
        return {
            "start": row["received"],
            "received_at": row["received"],
            "mail_date": row["mail_date"],
            "quoted_at": row["quoted"],
            "seconds": total,
            "duration_seconds": duration,
            "wait_seconds": wait,
        }

    def timing_stats(
        self, *, assignee: str | None = None, include_unassigned: bool = True
    ) -> dict:
        """Метрика «письмо → первый расчёт», по одной строке на заявку.

        Раньше JOIN со всеми версиями КП считал каждую правку отдельной заявкой:
        у заявки с тремя пересчётами count был 3, медиана и максимум — по
        последней версии, а не по первой. Теперь берётся первый снимок КП —
        именно он отвечает на вопрос «за сколько сервис подготовил КП».

        Отсчёт — от приёма письма сервисом (`created_at`), а не от заголовка
        Date: у старого/пересланного письма Date даёт «ожидание» в дни, и
        отчёт показывал 443 053 с вместо секунд. Заголовок Date остаётся
        в карточке заявки как «письмо от».

        assignee ограничивает выборку так же, как очередь менеджера: иначе
        медиана на главной считалась по чужим заявкам.
        """
        scope = ""
        params: list[object] = []
        if assignee:
            scope = (
                " AND (r.assignee = ? OR r.assignee IS NULL)"
                if include_unassigned
                else " AND r.assignee = ?"
            )
            params.append(assignee)
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT r.created_at AS received, r.received_at AS mail_date,"
                " q.created_at AS quoted, q.duration_ms AS duration_ms"
                " FROM rfqs r JOIN quotes q ON q.id = ("
                "   SELECT id FROM quotes WHERE rfq_id = r.id ORDER BY rowid LIMIT 1"
                f" ) WHERE 1 = 1{scope}",
                params,
            ).fetchall()
        durations: list[float] = []
        waits: list[float] = []
        for row in rows:
            total = _seconds_between(row["received"], row["quoted"])
            duration = (row["duration_ms"] / 1000) if row["duration_ms"] is not None else None
            if duration is not None:
                durations.append(duration)
            if total is not None and duration is not None:
                waits.append(max(total - duration, 0.0))

        def median(values: list[float]) -> float | None:
            if not values:
                return None
            ordered = sorted(values)
            middle = len(ordered) // 2
            result = ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2
            return round(result, 1)

        return {
            "count": len(durations),
            "median_seconds": median(durations),
            "max_seconds": round(max(durations), 1) if durations else None,
            "median_wait_seconds": median(waits),
        }


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _parse_dt(value: str):
    """Понимает и ISO из базы, и заголовок Date из письма (RFC 2822)."""
    from datetime import datetime
    from email.utils import parsedate_to_datetime

    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is None:
        from datetime import timezone

        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _seconds_between(start: str, end: str) -> float | None:
    """Разница между двумя метками времени. None, если что-то не разобралось."""
    first = _parse_dt(start)
    second = _parse_dt(end)
    if first is None or second is None:
        return None
    return max((second - first).total_seconds(), 0.0)


