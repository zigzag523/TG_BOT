from __future__ import annotations

import asyncio
import json
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from zoneinfo import ZoneInfo

import openpyxl

from core.permissions import AccessDenied, Feature
from database.models import Plan
from modules.excel import ExcelInputError
from modules.listing_rules import (RULE_HEADERS, RULES_SHEET, RulesValidationError, advance, build_rules_log_workbook,
                                   build_rules_template_workbook, expand_rule, initial_schedule, parse_interval,
                                   parse_rules_workbook, schedule_state)
from modules.listing_schedule import ListingScheduleService
from tests.base import A, Base

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def make_book(rows: list[dict], headers=RULE_HEADERS) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = RULES_SHEET
    ws.append(list(headers))
    for row in rows:
        ws.append([row.get(h) for h in headers])
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def base_row(**extra) -> dict:
    row = {"Название (шаблон)": "Ключ #{n}", "ID категории Playerok": "cat1", "ID способа получения Playerok": "obt1",
           "Цена, ₽": 150}
    row.update(extra)
    return row


def errors_of(rows) -> list[str]:
    with_error = None
    try:
        parse_rules_workbook(make_book(rows), now=NOW)
    except RulesValidationError as error:
        with_error = error.errors
    assert with_error is not None, "ожидалась ошибка валидации"
    return with_error


