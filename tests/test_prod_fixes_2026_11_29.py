"""Регрессии, найденные при аудите 29.11.2026 (этап 8).

Каждый тест — дефект, который уже случился на стенде или в расчёте, а не
«на всякий случай»: суммы Excel, НДС строки в УПД, purge заказов, номера КП,
имена папок IMAP.
"""

import support  # общий стенд

import os
import sqlite3
import unittest
from decimal import Decimal

os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")

from io import BytesIO  # noqa: E402

from kpbot.cabinet_store import CabinetStore  # noqa: E402
from kpbot.domain import LineStatus, PriceItem, RfqLine, price_quote  # noqa: E402
from kpbot.export import build_rfq_xlsx  # noqa: E402  (подключает vendor/openpyxl)
from kpbot.mailbox import _mailbox_name  # noqa: E402
from kpbot.store import Store  # noqa: E402

from openpyxl import load_workbook  # noqa: E402


def _quote_dict(quote, *, delivery_vat="0.00", delivery="0.00") -> dict:
    return {
        "subtotal": str(quote.subtotal),
        "vat": str(quote.vat),
        "delivery": delivery,
        "delivery_vat": delivery_vat,
        "total": str(quote.total),
        "vat_rate": str(quote.vat_rate),
        "prices_include_vat": int(quote.prices_include_vat),
        "lines": [
            {
                "sku": line.sku,
                "name": line.name,
                "unit": line.unit,
                "qty": str(line.qty),
                "price": str(line.price),
                "amount": str(line.amount),
                "net": str(line.net),
                "vat": str(line.vat),
                "vat_rate": str(line.vat_rate),
            }
            for line in quote.lines
        ],
    }


class ExportInclusiveTotalsTest(unittest.TestCase):
    def test_gross_delivery_totals_add_up_in_excel(self) -> None:
        line = RfqLine(
            idx=1, raw_text="уголок", qty=Decimal("10"), unit="шт",
            matched_sku="KR-001", matched_name="Уголок", match_score=1.0,
            status=LineStatus.OK,
        )
        quote = price_quote(
            [line], {"KR-001": PriceItem("KR-001", "Уголок", "шт", Decimal("122.00"))},
            vat_rate=Decimal("0.22"), delivery=Decimal("122.00"),
            prices_include_vat=True,
        )
        # 1220 с НДС + 122 доставка с НДС = 1342.
        self.assertEqual(quote.total, Decimal("1342.00"))
        rfq = {"id": "a" * 32, "sender": "a@b.ru", "subject": "Заявка",
               "created_at": "2026-11-29T12:00:00+00:00", "status": "draft_ready", "lines": []}
        book = load_workbook(BytesIO(build_rfq_xlsx(rfq, _quote_dict(
            quote, delivery_vat="22.00", delivery="122.00"))))
        sheet = book["Расчёт"]
        values = {str(sheet.cell(row=row, column=6).value): sheet.cell(row=row, column=7).value
                  for row in range(1, sheet.max_row + 1)
                  if sheet.cell(row=row, column=6).value}
        self.assertAlmostEqual(values["Сумма с НДС по товарам"], 1220.00)
        self.assertAlmostEqual(values["Доставка с НДС"], 122.00)
        self.assertAlmostEqual(values["Итого"], 1342.00)
        # Товары + доставка = итого; НДС — «в том числе», его не прибавляем.
        self.assertAlmostEqual(
            values["Сумма с НДС по товарам"] + values["Доставка с НДС"], values["Итого"]
        )


class PurgeKeepsOrderSnapshotTest(unittest.TestCase):
    def test_purge_does_not_delete_rfq_linked_to_cabinet_order(self) -> None:
        db = support.ROOT / "purge-order.sqlite3"
        store = Store(db)
        cabinet = CabinetStore(db)
        company = cabinet.create_company("ООО Тест")
        user = cabinet.create_user(company["id"], email="u@test.ru", password="password1",
                                   role="client_admin")
        rfq_id = "b" * 32
        store.save_rfq(
            rfq_id=rfq_id, message_id="purge-1", sender="u@test.ru", subject="Заказ",
            received_at="2026-01-01T00:00:00+00:00", status="draft_ready",
            raw_text="уголок 10 шт",
            lines=[RfqLine(idx=1, raw_text="уголок 10 шт", qty=Decimal("10"), unit="шт",
                           matched_sku="KR-1", status=LineStatus.OK)],
        )
        quote = price_quote(
            [RfqLine(idx=1, raw_text="уголок 10 шт", qty=Decimal("10"), unit="шт",
                     matched_sku="KR-1", status=LineStatus.OK)],
            {"KR-1": PriceItem("KR-1", "Уголок", "шт", Decimal("100"))},
        )
        store.save_quote("c" * 32, rfq_id, quote)
        cabinet.create_order(company_id=company["id"], created_by=user["id"],
                             number="ЛК-20260101-001", comment="", total=str(quote.total),
                             lines=[], rfq_id=rfq_id, quote_id="c" * 32)
        with sqlite3.connect(db) as conn:
            conn.execute("UPDATE rfqs SET created_at = '2020-01-01T00:00:00+00:00' WHERE id = ?",
                         (rfq_id,))
            conn.commit()

        result = store.purge_older_than(1, dry_run=False)

        self.assertEqual(result["rfqs"], 0, "заявка с заказом ЛК не должна удаляться")
        self.assertIsNotNone(store.get_rfq(rfq_id))
        self.assertIsNotNone(store.get_quote_by_id("c" * 32), "снимок КП заказа должен остаться")


class QuoteNumberSequenceTest(unittest.TestCase):
    def test_number_is_not_reused_after_delete(self) -> None:
        store = Store(support.ROOT / "quote-numbers.sqlite3")
        first = "d" * 32
        store.save_rfq(rfq_id=first, message_id="n-1", sender="a@b.ru", subject="1",
                       received_at="", status="draft_ready", raw_text="x",
                       lines=[RfqLine(idx=1, raw_text="x", qty=Decimal("1"), unit="шт",
                                      matched_sku="S", status=LineStatus.OK)])
        quote = price_quote([], {}, vat_rate=Decimal("0.22"))
        n1 = store.save_quote("e" * 32, first, quote)
        store.delete_rfq(first)
        second = "f" * 32
        store.save_rfq(rfq_id=second, message_id="n-2", sender="a@b.ru", subject="2",
                       received_at="", status="draft_ready", raw_text="x",
                       lines=[RfqLine(idx=1, raw_text="x", qty=Decimal("1"), unit="шт",
                                      matched_sku="S", status=LineStatus.OK)])
        n2 = store.save_quote("1" * 32, second, quote)
        self.assertEqual((n1, n2), (1, 2), "номер КП не должен выдаваться повторно")


class ImapFolderNameTest(unittest.TestCase):
    def test_special_and_cyrillic_folders_are_quoted_and_encoded(self) -> None:
        self.assertEqual(_mailbox_name("[Gmail]/All Mail"), '"[Gmail]/All Mail"')
        encoded = _mailbox_name("Входящие")
        self.assertTrue(encoded.startswith('"&'))
        self.assertTrue(encoded.endswith('-"'))
        self.assertEqual(_mailbox_name("INBOX"), '"INBOX"')


if __name__ == "__main__":
    unittest.main()
