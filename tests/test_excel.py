from __future__ import annotations

import asyncio
import re
import unittest
from datetime import timedelta, datetime, timezone
from io import BytesIO
from pathlib import Path

from modules.excel import (ITEM_STATUSES, ExcelInputError, build_import_template_workbook, build_items_workbook,
                           parse_creation_workbook, parse_items_workbook, read_items_export_status,
                           reconcile_items, build_import_report_workbook, build_deals_workbook, parse_items_edit_workbook)
from tests.base import A, B, Base


class TestExcelWorkbook(unittest.TestCase):
    def setUp(self):
        self.items = [
            {"id": "item-1", "name": "Товар один", "price": 125.5, "status": "APPROVED"},
            {"id": "item-2", "name": "Товар два", "price": 300, "status": "EXPIRED"},
        ]

    def test_extract_item_id_from_playerok_link_or_accept_plain_id(self):
        from modules.excel import extract_playerok_item_id
        self.assertEqual(extract_playerok_item_id("dc05840eabb5"), "dc05840eabb5")
        self.assertEqual(
            extract_playerok_item_id("https://playerok.com/products/dc05840eabb5-210kk-na-vash-akkaunt?from=share"),
            "dc05840eabb5",
        )
        self.assertEqual(
            extract_playerok_item_id(
                "https://playerok.com/products/2f4d9026e442-google-gmail-akkaunt-region-ssha-polnyy-dostup"
            ),
            "2f4d9026e442",
        )
        self.assertEqual(
            extract_playerok_item_id("www.playerok.com/products/DC05840EABB5-test"), "dc05840eabb5")

    def test_rejects_invalid_playerok_link(self):
        from modules.excel import ExcelInputError, extract_playerok_item_id
        for reference in (
            "https://example.com/products/dc05840eabb5-item",
            "https://playerok.com/profile/seller/products",
            "https://playerok.com/products/not-an-id",
        ):
            with self.subTest(reference=reference), self.assertRaises(ExcelInputError):
                extract_playerok_item_id(reference)

    def test_export_then_parse_roundtrip(self):
        payload = build_items_workbook(self.items)
        self.assertEqual(parse_items_workbook(payload), self.items)

    def test_reconciliation_detects_field_changes_and_new_missing(self):
        live = [
            {"id": "item-1", "name": "Новое название", "price": 150, "status": "APPROVED"},
            {"id": "item-3", "name": "Новый", "price": 90, "status": "APPROVED"},
        ]
        report = reconcile_items(self.items, live)
        self.assertEqual((report["matched"], report["changed"], report["missing_live"], report["new_live"]),
                         (1, 1, 1, 1))
        self.assertEqual(report["changes"][0]["fields"], ["название", "цена"])

    def test_duplicate_ids_rejected(self):
        import openpyxl
        from io import BytesIO
        wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Товары"
        ws.append(["ID", "Название", "Цена", "Статус"])
        ws.append(["x", "A", 1, "APPROVED"]); ws.append(["x", "B", 2, "EXPIRED"])
        out = BytesIO(); wb.save(out)
        with self.assertRaisesRegex(ExcelInputError, "повторяется"):
            parse_items_workbook(out.getvalue())

    def test_missing_id_rejected(self):
        import openpyxl
        from io import BytesIO
        wb = openpyxl.Workbook(); ws = wb.active; ws.title = "Товары"
        ws.append(["ID", "Название", "Цена", "Статус"]); ws.append([None, "A", 1, "APPROVED"])
        out = BytesIO(); wb.save(out)
        with self.assertRaisesRegex(ExcelInputError, "отсутствует ID"):
            parse_items_workbook(out.getvalue())

    def test_non_xlsx_and_oversized_input_rejected(self):
        with self.assertRaises(ExcelInputError):
            parse_items_workbook(b"not an xlsx")
        with self.assertRaises(ExcelInputError):
            parse_items_workbook(b"x" * (5 * 1024 * 1024 + 1))

    def test_wrong_sheet_rejected(self):
        import openpyxl
        from io import BytesIO
        wb = openpyxl.Workbook(); wb.active.title = "Sheet"
        out = BytesIO(); wb.save(out)
        with self.assertRaisesRegex(ExcelInputError, "лист"):
            parse_items_workbook(out.getvalue())

    def test_rejects_inflated_worksheet_dimensions_before_iteration(self):
        import zipfile
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Товары"
        ws.append(["ID", "Название", "Цена", "Статус"])
        ws.append(["item-1", "Товар", 100, "APPROVED"])
        source = BytesIO()
        wb.save(source)

        modified = BytesIO()
        patched = False
        with zipfile.ZipFile(BytesIO(source.getvalue()), "r") as original, \
                zipfile.ZipFile(modified, "w", compression=zipfile.ZIP_DEFLATED) as target:
            for info in original.infolist():
                data = original.read(info.filename)
                if info.filename == "xl/worksheets/sheet1.xml":
                    # openpyxl пишет пробел перед "/>", поэтому подмена регулярным выражением:
                    # без фактической подмены тест молча проверял бы исходный маленький файл.
                    data, count = re.subn(rb'<dimension ref="[^"]+"\s*/>',
                                          b'<dimension ref="A1:XFD1048576" />', data)
                    patched = patched or count == 1
                target.writestr(info.filename, data)
        self.assertTrue(patched, "не удалось подменить dimension в тестовом файле")

        with self.assertRaisesRegex(ExcelInputError, "слишком большой"):
            parse_items_workbook(modified.getvalue())

    def test_export_status_is_embedded_and_read_back(self):
        payload = build_items_workbook(self.items, status="SOLD")
        self.assertEqual(read_items_export_status(payload), "SOLD")
        self.assertEqual(parse_items_workbook(payload), self.items)

    def test_all_playerok_statuses_are_exportable(self):
        for status in ITEM_STATUSES:
            with self.subTest(status=status):
                self.assertEqual(read_items_export_status(build_items_workbook(self.items, status=status)), status)

    def test_export_does_not_turn_formula_like_names_into_formulas(self):
        import openpyxl
        from io import BytesIO
        payload = build_items_workbook([{"id": "1", "name": "=HYPERLINK(\"https://bad\")",
                                         "price": 1, "status": "APPROVED"}])
        wb = openpyxl.load_workbook(BytesIO(payload), data_only=False)
        self.assertEqual(wb["Товары"]["B2"].data_type, "s")
        self.assertEqual(wb["Товары"]["B2"].value, '=HYPERLINK("https://bad")')

    def test_template_keeps_identifiers_as_text(self):
        import openpyxl
        from io import BytesIO
        wb = openpyxl.load_workbook(BytesIO(build_import_template_workbook()))
        ws = wb["Импорт"]
        self.assertEqual(ws["A2"].number_format, "@")
        self.assertEqual(ws["B2"].number_format, "@")
        self.assertEqual(ws["D2"].number_format, "#,##0")

    def test_miniapp_template_uses_names_and_hidden_ids_for_all_rows(self):
        import openpyxl
        selected_place = [{"id": "place-1", "group": "Плейс", "label": "Brookhaven",
                           "type": "SELECTOR", "field": "place", "value": "brookhaven",
                           "multiple": False}]
        payload = build_import_template_workbook(prefill={
            "game_name": "Roblox", "category_id": "cat-123", "category_name": "Game Pass",
            "obtaining_id": "obt-456", "obtaining_name": "Продажа", "options": selected_place,
        })
        wb = openpyxl.load_workbook(BytesIO(payload), data_only=True)
        ws = wb["Импорт"]
        self.assertEqual(ws.cell(1, 1).value, "Категория (выбрана в Mini App)")
        self.assertEqual(ws.cell(2, 1).value, "Game Pass")
        self.assertEqual(wb["_PA_SETUP"].sheet_state, "veryHidden")
        # Fill two rows without entering or copying technical IDs.
        for row, name, price in ((2, "UC 60", 100), (3, "UC 325", 450)):
            ws.cell(row, 3, name); ws.cell(row, 4, price); ws.cell(row, 5, "Описание")
        out = BytesIO(); wb.save(out)
        items = parse_creation_workbook(out.getvalue())
        self.assertEqual(len(items), 2)
        self.assertEqual({row["game_category_id"] for row in items}, {"cat-123"})
        self.assertEqual({row["obtaining_type_id"] for row in items}, {"obt-456"})
        self.assertEqual(items[0]["options"], selected_place)
        self.assertEqual(items[1]["options"], selected_place)

    def test_import_template_is_blank_and_does_not_create_sample_row(self):
        with self.assertRaisesRegex(ExcelInputError, "нет заполненных строк"):
            parse_creation_workbook(build_import_template_workbook())

    def test_import_validation_collects_errors_from_all_rows(self):
        import openpyxl
        from io import BytesIO
        wb = openpyxl.load_workbook(BytesIO(build_import_template_workbook()))
        ws = wb["Импорт"]
        ws.cell(2, 1, None); ws.cell(2, 2, "obt-1"); ws.cell(2, 3, ""); ws.cell(2, 4, 0)
        ws.cell(2, 6, "{bad"); ws.cell(2, 7, "[]")
        ws.cell(3, 1, "cat-2"); ws.cell(3, 2, None); ws.cell(3, 3, "Второй"); ws.cell(3, 4, -5)
        ws.cell(3, 6, "[]"); ws.cell(3, 7, "{bad")
        out = BytesIO(); wb.save(out)
        with self.assertRaises(ExcelInputError) as caught:
            parse_creation_workbook(out.getvalue())
        text = str(caught.exception)
        self.assertIn("Строка 2", text)
        self.assertIn("Строка 3", text)
        self.assertGreaterEqual(text.count("цена должна быть положительным целым числом"), 2)
        self.assertIn("Опции (JSON)", text)
        self.assertIn("Данные товара (JSON)", text)

    def test_import_report_has_row_result_id_and_error_columns(self):
        import openpyxl
        wb = openpyxl.load_workbook(BytesIO(build_import_report_workbook([
            {"row": 4, "name": "Товар", "result": "Создан и проверен", "new_id": "item-1", "error": ""},
            {"row": 5, "name": "Другой", "result": "Ошибка", "new_id": "", "error": "Не удалось"},
        ])))
        ws = wb["Результат импорта"]
        self.assertEqual([ws.cell(1, col).value for col in range(1, 6)],
                         ["Строка", "Товар", "Результат", "Новый ID", "Ошибка"])
        self.assertEqual(ws["D2"].value, "item-1")

    def test_export_contains_age_and_duplicates_sheet(self):
        import openpyxl
        from modules.duplicates import find_duplicates
        items = [
            {"id": "a", "name": "Повтор", "price": 100, "status": "APPROVED",
             "created_at": "2026-11-29T12:00:00Z", "approval_date": "2026-11-30T12:00:00Z"},
            {"id": "b", "name": "Повтор", "price": 100, "status": "EXPIRED",
             "created_at": "2026-11-28T12:00:00Z", "approval_date": "2026-11-29T12:00:00Z"},
        ]
        data = build_items_workbook(items, duplicate_groups=find_duplicates(items),
                                    now=datetime(2026, 12, 1, 12, tzinfo=timezone.utc))
        wb = openpyxl.load_workbook(BytesIO(data), data_only=True)
        self.assertEqual(wb["Товары"]["E2"].value, "2026-11-29T12:00:00Z")
        self.assertEqual(wb["Товары"]["F2"].value, "2026-11-30T12:00:00Z")
        self.assertEqual(wb["Товары"]["G2"].value, 1)
        self.assertIn("Дубли", wb.sheetnames)
        self.assertEqual(wb["Дубли"].max_row, 3)

    def test_signed_export_rejects_changed_id_status_and_another_account(self):
        import openpyxl
        key = "test-integrity-key"
        original = [{"id": "item-1", "name": "Товар", "price": 100, "status": "APPROVED"}]
        payload = build_items_workbook(original, integrity_key=key, user_id=7, connection_id=12)
        self.assertEqual(parse_items_edit_workbook(payload, integrity_key=key, user_id=7, connection_id=12)[0]["id"], "item-1")
        with self.assertRaisesRegex(ExcelInputError, "другого пользователя"):
            parse_items_edit_workbook(payload, integrity_key=key, user_id=8, connection_id=12)
        with self.assertRaisesRegex(ExcelInputError, "другого пользователя"):
            parse_items_edit_workbook(payload, integrity_key=key, user_id=7, connection_id=13)

        wb = openpyxl.load_workbook(BytesIO(payload))
        wb["Товары"]["D2"] = "SOLD"
        altered = BytesIO(); wb.save(altered)
        with self.assertRaisesRegex(ExcelInputError, "ID и статус изменять нельзя"):
            parse_items_edit_workbook(altered.getvalue(), integrity_key=key, user_id=7, connection_id=12)

        wb = openpyxl.load_workbook(BytesIO(payload))
        wb["Товары"]["A2"] = "another-item"
        altered = BytesIO(); wb.save(altered)
        with self.assertRaisesRegex(ExcelInputError, "ID и статус изменять нельзя"):
            parse_items_edit_workbook(altered.getvalue(), integrity_key=key, user_id=7, connection_id=12)

    def test_deals_workbook_calculates_profit_only_for_confirmed_sales(self):
        import openpyxl
        rows = [
            {"playerok_deal_id": "sale", "item_id": "item-1", "item_name": "Продажа", "status": "CONFIRMED",
             "price": 100, "cost_price": 40, "transaction_fee": 10, "success_at": "2026-12-01T10:00:00Z"},
            {"playerok_deal_id": "pending", "item_id": "item-2", "item_name": "Ожидание", "status": "PAID",
             "price": 200, "cost_price": 20, "paid_at": "2026-12-01T11:00:00Z"},
        ]
        wb = openpyxl.load_workbook(BytesIO(build_deals_workbook(rows, {"commission_default": 10},
                                                                  "2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z", "day")),
                                 data_only=True)
        ws = wb["Сделки"]
        self.assertEqual(ws["N2"].value, 50)
        self.assertIsNone(ws["M3"].value)
        self.assertIsNone(ws["N3"].value)

    def test_import_template_accepts_valid_json_and_rejects_buyer_fields(self):
        import openpyxl
        from io import BytesIO

        payload = build_import_template_workbook()
        wb = openpyxl.load_workbook(BytesIO(payload))
        ws = wb["Импорт"]
        ws.append(["cat-1", "obt-1", "Товар", 350, "Описание",
                   '[{"id":"o1","group":"g1","label":"Server","type":"SELECTOR","field":"server","value":"EU","value_range_limit":null}]',
                   '[{"id":"f1","label":"Login","type":"ITEM_DATA","input_type":"INPUT","copyable":true,"hidden":false,"required":true,"value":"demo"}]'])
        out = BytesIO(); wb.save(out)
        items = parse_creation_workbook(out.getvalue())
        self.assertEqual(items[0]["options"][0]["type"], "SELECTOR")
        self.assertEqual(items[0]["data_fields"][0]["type"], "ITEM_DATA")

        wb = openpyxl.load_workbook(BytesIO(payload))
        wb["Импорт"].append(["cat-1", "obt-1", "Товар", 350, "Описание", "[]",
                             '[{"id":"f1","label":"Buyer","type":"OBTAINING_DATA","input_type":"INPUT","copyable":false,"hidden":false,"required":true,"value":""}]'])
        out = BytesIO(); wb.save(out)
        with self.assertRaisesRegex(ExcelInputError, "OBTAINING_DATA"):
            parse_creation_workbook(out.getvalue())


    def test_named_template_rejects_unfilled_required_item_data_before_preview(self):
        import openpyxl
        from io import BytesIO

        field = {"id": "region-id", "label": "Регион аккаунта", "type": "ITEM_DATA",
                 "input_type": "INPUT", "copyable": False, "hidden": True, "required": True, "value": ""}
        raw = build_import_template_workbook(prefill={"category_id":"cat", "obtaining_id":"obt",
                                                       "data_fields":[field]})
        workbook = openpyxl.load_workbook(BytesIO(raw))
        sheet = workbook["Импорт"]
        sheet["C2"] = "Товар"
        sheet["D2"] = 100
        out = BytesIO(); workbook.save(out)
        with self.assertRaisesRegex(ExcelInputError, "Регион аккаунта"):
            parse_creation_workbook(out.getvalue())


