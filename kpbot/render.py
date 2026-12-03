"""Рендер КП: HTML (Jinja2, autoescape), DOCX (python-docx) и PDF через headless-браузер.

PDF-адаптер сознательно необязательный: если браузер в окружении недоступен,
КП всё равно отдаётся в HTML (печать в PDF из браузера) и в DOCX (правится в Word).
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from decimal import Decimal
from email.utils import parsedate_to_datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .config import BASE_DIR, settings

log = logging.getLogger("kpbot.render")

_VENDOR = BASE_DIR / "vendor"
if _VENDOR.exists() and str(_VENDOR) not in sys.path:
    # В конец, а не в начало: установленные пакеты важнее вендорной копии.
    # Vendor остаётся запасным вариантом для окружений без PyPI.
    sys.path.append(str(_VENDOR))

_env = Environment(
    loader=FileSystemLoader(str(settings.templates_dir)),
    autoescape=select_autoescape(["html", "xml"]),
    trim_blocks=True,
    lstrip_blocks=True,
)


# Реквизиты-заглушки из конфигурации. Пока владелец не заполнил настоящие,
# документ помечается «ДЕМО»: клиент не должен получить КП от «Ромашки» с
# несуществующим ИНН и принять его за настоящий счёт.
DEMO_INNS = frozenset({"", "7700000000", "0000000000"})
DEMO_NAMES = frozenset({"", "ооо «ромашка»", 'ооо "ромашка"', "ромашка"})
DEMO_NOTE = (
    "ДЕМО: реквизиты поставщика не заполнены — документ демонстрационный, "
    "реальному клиенту его отправлять нельзя."
)


def demo_company(company: dict | None) -> bool:
    """Демонстрационные ли реквизиты: ИНН и название — заглушки из настроек.

    Проверяем оба поля: одного «настоящего» ИНН мало, если название осталось
    «ООО «Ромашка»», и наоборот. Пустой ИНН — тоже демо.
    """
    data = company or {}
    inn = str(data.get("inn") or "").strip()
    name = str(data.get("name") or "").strip().casefold()
    return inn in DEMO_INNS or name in DEMO_NAMES


def rub(value: object) -> str:
    """1234.5 -> '1 234,50'."""
    try:
        amount = Decimal(str(value if value is not None else "0"))
    except Exception:
        return str(value)
    return f"{amount:,.2f}".replace(",", " ").replace(".", ",")


def date_ru(value: object) -> str:
    """Дата для документа: «Fri, 20 Nov 2026 10:00:00 +0300» → «20.11.2026».

    Заголовок Date письма — это RFC 2822, а не ISO; резать его по символам нельзя.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = parsedate_to_datetime(text)
        if parsed is not None:
            return parsed.strftime("%d.%m.%Y")
    except (TypeError, ValueError, IndexError):
        pass
    try:
        from datetime import datetime

        return datetime.fromisoformat(text.replace("Z", "+00:00")).strftime("%d.%m.%Y")
    except ValueError:
        return text[:20]