class TestParsing(unittest.TestCase):
    def test_one_row_n_identical_items(self):
        rule = parse_rules_workbook(make_book([base_row(**{"Название (шаблон)": "Ключ", "Количество": 7})]), now=NOW)[0]
        items = expand_rule(rule, run_no=1, now=NOW)
        self.assertEqual(len(items), 7)
        self.assertEqual({i["name"] for i in items}, {"Ключ"})
        self.assertEqual(len({i["_idem"] for i in items}), 7)            # одинаковые товары, но разные ключи идемпотентности

    def test_template_numbering_and_date(self):
        rule = parse_rules_workbook(make_book([base_row(**{"Название (шаблон)": "Акк {date} №{n:03}/{total}", "Количество": 3})]), now=NOW)[0]
        names = [i["name"] for i in expand_rule(rule, run_no=2, now=NOW)]
        self.assertEqual(names, ["Акк 2026-12-01 №001/3", "Акк 2026-12-01 №002/3", "Акк 2026-12-01 №003/3"])

    def test_variants_list_with_overrides(self):
        variants = json.dumps([{"name": "Базовый", "count": 2}, {"name": "Премиум", "price": 250}], ensure_ascii=False)
        rule = parse_rules_workbook(make_book([base_row(**{"Варианты (JSON)": variants})]), now=NOW)[0]
        items = expand_rule(rule, run_no=1, now=NOW)
        self.assertEqual([(i["name"], i["price"]) for i in items], [("Базовый", 150), ("Базовый", 150), ("Премиум", 250)])
        self.assertEqual(rule["per_run"], 3)

    def test_per_item_data_fields_in_variants(self):
        field = {"id": "F", "label": "Ключ", "type": "ITEM_DATA", "input_type": "INPUT", "copyable": True,
                 "hidden": True, "required": True, "value": "AAA"}
        variants = json.dumps([{"name": "K1", "data_fields": [field]}, {"name": "K2", "data_fields": [dict(field, value="BBB")]}])
        items = expand_rule(parse_rules_workbook(make_book([base_row(**{"Варианты (JSON)": variants})]), now=NOW)[0], run_no=1, now=NOW)
        self.assertEqual([i["data_fields"][0]["value"] for i in items], ["AAA", "BBB"])

    def test_same_run_same_keys_different_run_different_keys(self):
        rule = parse_rules_workbook(make_book([base_row(**{"Количество": 2})]), now=NOW)[0]
        a = [i["_idem"] for i in expand_rule(rule, run_no=1, now=NOW)]
        self.assertEqual(a, [i["_idem"] for i in expand_rule(rule, run_no=1, now=NOW)])
        self.assertTrue(set(a).isdisjoint(i["_idem"] for i in expand_rule(rule, run_no=2, now=NOW)))

    def test_errors_are_collected_with_row_and_column(self):
        errs = errors_of([base_row(**{"Цена, ₽": "abc"}), base_row(**{"Название (шаблон)": None, "Метка правила": "b"})])
        self.assertTrue(any(e.startswith("Строка 2, колонка «Цена, ₽»") for e in errs))
        self.assertTrue(any(e.startswith("Строка 3, колонка «Название (шаблон)»") for e in errs))

    def test_json_error_is_understandable_and_detects_curly_quotes(self):
        errs = errors_of([base_row(**{"Опции (JSON)": "[{“id”: 1}]"})])
        self.assertIn("кавычки", errs[0])
        self.assertIn("Опции (JSON)", errs[0])
        errs = errors_of([base_row(**{"Варианты (JSON)": "[{'name': 'x'}]"})])
        self.assertIn("двойных кавычках", errs[0])

    def test_json_semantic_errors(self):
        self.assertIn("опция №1", errors_of([base_row(**{"Опции (JSON)": '[{"id":"1"}]'})])[0])
        errs = errors_of([base_row(**{"Варианты (JSON)": '[{"nmae":"x"}]'})])
        self.assertIn("неизвестный ключ «nmae»", errs[0])
        self.assertIn("name", errs[0])
        self.assertIn("count от 1 до 50", errors_of([base_row(**{"Варианты (JSON)": '[{"count":0}]'})])[0])
        self.assertIn("непустой массив", errors_of([base_row(**{"Варианты (JSON)": '{"a":1}'})])[0])

    def test_quantity_limits_and_conflict_with_variants(self):
        self.assertIn("от 1 до 50", errors_of([base_row(**{"Количество": 51})])[0])
        self.assertIn("внутри варианта", errors_of([base_row(**{"Количество": 3, "Варианты (JSON)": '[{"name":"x"}]'})])[0])
        self.assertIn("не больше 50", errors_of([base_row(**{"Варианты (JSON)": '[{"count":30},{"count":30}]'})])[0])

    def test_unknown_placeholder_gets_hint(self):
        errs = errors_of([base_row(**{"Название (шаблон)": "Ключ {nn}"})])
        self.assertIn("{nn}", errs[0])
        self.assertIn("{n}", errs[0])
        self.assertIn("лишняя", errors_of([base_row(**{"Название (шаблон)": "Ключ {"})])[0])

    def test_duplicates_in_file(self):
        errs = errors_of([base_row(**{"Метка правила": "a"}), base_row(**{"Метка правила": "a", "Цена, ₽": 99})])
        self.assertTrue(any("уникальны" in e for e in errs))
        errs = errors_of([base_row(**{"Метка правила": "a"}), base_row(**{"Метка правила": "b"})])
        self.assertTrue(any("дубль" in e for e in errs))

    def test_schedule_columns(self):
        rule = parse_rules_workbook(make_book([base_row(**{"Интервал, мин": 30, "Старт": "2026-12-02 09:00",
                                                           "Остановить в": "2026-12-02 21:00", "Макс. запусков": 5})]),
                                    tz=ZoneInfo("Europe/Moscow"), now=NOW)[0]
        self.assertEqual(rule["interval_minutes"], 30)
        self.assertEqual(datetime.fromisoformat(rule["start_at"]), datetime(2026, 12, 2, 6, 0, tzinfo=timezone.utc))
        self.assertEqual(rule["max_runs"], 5)

    def test_schedule_errors(self):
        self.assertIn("от 15", errors_of([base_row(**{"Интервал, мин": 5})])[0])
        self.assertIn("только с интервалом", errors_of([base_row(**{"Макс. запусков": 3})])[0])
        self.assertIn("позже старта", errors_of([base_row(**{"Интервал, мин": 30, "Старт": "2026-12-05 10:00",
                                                             "Остановить в": "2026-12-05 09:00"})])[0])
        self.assertIn("формат", errors_of([base_row(**{"Интервал, мин": 30, "Старт": "завтра"})])[0])

    def test_interval_units(self):
        self.assertEqual((parse_interval("45 мин"), parse_interval("2 ч"), parse_interval("1 д"), parse_interval(None)),
                         (45, 120, 1440, None))
        with self.assertRaises(ValueError):
            parse_interval("20.5 мин")

    def test_disabled_row_and_formulas_and_missing_sheet(self):
        rule = parse_rules_workbook(make_book([base_row(Вкл="нет")]), now=NOW)[0]
        self.assertFalse(rule["enabled"])
        wb = openpyxl.Workbook()
        wb.active.title = "Другое"
        out = BytesIO()
        wb.save(out)
        with self.assertRaises(ExcelInputError):
            parse_rules_workbook(out.getvalue())
        wb = openpyxl.Workbook()
        wb.active.title = RULES_SHEET
        wb.active.append(list(RULE_HEADERS))
        wb.active.append(["да", "k", "n", "c", "o", "=1+1"])
        out = BytesIO()
        wb.save(out)
        with self.assertRaises(ExcelInputError):
            parse_rules_workbook(out.getvalue())

    def test_missing_required_column_message(self):
        headers = tuple(h for h in RULE_HEADERS if h != "Цена, ₽")
        with self.assertRaises(ExcelInputError) as ctx:
            parse_rules_workbook(make_book([], headers))
        self.assertIn("Цена, ₽", str(ctx.exception))

    def test_template_roundtrip_is_empty_until_filled(self):
        tpl = build_rules_template_workbook(prefill={"category_id": "c", "obtaining_id": "o"})
        with self.assertRaises(ExcelInputError):                       # заполнены только ID: нет названия/цены → понятные ошибки
            parse_rules_workbook(tpl)
        wb = openpyxl.load_workbook(BytesIO(tpl))
        self.assertEqual(wb.sheetnames, [RULES_SHEET, "Инструкция", "Примеры", "Справочник JSON"])

    def test_examples_sheet_rows_are_valid_rules(self):
        wb = openpyxl.load_workbook(BytesIO(build_rules_template_workbook()))
        ex = wb["Примеры"]
        rows = [[c.value for c in r] for r in ex.iter_rows(min_row=2, max_row=4)]
        book = make_book([dict(zip(RULE_HEADERS, r)) for r in rows])
        rules = parse_rules_workbook(book, now=datetime(2026, 12, 1, tzinfo=timezone.utc))
        self.assertEqual([r["per_run"] for r in rules], [10, 3, 3])

    def test_schedule_math(self):
        st = initial_schedule({"interval_minutes": 30, "start_at": None, "max_runs": 2}, NOW)
        self.assertEqual(schedule_state(st, NOW)[0], "due")
        st["next_run_at"] = advance(st, NOW)
        self.assertEqual(datetime.fromisoformat(st["next_run_at"]), NOW + timedelta(minutes=30))
        self.assertEqual(schedule_state(st, NOW + timedelta(minutes=10))[0], "wait")
        # пропущенные тики не догоняются пачкой: после простоя 100 мин следующий — ближайший будущий узел сетки
        later = NOW + timedelta(minutes=100)
        self.assertEqual(datetime.fromisoformat(advance(st, later)), NOW + timedelta(minutes=120))
        st["runs_completed"] = 2
        self.assertEqual(schedule_state(st, later)[0], "finished")
        st.update(runs_completed=0, stop_at=(NOW + timedelta(hours=1)).isoformat())
        self.assertEqual(schedule_state(st, NOW + timedelta(hours=2))[0], "finished")


