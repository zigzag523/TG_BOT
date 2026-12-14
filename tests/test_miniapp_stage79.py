from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from bot.service import BotService
from core.permissions import Feature
from database.models import Plan
from modules.listing_rules import build_visual_rule, expand_rule
from modules.listing_schedule import ListingScheduleService
from tests.base import A, Base


class TestVisualRulePayload(unittest.TestCase):
    def test_builds_domain_rule_and_expands_placeholders(self):
        rule = build_visual_rule({
            "key": "keys-30", "name": "Ключ {n:03}", "category_id": "category-1",
            "obtaining_id": "method-1", "price": 150, "quantity": 3,
            "description": "Партия {run}", "publish": False,
            "interval_minutes": 60, "max_runs": 4,
        })
        self.assertEqual(rule["per_run"], 3)
        self.assertEqual(rule["interval_minutes"], 60)
        expanded = expand_rule(rule, run_no=2, now=datetime(2026, 12, 11, 9, 5, tzinfo=timezone.utc))
        self.assertEqual([row["name"] for row in expanded], ["Ключ 001", "Ключ 002", "Ключ 003"])
        self.assertTrue(all(row["price"] == 150 for row in expanded))

    def test_rejects_invalid_identifiers_and_unknown_placeholders(self):
        base = {"key": "valid", "name": "Key {n}", "category_id": "category-1",
                "obtaining_id": "method-1", "price": 100, "quantity": 1}
        for patch in ({"category_id": "category 1"}, {"name": "Key {unknown}"}, {"unexpected": True}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                build_visual_rule({**base, **patch})

    def test_max_runs_requires_repeat_interval(self):
        with self.assertRaises(ValueError):
            build_visual_rule({"key": "once", "name": "Key", "category_id": "c", "obtaining_id": "o",
                               "price": 100, "quantity": 1, "max_runs": 2})


class TestMiniAppStage79Builder(unittest.IsolatedAsyncioTestCase):
    def make_service(self):
        service = object.__new__(BotService)
        ctx = SimpleNamespace(
            user_id=10,
            for_connection=lambda connection_id: SimpleNamespace(
                user_id=10, connection_id=connection_id, enabled_features=frozenset({Feature.EXCEL_IMPORT_LISTING})
            ),
        )
        service.perms = SimpleNamespace(
            authorize=lambda telegram_id, feature: (self.assertEqual(telegram_id, A), ctx)[1],
            allows=lambda _ctx, _feature: True,
        )
        connection = {"id": 5}
        active = SimpleNamespace(id=5, status="active")
        service._active_conn = lambda _ctx: active if connection["id"] == 5 else SimpleNamespace(
            id=connection["id"], status="active"
        )
        service.repo = SimpleNamespace(clock=lambda: datetime(2026, 12, 11, 9, tzinfo=timezone.utc))
        service._miniapp_listing_pending = {}
        calls = []

        class ListingSchedule:
            @staticmethod
            def check_access(received_ctx, rules):
                calls.append(("check", received_ctx.user_id, rules[0]["key"]))

            async def apply(self, received_ctx, connection_id, rules):
                calls.append(("apply", received_ctx.user_id, connection_id, rules[0]["key"]))
                return ["Rule created"]

            async def status(self, _ctx):
                return []

        service.listing_schedule = ListingSchedule()
        return service, connection, calls

    async def test_preview_and_confirm_are_single_use_and_account_bound(self):
        service, _connection, calls = self.make_service()
        preview = await service.miniapp_listing_preview(A, {
            "key": "visual-1", "name": "Item {n}", "category_id": "cat-1",
            "obtaining_id": "method-1", "price": 120, "quantity": 2,
            "description": "Batch {run}", "publish": False,
        })
        self.assertEqual(preview["sample_names"], ["Item 1", "Item 2"])
        result = await service.miniapp_listing_confirm(A, preview["confirmation_token"])
        self.assertTrue(result["created"])
        self.assertEqual(calls[-1], ("apply", 10, 5, "visual-1"))
        with self.assertRaises(ValueError):
            await service.miniapp_listing_confirm(A, preview["confirmation_token"])

    async def test_preview_cannot_be_confirmed_after_account_switch(self):
        service, connection, calls = self.make_service()
        preview = await service.miniapp_listing_preview(A, {
            "key": "visual-2", "name": "Item {n}", "category_id": "cat-1",
            "obtaining_id": "method-1", "price": 120, "quantity": 1,
        })
        connection["id"] = 8
        with self.assertRaises(ValueError):
            await service.miniapp_listing_confirm(A, preview["confirmation_token"])
        self.assertFalse(any(call[0] == "apply" for call in calls))

    async def test_rule_listing_is_connection_scoped_and_does_not_expose_secret_ref(self):
        service, _connection, _calls = self.make_service()
        service.listing_schedule.status = lambda _ctx: asyncio.sleep(0, result=[
            SimpleNamespace(id=1, enabled=True, task_type="listing_rule", settings={
                "connection_id": 5, "rule_key": "own", "name": "My rule", "state": "active",
                "state_label": "Работает", "per_run": 2, "price": 100, "publish": False,
                "interval_minutes": None, "rule_ref": "secret-ref-not-for-ui", "runs_completed": 1,
            }),
            SimpleNamespace(id=2, enabled=True, task_type="listing_rule", settings={
                "connection_id": 99, "rule_key": "foreign", "name": "Other", "rule_ref": "foreign-secret",
            }),
        ])
        result = await service.miniapp_listing_rules(A)
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(result["items"][0]["key"], "own")
        self.assertNotIn("secret-ref-not-for-ui", repr(result))
        self.assertNotIn("foreign-secret", repr(result))


class TestMiniAppStage79Persistence(Base):
    def test_confirm_persists_rule_through_listing_schedule_and_secret_store(self):
        import asyncio
        import json

        self.give(A, Plan.ULTRA)
        connection_id = self.connect_test_account(A, "stage79-account")
        ctx = self.perms.authorize(A, Feature.EXCEL_IMPORT_LISTING)

        class Secrets:
            def __init__(self):
                self.values = {}

            def put(self, user_id, secret):
                ref = f"secret-{len(self.values) + 1}"
                self.values[ref] = (user_id, secret)
                return ref

            def get(self, ref, user_id):
                owner, value = self.values[ref]
                if owner != user_id:
                    raise PermissionError
                return value

            def delete(self, ref, user_id):
                owner, _ = self.values[ref]
                if owner != user_id:
                    raise PermissionError
                self.values.pop(ref, None)

        secrets_store = Secrets()
        service = object.__new__(BotService)
        service.perms = self.perms
        service.repo = self.repo
        service.listing_schedule = ListingScheduleService(self.repo, secrets_store, pause=0)
        service._miniapp_listing_pending = {}
        preview = asyncio.run(service.miniapp_listing_preview(A, {
            "key": "panel-rule", "name": "Panel item {n:02}", "category_id": "cat-1",
            "obtaining_id": "method-1", "price": 275, "quantity": 2,
            "description": "Created from Mini App", "publish": False,
        }))
        saved = asyncio.run(service.miniapp_listing_confirm(A, preview["confirmation_token"]))
        self.assertTrue(saved["created"])
        tasks = self.repo.scope(ctx.user_id, connection_id).list_tasks()
        task = next(task for task in tasks if task.task_type == "listing_rule")
        self.assertEqual(task.settings["rule_key"], "panel-rule")
        self.assertNotIn("Created from Mini App", str(task.settings))
        self.assertNotIn("category-1", str(task.settings))
        self.assertEqual(len(secrets_store.values), 1)
        stored = json.loads(next(iter(secrets_store.values.values()))[1])
        self.assertEqual(stored["name"], "Panel item {n:02}")