class _FakeClient:
    def __init__(self, pages):
        self.pages, self.calls = list(pages), []
        self.created_items = {}
        self.own_items = {str(item.get("id")): dict(item) for page in self.pages
                          for item in (page.get("items") or []) if item.get("id")}
        self.create_calls = 0
        self.raise_after_create = False

    async def list_my_items(self, status, cursor, first):
        self.calls.append((status, cursor, first))
        page = self.pages.pop(0)
        for item in page.get("items") or []:
            if item.get("id"):
                self.own_items[str(item["id"])] = {**self.own_items.get(str(item["id"]), {}), **item}
        return page

    async def create_item(self, payload):
        self.create_calls += 1
        item_id = f"created-{self.create_calls}"
        item = {"id": item_id, "name": payload["name"], "price": payload["price"],
                "description": payload.get("description", ""), "status": "DRAFT"}
        self.created_items[item_id] = item
        if self.raise_after_create:
            raise RuntimeError("simulated lost response")
        return {key: item[key] for key in ("id", "name", "price", "status")}

    async def get_item_structure(self, item_id):
        # The SDK resolves URL slugs; internal own-item IDs are also accepted.
        if item_id not in self.own_items and str(item_id).split("-", 1)[0] not in self.own_items:
            raise ValueError("missing item")
        return {"category_id": "cat-1", "obtaining_id": "obt-1",
                "attributes": {"options": [{"id": "o1", "group": "g1", "label": "Server",
                                               "type": "SELECTOR", "field": "server", "value": "EU"}]}}

    async def get_item(self, item_id):
        if item_id in self.created_items:
            return dict(self.created_items[item_id])
        if item_id in self.own_items:
            return dict(self.own_items[item_id])
        raise ValueError("missing item")

    async def edit_item(self, item_id, patch):
        if item_id not in self.own_items:
            raise ValueError("missing own item")
        self.own_items[item_id].update(patch)
        return dict(self.own_items[item_id])

    async def get_recreate_snapshot(self, item_id):
        if item_id not in self.own_items:
            raise ValueError("missing item")
        return {"id": item_id, "category_id": "cat-1", "obtaining_id": "obt-1",
                "attributes": {"options": [{"id": "o1", "group": "g1", "label": "Server",
                                             "type": "SELECTOR", "field": "server", "value": "EU"}]},
                "data_fields": [{"label": "Login", "value": "must-not-copy"}]}