def _qty(value: object) -> str:
    """1000.000 -> '1000', 2.500 -> '2,5'."""
    try:
        amount = Decimal(str(value if value is not None else "0"))
    except Exception:
        return str(value)
    text = format(amount, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text.replace(".", ",")


def _ui_zone() -> timezone | ZoneInfo:
    """Часовой пояс интерфейса из настроек; при опечатке — UTC, а не падение."""
    try:
        return ZoneInfo(settings.timezone or "Europe/Moscow")
    except Exception:  # нет tzdata в системе или опечатка в KPBOT_TIMEZONE
        return timezone.utc


def _to_ui_time(parsed: datetime) -> datetime:
    """UTC из базы → местное время интерфейса. Время без зоны не трогаем."""
    if parsed.tzinfo is None:
        return parsed
    try:
        return parsed.astimezone(_ui_zone())
    except (ValueError, OverflowError):
        return parsed


def dt_ru(value: object) -> str:
    """Дата и время для интерфейса: «2026-11-26T15:02:06» → «26.11.2026 15:02».

    Заголовок Date письма — RFC 2822 («Fri, 20 Nov 2026 10:00:00 +0300»), а не ISO:
    раньше карточка заявки показывала его как есть, обрезая по 16 символов.

    В базе время в UTC. Показывать его как есть нельзя: на сервере в UTC журнал
    админки отставал бы от московских часов на три часа. Поэтому переводим в
    часовой пояс сервиса (KPBOT_TIMEZONE, по умолчанию Europe/Moscow).
    """
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = parsedate_to_datetime(text)
        if parsed is not None:
            return _to_ui_time(parsed).strftime("%d.%m.%Y %H:%M")
    except (TypeError, ValueError, IndexError):
        pass
    try:
        return _to_ui_time(datetime.fromisoformat(text.replace("Z", "+00:00"))).strftime(
            "%d.%m.%Y %H:%M"
        )
    except ValueError:
        return text[:16]


def date_local(value: object) -> str:
    """Дата для документа: время из базы (UTC) → местная дата сервиса, ДД.ММ.ГГГГ.

    В счёте, УПД и акте дата печаталась срезом строки (`2026-11-28`), а в
    российских первичных документах принят формат ДД.ММ.ГГГГ; к тому же вечерний
    заказ по UTC попадал бы во вчерашний день.
    """
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parsed = parsedate_to_datetime(text)
        if parsed is not None:
            return _to_ui_time(parsed).strftime("%d.%m.%Y")
    except (TypeError, ValueError, IndexError):
        pass
    try:
        return _to_ui_time(datetime.fromisoformat(text.replace("Z", "+00:00"))).strftime("%d.%m.%Y")
    except ValueError:
        return text[:10]


def num_ru(value: object) -> str:
    """Число для интерфейса: 95.0 → «95», 8.4 → «8,4» (в русском — запятая)."""
    try:
        amount = Decimal(str(value))
    except Exception:
        return str(value)
    text = format(amount.normalize(), "f")
    return text.replace(".", ",")


def plural_ru(value: object, one: str, few: str, many: str, with_number: bool = True) -> str:
    """«1 день», «2 дня», «5 дней»: число и слово в правильной форме.

    В отчёте пилота печаталось «период: 1 дней» и «1 заявок обработано» —
    документ для клиента с ошибкой в согласовании. `with_number=False` — когда
    число уже напечатано отдельно (плитка «6 / заявок обработано»).
    """
    try:
        number = abs(int(str(value).strip()))
    except (TypeError, ValueError):
        return f"{value} {many}" if with_number else many
    tail = number % 100
    if 11 <= tail <= 14:
        word = many
    else:
        last = number % 10
        word = one if last == 1 else (few if 2 <= last <= 4 else many)
    return f"{number} {word}" if with_number else word


_env.filters["rub"] = rub
_env.filters["qty"] = _qty
_env.filters["date_ru"] = date_ru
_env.filters["date_local"] = date_local
_env.filters["dt_ru"] = dt_ru
_env.filters["num_ru"] = num_ru
_env.filters["plural_ru"] = plural_ru


def render_template(name: str, /, **context: object) -> str:
    return _env.get_template(name).render(**context)


def write_html(path: Path, html: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html, encoding="utf-8")
    return path


def _browser_candidates() -> list[Path]:
    candidates = [
        # Windows
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
        Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
        Path(settings.edge_path),
        # Linux (сервер)
        Path("/usr/bin/google-chrome"),
        Path("/usr/bin/google-chrome-stable"),
        Path("/usr/bin/chromium"),
        Path("/usr/bin/chromium-browser"),
        Path("/snap/bin/chromium"),
    ]
    return [path for path in candidates if path.exists()]


def html_to_pdf(html_path: Path, pdf_path: Path) -> tuple[bool, str]:
    """Печать в PDF: сначала браузер, если его нет — WeasyPrint.

    Возвращает (успех, чем напечатали). Ошибка не роняет пайплайн.
    """
    ok, reason = _pdf_via_browser(html_path, pdf_path)
    if ok:
        return True, "browser"

    ok_weasy, reason_weasy = _pdf_via_weasyprint(html_path, pdf_path)
    if ok_weasy:
        return True, "weasyprint"

    return False, f"{reason}; {reason_weasy}"


def _pdf_via_weasyprint(html_path: Path, pdf_path: Path) -> tuple[bool, str]:
    """Запасной движок для серверов без браузера: HTML+CSS → PDF на чистом Python."""
    try:
        from weasyprint import HTML  # noqa: PLC0415 - тяжёлый импорт, грузим по требованию
    except Exception:
        return False, "weasyprint не установлен"

    try:
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        HTML(filename=str(html_path)).write_pdf(str(pdf_path))
    except Exception as exc:  # noqa: BLE001 - любые сбои рендера не должны валить приём
        return False, f"weasyprint: {str(exc)[:160]}"

    if pdf_path.exists() and pdf_path.stat().st_size > 1024:
        return True, "ok"
    return False, "weasyprint не создал файл"


def _pdf_via_browser(html_path: Path, pdf_path: Path) -> tuple[bool, str]:
    browsers = _browser_candidates()
    if not browsers:
        return False, "браузер для печати PDF не найден"

    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    if pdf_path.exists():
        pdf_path.unlink()

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    # Свой профиль на каждый рендер: общий каталог ломался при двух
    # одновременных PDF — один запрос удалял профиль, пока другой печатал.
    profile = Path(tempfile.mkdtemp(prefix="browser-profile-", dir=settings.data_dir))

    last_error = "неизвестная ошибка"
    try:
        for browser in browsers:
            command = [
                str(browser),
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                "--disable-background-networking",
                f"--user-data-dir={profile}",
                "--no-pdf-header-footer",
                f"--print-to-pdf={pdf_path}",
                html_path.as_uri(),
            ]
            try:
                completed = subprocess.run(  # noqa: S603 - аргументы фиксированы, shell=False
                    command,
                    capture_output=True,
                    timeout=settings.pdf_timeout_seconds,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                last_error = "печать PDF не уложилась в таймаут"
                continue
            except OSError as exc:
                last_error = f"не удалось запустить {browser.name}: {exc}"
                continue

            if pdf_path.exists() and pdf_path.stat().st_size > 1024:
                return True, "ok"
            stderr = completed.stderr.decode("utf-8", "replace").strip().splitlines()
            last_error = f"{browser.name}: код {completed.returncode}" + (
                f", {stderr[-1][:160]}" if stderr else ""
            )
    finally:
        shutil.rmtree(profile, ignore_errors=True)

    return False, last_error


def _doc_para(doc, text: str, size: int | None = None):
    """Абзац с текстом, который может быть пустым (пустые реквизиты — не ошибка)."""
    from docx.shared import Pt

    paragraph = doc.add_paragraph(text)
    if size is not None:
        for run in paragraph.runs:
            run.font.size = Pt(size)
    return paragraph


def _doc_logo(doc, company: dict[str, str]) -> None:
    """Логотип компании в DOCX.

    Поле «Логотип» в админке работало для HTML и PDF, а в DOCX его не было —
    клиент получал документ без бренда. python-docx понимает png/jpeg/gif/bmp;
    SVG и WebP пропускаем: КП важнее логотипа и не должно падать.
    """
    logo = str(company.get("logo") or "").strip()
    if not logo.startswith("data:image/"):
        return
    head, _, payload = logo.partition(",")
    kind = head.split(";")[0][len("data:image/"):].lower()
    if kind not in {"png", "jpeg", "jpg", "gif", "bmp"}:
        log.info("логотип %s в DOCX не поддерживается — пропуск", kind)
        return
    try:
        import base64
        from io import BytesIO

        from docx.shared import Cm

        doc.add_picture(BytesIO(base64.b64decode(payload)), width=Cm(4))
    except Exception as exc:  # логотип не должен ломать КП
        log.warning("логотип не добавлен в DOCX: %s", exc)


def render_quote_docx(
    path: Path,
    *,
    company: dict[str, str],
    client: dict[str, str],
    rfq: dict[str, str],
    quote: object,
    valid_days: int,
) -> Path:
    """КП в DOCX — его можно править в Word и печатать в PDF оттуда."""
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Cm, Pt

    doc = Document()
    section = doc.sections[0]
    section.page_width = Cm(21)
    section.page_height = Cm(29.7)
    section.left_margin = Cm(1.6)
    section.right_margin = Cm(1.2)

    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(10)

    _doc_logo(doc, company)

    if demo_company(company):
        # Плашка в самом верху: её видно и в Word, и в PDF, напечатанном из Word.
        from docx.shared import RGBColor

        stamp = doc.add_paragraph()
        stamp_run = stamp.add_run(DEMO_NOTE)
        stamp_run.bold = True
        stamp_run.font.size = Pt(12)
        stamp_run.font.color.rgb = RGBColor(0xB0, 0x1B, 0x1B)

    title = doc.add_paragraph()
    run = title.add_run(company["name"])
    run.bold = True
    run.font.size = Pt(14)

    for text in (
        f"ИНН {company['inn']} · КПП {company['kpp']}",
        company["address"],
        f"{company['phone']} · {company['email']}",
    ):
        if text.strip():
            _doc_para(doc, text, 8)

    head = doc.add_paragraph()
    head.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    number = quote.number if getattr(quote, "number", None) else rfq["id"][:8].upper()
    issued = date_ru(rfq.get("received_at", ""))
    head_run = head.add_run(f"Коммерческое предложение № {number}" + (f" от {issued}" if issued else ""))
    head_run.bold = True
    head_run.font.size = Pt(13)

    meta = doc.add_paragraph()
    meta.add_run(f"Кому: {client['sender']}\nПо заявке: {client['subject']}")

    table = doc.add_table(rows=1, cols=7)
    table.style = "Table Grid"
    headers = ("№", "Наименование", "Артикул", "Ед.", "Кол-во", "Цена, ₽", "Сумма, ₽")
    for index, label in enumerate(headers):
        cell = table.rows[0].cells[index]
        cell.text = label
        for paragraph in cell.paragraphs:
            for cell_run in paragraph.runs:
                cell_run.bold = True
                cell_run.font.size = Pt(8)

    for number, line in enumerate(quote.lines, start=1):
        cells = table.add_row().cells
        values = (
            str(number),
            line.name,
            line.sku,
            line.unit,
            _qty(line.qty),
            rub(line.price),
            rub(line.amount),
        )
        for index, value in enumerate(values):
            cells[index].text = value
            for paragraph in cells[index].paragraphs:
                for cell_run in paragraph.runs:
                    cell_run.font.size = Pt(9)

    doc.add_paragraph()
    delivery_vat = getattr(quote, "delivery_vat", Decimal("0.00"))
    breakdown = [item for item in getattr(quote, "vat_breakdown", []) if item[2]]
    rates_part = [
        (f"НДС {int(round(rate * 100))}%", f"{rub(rate_vat)} ₽")
        for rate, _net, rate_vat in breakdown
    ]
    if getattr(quote, "prices_include_vat", False):
        totals = [
            ("Сумма с НДС по товарам", f"{rub(quote.subtotal + quote.vat - delivery_vat)} ₽"),
        ]
        if len(breakdown) > 1:
            totals.extend(
                (label.replace("НДС", "В том числе НДС", 1), value)
                for label, value in rates_part
            )
        else:
            totals.append(
                (f"В том числе НДС {int(round(quote.vat_rate * 100))}%", f"{rub(quote.vat)} ₽")
            )
        totals.append(("Доставка с НДС", f"{rub(quote.delivery)} ₽"))
    else:
        totals = [("Сумма без НДС", f"{rub(quote.subtotal)} ₽")]
        if len(breakdown) > 1:
            totals.extend(rates_part)
        else:
            totals.append(
                (f"НДС {int(round(quote.vat_rate * 100))}%", f"{rub(quote.vat)} ₽")
            )
        totals.append(("Доставка без НДС", f"{rub(quote.delivery)} ₽"))
    for label, value in totals:
        row = doc.add_paragraph()
        row.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        row.add_run(f"{label}: {value}")

    total = doc.add_paragraph()
    total.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    total_run = total.add_run(f"Итого к оплате: {rub(quote.total)} ₽")
    total_run.bold = True
    total_run.font.size = Pt(12)

    if quote.excluded:
        note = doc.add_paragraph()
        note.add_run(
            f"Позиции, требующие уточнения ({len(quote.excluded)}): "
            "в расчёт не включены, цену по ним не подтверждаем."
        ).italic = True
        for item in quote.excluded:
            doc.add_paragraph(f"— {item}", style="List Bullet")

    doc.add_paragraph(
        f"Предложение действительно {valid_days} календарных дней с даты выставления."
    )
    doc.add_paragraph("Срок поставки и условия оплаты согласуются отдельно.")

    doc.add_paragraph()
    sign = doc.add_paragraph()
    sign.add_run("\n\n" + company["signer"] + "\n_______________________ / подпись, печать")

    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return path