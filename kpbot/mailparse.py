"""Разбор письма (.eml) в текст. Никакого HTML-рендера и никаких переходов по ссылкам."""

from __future__ import annotations

import email
import csv
import hashlib
import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage, Message
from email.utils import formatdate, make_msgid, parseaddr
from html.parser import HTMLParser
from pathlib import Path

MAX_TEXT_CHARS = 200_000
# Вложение-заявка (Excel/Word/PDF): не больше 5 МБ на файл и 20 МБ распакованных
# данных. Второе — защита от zip-бомбы: xlsx/docx внутри zip, и «файл на 20 КБ»
# может развернуться в гигабайты.
MAX_ATTACHMENT_BYTES = 5 * 1024 * 1024
MAX_ATTACHMENT_UNCOMPRESSED = 20 * 1024 * 1024
MAX_ATTACHMENT_TEXT = 60_000
# Вложение может быть и «письмом на 50 000 строк». Раньше текст собирался
# целиком в память и обрезался уже после: один xlsx на 20 МБ распаковки
# съедал память процесса и время воркера. Теперь читаем до бюджета.
MAX_ATTACHMENT_ROWS = 5000
MAX_ATTACHMENTS = 10
_WHITESPACE = re.compile(r"[ \t\u00a0]+")
# Заголовки, по которым видно, что перед нами письмо, а не текст заявки.
# Список закрытый: строка «SKU: 123» в обычном текстовом файле письмом не делает.
_EMAIL_HEADERS = (
    b"from", b"subject", b"date", b"message-id", b"mime-version", b"content-type",
    b"to", b"return-path", b"received", b"dkim-signature", b"delivered-to", b"reply-to",
)


