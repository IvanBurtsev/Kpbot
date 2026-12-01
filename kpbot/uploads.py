"""Проверка загружаемых файлов: расширение, сигнатура и размер.

Расширение говорит, чем файл назвали, а не чем он является: «прайс.xlsx» может
быть exe, архивом или бинарным мусором, и раньше такой файл доходил до
парсера — тот падал с технической ошибкой или, хуже, разбирал не то.
"""

from __future__ import annotations

# Что мы вообще принимаем: имя расширения → как выглядит содержимое.
TEXT_KINDS = ("csv", "txt", "eml")
ZIP_MAGIC = b"PK\x03\x04"
IMAGE_MAGIC = {
    "png": (b"\x89PNG\r\n\x1a\n",),
    "jpg": (b"\xff\xd8\xff",),
    "jpeg": (b"\xff\xd8\xff",),
    "webp": (b"RIFF",),
}
# Исполняемые и документы «не того» типа: их не разбираем ни под каким именем.
_NEVER = (b"MZ", b"\x7fELF", b"%PDF", b"\xd0\xcf\x11\xe0")  # exe, elf, pdf, старый doc/xls


def _looks_like_text(raw: bytes) -> bool:
    if b"\x00" in raw:
        return False
    for encoding in ("utf-8", "cp1251"):
        try:
            raw.decode(encoding)
            return True
        except UnicodeDecodeError:
            continue
    return False


def _looks_like_xlsx(raw: bytes) -> bool:
    return raw.startswith(ZIP_MAGIC)


def check_upload(
    filename: str,
    raw: bytes,
    *,
    allowed: tuple[str, ...],
    limit: int,
) -> tuple[str, str]:
    """Проверить файл до разбора. Возвращает (вид, ошибка); ошибка пустая — ок.

    Вид — расширение без точки. Ошибку показываем человеку как есть.
    """
    name = (filename or "").strip().lower()
    suffix = name.rsplit(".", 1)[-1] if "." in name else ""
    if suffix not in allowed:
        names = ["." + kind for kind in allowed]
        wanted = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " и " + names[-1]
        return "", f"поддерживаются только {wanted}"
    if not raw:
        return "", "файл пустой"
    if len(raw) > limit:
        megabytes = limit / (1024 * 1024)
        return "", f"файл больше {megabytes:g} МБ — уменьшите его"
    if raw.startswith(_NEVER):
        return "", "это не таблица и не письмо: похоже на программу или PDF"

    if suffix == "xlsx":
        if not _looks_like_xlsx(raw):
            return "", "файл .xlsx повреждён или это не Excel: внутри нет ZIP-контейнера"
        return suffix, ""

    if suffix in TEXT_KINDS:
        if raw.startswith(ZIP_MAGIC):
            return "", f"внутри .{suffix} лежит архив или Excel, а не текст"
        if not _looks_like_text(raw):
            return "", f"файл .{suffix} не похож на текст: внутри двоичные данные"
        return suffix, ""

    if suffix in IMAGE_MAGIC:
        if suffix == "webp":
            if not (raw.startswith(b"RIFF") and raw[8:12] == b"WEBP"):
                return "", "файл .webp повреждён"
        elif not raw.startswith(IMAGE_MAGIC[suffix]):
            return "", f"файл .{suffix} повреждён: не совпадает сигнатура"
        return suffix, ""

    if suffix == "svg":
        head = raw[:4096].lower()
        if b"<svg" not in head:
            return "", "файл .svg не содержит SVG-разметки"
        return suffix, ""

    return suffix, ""
