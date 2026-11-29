"""Отчёт пилота: цифры, которые показывают клиенту после двух недель.

Пилотное соглашение обещает «количество заявок, долю строк без человека,
среднее время подготовки КП». Этот модуль собирает обещанное в один HTML,
который можно распечатать или отправить клиенту.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from .config import settings
from .render import dt_ru, render_template

# Статусы для клиента — по-русски. Раньше в отчёт печатались коды базы
# («draft_ready», «human_review»): документ для клиента выглядел как выгрузка.
RFQ_STATUS_LABELS = {
    "received": "принята",
    "parsed": "разобрана",
    "priced": "рассчитана",
    "draft_ready": "КП готово",
    "human_review": "нужна проверка",
    "approved": "одобрена",
    "sent": "КП отправлено",
    "rejected": "отказ",
}


def _money(value: object) -> str:
    try:
        amount = Decimal(str(value or "0"))
    except Exception:
        return str(value)
    return f"{amount:,.2f}".replace(",", " ").replace(".", ",")


def _generated_at() -> str:
    """Время формирования — по часовому поясу сервиса, как весь интерфейс."""
    zone = "МСК" if settings.timezone == "Europe/Moscow" else settings.timezone
    return f"{dt_ru(datetime.now(timezone.utc).isoformat())} ({zone})"


def build_pilot_report(
    store, *, days: int = 30, company: str = "", period_note: str = "", assignee: str | None = None
) -> str:
    data = store.report(days, assignee=assignee)
    unmatched = store.unmatched_report(days, assignee=assignee)
    statuses = data.get("statuses") or {}
    by_label = {
        label: statuses[key]
        for key, label in RFQ_STATUS_LABELS.items()
        if key in statuses
    }
    # Неизвестный статус (новая версия/старая база) не выбрасываем из отчёта:
    # лучше показать код, чем потерять строку.
    by_label.update(
        {key: value for key, value in statuses.items() if key not in RFQ_STATUS_LABELS}
    )
    data["statuses"] = by_label

    quotes = int(data.get("quotes") or 0)
    median = data.get("median_seconds")
    baseline_minutes = 20
    saved_hours = None
    if quotes and median is not None:
        saved_hours = round(
            max(0.0, (quotes * baseline_minutes - quotes * float(median) / 60) / 60), 1
        )

    return render_template(
        "report.html",
        generated_at=_generated_at(),
        company=company,
        period_note=period_note,
        days=int(days),
        data=data,
        unmatched=unmatched,
        total_sum=_money(data.get("total_sum")),
        llm_cost=_money(data.get("llm_cost")),
        saved_hours=saved_hours,
        baseline_minutes=baseline_minutes,
    )