class _HtmlText(HTMLParser):
    """HTML → текст с сохранением строк таблиц.

    Раньше теги просто заменялись на перевод строки, и табличная заявка
    превращалась в столбик «Уголок 50х50 / 200 / шт», где количество уже
    не связано с названием. Теперь ячейки строки склеиваются пробелом,
    а строки таблицы разделяются переводом строки.
    """

    _BLOCK = {
        "p", "div", "br", "li", "ul", "ol", "tr", "table", "h1", "h2", "h3",
        "h4", "h5", "h6", "blockquote", "pre", "section", "article", "header",
        "footer",
    }
    _CELL = {"td", "th"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style"}:
            self._skip_depth += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")
        elif tag in self._CELL:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in self._BLOCK:
            self.parts.append("\n")
        elif tag in self._CELL:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self.parts.append(data)

    def text(self) -> str:
        return "".join(self.parts)


@dataclass(slots=True)
class ParsedEmail:
    sender: str
    subject: str
    message_id: str
    received_at: str
    text: str
    attachments: list[str] = field(default_factory=list)
    # Все имена файлов, даже если текст из них не извлёкся: по имени узнаём
    # собственное КП (kp-<id>.pdf/docx), вернувшееся в ящик.
    attachment_files: list[str] = field(default_factory=list)


def sender_display_name(value: str) -> str:
    """«ИП Сергеев <mail@example.ru>» → «ИП Сергеев»; без имени остаётся адрес."""
    text = (value or "").strip()
    if not text:
        return ""
    match = re.match(r'^\s*"?([^"<]*?)"?\s*<[^>]+>\s*$', text)
    name = (match.group(1).strip() if match else text).strip().strip('"')
    return name or text


def sender_address(value: str) -> str:
    """«ИП Сергеев <mail@example.ru>» → «mail@example.ru».

    Отправитель заявки может быть записан с названием компании: заказ из личного
    кабинета клиента приходит именно так. В поле «Кому» карточки должен попадать
    чистый адрес — иначе браузер считает его неверным и не даёт отправить КП.
    """
    text = (value or "").strip()
    if not text:
        return ""
    parsed = parseaddr(text)[1].strip()
    return parsed or text


def _has_email_headers(raw: bytes) -> bool:
    """Файл начинается с заголовков письма (From:, Subject:, MIME-Version: …)?"""
    head = raw[:4096]
    if head.startswith(b"\xef\xbb\xbf"):
        head = head[3:]
    lines = [line.rstrip(b"\r") for line in head.split(b"\n")[:20]]
    start = 0
    # Письмо может начинаться с пустой строки (так бывает после сохранения из
    # некоторых клиентов), но не может начинаться с текста заявки.
    while start < len(lines) and not lines[start].strip() and start < 2:
        start += 1
    for line in lines[start:]:
        if not line.strip():
            return False
        if line.split(b":", 1)[0].strip().lower() in _EMAIL_HEADERS:
            return True
    return False


def _decode_plain_text(raw: bytes) -> str:
    """Текст заявки без заголовков письма: UTF-8, затем windows-1251.

    Раньше такой файл отдавался в email-парсер, который читал его как us-ascii:
    все кириллические буквы превращались в «�», и заявка «не находилась».
    """
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _looks_binary(text: str) -> bool:
    """Файл переименован в .txt/.eml, но это не текст (архив, картинка, docx).

    cp1251 декодирует любые байты, поэтому без проверки «заявка» из архива
    могла бы уйти в очередь мусорными строками. Управляющие символы — надёжный
    признак двоичных данных; 1% — с большим запасом.
    """
    sample = text[:20_000]
    if not sample:
        return False
    control = sum(1 for char in sample if char < " " and char not in "\n\r\t")
    return control > len(sample) * 0.01


def _repair_decoding(part: Message, payload: str) -> str:
    """Перекодирует часть письма, если декодер поставил символы замены."""
    raw_payload = part.get_payload(decode=True) or b""
    if not raw_payload:
        return payload
    candidates = (part.get_content_charset(), "utf-8", "cp1251")
    for encoding in candidates:
        if not encoding:
            continue
        try:
            decoded = raw_payload.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
        if "\ufffd" not in decoded:
            return decoded
    return payload


def parse_eml(raw: bytes) -> ParsedEmail:
    if not raw:
        raise ValueError("пустое письмо")
    if len(raw) > 20 * 1024 * 1024:
        raise ValueError("письмо больше 20 МБ")

    message_id_auto = f"local-{hashlib.sha256(raw).hexdigest()[:32]}"
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if not _has_email_headers(raw):
        # Заявка сохранена как обычный текст: заголовков письма нет, отправителя
        # и темы тоже. Имя файла и подпись «загрузка с компьютера» подставит
        # пайплайн — иначе в очереди была бы пустая строка без ссылки.
        text = _decode_plain_text(raw)
        if not text.strip():
            raise ValueError("пустой файл")
        if _looks_binary(text):
            raise ValueError("файл не похож на текст — нужен .eml или .txt")
        return ParsedEmail(
            sender="",
            subject="",
            message_id=message_id_auto,
            received_at=now,
            text=text[:MAX_TEXT_CHARS],
        )

    msg: Message = email.message_from_bytes(raw, policy=policy.default)

    sender = parseaddr(str(msg.get("From", "")))[1] or str(msg.get("From", "")).strip()
    subject = str(msg.get("Subject", "")).strip()
    # hash(raw) не годится: в Python он рандомизируется на каждый процесс, и
    # после рестарта то же письмо получало новый Message-ID — дубль в очереди.
    message_id = str(msg.get("Message-ID", "")).strip() or message_id_auto
    received_at = str(msg.get("Date", "")).strip() or now

    text, attachments, attachment_files = _extract_text(msg)
    if not text and not attachments:
        raise ValueError("в письме нет ни текста, ни разбираемых вложений")
    if text and not attachments and _looks_binary(text):
        # Текстовая часть — на самом деле двоичные данные (письмо собрано
        # программой с ошибкой). Разбирать такое в позиции нельзя.
        raise ValueError("в письме нет читаемого текста — проверьте кодировку")

    return ParsedEmail(
        sender=sender[:320],
        subject=subject[:500],
        message_id=message_id[:500],
        received_at=received_at,
        text=text[:MAX_TEXT_CHARS],
        attachments=attachments,
        attachment_files=attachment_files,
    )


def _zip_uncompressed_size(data: bytes) -> int:
    """Сколько распакуется: защита от zip-бомбы в xlsx/docx."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            return sum(item.file_size for item in archive.infolist())
    except (zipfile.BadZipFile, OSError):
        return 0


def _xlsx_text(data: bytes) -> str:
    from openpyxl import load_workbook

    book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    lines: list[str] = []
    used = 0
    try:
        for sheet in book.worksheets:
            for index, row in enumerate(sheet.iter_rows(values_only=True)):
                if index >= MAX_ATTACHMENT_ROWS or used >= MAX_ATTACHMENT_TEXT:
                    return "\n".join(lines)
                cells = [str(cell).strip() for cell in row if cell not in (None, "")]
                if cells:
                    line = " ".join(cells)
                    lines.append(line)
                    used += len(line) + 1
    finally:
        book.close()
    return "\n".join(lines)


def _docx_text(data: bytes) -> str:
    from docx import Document

    document = Document(io.BytesIO(data))
    lines: list[str] = []
    used = 0

    def add(text: str) -> bool:
        """Добавляет строку, пока не исчерпан бюджет. False — пора остановиться."""
        nonlocal used
        text = text.strip()
        if not text:
            return True
        lines.append(text)
        used += len(text) + 1
        return used < MAX_ATTACHMENT_TEXT and len(lines) < MAX_ATTACHMENT_ROWS

    for paragraph in document.paragraphs:
        if not add(paragraph.text):
            return "\n".join(lines)
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if cells and not add(" ".join(cells)):
                return "\n".join(lines)
    return "\n".join(lines)


def _pdf_text(data: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError:
        return ""
    try:
        reader = PdfReader(io.BytesIO(data))
        parts: list[str] = []
        used = 0
        for page in reader.pages[:30]:
            text = page.extract_text() or ""
            parts.append(text)
            used += len(text)
            if used >= MAX_ATTACHMENT_TEXT:
                break
        return "\n".join(parts)
    except Exception:  # noqa: BLE001 - битый PDF не должен ронять разбор письма
        return ""


def _csv_text(data: bytes) -> str:
    """CSV-вложение → строки «наименование — количество единица».

    Раньше CSV отдавался как обычный текст, а экстрактор режет текст по «;»:
    строка «Уголок 50х50;200;шт» превращалась в три обрывка без пары
    «количество + единица» и не давала ни одной позиции.
    """
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1251", "replace")
    sample = text[:4096]
    delimiter = max((";", ",", "\t"), key=sample.count)
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    rows = [row for row in rows if any(str(cell).strip() for cell in row)]
    if not rows:
        return text

    header = [str(cell).strip().casefold() for cell in rows[0]]

    def column(*needles: str) -> int | None:
        for index, cell in enumerate(header):
            if any(needle in cell for needle in needles):
                return index
        return None

    name_col = column("наимен", "товар", "номенклат", "позиц")
    qty_col = column("кол-во", "количество", "колич")
    unit_col = column("ед.", "единиц", "ед ")
    has_header = name_col is not None and (qty_col is not None or unit_col is not None)
    # Без шапки считаем порядок «название;количество;единица» — типовой формат
    # выгрузки из 1С и таблиц, которые присылают снабженцы.
    if not has_header:
        name_col, qty_col, unit_col = 0, 1 if len(rows[0]) > 1 else None, 2 if len(rows[0]) > 2 else None
        data_rows = rows
    else:
        data_rows = rows[1:]

    lines: list[str] = []
    for row in data_rows[:MAX_ATTACHMENT_ROWS]:
        def cell(index: int | None, row=row) -> str:
            if index is None or index >= len(row):
                return ""
            return str(row[index]).strip()

        name = cell(name_col)
        if not name:
            continue
        qty = cell(qty_col)
        unit = cell(unit_col)
        line = name
        if qty:
            line += f" — {qty}"
        if unit:
            line += f" {unit}"
        lines.append(line)
    return "\n".join(lines)


def _attachment_text(filename: str, data: bytes) -> str:
    """Текст вложения-заявки: xlsx, docx, pdf, csv/txt."""
    suffix = Path(filename).suffix.lower()
    if suffix in {".xlsx", ".xlsm"}:
        if _zip_uncompressed_size(data) > MAX_ATTACHMENT_UNCOMPRESSED:
            return ""
        return _xlsx_text(data)
    if suffix == ".docx":
        if _zip_uncompressed_size(data) > MAX_ATTACHMENT_UNCOMPRESSED:
            return ""
        return _docx_text(data)
    if suffix == ".pdf":
        return _pdf_text(data)
    if suffix in {".csv", ".txt"}:
        if suffix == ".csv":
            return _csv_text(data)
        try:
            return data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return data.decode("cp1251", "replace")
    return ""


def _extract_text(msg: Message) -> tuple[str, list[str], list[str]]:
    plain_parts: list[str] = []
    html_parts: list[str] = []
    attachment_parts: list[str] = []
    attachment_names: list[str] = []
    attachment_files: list[str] = []

    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        filename = part.get_filename()
        if filename:
            # Заявка часто лежит в Excel/Word/PDF, а в теле — «список во вложении».
            if len(attachment_names) >= MAX_ATTACHMENTS:
                continue
            try:
                payload = part.get_payload(decode=True)
            except Exception:  # noqa: BLE001 - битое вложение не должно ронять письмо
                payload = None
            if not payload or len(payload) > MAX_ATTACHMENT_BYTES:
                continue
            # Имя вложения нужно и без текста: по нему узнаём собственное КП
            # (kp-<id>.pdf/docx), даже если PDF не читается (скан, битый файл).
            attachment_files.append(filename[:120])
            try:
                extracted = _attachment_text(filename, payload)
            except Exception:  # noqa: BLE001 - битый файл пропускаем
                extracted = ""
            if extracted.strip():
                attachment_parts.append(extracted[:MAX_ATTACHMENT_TEXT])
                attachment_names.append(filename[:120])
            continue
        content_type = part.get_content_type()
        if content_type not in {"text/plain", "text/html"}:
            continue
        try:
            payload = part.get_content()
        except Exception:
            continue
        if not isinstance(payload, str):
            continue
        if "\ufffd" in payload:
            # Письмо без charset (или с неверным) — старые клиенты и 1С пишут
            # windows-1251. email-парсер декодирует как us-ascii и ставит «�»:
            # заявка приходит «нечитаемой» и не находится в прайсе. Пробуем
            # объявленную кодировку, UTF-8 и windows-1251 — без потери букв.
            payload = _repair_decoding(part, payload)
        if content_type == "text/plain":
            plain_parts.append(payload)
        else:
            html_parts.append(payload)

    # multipart/alternative часто присылает пустой text/plain и полный HTML.
    # Наличие части — не повод игнорировать HTML: иначе письмо выглядит пустым
    # и уходит в skipped, хотя заявка в нём есть.
    if any(part.strip() for part in plain_parts):
        body = "\n".join(part for part in plain_parts if part.strip())
    else:
        parser = _HtmlText()
        parser.feed("\n".join(html_parts))
        parser.close()
        body = parser.text()

    chunks = ([body] if body.strip() else []) + attachment_parts
    text = _WHITESPACE.sub(" ", "\n".join(chunks))
    lines = [line.strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line), attachment_names, attachment_files


def build_reply_eml(
    *,
    sender_to: str,
    sender_from: str,
    subject: str,
    body: str,
    in_reply_to: str | None = None,
) -> bytes:
    """Текст ответа клиенту. Отправку выполняет отдельный шаг."""
    msg = EmailMessage()
    msg["From"] = sender_from
    msg["To"] = sender_to
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = make_msgid(domain="kpbot.local")
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)
    return msg.as_bytes()