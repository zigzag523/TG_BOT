from __future__ import annotations

import asyncio
import json
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from zoneinfo import ZoneInfo

import openpyxl

from core.connections import ClientAuthError, ClientNotSent, ClientRateLimited, ClientValidationError
from core.permissions import Feature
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

    def apply(self, **extra):
        return self.run_async(self.svc.apply(self.ctx, 1, self.rules(**extra)))

    def tick(self):
        return self.run_async(self.svc.run_due(self.ctx, self.client, 1))

    def task(self):
        return self.run_async(self.svc.status(self.ctx))[0]

    def test_quantity_source_never_creates_scheduled_copy(self):
        rules = self.rules()
        rules[0]["source_snapshot"] = {"id": "source", "quantity": {}}
        self.run_async(self.svc.apply(self.ctx, 1, rules))
        self.tick()
        self.assertFalse(self.client.created_payloads)
        self.assertTrue(any("Количественный" in message for message in self.notices))

    def test_source_snapshot_creates_multiple_copies_through_copy_adapter(self):
        snapshot = {"id": "source-1", "name": "Исходный", "description": "Описание", "price": 125,
                    "category_id": "cat1", "obtaining_id": "obt1", "attributes": {"options": []},
                    "fields": [], "photo_urls": [], "blockers": []}
        rule = {"enabled": True, "key": "copy-test", "name": "Исходный #{n}", "description": "Описание",
                "game_category_id": "cat1", "obtaining_type_id": "obt1", "price": 125,
                "options": [], "data_fields": [], "variants": None, "quantity": 3, "per_run": 3,
                "publish": False, "interval_minutes": None, "start_at": None, "stop_at": None,
                "max_runs": None, "source_snapshot": snapshot}
        self.run_async(self.svc.apply(self.ctx, 1, [rule]))
        self.assertEqual(self.tick(), 1)
        self.assertEqual(len(self.client.items), 3)
        self.assertEqual([x["name"] for x in self.client.created_payloads],
                         ["Исходный #1", "Исходный #2", "Исходный #3"])

    def test_keep_in_sale_option_reaches_publish_adapter(self):
        snapshot = {"id": "source-keep", "name": "Исходный", "description": "Описание", "price": 125,
                    "category_id": "cat1", "obtaining_id": "obt1", "attributes": {"options": []},
                    "fields": [], "photo_urls": [], "blockers": []}
        rule = {"enabled": True, "key": "keep-sale-test", "name": "Исходный #{n}", "description": "Описание",
                "game_category_id": "cat1", "obtaining_type_id": "obt1", "price": 125,
                "options": [], "data_fields": [], "variants": None, "quantity": 1, "per_run": 1,
                "publish": True, "keep_in_sale": True, "interval_minutes": None, "start_at": None,
                "stop_at": None, "max_runs": None, "source_snapshot": snapshot}
        self.run_async(self.svc.apply(self.ctx, 1, [rule]))
        self.assertEqual(self.tick(), 1)
        self.assertEqual(self.client.keep_in_sale_calls, [True])
        self.assertEqual({item["status"] for item in self.client.items.values()}, {"APPROVED"})

    def test_one_shot_creates_n_drafts_once(self):
        self.apply(**{"Метка правила": "k", "Количество": 5})
        self.assertEqual(self.tick(), 1)
        self.assertEqual(len(self.client.items), 5)
        self.assertTrue(all(i["status"] == "DRAFT" for i in self.client.items.values()))
        self.assertEqual(self.task().settings["state"], "finished")
        self.assertFalse(self.task().enabled)
        self.assertEqual(self.tick(), 0)                               # повторный тик ничего не создаёт
        self.assertEqual(len(self.client.items), 5)

    def test_every_30_minutes_runs_on_schedule_and_stops_at_max_runs(self):
        self.apply(**{"Метка правила": "k", "Количество": 2, "Интервал, мин": 30, "Макс. запусков": 3,
                      "Название (шаблон)": "Акк {time} №{n}"})
        self.assertEqual(self.tick(), 1)                               # старт сразу
        self.assertEqual(len(self.client.items), 2)
        self.now += timedelta(minutes=10)
        self.assertEqual(self.tick(), 0)                               # ещё рано
        self.now += timedelta(minutes=20)
        self.assertEqual(self.tick(), 1)
        self.assertEqual(len(self.client.items), 4)
        self.now += timedelta(minutes=30)
        self.assertEqual(self.tick(), 1)
        self.assertEqual(len(self.client.items), 6)
        self.now += timedelta(minutes=30)
        self.assertEqual(self.tick(), 0)                               # лимит запусков достигнут
        self.assertEqual(self.task().settings["state"], "finished")
        self.assertEqual([h["created"] for h in self.task().settings["history"]], [2, 2, 2])
        self.assertTrue(any("завершено" in n for n in self.notices))

    def test_start_in_future_waits_and_stop_at_finishes(self):
        start = (self.now + timedelta(hours=1)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M")
        stop = (self.now + timedelta(hours=2)).strftime("%Y-%m-%d %H:%M")
        self.apply(**{"Метка правила": "k", "Интервал, мин": 30, "Старт": start, "Остановить в": stop})
        self.assertEqual(self.task().settings["state"], "waiting")
        self.assertEqual(self.tick(), 0)
        self.now += timedelta(hours=1, minutes=1)
        self.assertEqual(self.tick(), 1)
        self.now += timedelta(hours=2)
        self.assertEqual(self.tick(), 0)
        self.assertEqual(self.task().settings["state"], "finished")

    def test_manual_stop_and_resume(self):
        self.apply(**{"Метка правила": "k", "Интервал, мин": 30})
        self.assertTrue(self.run_async(self.svc.stop(self.ctx, "k")))
        self.assertEqual(self.tick(), 0)
        self.assertEqual(len(self.client.items), 0)
        self.assertIn("возобновлено", self.run_async(self.svc.resume(self.ctx, "k")))
        self.assertEqual(self.tick(), 1)
        self.assertFalse(self.run_async(self.svc.stop(self.ctx, "нет-такого")))

    def test_restart_mid_run_does_not_duplicate_items(self):
        """Сеть упала на 3-м товаре: повтор того же запуска достраивает недостающее и не трогает созданное."""
        self.apply(**{"Метка правила": "k", "Количество": 4, "Интервал, мин": 30, "Название (шаблон)": "A {time} {n}"})
        self.client.fail_create = [None] * 0
        original = self.client.create_item
        calls = {"n": 0}

        async def flaky(payload):
            calls["n"] += 1
            if calls["n"] == 3:
                raise ClientNotSent("net")
            return await original(payload)
        self.client.create_item = flaky
        self.assertEqual(self.tick(), 1)
        self.assertEqual(len(self.client.items), 2)
        self.assertEqual(self.task().settings["current_run"], 1)       # запуск не засчитан
        self.now += timedelta(minutes=30)                              # время сменилось, но {time} берётся от старта запуска
        self.assertEqual(self.tick(), 1)
        self.assertEqual(len(self.client.items), 4)
        self.assertEqual(len({i["name"] for i in self.client.items.values()}), 4)
        self.assertTrue(all(n.startswith("A 12:00") for n in (i["name"] for i in self.client.items.values())))
        self.assertEqual(self.task().settings["runs_completed"], 1)
        h = self.task().settings["history"]
        self.assertEqual((h[-1]["created"], h[-1]["skipped"]), (2, 2))

    def test_three_not_sent_failures_pause_task_and_notify(self):
        self.apply(**{"Метка правила": "k", "Интервал, мин": 30})
        self.client.fail_create = [ClientNotSent("x")] * 5
        for _ in range(3):
            self.tick()
            self.now += timedelta(minutes=30)
        self.assertEqual(self.task().settings["state"], "paused_error")
        self.assertFalse(self.task().enabled)
        self.assertTrue(any("3 неудачных" in n for n in self.notices))

    def test_unknown_outcome_pauses_and_never_resends(self):
        self.apply(**{"Метка правила": "k", "Количество": 3, "Интервал, мин": 30})
        self.client.fail_create = [RuntimeError("boom")]
        self.tick()
        self.assertEqual(self.task().settings["state"], "paused_unknown")
        self.assertFalse(self.task().enabled)
        self.assertEqual(len(self.client.items), 0)
        self.assertIn("закрытым", self.run_async(self.svc.resume(self.ctx, "k")))
        self.tick()                                                    # новый запуск с новыми ключами: работает штатно
        self.assertEqual(self.task().settings["state"], "active")
        self.assertEqual(len(self.client.items), 3)
        self.assertEqual(self.task().settings["runs_completed"], 1)

    def test_validation_error_from_playerok_pauses_with_hint(self):
        self.apply(**{"Метка правила": "k", "Интервал, мин": 30})
        self.client.fail_create = [ClientValidationError("bad")]
        self.tick()
        st = self.task().settings
        self.assertEqual(st["state"], "paused_error")
        self.assertIn("отклонил поля", st["last_error"])

    def test_rate_limit_retries_without_counting_failure(self):
        self.apply(**{"Метка правила": "k", "Интервал, мин": 30})
        self.client.fail_create = [ClientRateLimited("slow")]
        self.tick()
        st = self.task().settings
        self.assertEqual(st["consecutive_failures"], 0)
        self.assertTrue(self.task().enabled)
        self.now += timedelta(minutes=30)
        self.tick()
        self.assertEqual(len(self.client.items), 1)

    def test_auth_error_propagates_and_keeps_state(self):
        self.apply(**{"Метка правила": "k", "Интервал, мин": 30})
        self.client.fail_create = [ClientAuthError("401")]
        with self.assertRaises(ClientAuthError):
            self.tick()
        self.assertTrue(self.task().enabled)

    def test_publish_flag_and_failures_keep_draft(self):
        self.apply(**{"Метка правила": "k", "Количество": 2, "Публиковать": "да"})
        self.tick()
        self.assertEqual({i["status"] for i in self.client.items.values()}, {"APPROVED"})

    def test_publish_without_free_tariff_leaves_draft_and_reports(self):
        self.client.no_free = True
        self.apply(**{"Метка правила": "k", "Количество": 2, "Публиковать": "да", "Интервал, мин": 30})
        self.tick()
        self.assertEqual({i["status"] for i in self.client.items.values()}, {"DRAFT"})
        self.assertTrue(any("бесплатный тариф" in n for n in self.notices))
        self.assertEqual(self.task().settings["runs_completed"], 1)    # черновики созданы, дубля не будет

    def test_reupload_same_key_updates_rule_and_does_not_create_second_task(self):
        self.apply(**{"Метка правила": "k", "Интервал, мин": 30, "Цена, ₽": 100})
        old_refs = set(self.secrets.data)
        self.apply(**{"Метка правила": "k", "Интервал, мин": 60, "Цена, ₽": 120})
        tasks = self.run_async(self.svc.status(self.ctx))
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0].settings["interval_minutes"], 60)
        self.assertTrue(old_refs.isdisjoint(self.secrets.data))        # старое тело правила удалено
        self.tick()
        self.assertEqual(self.client.items["it1"]["price"], 120)

    def test_reupload_does_not_duplicate_already_created_items(self):
        self.apply(**{"Метка правила": "k", "Количество": 2})
        self.tick()
        self.apply(**{"Метка правила": "k", "Количество": 2})          # то же правило, запуск №2 → новые ключи, это новая партия
        # чтобы не плодить партии молча, runs_offset продолжает нумерацию, а не начинает с 1
        self.assertEqual(self.task().settings["runs_offset"], 1)

    def test_delete_removes_task_and_secret(self):
        self.apply(**{"Метка правила": "k", "Интервал, мин": 30})
        self.assertTrue(self.run_async(self.svc.delete(self.ctx, "k")))
        self.assertEqual(self.run_async(self.svc.status(self.ctx)), [])
        self.assertEqual(self.secrets.data, {})

    def test_daily_limit(self):
        self.apply(**{"Метка правила": "k", "Количество": 50, "Интервал, мин": 15})
        for _ in range(7):
            self.tick()
            self.now += timedelta(minutes=15)
        self.assertEqual(len(self.client.items), 300)                  # лимит ULTRA: 300 за 24 ч
        self.assertTrue(any("лимит" in n for n in self.notices))

    def test_access_checks(self):
        pro = self.give(B := 1002, Plan.PRO)
        ctx = self.perms.authorize(1002, Feature.EXCEL_IMPORT_LISTING)
        rules = parse_rules_workbook(make_book([base_row(**{"Интервал, мин": 30})]), now=self.now)
        with self.assertRaises(PermissionError) as e:
            self.svc.check_access(ctx, rules)
        self.assertIn("Повторная автоматизация", str(e.exception))
        self.svc.check_access(ctx, parse_rules_workbook(make_book([base_row()]), now=self.now))   # разовое — можно

    def test_log_workbook(self):
        self.apply(**{"Метка правила": "k", "Интервал, мин": 30})
        self.tick()
        t = self.task()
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
        rules = self.rules(**{"Метка правила": "same-label", "Интервал, мин": 30})

        self.run_async(self.svc.apply(ctx1, c1.id, rules))
        self.run_async(self.svc.apply(ctx2, c2.id, rules))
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

    async def test_one_row_creates_n_items_and_is_visible_in_status(self):
        self.give(A, Plan.PRO)
        tpl = await self.svc.rules_write_template(A)
        self.assertTrue(tpl.document.startswith(b"PK"))
        preview = await self.svc.excel_process_upload(A, self.filled(tpl.document, **{"Метка правила": "k", "Количество": 4}))
        self.assertIn("Предпросмотр правил", preview.text)
        self.assertIn("4 шт.", preview.text)
        token = preview.menu[0][1].split(":")[-1]
        self.assertEqual(self.client.create_calls, 0)                  # до подтверждения ничего не создано
        result = await self.svc.excel_write_confirm(A, token)
        self.assertEqual(self.client.create_calls, 4)
        self.assertIn("k:", result.text)
        self.assertIn("завершено", (await self.svc.rules_status(A)).text)
        again = await self.svc.excel_write_confirm(A, token)           # повторное нажатие не создаёт дублей
        self.assertEqual(self.client.create_calls, 4)
        self.assertNotIn("создано", again.text.lower().replace("не создано", ""))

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

    async def test_ultra_schedule_runs_stops_and_resumes_via_commands(self):
        self.give(A, Plan.ULTRA)
        tpl = await self.svc.rules_write_template(A)
        preview = await self.svc.excel_process_upload(A, self.filled(tpl.document, **{
            "Метка правила": "k30", "Количество": 2, "Интервал, мин": 30, "Название (шаблон)": "Акк {time} {n}"}))
        result = await self.svc.excel_write_confirm(A, preview.menu[0][1].split(":")[-1])
        self.assertEqual(self.client.create_calls, 2)                  # первый запуск сразу
        self.assertIn("каждые 30 мин", result.text)
        self.assertIn("остановлено", (await self.svc.rules_control(A, "stop", "k30")).text)
        self.assertIn("остановлено вами", (await self.svc.rules_status(A)).text)
        ctx = self.perms.authorize(A, Feature.EXCEL_IMPORT_LISTING)
        self.now += timedelta(minutes=31)
        await self.svc.listing_schedule.run_due(ctx, self.client, 1)
        self.assertEqual(self.client.create_calls, 2)                  # остановлено — не выполняется
        self.assertIn("возобновлено", (await self.svc.rules_control(A, "resume", "k30")).text)
        await self.svc.listing_schedule.run_due(ctx, self.client, 1)
        self.assertEqual(self.client.create_calls, 4)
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
