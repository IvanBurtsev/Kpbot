"""Страница «Прайс»: загрузка, валюта, ставки, поиск, остатки, права.

Регрессии аудита 28.11.2026:

* загрузка прайса с колонкой «Цена с НДС» смотрела на `.env`, а не на настройку
  клиента: файл отклонялся советом править конфиг сервера;
* дата обновления и цены показывались как `2026-11-28T19:04:32` и `34.50 ₽`;
* ставка НДС позиции не была видна — при смешанных 22/10 это скрывало причину
  разной суммы;
* при поиске печаталось «показаны первые 1 из 55» — это не усечение, а результат;
* слишком большой файл отдавал английское «payload too large» без подсказки;
* лимит в тексте был жёстко «2 МБ», хотя он настраивается;
* замена всего прайса не спрашивала подтверждения.
"""

import support  # общий стенд: изолированные данные, сеть запрещена

import os
import re
import unittest

os.environ.setdefault("KPBOT_API_KEY", "test-key")
os.environ.setdefault("KPBOT_UI_PASSWORD", "test-pass")
os.environ.setdefault("KPBOT_SESSION_SECRET", "test-secret")
os.environ.setdefault("KPBOT_PDF_ENABLED", "false")

from fastapi.testclient import TestClient  # noqa: E402

from kpbot.web import app, settings, store  # noqa: E402


def _csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    return match.group(1) if match else ""


def _flash(response) -> str:
    from urllib.parse import unquote_plus

    match = re.search(r"flash=([^&]+)", response.headers.get("location", ""))
    return unquote_plus(match.group(1)) if match else ""


def _error(response) -> str:
    """Отказ приходит красным сообщением `error=`, а не зелёным `flash=`."""
    from urllib.parse import unquote_plus

    match = re.search(r"error=([^&]+)", response.headers.get("location", ""))
    return unquote_plus(match.group(1)) if match else ""


class PricesPageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": "test-pass"})
        self.saved_items = store.price_items()
        self.saved_settings = store.get_settings()
        self.token = _csrf(self.client.get("/ui/prices").text)

    def tearDown(self) -> None:
        store.replace_price_items(self.saved_items)
        store.set_settings(
            {key: self.saved_settings.get(key, "") for key in ("prices_include_vat", "vat_rate")}
        )

    def _upload(self, name: str, content: bytes, url: str = "/ui/prices/upload"):
        return self.client.post(
            url,
            data={"csrf_token": self.token},
            files={"file": (name, content, "application/octet-stream")},
            follow_redirects=False,
        )

    # ---------- деньги и ставки ----------

    def test_vat_inclusive_upload_follows_tenant_setting(self) -> None:
        store.set_settings({"prices_include_vat": "1"})
        response = self._upload(
            "vat.csv", "SKU;Наименование;Ед.;Цена с НДС\nD1;Розетка;шт;315\n".encode()
        )
        self.assertEqual(response.status_code, 303)
        self.assertEqual([item.sku for item in store.price_items()], ["D1"])
        self.assertNotIn("KPBOT_PRICES_INCLUDE_VAT", _flash(response))

    def test_vat_inclusive_upload_refused_without_setting(self) -> None:
        store.set_settings({"prices_include_vat": ""})
        response = self._upload(
            "vat.csv", "SKU;Наименование;Ед.;Цена с НДС\nD1;Розетка;шт;315\n".encode()
        )
        self.assertEqual(response.status_code, 303)
        self.assertIn("НДС", _error(response))

    def test_illegal_vat_rate_in_price_is_rejected(self) -> None:
        response = self._upload(
            "vat20.csv", "SKU;Наименование;Ед.;Цена;Ставка НДС\nV1;Товар;шт;100;20\n".encode()
        )
        self.assertIn("не применяется", _error(response))

    def test_legal_vat_rate_is_kept(self) -> None:
        self._upload(
            "vat10.csv", "SKU;Наименование;Ед.;Цена;Ставка НДС\nV2;Товар;шт;100;10\n".encode()
        )
        item = store.price_items()[0]
        self.assertEqual(item.vat_rate, __import__("decimal").Decimal("0.1"))

    def test_foreign_currency_is_rejected(self) -> None:
        response = self._upload(
            "usd.csv", "SKU;Наименование;Ед.;Цена;Валюта\nX1;Товар;шт;10;USD\n".encode()
        )
        self.assertIn("валюте", _error(response))

    def test_duplicate_sku_keeps_last_row(self) -> None:
        self._upload(
            "dup.csv", "SKU;Наименование;Ед.;Цена\nD;Первый;шт;10\nD;Второй;шт;20\n".encode()
        )
        self.assertEqual([item.name for item in store.price_items()], ["Второй"])

    # ---------- разбор файла ----------

    def test_header_without_price_is_explained(self) -> None:
        response = self._upload(
            "noprice.csv", "Код;Наименование;Количество\nA;Товар;5\n".encode()
        )
        self.assertIn("шапка", _error(response))

    def test_empty_price_is_refused(self) -> None:
        response = self._upload("empty.csv", "SKU;Наименование;Ед.;Цена\n".encode())
        self.assertIn("пуст", _error(response))

    def test_wrong_extension_is_refused(self) -> None:
        response = self._upload("price.txt", b"x")
        self.assertIn("xlsx", _error(response))

    def test_too_big_file_gets_russian_message(self) -> None:
        big = "SKU;Наименование;Ед.;Цена\n".encode() + b"Z;T;u;1\n" * 400_000
        response = self._upload("big.csv", big)
        self.assertEqual(response.status_code, 413)
        self.assertIn("больш", response.text.lower())

    def test_csv_without_header_is_read_positionally(self) -> None:
        self._upload("nohead.csv", "N1;Молоток;шт;500\nN2;Гвоздь;кг;250\n".encode())
        self.assertEqual(store.price_count(), 2)

    # ---------- страница ----------

    def test_page_shows_human_date_money_and_vat(self) -> None:
        self._upload(
            "one.csv", "SKU;Наименование;Ед.;Цена;Ставка НДС\nA1;Уголок;шт;34,50;22\n".encode()
        )
        page = self.client.get("/ui/prices").text
        self.assertIn("34,50 ₽", page)
        self.assertIn(">НДС</th>", page.replace("\n", ""))
        self.assertIn("22%", page)
        self.assertNotRegex(page, r"обновлён \d{4}-\d\d-\d\dT")

    def test_search_shows_found_count_not_false_truncation(self) -> None:
        self._upload(
            "two.csv", "SKU;Наименование;Ед.;Цена\nA1;Уголок;шт;1\nB1;Кабель;м;2\n".encode()
        )
        page = self.client.get("/ui/prices?q=уголок").text
        self.assertIn("найдено", page)
        self.assertNotIn("показаны первые", page)

    def test_pagination_splits_long_price_list(self) -> None:
        rows = "".join(f"K{i:04d};Товар {i};шт;10\n" for i in range(305))
        self._upload("many.csv", f"SKU;Наименование;Ед.;Цена\n{rows}".encode())
        first = self.client.get("/ui/prices").text
        self.assertIn("страница 1 из 4", first)
        self.assertIn("K0000", first)
        self.assertNotIn("K0150", first)
        second = self.client.get("/ui/prices?page=2").text
        self.assertIn("страница 2 из 4", second)
        self.assertIn("K0100", second)
        self.assertIn("page=3", second)

    def test_export_keeps_vat_rates(self) -> None:
        self._upload(
            "rates.csv",
            "SKU;Наименование;Ед.;Цена;Ставка НДС\nA1;Уголок;шт;34,50;22\nB1;Кабель;м;128;10\n".encode(),
        )
        response = self.client.get("/ui/prices/export.xlsx")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.content.startswith(b"PK"))
        path = support.subdir("prices_export") / "export.xlsx"
        path.write_bytes(response.content)
        from kpbot.pricelist import load_price_items

        items = {item.sku: item for item in load_price_items(path)}
        self.assertEqual(items["A1"].vat_rate, __import__("decimal").Decimal("0.22"))
        self.assertEqual(items["B1"].vat_rate, __import__("decimal").Decimal("0.1"))

    def test_export_requires_login(self) -> None:
        fresh = TestClient(app, follow_redirects=False)
        response = fresh.get("/ui/prices/export.xlsx")
        self.assertEqual(response.status_code, 303)
        self.assertIn("/ui/login", response.headers.get("location", ""))

    def test_stock_table_is_shown(self) -> None:
        self._upload(
            "stock2.csv", "Артикул;Остаток;Единица;Склад\nA1;10;шт;Основной\n".encode(),
            url="/ui/prices/stock",
        )
        page = self.client.get("/ui/prices").text
        self.assertIn("A1", page)
        self.assertIn("Основной", page)
        self.assertIn(">Остаток</th>", page.replace("\n", ""))

    def test_search_ignores_yo_and_case(self) -> None:
        self._upload(
            "yo.csv", "SKU;Наименование;Ед.;Цена\nA1;Ёлка новогодняя;шт;100\n".encode()
        )
        self.assertIn("Ёлка", self.client.get("/ui/prices?q=елка").text)
        self.assertIn("Ёлка", self.client.get("/ui/prices?q=ЁЛКА").text)

    def test_upload_form_asks_confirmation(self) -> None:
        page = self.client.get("/ui/prices").text
        self.assertIn("data-confirm", page)
        self.assertIn("полностью заменён", page)

    def test_csrf_is_required(self) -> None:
        response = self.client.post(
            "/ui/prices/upload", data={}, files={"file": ("a.csv", b"x", "text/csv")}
        )
        self.assertEqual(response.status_code, 403)

    # ---------- остатки ----------

    def test_suggestion_price_is_russian_formatted(self) -> None:
        """Подсказка в карточке показывает деньги как весь интерфейс: 34,50 ₽."""
        self._upload(
            "hint.csv", "Код;Наименование;Ед.;Цена\nH-1;Подсказка для карточки;шт;34,5\n".encode()
        )
        data = self.client.get("/ui/prices/search", params={"q": "подсказка"}).json()
        self.assertTrue(data, "подсказка пуста")
        self.assertEqual(data[0]["price"], "34,50 ₽")

    def test_suggestion_finds_by_article(self) -> None:
        """Поле обещает «артикул или название»: код должен находиться в подсказке."""
        self._upload(
            "code.csv", "Код;Наименование;Ед.;Цена\nSKU-777;Товар по коду;шт;5\n".encode()
        )
        by_prefix = self.client.get("/ui/prices/search", params={"q": "sku-7"}).json()
        self.assertTrue(by_prefix, "подсказка не нашла позицию по коду")
        self.assertEqual(by_prefix[0]["sku"], "SKU-777")
        exact = self.client.get("/ui/prices/search", params={"q": "SKU-777"}).json()
        self.assertEqual(exact[0]["sku"], "SKU-777")

    def test_stock_upload_and_bad_stock_file(self) -> None:
        good = self._upload(
            "stock.csv", "Артикул;Остаток;Единица\nA1;10;шт\n".encode(), url="/ui/prices/stock"
        )
        self.assertEqual(good.status_code, 303)
        self.assertGreaterEqual(store.stock_count(), 1)
        bad = self._upload("bad.csv", "Артикул;Единица\nA1;шт\n".encode(), url="/ui/prices/stock")
        self.assertIn("количеств", _error(bad).lower())

    def test_stock_upload_asks_confirmation(self) -> None:
        """Остатки заменяются целиком: один клик не должен стирать их молча."""
        page = self.client.get("/ui/prices").text
        block = page.split('action="/ui/prices/stock"', 1)[1][:300]
        self.assertIn("data-confirm", block)
        self.assertIn("заменены", block)

    def test_mobile_search_form_is_a_filter_row(self) -> None:
        """B-088: без класса `filters` поле поиска на 390 растягивалось на 240 px.

        Правка B-073 сделана для `.row.filters input[type=search]`; страница
        «Прайс» использовала просто `.row`, и в колонке `flex-basis: 240px`
        становился высотой поля.
        """
        page = self.client.get("/ui/prices").text
        self.assertIn('<form method="get" action="/ui/prices" class="row filters">', page)

    def test_stock_warehouse_guid_is_not_shown(self) -> None:
        """B-089: ссылка склада из 1С не печатается в «Остатках»."""
        store.replace_stock([("A-1", "5", "шт", "00000000-0000-0000-0000-000000000000")])
        try:
            page = self.client.get("/ui/prices").text
        finally:
            store.replace_stock([])
        self.assertNotIn("00000000-0000-0000-0000-000000000000", page)
        self.assertIn('data-label="Склад">—', page)

    def test_price_list_comes_before_stock_on_the_page(self) -> None:
        """B-090: остатки больше не вытесняют прайс на телефоне."""
        store.replace_stock([("A-1", "5", "шт", "")])
        try:
            page = self.client.get("/ui/prices").text
        finally:
            store.replace_stock([])
        self.assertLess(
            page.index('class="cards-table price-table"'), page.index('class="stock-block"')
        )

    def test_mobile_hides_per_row_stock_updated(self) -> None:
        """Дата обновления одна на блок — в каждой карточке остатков она лишняя."""
        css = self.client.get("/static/app.css").text
        marker = '.stock-table td[data-label="Обновлено"]'
        self.assertIn(marker, css)
        self.assertIn("display: none", css[css.index(marker):][:160])

    def test_stock_block_is_collapsed_by_default(self) -> None:
        """B-091: карточки остатков похожи на прайс — блок свёрнут в «Остатки: N»."""
        page = self.client.get("/ui/prices").text
        self.assertIn('<details class="stock-block">', page)
        self.assertNotIn('<details class="stock-block" open', page)
        summary = page.split('<details class="stock-block">', 1)[1][:200]
        self.assertIn("Остатки", summary)

    def test_search_hides_stock_and_explains_empty_result(self) -> None:
        """B-091: при поиске остатки не показываются, а пустой результат назван."""
        page = self.client.get("/ui/prices", params={"q": "пшшм"}).text
        self.assertNotIn('class="cards-table stock-table"', page)
        self.assertIn("ничего не найдено по запросу «пшшм»", page)
        self.assertIn('href="/ui/prices">сбросить', page)
        # Пустая карточка от скрытого блока остатков тоже не должна оставаться.
        self.assertEqual(page.count('<section class="card">'), 2)


