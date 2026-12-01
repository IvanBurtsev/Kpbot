"""Замер разбора на корпусе писем: сколько строк разобрано без человека.

    python scripts/corpus_bench.py --count 100 --seed 2026 --out docs/CORPUS.md
    python scripts/corpus_bench.py --imap --count 100     # + реальные письма из ящика

Ничего не пишет в базу: только `Pipeline.analyze` (чтение прайса) и разбор
`.eml` из почты (read-only, письма не помечаются прочитанными).
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import random
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from kpbot.config import settings  # noqa: E402
from kpbot.domain import LineStatus  # noqa: E402
from kpbot.pipeline import Pipeline  # noqa: E402
from kpbot.store import Store  # noqa: E402


@dataclass(slots=True)
class Letter:
    source: str
    template: str
    text: str
    subject: str = ""


@dataclass(slots=True)
class LetterResult:
    source: str
    template: str
    subject: str
    lines: int = 0
    ok: int = 0
    ambiguous: int = 0
    no_match: int = 0
    invalid: int = 0
    is_request: bool = True
    total: str = "0.00"
    excerpt: str = ""


def _typo(text: str, rng: random.Random) -> str:
    """Порча одной буквы — так выглядят письма, набранные на бегу."""
    if len(text) < 6:
        return text
    index = rng.randrange(1, len(text) - 1)
    return text[:index] + text[index + 1] + text[index] + text[index + 2 :]


def build_corpus(pipeline: Pipeline, count: int, seed: int) -> list[Letter]:
    items = list(pipeline.price_index().items)
    if not items:
        raise SystemExit("прайс пуст: сначала загрузите прайс-лист")
    rng = random.Random(seed)
    letters: list[Letter] = []

    def pick(n: int) -> list:
        return [rng.choice(items) for _ in range(n)]

    def qty() -> int:
        return rng.choice([1, 2, 3, 4, 5, 8, 10, 12, 15, 20, 30, 50, 100, 150, 200])

    def line_numbered(item, number: int) -> str:
        return f"{number}. {item.name} — {qty()} {item.unit}"

    def line_comma(item) -> str:
        return f"{qty()} {item.unit} {item.name}"

    def line_semicolon(item) -> str:
        return f"{item.name};{qty()};{item.unit}"

    greeting = ("Здравствуйте!", "Добрый день!", "Добрый день.", "Приветствую!")
    tail = (
        "Срок — до конца недели. Оплата по счёту.",
        "Нужно на объект, самовывоз.",
        "Прошу выставить счёт на ООО «Строй-Монтаж».",
        "Если чего-то нет — предложите аналог.",
        "",
    )
    signature = (
        "С уважением, Андрей Соколов, снабжение",
        "Игорь Сергеев",
        "Спасибо!\nОльга, закупки",
        "",
    )

    # 30 нумерованных списков
    for _ in range(round(count * 0.30)):
        chosen = pick(rng.randint(2, 6))
        body = "\n".join(line_numbered(item, index) for index, item in enumerate(chosen, start=1))
        letters.append(
            Letter(
                source="synthetic",
                template="нумерованный список",
                subject="Заявка на материалы",
                text=f"{rng.choice(greeting)}\n\nПрошу рассчитать:\n\n{body}\n\n"
                f"{rng.choice(tail)}\n\n{rng.choice(signature)}\n",
            )
        )

    # 20 строк через запятую
    for _ in range(round(count * 0.20)):
        chosen = pick(rng.randint(2, 4))
        body = ", ".join(line_comma(item) for item in chosen)
        letters.append(
            Letter(
                source="synthetic",
                template="через запятую",
                subject="Заказ",
                text=f"{rng.choice(greeting)} Нужно {body}. {rng.choice(tail)}\n",
            )
        )

    # 15 таблица через точку с запятой (вставка из Excel)
    for _ in range(round(count * 0.15)):
        chosen = pick(rng.randint(2, 5))
        body = "\n".join(line_semicolon(item) for item in chosen)
        letters.append(
            Letter(
                source="synthetic",
                template="таблица ;",
                subject="Заявка (выгрузка)",
                text=f"Наименование;Кол-во;Ед.\n{body}\n\n{rng.choice(signature)}\n",
            )
        )

    # 15 опечаток и строчных букв
    for _ in range(round(count * 0.15)):
        chosen = pick(rng.randint(2, 4))
        rows = []
        for item in chosen:
            name = _typo(item.name.lower(), rng)
            rows.append(f"{name} - {qty()} {item.unit}")
        letters.append(
            Letter(
                source="synthetic",
                template="опечатки",
                subject="заявка срочно",
                text="здравствуйте нужно срочно\n" + "\n".join(rows) + "\n",
            )
        )

    # 5 писем без количества — должны уйти человеку
    for _ in range(round(count * 0.05)):
        chosen = pick(rng.randint(1, 3))
        body = "\n".join(f"- {item.name}" for item in chosen)
        letters.append(
            Letter(
                source="synthetic",
                template="без количества",
                subject="Уточните наличие",
                text=f"{rng.choice(greeting)}\n\nИнтересует:\n{body}\n\nЦены подскажите, пожалуйста.\n",
            )
        )

    # 10 смешанных: часть позиций не из прайса
    unknown = (
        "Фильтр масляный для компрессора",
        "Канистра 20 л",
        "Ключ гаечный 17х19",
        "Перчатки х/б с ПВХ",
    )
    for _ in range(round(count * 0.10)):
        chosen = pick(rng.randint(1, 3))
        rows = [f"{item.name} — {qty()} {item.unit}" for item in chosen]
        rows.append(f"{rng.choice(unknown)} — {qty()} шт")
        rng.shuffle(rows)
        letters.append(
            Letter(
                source="synthetic",
                template="есть чужие позиции",
                subject="Заявка на объект",
                text=f"{rng.choice(greeting)}\n\nНужно:\n" + "\n".join(rows) + "\n",
            )
        )

    # 5 не-заявок (рассылки) — не должны попадать в очередь
    for _ in range(round(count * 0.05)):
        letters.append(
            Letter(
                source="synthetic",
                template="не заявка",
                subject="Новости рынка",
                text="Новые проекты на бирже. Скидки 20% на весь ассортимент до пятницы. "
                "Подписаться на рассылку можно в личном кабинете.\n",
            )
        )

    while len(letters) < count:
        chosen = pick(rng.randint(2, 4))
        body = "\n".join(line_numbered(item, index) for index, item in enumerate(chosen, start=1))
        letters.append(
            Letter(
                source="synthetic",
                template="нумерованный список",
                subject="Заявка",
                text=f"{rng.choice(greeting)}\n\n{body}\n",
            )
        )
    return letters[:count]


def letters_from_imap(limit: int = 10) -> list[Letter]:
    """Последние письма из ящика (read-only): реальный корпус, если он есть.

    Собственные КП (вложения kp-<id>.pdf/docx) в корпус не берём: это не заявки,
    их отсекает и опрос почты.
    """
    import email
    import imaplib
    import re
    from email.header import decode_header, make_header

    from kpbot.mailparse import parse_eml

    if not settings.imap_host or not settings.imap_user:
        return []
    result: list[Letter] = []
    own_kp = re.compile(r"kp-[0-9a-f]{8}\.(pdf|docx)")
    try:
        client = imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port)
        try:
            client.login(settings.imap_user, settings.imap_password)
            client.select(f'"{settings.imap_folder}"', readonly=True)
            status, data = client.search(None, "ALL")
            if status != "OK":
                return []
            for uid in data[0].split()[-limit:]:
                status, payload = client.fetch(uid, "(BODY.PEEK[])")
                if status != "OK" or not payload:
                    continue
                raw = payload[0][1]
                try:
                    parsed = parse_eml(raw)
                except Exception:  # noqa: BLE001 - битое письмо не в корпус
                    continue
                if any(own_kp.fullmatch(str(name).lower()) for name in parsed.attachment_files):
                    continue
                message = email.message_from_bytes(raw)
                subject = str(make_header(decode_header(message.get("Subject", ""))))
                result.append(
                    Letter(
                        source="ящик",
                        template="реальное письмо",
                        subject=subject,
                        text=parsed.text,
                    )
                )
        finally:
            try:
                client.logout()
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001 - нет почты — не повод падать
        print(f"# почта недоступна: {exc}", file=sys.stderr)
    return result


def analyze_letters(pipeline: Pipeline, letters: list[Letter]) -> list[LetterResult]:
    results: list[LetterResult] = []
    for letter in letters:
        text = letter.text
        lines, quote, is_request = pipeline.analyze(text)
        item = LetterResult(
            source=letter.source,
            template=letter.template,
            subject=letter.subject,
            lines=len(lines),
            is_request=is_request,
            total=str(quote.total),
            excerpt=" ".join(text.split())[:160],
        )
        for line in lines:
            if line.status == LineStatus.OK:
                item.ok += 1
            elif line.status == LineStatus.AMBIGUOUS:
                item.ambiguous += 1
            elif line.status == LineStatus.NO_MATCH:
                item.no_match += 1
            else:
                item.invalid += 1
        results.append(item)
    return results


def summarize(results: list[LetterResult]) -> dict:
    lines = sum(item.lines for item in results)
    ok = sum(item.ok for item in results)
    requests = [item for item in results if item.is_request]
    auto_letters = [
        item for item in requests if item.lines and item.ok == item.lines
    ]
    return {
        "letters": len(results),
        "requests": len(requests),
        "lines": lines,
        "ok": ok,
        "ambiguous": sum(item.ambiguous for item in results),
        "no_match": sum(item.no_match for item in results),
        "invalid": sum(item.invalid for item in results),
        "auto_rate": (ok / lines) if lines else 0.0,
        "auto_letters": len(auto_letters),
        "auto_letters_rate": (len(auto_letters) / len(requests)) if requests else 0.0,
    }


def format_markdown(results: list[LetterResult], summary: dict, *, title: str) -> str:
    rows = [
        "| письмо | тип | строк | разобрано | похоже | не найдено | без кол-ва | заявка | итого, ₽ |",
        "|---|---|---:|---:|---:|---:|---:|:--:|---:|",
    ]
    for index, item in enumerate(results, start=1):
        flag = "да" if item.is_request else "нет"
        rows.append(
            f"| {index} | {item.template} | {item.lines} | {item.ok} | {item.ambiguous} | "
            f"{item.no_match} | {item.invalid} | {flag} | {item.total} |"
        )
    table = "\n".join(rows)
    by_template: dict[str, list[LetterResult]] = {}
    for item in results:
        by_template.setdefault(item.template, []).append(item)
    grouped = [
        "| тип письма | писем | строк | разобрано | похоже | не найдено | без кол-ва |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for name, items in sorted(by_template.items(), key=lambda pair: -len(pair[1])):
        grouped.append(
            f"| {name} | {len(items)} | {sum(i.lines for i in items)} | {sum(i.ok for i in items)} | "
            f"{sum(i.ambiguous for i in items)} | {sum(i.no_match for i in items)} | "
            f"{sum(i.invalid for i in items)} |"
        )
    worst = sorted(
        [item for item in results if item.lines and item.ok < item.lines],
        key=lambda item: -(item.lines - item.ok),
    )[:10]
    worst_lines = [
        "| письмо | тип | строк | разобрано | пример |",
        "|---|---|---:|---:|---|",
    ]
    for item in worst:
        worst_lines.append(
            f"| {item.subject or '—'} | {item.template} | {item.lines} | {item.ok} | {item.excerpt} |"
        )
    return f"""# {title}

