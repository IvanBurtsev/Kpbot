#!/usr/bin/env python3
"""Стенд «объём»: прайс 10 000 позиций, 1 000 заявок, 300 заказов ЛК.

Зачем: на 55 позициях и 17 заявках всё быстро. «Страница грузится 8 секунд»
и «поиск не находит» появляются на данных клиента. Скрипт поднимает такой
стенд на **копии** (свой каталог данных, боевую `data/` не трогает) и меряет
бюджеты из ТЗ §9: страница прайса < 1 с, поиск < 1 с, очередь < 1 с.

Запуск:

    python scripts/e2e/volume.py --reset
    # затем поднять сервис на этом каталоге и замерить HTTP:
    python scripts/e2e/volume.py --url http://127.0.0.1:8011 --password ...

Без `--url` скрипт только собирает данные и меряет работу хранилища —
это не заменяет замер страницы, но ловит медленные запросы к SQLite.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def prepare_env(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    os.environ["KPBOT_DATA_DIR"] = str(data_dir)
    os.environ["KPBOT_ENV_FILE"] = "none"
    os.environ["KPBOT_ENV"] = "dev"
    os.environ["KPBOT_OFFLINE"] = "1"
    os.environ["KPBOT_LLM_ENABLED"] = "false"
    os.environ["KPBOT_TELEGRAM_ENABLED"] = "false"
    os.environ["KPBOT_MAX_ENABLED"] = "false"
    os.environ["KPBOT_SMTP_ENABLED"] = "false"
    os.environ["KPBOT_PDF_ENABLED"] = "false"
    os.environ["KPBOT_API_KEY"] = "volume-key"
    os.environ["KPBOT_UI_PASSWORD"] = os.environ.get("KPBOT_VOLUME_PASSWORD", "volume-pass")
    os.environ["KPBOT_ALLOW_SHARED_LOGIN"] = "1"
    sys.path.insert(0, str(ROOT))


def build_price(size: int, seed: int = 7) -> list:
    from kpbot.domain import PriceItem

    rng = random.Random(seed)
    names = [
        "Уголок монтажный {n}х{n} мм стальной",
        "Кабель ВВГнг-LS {n}х{a}.5",
        "Труба ППР {n} мм PN20",
        "Саморез по дереву {a}.2х{n} мм",
        "Цемент М{n} {a} кг",
        "Плита OSB {n} мм 1250х2500",
        "Кран шаровой {a}/2 дюйма латунь",
        "Профиль ПН-{n}/{a} 3 м",
        "Грунтовка глубокого проникновения {n} л",
        "Пена монтажная {n} мл",
    ]
    items = []
    for index in range(size):
        template = names[index % len(names)]
        name = template.format(
            n=rng.choice([16, 20, 25, 32, 40, 50, 75, 100, 500, 750]),
            a=rng.choice([1, 2, 3, 5, 6, 9]),
        )
        items.append(
            PriceItem(
                sku=f"SKU-{index:06d}",
                name=f"{name} №{index}",
                unit="шт" if index % 3 else "м",
                price=Decimal(f"{rng.randint(50, 50000) / 100:.2f}"),
            )
        )
    return items


def build_volume(data_dir: Path, price_size: int, rfq_count: int, order_count: int) -> dict:
    from kpbot.cabinet_store import CabinetStore
    from kpbot.domain import LineStatus, RfqLine
    from kpbot.pipeline import calc_settings, price_quote
    from kpbot.store import Store

    from kpbot.config import settings

    db_path = data_dir / "kpbot.sqlite3"
    store = Store(db_path)
    store.init_schema()

    started = time.perf_counter()
    items = build_price(price_size)
    count = store.replace_price_items(items)
    price_seconds = time.perf_counter() - started
    print(f"прайс: {count} позиций за {price_seconds:.2f} с")

    rng = random.Random(11)
    calc = calc_settings(store, settings)
    catalogue = {item.sku: item for item in items}
    started = time.perf_counter()
    now = datetime.now(timezone.utc)
    for index in range(rfq_count):
        picked = rng.sample(items, 5)
        lines = [
            RfqLine(
                idx=position,
                raw_text=f"{item.name} — {qty} {item.unit}",
                qty=Decimal(qty),
                unit=item.unit,
                matched_sku=item.sku,
                matched_name=item.name,
                match_score=1.0,
                status=LineStatus.OK,
            )
            for position, (item, qty) in enumerate(
                [(item, rng.randint(1, 20)) for item in picked], start=1
            )
        ]
        quote = price_quote(lines, catalogue, **calc.as_kwargs())
        rfq_id = f"{index:032x}"
        received = (now - timedelta(minutes=index * 7)).isoformat()
        store.save_rfq(
            rfq_id=rfq_id,
            message_id=f"volume-{index}@example.ru",
            sender=f"client{index % 50}@example.ru",
            subject=f"Объёмная заявка №{index}",
            received_at=received,
            status="draft_ready",
            raw_text="\n".join(line.raw_text for line in lines),
            lines=lines,
        )
        store.save_quote(f"{index:032x}", rfq_id, quote)
    rfq_seconds = time.perf_counter() - started
    print(f"заявки: {rfq_count} за {rfq_seconds:.2f} с")

    cabinet = CabinetStore(db_path)
    company = cabinet.create_company("ООО Объём", inn="2634000099")
    client = cabinet.create_user(
        company["id"], email="volume@example.ru", password="volume-client",
        role="client_admin", name="Объём",
    )
    started = time.perf_counter()
    for index in range(order_count):
        picked = rng.sample(items[:200], 2)
        lines = [
            {
                "sku": item.sku, "name": item.name, "unit": item.unit,
                "qty": 2, "price": str(item.price), "amount": str(item.price * 2),
            }
            for item in picked
        ]
        total = sum(Decimal(line["amount"]) for line in lines)
        cabinet.create_order(
            company_id=company["id"], created_by=client["id"],
            number=cabinet.next_number(), comment="объём",
            total=str(total), lines=lines,
        )
    order_seconds = time.perf_counter() - started
    print(f"заказы ЛК: {order_count} за {order_seconds:.2f} с")
    return {
        "price_items": count,
        "rfqs": rfq_count,
        "orders": order_count,
        "price_build_seconds": round(price_seconds, 2),
        "rfq_build_seconds": round(rfq_seconds, 2),
        "order_build_seconds": round(order_seconds, 2),
    }


def measure_store() -> dict:
    from kpbot.config import settings
    from kpbot.store import Store

    store = Store(settings.db_path)
    results = {}

    def timed(name: str, func):
        started = time.perf_counter()
        value = func()
        results[name] = {
            "ms": round((time.perf_counter() - started) * 1000, 1),
            "rows": value if isinstance(value, int) else None,
        }
        return value

    timed("очередь: 50 заявок", lambda: len(store.list_rfqs(51)))
    timed("очередь: поиск", lambda: len(store.list_rfqs(51, query="Объёмная заявка №99")))
    timed("отчёт за 30 дней", lambda: len(store.report(30) or {}) or 1)
    timed("прайс: все 10 000", lambda: len(store.price_items()))
    timed("прайс: поиск по названию", lambda: len([
        item for item in store.price_items() if "уголок" in item.name.lower()
    ]))
    timed("заявка: карточка + расчёт", lambda: len(store.get_rfq(f"{42:032x}") or {}))
    return results


def measure_http(url: str, password: str, email: str = "admin@local") -> dict:
    import httpx

    results = {}
    with httpx.Client(base_url=url.rstrip("/"), follow_redirects=False, timeout=60) as client:
        # Вход общим паролем разрешён только на этом стенде (KPBOT_ALLOW_SHARED_LOGIN).
        login = client.post("/ui/login", data={"password": password})
        if login.status_code != 303:
            login = client.post("/ui/login", data={"email": email, "password": password})
        if login.status_code != 303:
            raise SystemExit(f"вход на стенд не выполнен: HTTP {login.status_code}")
        for name, path in (
            ("/ui", "/ui"),
            ("/ui/prices", "/ui/prices"),
            ("/ui/prices?q=уголок", "/ui/prices?q=уголок"),
            ("/ui/prices?page=50", "/ui/prices?page=50"),
            ("/ui/report", "/ui/report"),
            ("/api/v1/health", "/api/v1/health"),
        ):
            started = time.perf_counter()
            response = client.get(path)
            results[name] = {
                "ms": round((time.perf_counter() - started) * 1000, 1),
                "status": response.status_code,
                "bytes": len(response.content),
            }
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Объёмный стенд kpbot")
    parser.add_argument("--data-dir", default=".tmp/volume/data")
    parser.add_argument("--price", type=int, default=10_000)
    parser.add_argument("--rfqs", type=int, default=1_000)
    parser.add_argument("--orders", type=int, default=300)
    parser.add_argument("--reset", action="store_true", help="удалить старый стенд")
    parser.add_argument("--skip-build", action="store_true",
                        help="не пересобирать данные, только замерить готовый стенд")
    parser.add_argument("--url", default="", help="живой стенд для HTTP-замеров")
    parser.add_argument("--password", default=os.environ.get("KPBOT_VOLUME_PASSWORD", "volume-pass"))
    args = parser.parse_args()

    data_dir = Path(args.data_dir)
    if not data_dir.is_absolute():
        data_dir = ROOT / data_dir
    if args.reset and data_dir.exists():
        shutil.rmtree(data_dir, ignore_errors=True)

    prepare_env(data_dir)
    report = {"generated_at": datetime.now().isoformat(timespec="seconds")}
    if args.skip_build:
        report["built"] = {"skipped": True}
    else:
        report["built"] = build_volume(data_dir, args.price, args.rfqs, args.orders)
    report["store"] = measure_store()

    if args.url:
        report["http"] = measure_http(args.url, args.password)

    report_path = data_dir.parent / "report.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\nбюджеты §9:")
    budgets = {
        "очередь: 50 заявок": 1000,
        "очередь: поиск": 1000,
        "прайс: все 10 000": 1000,
        "прайс: поиск по названию": 1000,
    }
    failed = 0
    for name, data in report["store"].items():
        budget = budgets.get(name, 2000)
        mark = "ok" if data["ms"] <= budget else "МЕДЛЕННО"
        if mark != "ok":
            failed += 1
        print(f"  [{mark:8}] {name:34} {data['ms']:>8} мс (бюджет {budget} мс)")
    for name, data in (report.get("http") or {}).items():
        mark = "ok" if data["ms"] <= 1000 and data["status"] in (200, 303) else "ПРОВЕРИТЬ"
        if mark != "ok":
            failed += 1
        print(f"  [{mark:8}] HTTP {name:30} {data['ms']:>8} мс · {data['status']} · {data['bytes']} Б")
    print(f"\nданные: {data_dir}")
    print(f"отчёт: {report_path}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