class PricesFeedbackTest(unittest.TestCase):
    """Отказ — красным, замечание — жёлтым, успех — зелёным."""

    def setUp(self) -> None:
        self.client = TestClient(app, follow_redirects=False)
        self.client.post("/ui/login", data={"password": "test-pass"})
        self.saved_items = store.price_items()
        self.token = _csrf(self.client.get("/ui/prices").text)

    def tearDown(self) -> None:
        store.replace_price_items(self.saved_items)

    def _upload(self, name: str, content: bytes, url: str = "/ui/prices/upload"):
        return self.client.post(
            url,
            data={"csrf_token": self.token},
            files={"file": (name, content, "application/octet-stream")},
            follow_redirects=False,
        )

    def test_refusal_is_red_not_green(self) -> None:
        response = self._upload("bad.csv", "Код;Наименование;Количество\nA;T;5\n".encode())
        self.assertIn("error=", response.headers["location"])
        page = self.client.get(response.headers["location"]).text
        self.assertIn('class="error"', page)
        self.assertNotIn('class="ok"', page)

    def test_success_is_green(self) -> None:
        response = self._upload("ok.csv", "Код;Наименование;Цена\nA;Товар;10\n".encode())
        self.assertIn("flash=", response.headers["location"])
        page = self.client.get(response.headers["location"]).text
        self.assertIn('class="ok"', page)
        self.assertIn("прайс обновлён: 1", page)

    def test_skipped_rows_are_reported_not_hidden(self) -> None:
        """Две строки, одну из которых нельзя посчитать: об этом надо сказать."""
        response = self._upload(
            "skips.csv",
            "Код;Наименование;Цена\nA;Хорошая;10\nB;Битая;дорого\n".encode(),
        )
        from urllib.parse import unquote_plus

        warning = unquote_plus(response.headers["location"].split("warning=", 1)[-1])
        self.assertIn("пропущено: 1", warning)
        page = self.client.get(response.headers["location"]).text
        self.assertIn('class="warn"', page)
        self.assertIn("пропущено: 1", page)

    def test_duplicates_are_reported(self) -> None:
        response = self._upload(
            "dups.csv", "Код;Наименование;Цена\nD;Первый;10\nD;Второй;20\n".encode()
        )
        from urllib.parse import unquote_plus

        warning = unquote_plus(response.headers["location"].split("warning=", 1)[-1])
        self.assertIn("повторяющихся артикулов: 1", warning)

    def test_export_does_not_create_formulas(self) -> None:
        """Имя из файла клиента «=1+1» не должно стать формулой в Excel."""
        from io import BytesIO

        from openpyxl import load_workbook

        self._upload("f.csv", "Код;Наименование;Цена\nQ-1;=1+1;10\nQ-2;+7 900;20\n".encode())
        response = self.client.get("/ui/prices/export.xlsx")
        book = load_workbook(BytesIO(response.content))
        cells = {cell.value for row in book.active.iter_rows() for cell in row}
        self.assertIn("'=1+1", cells, "формула не обезврежена")
        self.assertIn("'+7 900", cells)
        self.assertNotIn("=1+1", cells)

    def test_short_rows_are_reported(self) -> None:
        """Строка короче шапки не попадает в прайс — об этом надо сказать."""
        response = self._upload(
            "short.csv",
            "Код;Наименование;Ед.;Цена\nA;Товар;шт;10\nB;Короткая строка\n".encode(),
        )
        from urllib.parse import unquote_plus

        warning = unquote_plus(response.headers["location"].split("warning=", 1)[-1])
        self.assertIn("короче шапки", warning)
        self.assertEqual(store.price_count(), 1, "в прайс попала лишняя строка")

    def test_long_search_query_is_truncated(self) -> None:
        """Запрос на килобайты не должен раздувать ссылки пагинации."""
        page = self.client.get("/ui/prices", params={"q": "я" * 500}).text
        match = re.search(r'name="q" value="([^"]*)"', page)
        self.assertIsNotNone(match)
        self.assertEqual(len(match.group(1)), 100)

    def test_row_without_name_is_reported(self) -> None:
        """B-085: строка с артикулом и ценой, но без названия, не исчезает молча."""
        response = self._upload(
            "noname.csv",
            "Код;Наименование;Ед.;Цена\nN-1;Есть имя;шт;10\nN-2;;шт;20\n".encode(),
        )
        from urllib.parse import unquote_plus

        self.assertIn("warning=", response.headers["location"])
        warning = unquote_plus(response.headers["location"].split("warning=", 1)[-1])
        self.assertIn("без наименования пропущено: 1", warning)
        self.assertEqual([item.sku for item in store.price_items()], ["N-1"])

    def test_export_import_keeps_names_that_look_like_formulas(self) -> None:
        """B-086: цикл выгрузка → Excel → загрузка не оставляет апостроф в названии."""
        from io import BytesIO

        from openpyxl import load_workbook

        self._upload("f.csv", "Код;Наименование;Ед.;Цена\nQ-1;=1+1;шт;10\n".encode())
        export = self.client.get("/ui/prices/export.xlsx")
        cells = {cell.value for row in load_workbook(BytesIO(export.content)).active.iter_rows()
                 for cell in row}
        self.assertIn("'=1+1", cells, "формула не обезврежена при выгрузке")

        self._upload("export.xlsx", export.content)
        self.assertEqual(store.price_items()[0].name, "=1+1",
                         "защитный апостроф остался в названии после обратной загрузки")

    def test_suggestion_finds_part_of_word(self) -> None:
        """B-087: подсказка ищет «угол» так же, как список на «Прайсе»."""
        self._upload(
            "search.csv",
            "Код;Наименование;Ед.;Цена\nU-1;Уголок поисковый;шт;10\n".encode(),
        )
        response = self.client.get(
            "/ui/prices/search", params={"q": "угол"}, headers={"Accept": "application/json"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("U-1", [item["sku"] for item in response.json()])


if __name__ == "__main__":
    unittest.main()