class _FakeConnections:
    def __init__(self, client, secrets):
        self.client, self.secrets = client, secrets
    async def get_client(self, ctx, connection_id): return self.client


class TestExcelService(Base, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Base.setUp(self)
        from bot.service import BotService
        self.client = _FakeClient([{"items": [{"id": "x", "name": "Тест", "price": 10, "status": "APPROVED"}],
                                   "has_next": False, "end_cursor": None}])
        self.scope(A).add_connection("fake-ref", 1)
        from cryptography.fernet import Fernet
        from core.secret_store import EncryptedFileSecretStore
        self.secrets = EncryptedFileSecretStore(Path(self.tmp.name) / "secrets", Fernet.generate_key())
        self.connections = _FakeConnections(self.client, self.secrets)
        self.svc = BotService(self.repo, self.perms, self.users, self.lic, self.connections, self.config)

    async def test_pro_export_produces_xlsx(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        reply = await self.svc.excel_export(A)
        self.assertIsNotNone(reply.document)
        self.assertTrue(reply.document.startswith(b"PK"))
        self.assertEqual(reply.document_name, "playerok_items.xlsx")
        self.assertEqual(self.client.calls[0][2], 24)  # API page size is capped at 24

    async def test_export_uses_selected_status_at_playerok_and_embeds_it(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        reply = await self.svc.excel_export(A, "SOLD")
        self.assertIsNotNone(reply.document)
        self.assertEqual(self.client.calls[0][0], "SOLD")
        self.assertEqual(read_items_export_status(reply.document), "SOLD")
        self.assertEqual(reply.document_name, "playerok_items_sold.xlsx")

    async def test_export_duplicate_sheet_uses_name_price_only_and_ignores_descriptions(self):
        from database.models import Plan
        import openpyxl
        self.give(A, Plan.PRO)
        page_items = [
            {"id": "a", "name": "Один и тот же товар", "price": 100, "status": "APPROVED"},
            {"id": "b", "name": "Один и тот же товар", "price": 100, "status": "APPROVED"},
        ]
        self.client.pages = [{"items": page_items, "has_next": False, "end_cursor": None}]
        # Описание с одинаковым логином намеренно не влияет на поиск дублей.
        self.client.own_items.update({
            "a": {**page_items[0], "description": "Login: user@example.com"},
            "b": {**page_items[1], "description": "Login: user@example.com"},
        })
        reply = await self.svc.excel_export(A)
        self.assertIsNotNone(reply.document)
        wb = openpyxl.load_workbook(BytesIO(reply.document), data_only=True)
        duplicate_sheet = wb["Дубли"]
        self.assertEqual(duplicate_sheet["A2"].value, "Название + цена")
        self.assertEqual(duplicate_sheet["B2"].value, "один и тот же товар")
        self.assertEqual({duplicate_sheet[f"C{row}"].value for row in (2, 3)}, {"a", "b"})
        all_values = " ".join(str(cell.value) for sheet in wb for row in sheet.iter_rows() for cell in row
                               if cell.value is not None)
        self.assertNotIn("user@example.com", all_values)
        self.assertNotIn("Совпадение логина", all_values)

    async def test_export_progress_is_reported_for_long_downloads(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        self.svc.api_pause = 0
        pages = []
        for page_no in range(10):
            pages.append({"items": [{"id": f"x-{page_no}", "name": f"Товар {page_no}", "price": 1,
                                     "status": "APPROVED"}], "total": 1000,
                          "has_next": page_no < 9, "end_cursor": f"c{page_no}" if page_no < 9 else None})
        self.client.pages = pages
        progress = []
        async def on_progress(text):
            progress.append(text)
        reply = await self.svc.excel_export(A, "ALL", progress=on_progress)
        self.assertIsNotNone(reply.document)
        self.assertTrue(any("10 из ~1000" in text for text in progress))

    async def test_each_status_is_sent_to_playerok_api(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        for status in ITEM_STATUSES:
            self.client.pages = [{"items": [], "has_next": False, "end_cursor": None}]
            reply = await self.svc.excel_export(A, status)
            self.assertIsNotNone(reply.document, status)
            self.assertEqual(self.client.calls[-1][0], status)

    async def test_import_without_selected_mode_explains_next_step(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        reply = await self.svc.excel_process_upload(A, build_import_template_workbook())
        self.assertIn("Не выбран сценарий Excel", reply.text)

    async def test_reconcile_fetches_only_status_embedded_in_export(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        self.client.pages = [{"items": [{"id": "x", "name": "Тест", "price": 10, "status": "EXPIRED"}],
                              "has_next": False, "end_cursor": None}]
        payload = build_items_workbook([{"id": "x", "name": "Тест", "price": 10, "status": "EXPIRED"}],
                                       status="EXPIRED")
        reply = await self.svc.reconcile_upload(A, payload)
        self.assertIn("Фильтр файла: Истёкшие (EXPIRED)", reply.text)
        self.assertEqual(self.client.calls[0][0], "EXPIRED")
        self.assertIn("Новые ID на Playerok: 0", reply.text)

    async def test_start_cannot_export(self):
        from database.models import Plan
        self.give(A, Plan.START)
        reply = await self.svc.excel_export(A)
        self.assertIn("PRO", reply.text)
        self.assertIsNone(reply.document)

    async def test_reconcile_is_user_scoped_and_no_mutation(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        from modules.excel import build_items_workbook
        payload = build_items_workbook([{"id": "x", "name": "Тест", "price": 10, "status": "APPROVED"}])
        reply = await self.svc.reconcile_upload(A, payload)
        self.assertIn("Совпало по ID: 1", reply.text)
        self.assertIn("не редактировал", reply.text)
        self.assertEqual(len(self.client.calls), 1)

    async def test_import_requires_preview_confirm_and_blocks_semantic_reupload(self):
        from database.models import Plan
        import openpyxl
        from io import BytesIO
        import re

        self.give(A, Plan.PRO)
        self.svc.api_pause = 0
        template = await self.svc.excel_write_template(A)
        wb = openpyxl.load_workbook(BytesIO(template.document))
        wb["Импорт"].append(["cat-1", "obt-1", "Новый товар", 350, "Описание", "[]", "[]"])
        out = BytesIO(); wb.save(out)
        preview = await self.svc.excel_process_upload(A, out.getvalue())
        self.assertIn("Предпросмотр", preview.text)
        token = preview.menu[0][1].split(":")[-1]
        self.assertEqual(self.client.create_calls, 0)

        # Новая инстанция сервиса имитирует перезапуск бота: pending payload остаётся в SecretStore/БД.
        from bot.service import BotService
        restarted = BotService(self.repo, self.perms, self.users, self.lic, self.connections, self.config)
        result = await restarted.excel_write_confirm(A, token)
        self.assertIn("создано и проверено 1", result.text)
        self.assertEqual(self.client.create_calls, 1)
        self.assertEqual(self.client.created_items["created-1"]["status"], "DRAFT")
        self.assertIn("уже использовано", (await self.svc.excel_write_confirm(A, token)).text)

        await self.svc.excel_write_template(A)
        duplicate_preview = await self.svc.excel_process_upload(A, out.getvalue())
        duplicate_token = duplicate_preview.menu[0][1].split(":")[-1]
        duplicate_result = await self.svc.excel_write_confirm(A, duplicate_token)
        self.assertIn("ранее обработано 1", duplicate_result.text.lower())
        self.assertEqual(self.client.create_calls, 1)

    async def test_import_stops_after_unknown_create_result_and_blocks_retry(self):
        from database.models import Plan
        import openpyxl
        from io import BytesIO
        import re

        self.give(A, Plan.PRO)
        self.svc.api_pause = 0
        self.client.raise_after_create = True
        template = await self.svc.excel_write_template(A)
        wb = openpyxl.load_workbook(BytesIO(template.document))
        ws = wb["Импорт"]
        ws.append(["cat-1", "obt-1", "Товар один", 350, "Описание", "[]", "[]"])
        ws.append(["cat-1", "obt-1", "Товар два", 450, "Описание", "[]", "[]"])
        out = BytesIO(); wb.save(out)
        preview = await self.svc.excel_process_upload(A, out.getvalue())
        token = preview.menu[0][1].split(":")[-1]
        result = await self.svc.excel_write_confirm(A, token)
        self.assertIn("неопределённый результат 1", result.text.lower())
        self.assertEqual(self.client.create_calls, 1)  # второй товар не отправляли
        self.assertEqual(len(self.client.created_items), 1)  # первый мог создаться, хотя ответ потерян
        await self.svc.excel_write_template(A)
        duplicate_preview = await self.svc.excel_process_upload(A, out.getvalue())
        duplicate_token = duplicate_preview.menu[0][1].split(":")[-1]
        duplicate = await self.svc.excel_write_confirm(A, duplicate_token)
        self.assertIn("неопределённый результат 1", duplicate.text.lower())
        import openpyxl
        report_wb = openpyxl.load_workbook(BytesIO(duplicate.document), data_only=True)
        report_values = [report_wb["Результат импорта"].cell(row, 3).value
                         for row in range(2, report_wb["Результат импорта"].max_row + 1)]
        self.assertIn("Не выполнялось", report_values)
        self.assertEqual(self.client.create_calls, 1)

    async def test_expired_import_confirmation_is_rejected(self):
        from database.models import Plan
        import openpyxl
        self.give(A, Plan.PRO)
        template = await self.svc.excel_write_template(A)
        wb = openpyxl.load_workbook(BytesIO(template.document))
        wb["Импорт"].append(["cat-1", "obt-1", "С истёкшим подтверждением", 350, "", "[]", "[]"])
        output = BytesIO(); wb.save(output)
        preview = await self.svc.excel_process_upload(A, output.getvalue())
        token = preview.menu[0][1].split(":")[-1]
        self.now += timedelta(minutes=16)
        expired = await self.svc.excel_write_confirm(A, token)
        self.assertIn("истекло", expired.text)
        self.assertEqual(self.client.create_calls, 0)

    async def test_upload_mode_expires_and_cancel_clears_it(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        await self.svc.excel_write_template(A)
        self.now += timedelta(minutes=16)
        expired = await self.svc.excel_process_upload(A, build_import_template_workbook())
        self.assertIn("истёк", expired.text)
        self.assertIsNone(self.scope(A).get_settings().get("excel_upload_mode"))
        await self.svc.excel_write_template(A)
        cancelled = await self.svc.excel_upload_cancel(A)
        self.assertIn("отменён", cancelled.text)
        self.assertIsNone(self.scope(A).get_settings().get("excel_upload_mode"))

    async def test_import_confirmation_is_atomically_single_use(self):
        from database.models import Plan
        import openpyxl
        self.give(A, Plan.PRO)
        template = await self.svc.excel_write_template(A)
        wb = openpyxl.load_workbook(BytesIO(template.document))
        wb["Импорт"].append(["cat-1", "obt-1", "Один раз", 100, "", "[]", "[]"])
        output = BytesIO(); wb.save(output)
        preview = await self.svc.excel_process_upload(A, output.getvalue())
        token = preview.menu[0][1].split(":")[-1]
        confirm_1 = await self.svc.excel_write_confirm(A, token)
        confirm_2 = await self.svc.excel_write_confirm(A, token)
        self.assertIn("создано и проверено 1", confirm_1.text)
        self.assertIn("не найдено", confirm_2.text.lower())
        self.assertEqual(self.client.create_calls, 1)

    async def test_cancel_confirmation_atomically_blocks_confirm(self):
        from database.models import Plan
        import openpyxl
        self.give(A, Plan.PRO)
        template = await self.svc.excel_write_template(A)
        wb = openpyxl.load_workbook(BytesIO(template.document))
        wb["Импорт"].append(["cat-1", "obt-1", "Отменённый", 100, "", "[]", "[]"])
        output = BytesIO(); wb.save(output)
        preview = await self.svc.excel_process_upload(A, output.getvalue())
        token = preview.menu[0][1].split(":")[-1]
        cancelled = await self.svc.excel_write_cancel(A, token)
        self.assertIn("Предпросмотр отменён", cancelled.text)
        restarted = type(self.svc)(self.repo, self.perms, self.users, self.lic, self.connections, self.config)
        confirm = await restarted.excel_write_confirm(A, token)
        self.assertIn("не найдено", confirm.text.lower())
        self.assertEqual(self.client.create_calls, 0)
        # И отмена, и подтверждение используют один атомарный ключ действия.
        self.assertFalse(self.scope(A).claim_event(
            "excel_action", f"{self.scope(A).list_connections()[0].id}:{token}"))

    async def test_edit_excel_preview_queues_price_and_verifies_name(self):
        from database.models import Plan
        from modules.excel import build_items_workbook
        import openpyxl
        self.give(A, Plan.PRO)
        original = {"id": "x", "name": "Старое имя", "price": 100, "status": "APPROVED"}
        self.client.own_items["x"] = dict(original)
        payload = build_items_workbook([original], status="APPROVED", integrity_key=self.config.license_pepper,
                                       user_id=self.repo.find_user_by_telegram_id(A).id,
                                       connection_id=self.scope(A).list_connections()[0].id)
        wb = openpyxl.load_workbook(BytesIO(payload))
        wb["Товары"]["B2"] = "Новое имя"
        wb["Товары"]["C2"] = 150
        output = BytesIO(); wb.save(output)
        await self.svc.excel_select_edit(A)
        preview = await self.svc.excel_process_upload(A, output.getvalue())
        self.assertIn("Предпросмотр правок", preview.text)
        token = preview.menu[0][1].split(":")[-1]
        self.assertEqual(self.client.own_items["x"]["name"], "Старое имя")
        result = await self.svc.excel_write_confirm(A, token)
        self.assertIn("названия изменены 0", result.text)
        self.assertIn("повышение цены опубликованной карточки", result.text.lower())
        # A prohibited price increase must not partially apply the name edit either.
        self.assertEqual(self.client.own_items["x"]["name"], "Старое имя")
        self.assertEqual(self.scope(A).price_list(), [])

    async def test_template_from_own_item_does_not_copy_item_data(self):
        from database.models import Plan
        import openpyxl
        self.give(A, Plan.PRO)
        self.client.own_items["x"] = {"id": "x", "name": "Источник", "price": 10, "status": "APPROVED"}
        reply = await self.svc.excel_write_template_from_item(A, "x")
        self.assertIsNotNone(reply.document)
        wb = openpyxl.load_workbook(BytesIO(reply.document), data_only=True)
        ws = wb["Импорт"]
        self.assertEqual(ws["A2"].value, "cat-1")
        self.assertEqual(ws["B2"].value, "obt-1")
        self.assertIn('"id": "o1"', ws["F2"].value)
        self.assertEqual(ws["G2"].value, "[]")
        values = " ".join(str(cell.value) for sheet in wb for row in sheet.iter_rows() for cell in row if cell.value is not None)
        self.assertNotIn("must-not-copy", values)

    async def test_template_from_playerok_link_uses_extracted_item_id(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        item_id = "2f4d9026e442"
        self.client.own_items[item_id] = {"id": item_id, "name": "Источник", "price": 10, "status": "APPROVED"}
        requested = []
        original = self.client.get_item_structure

        async def track_structure(value):
            requested.append(value)
            return await original(value)

        self.client.get_item_structure = track_structure
        reply = await self.svc.excel_write_template_from_item(
            A, "https://playerok.com/products/2f4d9026e442-google-gmail-akkaunt-region-ssha-polnyy-dostup")
        self.assertIsNotNone(reply.document)
        self.assertEqual(requested, ["2f4d9026e442-google-gmail-akkaunt-region-ssha-polnyy-dostup"])

    async def test_listing_tab_accepts_product_url_as_plain_input(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        item_id = "2f4d9026e442"
        self.client.own_items[item_id] = {"id": item_id, "name": "Источник", "price": 10, "status": "APPROVED"}
        prompt = self.svc.listing_from_start(A)
        self.assertIn("ссылку Playerok", prompt.text)
        self.assertTrue(self.svc.dialog_active(A))
        self.assertTrue(self.svc.dialog_uses_menu_panel(A))
        reply = await self.svc.dialog_input(
            A, "https://playerok.com/products/2f4d9026e442-google-gmail-akkaunt-region-ssha-polnyy-dostup")
        self.assertIsNotNone(reply.document)
        self.assertFalse(self.svc.dialog_active(A))

    async def test_template_from_foreign_item_uses_structure_only(self):
        from database.models import Plan
        from core.connections import ClientItemNotOwned
        self.give(A, Plan.PRO)

        async def foreign_item(_item_id):
            raise ClientItemNotOwned("foreign")

        async def structure(_item_id):
            return {"category_id": "cat-9", "obtaining_id": "obt-9",
                    "attributes": {"options": [{"id": "o1", "group": "g", "label": "Server", "type": "SELECTOR",
                                                "field": "server", "value": "EU", "secret": "x"}]}}

        self.client.get_recreate_snapshot = foreign_item
        self.client.get_item_structure = structure
        reply = await self.svc.excel_write_template_from_item(A, "foreign-item")
        self.assertIsNotNone(reply.document)
        self.assertIn("только структура", reply.text)
        self.assertNotIn("Можно импортировать только свои", reply.text)

    async def test_template_from_missing_item_has_user_facing_error(self):
        from database.models import Plan
        from core.connections import ClientItemNotFound
        self.give(A, Plan.PRO)

        async def missing_item(_item_id):
            raise ClientItemNotFound("missing")

        self.client.get_item_structure = missing_item
        reply = await self.svc.excel_write_template_from_item(A, "missing-item")
        self.assertIn("Товар не найден", reply.text)
        self.assertIsNone(reply.document)

    async def test_template_from_invalid_link_does_not_call_playerok(self):
        reply = await self.svc.excel_write_template_from_item(A, "https://example.com/products/not-a-playerok-item")
        self.assertIn("Принимается только ссылка", reply.text)
        self.assertIsNone(reply.document)

    async def test_template_from_item_reports_missing_permission_without_server_error(self):
        reply = await self.svc.excel_write_template_from_item(B, "some-item")
        self.assertIn("🚫", reply.text)
        self.assertIsNone(reply.document)

    async def test_listing_wizard_autosaves_and_creates_one_draft_with_photo(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        source_id = "2f4d9026e442"
        self.client.own_items[source_id] = {
            "id": source_id, "name": "Исходный товар", "price": 100,
            "description": "Описание образца", "status": "APPROVED",
        }
        start = await self.svc.listing_start(A)
        self.assertIn("ШАГ 1", start.text)
        first = await self.svc.dialog_input(A, source_id)
        self.assertIn("название", first.text.lower())
        await self.svc.dialog_input(A, "Новый товар")
        # Имитируем перезапуск/истечение памяти: данные шага остались зашифрованным черновиком.
        self.svc._dialog.pop(A, None)
        resumed = await self.svc.listing_resume(A)
        self.assertIn("цену", resumed.text.lower())
        await self.svc.dialog_input(A, "350")
        await self.svc.dialog_input(A, "Описание товара")
        await self.svc.dialog_input(A, "[]")
        photo = b"\x89PNG\r\n\x1a\n" + b"test-image"
        saved_photo = await self.svc.listing_add_photo(A, photo)
        self.assertIn("1/10", saved_photo.text)
        preview = await self.svc.listing_photos_done(A)
        self.assertIn("ПРЕДПРОСМОТР", preview.text)
        self.assertEqual(preview.photo, photo)
        self.assertTrue(any("Создать черновик" in label for label, _ in preview.menu))
        self.assertFalse(any("опубликовать" in label.lower() for label, _ in preview.menu))
        result = await self.svc.listing_confirm(A)
        self.assertIn("Черновик подготовлен", result.text)
        self.assertEqual(self.client.create_calls, 1)
        draft = self.scope(A).listing_draft_latest(("created",))
        self.assertEqual(draft["status"], "created")
        self.assertEqual(draft["source_item_id"], source_id)


    async def test_listing_preview_does_not_offer_automated_publication(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        source_id = "a1b2c3d4e5f6"
        self.client.own_items[source_id] = {
            "id": source_id, "name": "Источник", "price": 100, "description": "Описание", "status": "APPROVED",
        }
        await self.svc.listing_start(A, new=True)
        for value in (source_id, "Новая карточка", "250", "Описание", "[]"):
            await self.svc.dialog_input(A, value)
        preview = await self.svc.listing_photos_done(A)
        labels = " ".join(label.lower() for label, _ in preview.menu)
        self.assertIn("создать черновик", labels)
        self.assertNotIn("опубликовать", labels)
        self.assertNotIn("publish", labels)
        result = await self.svc.listing_confirm(A)
        self.assertIn("Черновик подготовлен", result.text)
        self.assertEqual(self.client.create_calls, 1)
        self.assertEqual(self.client.created_items["created-1"]["status"], "DRAFT")

    async def test_discount_telegram_wizard_adds_lists_and_deletes_rule(self):
        from database.models import Plan
        self.give(A, Plan.ULTRA)
        self.client.own_items["x"] = {"id": "x", "name": "Тест", "price": 1000, "status": "APPROVED"}
        self.client.pages = [{"items": [dict(self.client.own_items["x"])], "has_next": False, "end_cursor": None}]
        picker = await self.svc.discount_start(A)
        self.assertIn("ВЫБЕРИТЕ ТОВАР", picker.text)
        self.assertTrue(any("discount_pick:0" in callback for _label, callback in picker.menu))
        selected = await self.svc.discount_pick(A, "0")
        self.assertIn("процентов", selected.text)
        await self.svc.dialog_input(A, "10")
        await self.svc.dialog_input(A, "24")
        created = await self.svc.dialog_input(A, "500")
        self.assertIn("Автоскидка", created.text)
        listed = await self.svc.discount_list(A)
        self.assertIn("−10%", listed.text)
        task_id = next(value.rsplit(":", 1)[-1] for _label, value in listed.menu if "discount_delete" in value)
        deleted = await self.svc.discount_delete(A, task_id)
        self.assertIn("удалено", deleted.text)

    async def test_manual_sale_uses_current_price_and_queues_lower_price(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        self.client.pages = [{"items": [{"id": "sale-1", "name": "Товар для скидки", "price": 699,
                                           "status": "APPROVED"}], "has_next": False, "end_cursor": None}]
        self.client.own_items["sale-1"] = {"id": "sale-1", "name": "Товар для скидки", "price": 699,
                                             "status": "APPROVED"}
        picker = await self.svc.price_sale_start(A)
        self.assertIn("ВЫБЕРИТЕ АКТИВНЫЙ ТОВАР", picker.text)
        self.assertTrue(any("sale_pick:0" in callback for _label, callback in picker.menu))
        picked = await self.svc.price_sale_pick(A, "0")
        self.assertIn("699 ₽", picked.text)
        preview = await self.svc.dialog_input(A, "499")
        self.assertIn("Было: 699 ₽", preview.text)
        self.assertIn("Стало: 499 ₽", preview.text)
        self.assertIn("−29%", preview.text)
        queued = await self.svc.price_sale_apply(A)
        self.assertIn("поставлено в очередь", queued.text)
        rows = self.scope(A).price_list(10)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["item_id"], rows[0]["old_price"], rows[0]["new_price"], rows[0]["reason"]),
                         ("sale-1", 699, 499, "manual"))

    async def test_manual_sale_rejects_fake_higher_old_price_and_stale_current_price(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        self.client.pages = [{"items": [{"id": "sale-2", "name": "Товар", "price": 699,
                                           "status": "APPROVED"}], "has_next": False, "end_cursor": None}]
        self.client.own_items["sale-2"] = {"id": "sale-2", "name": "Товар", "price": 699, "status": "APPROVED"}
        await self.svc.price_sale_start(A)
        await self.svc.price_sale_pick(A, "0")
        same = await self.svc.dialog_input(A, "700")
        self.assertIn("должна быть ниже", same.text)
        preview = await self.svc.dialog_input(A, "599")
        self.assertIn("ПРЕДПРОСМОТР СКИДКИ", preview.text)
        self.client.own_items["sale-2"]["price"] = 650
        result = await self.svc.price_sale_apply(A)
        self.assertIn("Цена уже изменилась", result.text)
        self.assertEqual(self.scope(A).price_list(10), [])

    async def test_listing_duplicate_guard_blocks_second_create_without_force(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        self.client.own_items["a1b2c3d4e5f6"] = {
            "id": "sample-002", "name": "Образец", "price": 50,
            "description": "Описание", "status": "APPROVED",
        }

        async def create_same_listing():
            await self.svc.listing_start(A, new=True)
            for value in ("a1b2c3d4e5f6", "Одинаковый товар", "350", "Описание", "[]"):
                await self.svc.dialog_input(A, value)
            await self.svc.listing_photos_done(A)
            return await self.svc.listing_confirm(A)

        first = await create_same_listing()
        self.assertIn("Черновик подготовлен", first.text)
        second = await create_same_listing()
        self.assertIn("уже создавался", second.text)
        self.assertEqual(self.client.create_calls, 1)
        forced = await self.svc.listing_confirm(A, force_duplicate=True)
        self.assertIn("Черновик подготовлен", forced.text)
        self.assertEqual(self.client.create_calls, 2)

    async def test_listing_copy_uses_owned_snapshot_and_creates_copy_draft(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        snapshot = {
            "id": "1234567890ab", "name": "Копируемый товар", "description": "Описание",
            "price": 120, "category_id": "cat-1", "obtaining_id": "obt-1",
            "attributes": {"options": [{"id": "opt", "group": "g", "label": "Регион",
                                          "type": "SELECTOR", "field": "region", "value": "EU"}]},
            "fields": [{"fieldId": "f1", "value": "secret-value"}],
            "photo_urls": ["https://example.test/photo.jpg"],
            "blockers": ["нет даты approvalDate"],
        }
        async def get_snapshot(item_id):
            self.assertEqual(item_id, "1234567890ab")
            return dict(snapshot)
        async def create_copy(source):
            self.assertEqual(source["id"], "1234567890ab")
            self.assertEqual(source["fields"][0]["value"], "secret-value")
            return {"id": "copy-001", "name": source["name"], "price": source["price"], "status": "DRAFT"}
        self.client.pages = [{"items": [{"id": "1234567890ab", "name": "Копируемый товар", "price": 120,
                                          "status": "APPROVED"}], "has_next": False, "end_cursor": None}]
        self.client.own_items["1234567890ab"] = {"id": "1234567890ab", "name": "Копируемый товар",
                                                  "price": 120, "status": "APPROVED"}
        self.client.get_recreate_snapshot = get_snapshot
        self.client.create_recreated_item = create_copy
        prompt = await self.svc.listing_copy_start(A)
        self.assertIn("Выберите свою карточку", prompt.text)
        self.assertTrue(any("copy_pick:0" in callback for _label, callback in prompt.menu))
        action = await self.svc.listing_copy_pick(A, "0")
        self.assertIn("Что сделать", action.text)
        self.assertNotIn("secret-value", action.text)
        preview = await self.svc.listing_copy_one(A)
        self.assertIn("КАРТОЧКИ", preview.text)
        self.assertNotIn("secret-value", preview.text)
        result = await self.svc.listing_confirm(A)
        self.assertIn("Копируемый товар", result.text)
        self.assertIn("copy-001", result.text)

    async def test_telegram_bulk_copy_creates_multiple_drafts_without_excel(self):
        from database.models import Plan
        self.give(A, Plan.ULTRA)
        item_id = "1234567890ab"
        self.client.pages = [{"items": [{"id": item_id, "name": "Копируемый товар", "price": 120,
                                          "status": "APPROVED"}], "has_next": False, "end_cursor": None}]
        self.client.own_items[item_id] = {"id": item_id, "name": "Копируемый товар", "price": 120,
                                           "status": "APPROVED"}
        snapshot = {"id": item_id, "name": "Копируемый товар", "description": "Описание", "price": 120,
                    "category_id": "cat-1", "obtaining_id": "obt-1",
                    "attributes": {"options": []}, "fields": [], "photo_urls": [], "blockers": []}
        async def get_snapshot(_item_id):
            return dict(snapshot)
        self.client.get_recreate_snapshot = get_snapshot
        async def create_copy(source):
            return await self.client.create_item({"name": source["name"], "price": source["price"],
                                                  "description": source["description"]})
        self.client.create_recreated_item = create_copy

        picker = await self.svc.listing_copy_start(A)
        self.assertIn("Выберите свою карточку", picker.text)
        await self.svc.listing_copy_pick(A, "0")
        await self.svc.listing_copy_bulk_start(A)
        await self.svc.listing_bulk_input(A, "3")
        settings = await self.svc.listing_bulk_interval(A, "0")
        self.assertIn("Что делать с каждой созданной карточкой", settings.text)
        confirmation = await self.svc.listing_bulk_publish(A, "0")
        self.assertIn("ПРОВЕРЬТЕ НАСТРОЙКИ", confirmation.text)
        self.assertIn("Опция «Оставлять при продаже»: выключено", confirmation.text)
        result = await self.svc.listing_bulk_confirm(A)
        self.assertIn("Массовое копирование настроено", result.text)
        self.assertEqual(self.client.create_calls, 3)
        self.assertEqual(len(self.client.created_items), 3)
        self.assertEqual({item["name"] for item in self.client.created_items.values()}, {"Копируемый товар"})

    async def test_telegram_bulk_copy_with_interval_keeps_source_title_unchanged(self):
        from database.models import Plan
        self.give(A, Plan.ULTRA)
        item_id = "copy-title-123"
        self.client.pages = [{"items": [{"id": item_id, "name": "ГАЛОЧКИ TELEGRAM — ПОДРОБНЫЙ ГАЙД",
                                          "price": 90, "status": "APPROVED"}],
                              "has_next": False, "end_cursor": None}]
        self.client.own_items[item_id] = {"id": item_id, "name": "ГАЛОЧКИ TELEGRAM — ПОДРОБНЫЙ ГАЙД",
                                          "price": 90, "status": "APPROVED"}
        snapshot = {"id": item_id, "name": "ГАЛОЧКИ TELEGRAM — ПОДРОБНЫЙ ГАЙД", "description": "Описание",
                    "price": 90, "category_id": "cat-1", "obtaining_id": "obt-1",
                    "attributes": {"options": []}, "fields": [], "photo_urls": [], "blockers": []}
        async def get_snapshot(_item_id):
            return dict(snapshot)
        async def create_copy(source):
            return await self.client.create_item({"name": source["name"], "price": source["price"],
                                                  "description": source["description"]})
        self.client.get_recreate_snapshot = get_snapshot
        self.client.create_recreated_item = create_copy

        await self.svc.listing_copy_start(A)
        await self.svc.listing_copy_pick(A, "0")
        await self.svc.listing_copy_bulk_start(A)
        await self.svc.listing_bulk_input(A, "3")
        await self.svc.listing_bulk_interval(A, "30")
        await self.svc.listing_bulk_publish(A, "0")
        result = await self.svc.listing_bulk_confirm(A)
        self.assertIn("Массовое копирование настроено", result.text)
        self.assertEqual(self.client.create_calls, 3)
        self.assertEqual({item["name"] for item in self.client.created_items.values()},
                         {"ГАЛОЧКИ TELEGRAM — ПОДРОБНЫЙ ГАЙД"})

    async def test_telegram_bulk_copy_exposes_keep_in_sale_choice_before_confirmation(self):
        from database.models import Plan
        self.give(A, Plan.ULTRA)
        item_id = "1234567890ab"
        self.client.pages = [{"items": [{"id": item_id, "name": "Копируемый товар", "price": 120,
                                          "status": "APPROVED"}], "has_next": False, "end_cursor": None}]
        self.client.own_items[item_id] = {"id": item_id, "name": "Копируемый товар", "price": 120,
                                           "status": "APPROVED"}
        snapshot = {"id": item_id, "name": "Копируемый товар", "description": "Описание", "price": 120,
                    "category_id": "cat-1", "obtaining_id": "obt-1",
                    "attributes": {"options": []}, "fields": [], "photo_urls": [], "blockers": []}
        async def get_snapshot(_item_id):
            return dict(snapshot)
        async def create_copy(source):
            return await self.client.create_item({"name": source["name"], "price": source["price"],
                                                  "description": source["description"]})
        self.client.get_recreate_snapshot = get_snapshot
        self.client.create_recreated_item = create_copy

        await self.svc.listing_copy_start(A)
        await self.svc.listing_copy_pick(A, "0")
        await self.svc.listing_copy_bulk_start(A)
        await self.svc.listing_bulk_input(A, "2")
        await self.svc.listing_bulk_interval(A, "0")
        publish_prompt = await self.svc.listing_bulk_publish(A, "1")
        self.assertIn("После продажи оставлять эту карточку активной", publish_prompt.text)
        self.assertIn("m:listing:bulk_keep_sale:1", [callback for _label, callback in publish_prompt.menu])
        self.assertIn("m:listing:bulk_keep_sale:0", [callback for _label, callback in publish_prompt.menu])

        confirmation = await self.svc.listing_bulk_keep_sale(A, "1")
        self.assertIn("Опция «Оставлять при продаже»: включено", confirmation.text)
        self.assertIn("bulk_confirm", [callback for _label, callback in confirmation.menu][0])

    async def test_telegram_bulk_confirmation_doubletap_starts_only_one_batch(self):
        from database.models import Plan
        self.give(A, Plan.ULTRA)
        item_id = "1234567890ab"
        self.client.pages = [{"items": [{"id": item_id, "name": "Копируемый товар", "price": 120,
                                          "status": "APPROVED"}], "has_next": False, "end_cursor": None}]
        self.client.own_items[item_id] = {"id": item_id, "name": "Копируемый товар", "price": 120,
                                           "status": "APPROVED"}
        snapshot = {"id": item_id, "name": "Копируемый товар", "description": "Описание", "price": 120,
                    "category_id": "cat-1", "obtaining_id": "obt-1", "attributes": {"options": []},
                    "fields": [], "photo_urls": [], "blockers": []}
        async def get_snapshot(_item_id):
            return dict(snapshot)
        self.client.get_recreate_snapshot = get_snapshot
        async def create_copy(source):
            return await self.client.create_item({"name": source["name"], "price": source["price"],
                                                  "description": source["description"]})
        self.client.create_recreated_item = create_copy

        await self.svc.listing_copy_start(A)
        await self.svc.listing_copy_pick(A, "0")
        await self.svc.listing_copy_bulk_start(A)
        await self.svc.listing_bulk_input(A, "3")
        await self.svc.listing_bulk_interval(A, "0")
        await self.svc.listing_bulk_publish(A, "0")

        started, release = asyncio.Event(), asyncio.Event()
        original_run_due = self.svc.listing_schedule.run_due
        async def delayed_run_due(*args, **kwargs):
            started.set()
            await release.wait()
            return await original_run_due(*args, **kwargs)
        self.svc.listing_schedule.run_due = delayed_run_due
        first = asyncio.create_task(self.svc.listing_bulk_confirm(A))
        await started.wait()
        second = await self.svc.listing_bulk_confirm(A)
        self.assertIn("уже запускается", second.text)
        release.set()
        result = await first
        self.assertIn("Массовое копирование настроено", result.text)
        self.assertEqual(self.client.create_calls, 3)

    async def test_card_analytics_reports_views_and_previous_snapshot_delta(self):
        from database.models import Plan
        self.give(A, Plan.START)
        item = {"id": "item-analytics", "name": "Аналитическая карточка", "price": 100,
                "status": "APPROVED", "views_counter": 10, "deals_counter": 2}
        self.client.pages = [{"items": [item], "has_next": False, "end_cursor": None, "total": 1}]
        first = await self.svc.items_analytics(A)
        self.assertIn("Просмотры суммарно: 10", first.text)
        item["views_counter"] = 16
        self.client.pages = [{"items": [item], "has_next": False, "end_cursor": None, "total": 1}]
        second = await self.svc.items_analytics(A)
        self.assertIn("разница показаний +6", second.text)
        self.assertIn("Счётчики не доказывают уникальную конверсию", second.text)

    async def test_card_analytics_does_not_sum_missing_counters_as_zero(self):
        from database.models import Plan
        self.give(A, Plan.START)
        self.client.pages = [{"items": [
            {"id": "item-with-views", "name": "Есть просмотры", "price": 100,
             "status": "APPROVED", "views_counter": 30, "deals_counter": 1},
            {"id": "item-without-views", "name": "Нет счётчика", "price": 100,
             "status": "APPROVED", "views_counter": None, "deals_counter": 0},
        ], "has_next": False, "end_cursor": None, "total": 2}]
        result = await self.svc.items_analytics(A)
        self.assertIn("Просмотры суммарно: нет данных", result.text)
        self.assertIn("Сделки суммарно: 1", result.text)
        self.assertIn("— просмотров, 0 сделок", result.text)

    async def test_miniapp_card_deals_fall_back_to_local_confirmed_sales(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        self.client.pages = [{"items": [{
            "id": "item-local-sales", "name": "Карточка", "price": 100,
            "status": "APPROVED", "views_counter": 80, "deals_counter": None,
        }], "has_next": False, "end_cursor": None, "total": 1}]
        self.scope(A).record_deal("local-sale-1", "CONFIRMED", "Карточка", 100,
                                  item_id="item-local-sales", success_at="2026-12-01T10:00:00Z")
        result = await self.svc.miniapp_analytics(A)
        self.assertIsNone(result["deals_total"])  # unknown Playerok total is not fabricated
        self.assertEqual(result["top_items"][0]["deals"], 1)
        self.assertEqual(result["top_items"][0]["deals_source"], "local_history")
        self.assertEqual(result["local_deals_total"], 1)

    async def test_miniapp_analytics_reuses_only_fresh_complete_catalog_snapshot(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        scope = self.scope(A)
        scope.items_cache_upsert([{
            "id": "cached-1", "name": "Кэшированная карточка", "price": 250,
            "status": "APPROVED", "created_at": "2026-11-20T10:00:00Z",
            "approval_date": "2026-11-21T10:00:00Z",
        }])
        scope.update_settings({"own_items_catalog_synced_at": "2026-12-01T11:55:00Z"})
        self.repo.clock = lambda: self.now - timedelta(minutes=10)
        scope.save_item_metric_snapshots([{
            "id": "cached-1", "name": "Кэшированная карточка", "price": 250,
            "status": "APPROVED", "views_counter": 90, "deals_counter": 1,
        }])
        self.repo.clock = lambda: self.now
        scope.save_item_metric_snapshots([{
            "id": "cached-1", "name": "Кэшированная карточка", "price": 250,
            "status": "APPROVED", "views_counter": 100, "deals_counter": 2,
        }])

        async def forbidden_catalog_call(*_args, **_kwargs):
            raise AssertionError("fresh complete cache must avoid sequential Playerok catalog calls")

        self.client.list_my_items = forbidden_catalog_call
        result = await self.svc.miniapp_analytics(A)
        self.assertEqual(result["catalog_source"], "snapshot_cache")
        self.assertEqual(result["items_count"], 1)
        self.assertEqual(result["views_total"], 100)
        self.assertEqual(result["top_items"][0]["views_delta"], 10)

    async def test_miniapp_analytics_does_not_reuse_metric_snapshot_when_catalog_is_incomplete(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        scope = self.scope(A)
        scope.items_cache_upsert([{"id": "cached-1", "name": "Старая карточка", "price": 100,
                                   "status": "APPROVED"}])
        scope.update_settings({"own_items_catalog_synced_at": "2026-12-01T11:55:00Z"})
        scope.save_item_metric_snapshots([{"id": "another-id", "name": "Не совпадает", "price": 100,
                                           "status": "APPROVED", "views_counter": 10, "deals_counter": 0}])
        self.client.pages = [{"items": [{"id": "live-1", "name": "Живая карточка", "price": 200,
                                          "status": "APPROVED", "views_counter": 20, "deals_counter": 1}],
                              "has_next": False, "end_cursor": None, "total": 1}]
        result = await self.svc.miniapp_analytics(A)
        self.assertEqual(result["catalog_source"], "playerok")
        self.assertEqual(result["top_items"][0]["id"], "live-1")

    async def test_seller_intelligence_uses_local_metric_snapshot_without_refetching_catalog(self):
        from database.models import Plan
        self.give(A, Plan.PRO)
        self.scope(A).save_item_metric_snapshots([{
            "id": "item-1", "name": "Товар", "price": 100, "status": "APPROVED",
            "views_counter": 100, "deals_counter": 2,
        }])
        async def forbidden_refetch(_telegram_id):
            raise AssertionError("seller intelligence must not fetch the Playerok catalog again")
        self.svc.miniapp_analytics = forbidden_refetch
        connection = self.scope(A).list_connections()[0]
        self.scope(A).set_connection_status(connection.id, "active", "seller-test-account")
        result = await self.svc.miniapp_seller_intelligence(A, connection.id)
        self.assertEqual(result["analytics"]["items_count"], 1)
        self.assertEqual(result["analytics"]["views_total"], 100)
        self.assertEqual(result["analytics"]["conversion_percent"], 2.0)

    async def test_card_analytics_tolerates_invalid_external_counters(self):
        from database.models import Plan
        self.give(A, Plan.START)
        item = {"id": "item-bad-metrics", "name": "Карточка с некорректными счётчиками",
                "price": "NaN", "status": "APPROVED",
                "views_counter": "not-a-number", "deals_counter": "1.5"}
        self.client.pages = [{"items": [item], "has_next": False, "end_cursor": None, "total": 1}]
        result = await self.svc.items_analytics(A)
        self.assertIn("Просмотры суммарно: нет данных", result.text)
        self.assertIn("Сделки суммарно: нет данных", result.text)
        self.assertIn("— просмотров, — сделок", result.text)
        history = self.scope(A).item_metric_history(10)
        self.assertEqual(len(history), 1)
        self.assertIsNone(history[0]["views"])
        self.assertIsNone(history[0]["deals"])

    async def test_competitor_price_change_sends_notification(self):
        from database.models import Plan
        self.give(A, Plan.ULTRA)
        scope = self.scope(A)
        connection = scope.list_connections()[0]
        scope.set_connection_status(connection.id, "active", playerok_account_id="competitor-test-account")
        scope.competitor_watch_add("a1b2c3d4e5f6", "Карточка конкурента", 100, 5)
        async def summary(_item_id):
            return {"id": "a1b2c3d4e5f6", "name": "Карточка конкурента", "price": 90, "status": "APPROVED"}
        self.client.get_public_item_summary = summary
        notifications = []
        async def notify(uid, text):
            notifications.append((uid, text))
        self.svc.notify_user = notify
        await self.svc.competitor_prices_once()
        self.assertEqual(len(notifications), 1)
        self.assertEqual(notifications[0][0], A)
        self.assertIn("подешевела", notifications[0][1])

    async def test_competitor_watch_list_toggle_and_remove_work(self):
        from database.models import Plan
        from core.permissions import Feature
        self.give(A, Plan.ULTRA)
        connection = self.scope(A).list_connections()[0]
        self.scope(A).set_connection_status(connection.id, "active", playerok_account_id="competitor-test-account")
        connection_id = connection.id
        scope = self.perms.authorize(A, Feature.COMPETITOR_PRICES).for_connection(connection_id).scope
        watch_id = scope.competitor_watch_add("a1b2c3d4e5f6", "Конкурент", 100, 5)
        listed = await asyncio.to_thread(self.svc.competitor_watch_list, A)
        self.assertIn(f"#{watch_id}", listed.text)
        self.assertTrue(any("m:watch:toggle:" in callback for _label, callback in listed.menu))

        toggled = await asyncio.to_thread(self.svc.competitor_watch_toggle, A, str(watch_id))
        self.assertIn("приостановлено", toggled.text)
        self.assertFalse(scope.competitor_watches()[0]["enabled"])
        toggled = await asyncio.to_thread(self.svc.competitor_watch_toggle, A, str(watch_id))
        self.assertIn("включено", toggled.text)
        self.assertTrue(scope.competitor_watches()[0]["enabled"])

        removed = await asyncio.to_thread(self.svc.competitor_watch_remove, A, str(watch_id))
        self.assertIn("удалено", removed.text)
        self.assertEqual(scope.competitor_watches(), [])

    async def test_competitor_notification_retry_and_silent_mode(self):
        from database.models import Plan
        from core.permissions import Feature
        self.give(A, Plan.ULTRA)
        connection = self.scope(A).list_connections()[0]
        self.scope(A).set_connection_status(connection.id, "active", playerok_account_id="competitor-test-account")
        connection_id = connection.id
        scope = self.perms.authorize(A, Feature.COMPETITOR_PRICES).for_connection(connection_id).scope
        scope.competitor_watch_add("a1b2c3d4e5f6", "Карточка конкурента", 100, 5)
        scope.update_settings({"notify_competitors_silent": True})

        async def summary(_item_id):
            return {"id": "a1b2c3d4e5f6", "name": "Карточка конкурента", "price": 90, "status": "APPROVED"}
        self.client.get_public_item_summary = summary
        notifications = []
        first = True
        async def notify(uid, text, silent=False):
            nonlocal first
            if first:
                first = False
                raise RuntimeError("temporary telegram failure")
            notifications.append((uid, text, silent))
        self.svc.notify_user = notify

        await self.svc.competitor_prices_once()
        current = scope.competitor_watches()[0]
        self.assertEqual(current["last_price"], 90)
        self.assertEqual(current["last_alert_price"], 100)  # failed notification remains retryable

        await self.svc.competitor_prices_once()
        self.assertEqual(len(notifications), 1)
        self.assertTrue(notifications[0][2])
        current = scope.competitor_watches()[0]
        self.assertEqual(current["last_alert_price"], 90)

    async def test_competitor_notifications_off_advance_baseline_without_sending(self):
        from database.models import Plan
        from core.permissions import Feature
        self.give(A, Plan.ULTRA)
        connection = self.scope(A).list_connections()[0]
        self.scope(A).set_connection_status(connection.id, "active", playerok_account_id="competitor-test-account")
        connection_id = connection.id
        scope = self.perms.authorize(A, Feature.COMPETITOR_PRICES).for_connection(connection_id).scope
        scope.competitor_watch_add("a1b2c3d4e5f6", "Карточка конкурента", 100, 5)
        scope.update_settings({"notify_competitors": False})
        async def summary(_item_id):
            return {"id": "a1b2c3d4e5f6", "name": "Карточка конкурента", "price": 90, "status": "APPROVED"}
        self.client.get_public_item_summary = summary
        notifications = []
        async def notify(*args, **kwargs):
            notifications.append((args, kwargs))
        self.svc.notify_user = notify
        await self.svc.competitor_prices_once()
        self.assertEqual(notifications, [])
        self.assertEqual(scope.competitor_watches()[0]["last_alert_price"], 90)

    async def test_items_list_shows_and_caches_created_and_published_dates(self):
        from database.models import Plan
        self.give(A, Plan.START)
        self.client.pages = [{"items": [{"id": "x", "name": "Тест", "price": 10, "status": "APPROVED",
                                           "created_at": "2026-10-30T10:00:00Z",
                                           "approval_date": "2026-11-01T10:00:00Z"}],
                              "has_next": False, "end_cursor": None, "total": 1}]
        reply = await self.svc.items_list(A)
        self.assertIn("Создан: 2026-10-30 10:00", reply.text)
        self.assertIn("Опубликован: 2026-11-01 10:00", reply.text)
        known = self.scope(A).items_cache_known()
        self.assertEqual(known.get("x"), "2026-11-01T10:00:00Z")
        saved = self.scope(A).item_organization_list(limit=5)
        self.assertEqual(saved, [])  # просмотр списка не создаёт лишние CRM-записи

    async def test_sales_export_contains_deals_and_summary(self):
        from database.models import Plan
        import openpyxl
        self.give(A, Plan.PRO)
        scope = self.scope(A)
        scope.record_deal("SALE", "CONFIRMED", "Продажа", 100, item_id="x", transaction_fee=10,
                          success_at="2026-12-01T10:00:00Z")
        scope.record_deal("PENDING", "PAID", "Ожидание", 50, item_id="y", paid_at="2026-12-01T11:00:00Z")
        deal = scope.get_deal_by_playerok_id("SALE")
        scope.set_profit(deal.id, 40)
        scope.update_settings({"commission_default": 10})
        reply = await self.svc.excel_sales_export(A, "month", "ALL")
        self.assertIsNotNone(reply.document)
        wb = openpyxl.load_workbook(BytesIO(reply.document), data_only=True)
        self.assertIn("Сделки", wb.sheetnames)
        self.assertEqual(wb["Сделки"].max_row, 3)
        self.assertIn("Прибыль после комиссии, ₽", [cell.value for cell in wb["Сделки"][1]])
        self.assertEqual(wb["Сделки"]["N2"].value, 50)

    async def test_user_b_cannot_reconcile_a_connection(self):
        from database.models import Plan
        self.give(B, Plan.PRO)
        from modules.excel import build_items_workbook
        payload = build_items_workbook([{"id": "x", "name": "Тест", "price": 10, "status": "APPROVED"}])
        reply = await self.svc.reconcile_upload(B, payload)
        self.assertIn("подключите аккаунт", reply.text)
        self.assertEqual(self.client.calls, [])


    async def test_concurrent_excel_previews_preserve_both_tokens(self):
        import asyncio
        import threading
        from unittest.mock import patch
        from core.permissions import Feature
        from database.models import Plan

        self.give(A, Plan.PRO)
        ctx = self.perms.authorize(A, Feature.EXCEL_IMPORT_LISTING)
        barrier = threading.Barrier(2, timeout=4)
        original = ctx.scope.get_settings

        def simultaneous_snapshot():
            snapshot = original()
            barrier.wait()
            return snapshot

        with patch.object(ctx.scope, "get_settings", side_effect=simultaneous_snapshot):
            await asyncio.gather(
                self.svc._excel_store_pending(ctx, "token-one", {"mode": "create", "connection_id": 1, "items": []}),
                self.svc._excel_store_pending(ctx, "token-two", {"mode": "create", "connection_id": 1, "items": []}),
            )
        refs = original()["excel_pending_confirmations"]
        self.assertEqual(set(refs), {"token-one", "token-two"})
        for token in refs:
            self.assertIsNotNone(await self.svc._excel_read_pending(ctx, token))
