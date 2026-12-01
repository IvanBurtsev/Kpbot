"""Проверка реквизитов, которые человек вводит руками.

ИНН, КПП, телефон и банковский счёт печатаются в КП, счёте и УПД. Опечатка
там — это документ, который клиент не примет, а «78ывп7868768» в поле ИНН
раньше спокойно сохранялось: форма проверяла только длину.

Правило: формат — жёсткая ошибка (сохранять нельзя), контрольное число ИНН —
замечание (данные сохраняются, но человек видит, что цифры, похоже, с опечаткой).
"""

from __future__ import annotations

import re

# Управляющие символы: в реквизитах им делать нечего, а в PDF/счёт они попадают.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_LETTER = re.compile(r"[A-Za-zА-Яа-яЁё]")
_KPP = re.compile(r"^\d{4}[0-9A-Z]{2}\d{3}$")

# Веса контрольного числа ИНН (приказ ФНС): 10 знаков — ЮЛ, 12 — ИП.
_INN_WEIGHTS_10 = (2, 4, 10, 3, 5, 9, 4, 6, 8)
_INN_WEIGHTS_11 = (7, 2, 4, 10, 3, 5, 9, 4, 6, 8)
_INN_WEIGHTS_12 = (3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8)


def clean_text(value: object, limit: int) -> str:
    """Текст без управляющих символов, обрезанный по пределу поля."""
    return _CONTROL.sub("", str(value or "")).strip()[:limit]


def _checksum(digits: str, weights: tuple[int, ...]) -> int:
    total = sum(int(digit) * weight for digit, weight in zip(digits, weights))
    return total % 11 % 10


def check_inn(value: object) -> tuple[str, str]:
    """ИНН: (нормализованный, замечание). Формат неверный — ValueError."""
    text = clean_text(value, 32)
    if not text:
        return "", ""
    digits = re.sub(r"\s", "", text)
    if not digits.isdigit():
        raise ValueError("ИНН: только цифры — 10 у организации или 12 у ИП")
    if len(digits) not in (10, 12):
        raise ValueError(
            f"ИНН: нужно 10 цифр у организации или 12 у ИП, а введено {len(digits)}"
        )
    if len(digits) == 10:
        valid = _checksum(digits, _INN_WEIGHTS_10) == int(digits[9])
    else:
        valid = (
            _checksum(digits, _INN_WEIGHTS_11) == int(digits[10])
            and _checksum(digits, _INN_WEIGHTS_12) == int(digits[11])
        )
    if not valid:
        return digits, "ИНН не проходит проверку контрольного числа — проверьте цифры"
    return digits, ""


def check_kpp(value: object) -> str:
    """КПП: 9 знаков — 4 цифры кода ИФНС, 2 знака причины, 3 цифры номера."""
    text = re.sub(r"\s", "", clean_text(value, 16))
    if not text:
        return ""
    if not _KPP.fullmatch(text):
        raise ValueError(
            "КПП: нужно 9 знаков — 4 цифры, 2 знака причины (обычно 01) и 3 цифры"
        )
    return text


def check_phone(value: object) -> str:
    """Телефон: российские номера приводятся к «+7 (999) 123-45-67»."""
    text = clean_text(value, 40)
    if not text:
        return ""
    if re.search(r"[^\d+\-()\s.]", text):
        # «опр000-00-00» раньше молча превращалось в 000-00-00: человек не видел,
        # что часть номера потеряна, и получал «сохранено» с чужим телефоном.
        raise ValueError("телефон: только цифры, пробелы и знаки + ( ) -")
    digits = re.sub(r"\D", "", text)
    if len(digits) == 10:
        digits = "7" + digits
    elif len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    if len(digits) == 11 and digits.startswith("7"):
        return f"+7 ({digits[1:4]}) {digits[4:7]}-{digits[7:9]}-{digits[9:11]}"
    # Иностранный номер: не выдумываем формат, но требуем правдоподобную длину.
    if text.startswith("+") and 8 <= len(digits) <= 15:
        return text
    raise ValueError("телефон: нужно 10–11 цифр, например +7 (999) 123-45-67")


def check_account(value: object) -> str:
    """Расчётный счёт: ровно 20 цифр."""
    text = re.sub(r"\s", "", clean_text(value, 32))
    if not text:
        return ""
    if not text.isdigit() or len(text) != 20:
        raise ValueError("расчётный счёт: 20 цифр без пробелов")
    return text


def check_bik(value: object) -> str:
    """БИК: ровно 9 цифр."""
    text = re.sub(r"\s", "", clean_text(value, 16))
    if not text:
        return ""
    if not text.isdigit() or len(text) != 9:
        raise ValueError("БИК: 9 цифр")
    return text


def check_name(value: object, field: str = "название") -> str:
    """Название компании: 2–200 знаков и хотя бы одна буква."""
    text = clean_text(value, 200)
    if not text:
        raise ValueError(f"{field}: заполните — оно печатается в документах")
    if len(text) < 2:
        raise ValueError(f"{field}: слишком коротко")
    if not _LETTER.search(text):
        raise ValueError(f"{field}: нужны буквы, а не только цифры и знаки")
    return text


def check_address(value: object) -> str:
    """Адрес: свободный текст, но не мусор из одних знаков."""
    text = clean_text(value, 300)
    if not text:
        return ""
    if len(text) < 5:
        raise ValueError("адрес: слишком короткий — укажите город и улицу")
    if not re.search(r"[A-Za-zА-Яа-яЁё0-9]", text):
        raise ValueError("адрес: нужны буквы или цифры")
    return text


def check_signer(value: object) -> str:
    """Подписант: «Фамилия И. О., должность» — свободный текст, но не мусор."""
    text = clean_text(value, 200)
    if not text:
        return ""
    if not _LETTER.search(text):
        raise ValueError("подписант: нужны буквы — это подпись в КП и письме")
    return text


def check_company_values(values: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """Проверить поля компании (ключи `company_*`) до записи в базу.

    Возвращает очищенные значения и замечания для человека. Ошибка формата —
    ValueError: сохранять документ с таким ИНН нельзя.
    """
    cleaned = dict(values)
    warnings: list[str] = []
    checks = (
        ("company_inn", lambda raw: check_inn(raw)),
        ("company_phone", lambda raw: (check_phone(raw), "")),
        ("company_kpp", lambda raw: (check_kpp(raw), "")),
        ("company_account", lambda raw: (check_account(raw), "")),
        ("company_bik", lambda raw: (check_bik(raw), "")),
        ("company_corr_account", lambda raw: (check_account(raw), "")),
        ("company_address", lambda raw: (check_address(raw), "")),
        ("company_signer", lambda raw: (check_signer(raw), "")),
    )
    for key, check in checks:
        if key not in cleaned:
            continue
        normalized, note = check(cleaned[key])
        cleaned[key] = normalized
        if note:
            warnings.append(note)
    if "company_name" in cleaned:
        cleaned["company_name"] = check_name(cleaned["company_name"], "название компании")
    return cleaned, warnings