class FakeClient:
    def __init__(self):
        self.items: dict[str, dict] = {}
        self.fail_create: list[Exception] = []
        self.publish_fail: Exception | None = None
        self.no_free = False
        self.created_payloads: list[dict] = []
        self.keep_in_sale_calls: list[bool] = []

    async def create_item(self, payload):
        if self.fail_create:
            raise self.fail_create.pop(0)
        item_id = f"it{len(self.items) + 1}"
        self.items[item_id] = {"id": item_id, "name": payload["name"], "price": payload["price"], "status": "DRAFT",
                               "description": payload.get("description", "")}
        self.created_payloads.append(payload)
        return {"id": item_id}

    async def create_recreated_item(self, snapshot):
        return await self.create_item({"name": snapshot["name"], "price": snapshot["price"],
                                       "description": snapshot.get("description", "")})

    async def get_item(self, item_id):
        return dict(self.items[item_id])

    async def free_priority_status(self, item_id, price):
        return None if self.no_free else "free"

    async def publish_item(self, item_id, status_id, *, keep_in_sale=False):
        if self.publish_fail:
            raise self.publish_fail
        self.keep_in_sale_calls.append(bool(keep_in_sale))
        self.items[item_id]["status"] = "APPROVED"


class FakeSecrets:
    def __init__(self):
        self.data: dict[str, str] = {}

    def put(self, user_id, secret):
        ref = f"ref{len(self.data) + 1}"
        self.data[ref] = secret
        return ref

    def get(self, ref, user_id):
        return self.data[ref]

    def delete(self, ref, user_id):
        self.data.pop(ref, None)