Корпус: **{summary['letters']} писем**, из них заявок — {summary['requests']}.
Разбор шёл через `Pipeline.analyze` без записи в базу (только чтение прайса).

## Итог

| Показатель | Значение |
|---|---:|
| строк всего | {summary['lines']} |
| разобрано без человека (однозначно в прайсе) | {summary['ok']} |
| похоже, нужен человек | {summary['ambiguous']} |
| не найдено в прайсе | {summary['no_match']} |
| без количества/единицы | {summary['invalid']} |
| **доля строк без человека** | **{summary['auto_rate']:.1%}** |
| писем, где все строки разобраны | {summary['auto_letters']} из {summary['requests']} ({summary['auto_letters_rate']:.0%}) |

## По типам писем

{chr(10).join(grouped)}

## Худшие письма

{chr(10).join(worst_lines)}

## По письмам

{table}
"""


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Замер разбора на корпусе писем")
    parser.add_argument("--count", type=int, default=100)
    parser.add_argument("--seed", type=int, default=2026)
    parser.add_argument("--imap", action="store_true", help="добавить реальные письма из ящика")
    parser.add_argument("--imap-limit", type=int, default=10)
    parser.add_argument("--out", default="", help="куда записать markdown")
    parser.add_argument("--json", default="", help="куда записать машинный итог")
    args = parser.parse_args(argv)

    store = Store(settings.db_path)
    pipeline = Pipeline(store, settings)
    pipeline.ensure_price_list()
    letters = build_corpus(pipeline, args.count, args.seed)
    if args.imap:
        real = letters_from_imap(args.imap_limit)
        if real:
            letters = letters[: max(0, args.count - len(real))] + real
    results = analyze_letters(pipeline, letters)
    summary = summarize(results)
    summary["price_items"] = len(pipeline.price_index().items)
    summary["seed"] = args.seed
    markdown = format_markdown(results, summary, title="P0.1: замер разбора писем")
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(markdown, encoding="utf-8")
    if args.json:
        Path(args.json).write_text(
            json.dumps(
                {"summary": summary, "letters": [dataclasses.asdict(item) for item in results]},
                ensure_ascii=False,
                indent=1,
            ),
            encoding="utf-8",
        )
    print(
        f"писем {summary['letters']} · строк {summary['lines']} · разобрано {summary['ok']} "
        f"({summary['auto_rate']:.1%}) · похоже {summary['ambiguous']} · не найдено {summary['no_match']}"
    )
    if not args.out:
        print(markdown)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