class TestScheduleService(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.secrets, self.client, self.notices = FakeSecrets(), FakeClient(), []

        async def notify(telegram_id, text):
            self.notices.append(text)
        self.svc = ListingScheduleService(self.repo, self.secrets, notify=notify, pause=0)
        self.ctx = self.perms.authorize(A, Feature.EXCEL_IMPORT_LISTING)

    def run_async(self, coro):
        return asyncio.run(coro)

    def rules(self, **extra):
        return parse_rules_workbook(make_book([base_row(**extra)]), now=self.now)

    def legacy(self, ctx, cid, key="k", **extra):
        ref = self.secrets.put(ctx.user_id, "{}")
        return ctx.scope.create_task("listing_rule", {
            "connection_id": cid, "rule_ref": ref, "rule_key": key, "state": "active",
            "interval_minutes": 30, "history": [], **extra}, True)

    def test_block_before_claim_and_wire_even_after_restart(self):
        from unittest.mock import Mock
        cid = self.connect_test_account(A, "fixture-shop")
        ctx = self.perms.authorize(A, Feature.EXCEL_IMPORT_LISTING).for_connection(cid)
        rules = self.rules(**{"Метка правила": "blocked", "Количество": 2})
        wire = Mock(wraps=self.client)
        with self.subTest("new"):
            with self.assertRaisesRegex(PermissionError, "вручную"):
                self.run_async(self.svc.apply(ctx, cid, rules))
            self.assertEqual(ctx.scope.list_tasks(), [])
            self.assertEqual(self.secrets.data, {})
        for publish in (False, True):
            rule = dict(rules[0], publish=publish, keep_in_sale=publish)
            ref = self.secrets.put(ctx.user_id, json.dumps(rule))
            task = ctx.scope.create_task("listing_rule", {
                "connection_id": cid, "rule_key": "blocked", "rule_ref": ref, "state": "active",
                "current_run": 1, "current_run_at": self.repo.now_iso(), "history": [],
                **initial_schedule(rule, self.now)}, True)
            with self.subTest(publish=publish):
                for _ in range(2):
                    self.assertEqual(self.run_async(self.svc.run_due(ctx, wire, cid)), 0)
                self.assertEqual(wire.mock_calls, [])
                self.assertEqual(ctx.scope.get_task(task.id), task)
                self.assertFalse(self.run_async(self.svc.has_active(ctx, cid)))
                with self.db.tx(write=False) as db:
                    self.assertEqual(db.execute("SELECT count(*) FROM excel_import_rows").fetchone()[0], 0)

    def test_copy_and_quantity_sources_never_call_create_or_publish_fallback(self):
        from unittest.mock import AsyncMock
        client = AsyncMock()
        client.publish_item.side_effect = TypeError("legacy signature")
        for source in ({"id": "source"}, {"id": "quantity", "quantity": {}}):
            rule = dict(self.rules()[0], source_snapshot=source, keep_in_sale=True, publish=True)
            with self.assertRaisesRegex(PermissionError, "вручную"):
                self.run_async(self.svc.apply(self.ctx, 1, [rule]))
            with self.assertRaisesRegex(PermissionError, "вручную"):
                self.run_async(self.svc._create_items(self.ctx, client, 1, rule, [rule]))
        self.assertEqual(client.mock_calls, [])
        self.assertEqual(self.ctx.scope.list_tasks(), [])

    def test_resume_and_reupload_preserve_unknown_claim_history_and_secret(self):
        from modules.automation import AutomationRunner
        cid = self.connect_test_account(A, "fixture-shop")
        ctx = self.perms.authorize(A, Feature.EXCEL_IMPORT_LISTING).for_connection(cid)
        task = self.legacy(ctx, cid, state="paused_unknown", current_run=3, runs_offset=2,
                           last_error="unknown", history=[{"created": 1, "at": self.repo.now_iso()}])
        ctx.scope.set_task_enabled(task.id, False)
        task = ctx.scope.get_task(task.id)
        ctx.scope.claim_excel_import_row(cid, "row", 1, "old")
        ctx.scope.update_excel_import_row(cid, "row", "unknown")
        before = ctx.scope.get_excel_import_row(cid, "row")
        secrets = dict(self.secrets.data)
        with self.assertRaisesRegex(AccessDenied, "вручную"):
            self.run_async(self.svc.resume(ctx, "k"))
        with self.assertRaisesRegex(AccessDenied, "вручную"):
            self.run_async(AutomationRunner(None).set_enabled(ctx, task.id, True))
        with self.assertRaisesRegex(PermissionError, "вручную"):
            self.run_async(self.svc.apply(ctx, cid, self.rules(**{"Метка правила": "k"})))
        self.assertEqual(ctx.scope.get_task(task.id), task)
        self.assertEqual(self.secrets.data, secrets)
        self.assertEqual(ctx.scope.get_excel_import_row(cid, "row"), before)
        self.assertFalse(ctx.scope.claim_excel_import_row(cid, "row", 1, "old"))
        self.assertEqual(self.run_async(self.svc.created_last_24h(ctx)), 1)

    def test_delete_removes_task_and_secret(self):
        self.legacy(self.ctx, 1)
        self.assertTrue(self.run_async(self.svc.delete(self.ctx, "k")))
        self.assertEqual(self.run_async(self.svc.status(self.ctx)), [])
        self.assertEqual(self.secrets.data, {})

    def test_access_checks(self):
        pro = self.give(B := 1002, Plan.PRO)
        ctx = self.perms.authorize(1002, Feature.EXCEL_IMPORT_LISTING)
        rules = parse_rules_workbook(make_book([base_row(**{"Интервал, мин": 30})]), now=self.now)
        with self.assertRaises(PermissionError) as e:
            self.svc.check_access(ctx, rules)
        self.assertIn("Повторная автоматизация", str(e.exception))
        self.svc.check_access(ctx, parse_rules_workbook(make_book([base_row()]), now=self.now))   # разовое — можно

    def test_log_workbook(self):
        t = self.legacy(self.ctx, 1, history=[{"created": 1, "at": self.repo.now_iso()}])
        data = build_rules_log_workbook([{"settings": t.settings}])
        wb = openpyxl.load_workbook(BytesIO(data))
        self.assertEqual(wb["Журнал запусков"].max_row, 2)
        self.assertEqual(wb["Правила"]["A2"].value, "k")

    def test_same_rule_key_is_independent_per_connected_account_and_control_uses_task_id(self):
        s = self.scope(A)
        c1 = s.add_connection("connection-one", 3)
        c2 = s.add_connection("connection-two", 3)
        ctx1 = self.perms.authorize(A, Feature.EXCEL_IMPORT_LISTING).for_connection(c1.id)
        ctx2 = self.perms.authorize(A, Feature.EXCEL_IMPORT_LISTING).for_connection(c2.id)
        self.legacy(ctx1, c1.id, "same-label")
        self.legacy(ctx2, c2.id, "same-label")
        tasks = self.run_async(self.svc.status(ctx1))
        self.assertEqual(len(tasks), 2)
        by_connection = {int(task.settings["connection_id"]): task for task in tasks}
        self.assertEqual(set(by_connection), {c1.id, c2.id})
        self.assertTrue(self.run_async(self.svc.stop(ctx1, f"id_{by_connection[c1.id].id}")))
        refreshed = {int(task.settings["connection_id"]): task for task in self.run_async(self.svc.status(ctx1))}
        self.assertFalse(refreshed[c1.id].enabled)
        self.assertTrue(refreshed[c2.id].enabled)


if __name__ == "__main__":
    unittest.main()


class TestRulesBotFlow(Base, unittest.IsolatedAsyncioTestCase):
    """Сквозной сценарий через BotService: шаблон → файл → предпросмотр → подтверждение → статус/стоп."""

    def setUp(self):
        Base.setUp(self)
        from pathlib import Path
        from cryptography.fernet import Fernet
        from bot.service import BotService
        from core.secret_store import EncryptedFileSecretStore
        from tests.test_excel import _FakeClient, _FakeConnections
        self.client = _FakeClient([])
        self.scope(A).add_connection("fake-ref", 1)
        self.secrets = EncryptedFileSecretStore(Path(self.tmp.name) / "secrets", Fernet.generate_key())
        self.svc = BotService(self.repo, self.perms, self.users, self.lic, _FakeConnections(self.client, self.secrets), self.config)
        self.svc.listing_schedule.pause = 0

    def filled(self, template: bytes, **extra) -> bytes:
        wb = openpyxl.load_workbook(BytesIO(template))
        ws = wb[RULES_SHEET]
        row = base_row(**extra)
        for col, header in enumerate(RULE_HEADERS, start=1):
            if header in row:
                ws.cell(2, col, row[header])
        out = BytesIO()
        wb.save(out)
        return out.getvalue()

    async def test_one_row_previews_but_cannot_schedule(self):
        self.give(A, Plan.PRO)
        tpl = await self.svc.rules_write_template(A)
        self.assertTrue(tpl.document.startswith(b"PK"))
        preview = await self.svc.excel_process_upload(A, self.filled(tpl.document, **{"Метка правила": "k", "Количество": 4}))
        self.assertIn("Предпросмотр правил", preview.text)
        self.assertIn("4 шт.", preview.text)
        token = preview.menu[0][1].split(":")[-1]
        self.assertEqual(self.client.create_calls, 0)                  # до подтверждения ничего не создано
        result = await self.svc.excel_write_confirm(A, token)
        self.assertIn("вручную", result.text)
        again = await self.svc.excel_write_confirm(A, token)
        self.assertEqual(self.client.create_calls, 0)
        self.assertFalse(self.scope(A).list_tasks())
        self.assertNotIn("создано", again.text.lower())

    async def test_bad_file_shows_row_and_column_and_keeps_upload_mode(self):
        self.give(A, Plan.PRO)
        tpl = await self.svc.rules_write_template(A)
        reply = await self.svc.excel_process_upload(A, self.filled(tpl.document, **{"Цена, ₽": "много", "Варианты (JSON)": "[{'a':1}]"}))
        self.assertIn("Строка 2, колонка «Цена, ₽»", reply.text)
        self.assertIn("Строка 2, колонка «Варианты (JSON)»", reply.text)
        self.assertEqual(self.client.create_calls, 0)
        self.assertEqual(self.scope(A).get_settings().get("excel_upload_mode"), "rules")

    async def test_interval_requires_repeat_feature_with_clear_message(self):
        self.give(A, Plan.PRO)
        tpl = await self.svc.rules_write_template(A)
        reply = await self.svc.excel_process_upload(A, self.filled(tpl.document, **{"Интервал, мин": 30}))
        self.assertIn("Повторная автоматизация", reply.text)

    async def test_ultra_cannot_schedule_or_resume_but_can_manage_history(self):
        self.give(A, Plan.ULTRA)
        tpl = await self.svc.rules_write_template(A)
        preview = await self.svc.excel_process_upload(A, self.filled(tpl.document, **{
            "Метка правила": "k30", "Количество": 2, "Интервал, мин": 30, "Название (шаблон)": "Акк {time} {n}"}))
        result = await self.svc.excel_write_confirm(A, preview.menu[0][1].split(":")[-1])
        self.assertIn("вручную", result.text)
        self.assertEqual(self.client.create_calls, 0)
        self.scope(A).create_task("listing_rule", {"connection_id": 1, "rule_key": "k30",
                                    "interval_minutes": 30, "state": "active", "history": []}, True)
        self.assertIn("остановлено", (await self.svc.rules_control(A, "stop", "k30")).text)
        self.assertIn("остановлено вами", (await self.svc.rules_status(A)).text)
        ctx = self.perms.authorize(A, Feature.EXCEL_IMPORT_LISTING)
        self.now += timedelta(minutes=31)
        await self.svc.listing_schedule.run_due(ctx, self.client, 1)
        self.assertEqual(self.client.create_calls, 0)
        self.assertIn("вручную", (await self.svc.rules_control(A, "resume", "k30")).text)
        await self.svc.listing_schedule.run_due(ctx, self.client, 1)
        self.assertEqual(self.client.create_calls, 0)
        log = await self.svc.rules_log(A)
        self.assertTrue(log.document.startswith(b"PK"))
        task = next(task for task in self.scope(A).list_tasks() if task.task_type == "listing_rule")
        status = await self.svc.rules_status(A)
        delete_callback = next(callback for label, callback in status.menu if label.startswith("🗑 Удалить"))
        self.assertEqual(delete_callback, f"m:listing:rules_delete:id_{task.id}")
        deleted = await self.svc.rules_control(A, "delete", delete_callback.rsplit(":", 1)[-1])
        self.assertIn("удалено", deleted.text)
        self.assertIn("Правил пока нет", deleted.text)
        self.assertIn("Правил пока нет", (await self.svc.rules_status(A)).text)
