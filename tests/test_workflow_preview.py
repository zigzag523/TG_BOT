"""Synthetic, read-only workflow draft preview; no event delivery or real history."""
import asyncio
import copy
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from core.permissions import AccessDenied
from database.models import Plan
from modules.event_workflows import EventWorkflowRunner
from modules.workflow_preview import preview_workflow
from tests.base import A, B
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data


class WorkflowPreviewTests(unittest.TestCase):
    def setUp(self):
        self.settings = {
            "trigger": "deal_paid", "item_id": "sample-item", "buyer_id": "sample-buyer",
            "min_price": 10, "max_price": 100,
            "actions": [
                {"type": "notify_owner", "delay_minutes": 0, "message": "Оплата {price} / {deal_id}"},
                {"type": "notify_owner", "delay_minutes": 30, "message": "{buyer_id} / {item}"},
                {"type": "notify_owner", "delay_minutes": 15, "message": "Последний {status}"},
            ],
        }
        self.sample = dict(direction="OUT", status="PAID", item_id="sample-item",
                           buyer_id="sample-buyer", price="50.25")

    def test_deterministic_match_and_cumulative_timeline_without_mutations(self):
        settings, sample = copy.deepcopy(self.settings), copy.deepcopy(self.sample)
        result = preview_workflow(settings, sample)
        self.assertEqual(result, preview_workflow(settings, sample))
        self.assertEqual((result["mode"], result["outcome"], result["projected_notifications"]),
                         ("synthetic", "matched", 3))
        self.assertEqual([step["after_minutes"] for step in result["steps"]], [0, 30, 45])
        self.assertEqual([step["delay_minutes"] for step in result["steps"]], [0, 30, 15])
        self.assertIn("50.25", result["steps"][0]["message"])
        self.assertIn("sample-buyer", result["steps"][1]["message"])
        self.assertIn("PAID", result["steps"][2]["message"])
        self.assertEqual(settings, self.settings)
        self.assertEqual(sample, self.sample)

    def test_all_four_triggers_and_runtime_aliases(self):
        for trigger, statuses in (("deal_paid", ["PAID"]), ("deal_confirmed", ["CONFIRMED"]),
                                  ("deal_refund", ["ROLLED_BACK", "REFUNDED", "REFUND"]),
                                  ("deal_failed", ["FAILED", "CANCELLED", "CANCELED"])):
            for status in statuses:
                with self.subTest(trigger=trigger, status=status):
                    self.assertEqual(preview_workflow(dict(trigger=trigger), dict(
                        direction="OUT", status=status, price=1))["outcome"], "matched")

    def test_known_mismatch_is_skip_even_if_other_field_is_unknown(self):
        for patch in ({"direction": "IN"}, {"status": "CONFIRMED"}, {"item_id": "wrong"},
                      {"buyer_id": "wrong"}, {"price": "9.99"}, {"price": "100.01"},
                      {"direction": "IN", "price": None}):
            with self.subTest(patch=patch):
                result = preview_workflow(self.settings, {**self.sample, **patch})
                self.assertEqual((result["outcome"], result["projected_notifications"], result["steps"]),
                                 ("skipped", 0, []))

    def test_unknown_required_fields_are_not_guessed_or_counted(self):
        for field in ("direction", "status", "item_id", "buyer_id", "price"):
            with self.subTest(field=field):
                result = preview_workflow(self.settings, {**self.sample, field: None})
                self.assertEqual((result["outcome"], result["projected_notifications"], result["steps"]),
                                 ("unknown", None, []))
        result = preview_workflow({"trigger": "deal_paid", "min_price": 0, "max_price": 50},
                                  dict(direction="OUT", status="PAID", price=None))
        self.assertEqual(result["outcome"], "unknown")
        self.assertTrue(any("0" in msg for msg in result["warnings"]))

    def test_real_zero_in_synthetic_input_distinct_from_missing(self):
        config = {"trigger": "deal_paid", "min_price": 0, "max_price": 50}
        event = dict(direction="OUT", status="PAID", price="0")
        result = preview_workflow(config, event)
        self.assertEqual((result["outcome"], result["projected_notifications"]), ("matched", 1))
        self.assertIn("0 ₽", result["steps"][0]["message"])
        self.assertEqual(preview_workflow(config, {**event, "price": ""})["outcome"], "unknown")
        unpriced = dict(trigger="deal_paid", actions=[dict(type="notify_owner", message="Оплата")])
        self.assertEqual(preview_workflow(unpriced, {**event, "price": None})["outcome"], "matched")

    def test_zero_maximum_matches_existing_unlimited_runtime_semantics(self):
        result = preview_workflow(dict(trigger="deal_paid", max_price=0), dict(direction="OUT", status="PAID", price=999))
        self.assertEqual(result["outcome"], "matched")
        self.assertTrue(any("0" in msg and "границ" in msg for msg in result["warnings"]))

    def test_invalid_input_and_unsupported_configuration_cannot_preview_actions(self):
        for patch in ({"price": True}, {"price": "NaN"}, {"price": "-1"},
                      {"price": {}}, {"direction": "bad"}, {"status": "?"}, {"item_id": "a b"},
                      {"buyer_id": []}, {"id": "real-data-unsupported"}):
            with self.subTest(patch=patch):
                result = preview_workflow(self.settings, {**self.sample, **patch})
                self.assertEqual((result["outcome"], result["projected_notifications"], result["steps"]),
                                 ("invalid", None, []))
        for settings in ({"trigger": "made_up"}, {"trigger": "deal_paid", "actions": [{"type": "execute_code"}]},
                         {"trigger": "deal_paid", "actions": []},
                         {"trigger": "deal_paid", "actions": [{"delay_minutes": 10_081}]},
                         {"trigger": "deal_paid", "min_price": float("inf")},
                         {"trigger": "deal_paid", "min_price": 1.25},
                         {"trigger": "deal_paid", "buyer_id": []},
                         {"trigger": "deal_paid", "actions": [{"type": False}]},
                         {"trigger": "deal_paid", "actions": [{"delay_minutes": 0.5}]}):
            with self.subTest(settings=settings):
                result = preview_workflow(settings, self.sample)
                self.assertEqual((result["outcome"], result["projected_notifications"], result["steps"]),
                                 ("invalid", None, []))

    def test_maximum_delay_is_relative_not_scheduled_timestamp(self):
        settings = dict(trigger="deal_paid", actions=[
            dict(type="notify_owner", delay_minutes=10080, message="Пример") for _ in range(5)])
        result = preview_workflow(settings, self.sample)
        self.assertEqual([row["after_minutes"] for row in result["steps"]],
                         [10080, 20160, 30240, 40320, 50400])
        self.assertTrue(all("run_at" not in row for row in result["steps"]))


class WorkflowPreviewServiceTests(ServiceBase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.START)
        self.first = self.connect_test_account(A, "dummy-workflow-A")
        self.second = self.connect_test_account(A, "dummy-workflow-B")
        self.other = self.connect_test_account(B, "dummy-workflow-B-owner")
        self.scope(A).set_active_connection(self.first)
        self.settings = dict(trigger="deal_paid", item_id="synthetic-item",
                             actions=[dict(type="notify_owner", delay_minutes=5, message="Пример {price}")])
        self.sample = dict(direction="OUT", status="PAID", item_id="synthetic-item", price="12")
        # A saved task exists and must be untouched regardless of preview outcome.
        self.scope(A).create_task("event_workflow", {"connection_id": self.first, "trigger": "deal_paid"}, True)

    def snapshot(self):
        with self.db.tx(write=False) as c:
            return tuple([tuple(row) for row in c.execute("SELECT * FROM " + table + " ORDER BY rowid")]
                         for table in ("automation_tasks", "processed_events", "operation_logs", "deals", "user_settings"))

    def run_preview(self, actor=A, connection=None, settings=None, sample=None):
        return asyncio.run(self.svc.miniapp_workflow_preview(
            actor, self.first if connection is None else connection,
            self.settings if settings is None else settings,
            self.sample if sample is None else sample,
        ))

    def test_preview_never_calls_runtime_marketplace_or_changes_database(self):
        before = self.snapshot()
        with (patch.object(self.svc.connections, "get_client", new_callable=AsyncMock) as client,
              patch.object(EventWorkflowRunner, "handle_deal", new_callable=AsyncMock) as handle,
              patch.object(EventWorkflowRunner, "run_due_actions", new_callable=AsyncMock) as due):
            result = self.run_preview()
            self.assertEqual((result["connection_id"], result["outcome"], result["projected_notifications"]),
                             (self.first, "matched", 1))
            self.assertEqual(self.run_preview(sample={**self.sample, "price": None})["outcome"], "unknown")
            self.assertEqual(self.run_preview(settings={"trigger": "x"})["outcome"], "invalid")
            client.assert_not_awaited()
            handle.assert_not_awaited()
            due.assert_not_awaited()
        self.assertEqual(self.snapshot(), before)

    def test_scope_selection_and_entitlement_are_server_checked(self):
        before = self.snapshot()
        for connection in (self.second, self.other, 9999, 0, True):
            with self.subTest(connection=connection), self.assertRaises((AccessDenied, ValueError)):
                self.run_preview(connection=connection)
        with self.assertRaises(AccessDenied):
            self.run_preview(actor=B, connection=self.other)
        self.assertEqual(self.snapshot(), before)
        self.scope(A).set_active_connection(self.second)
        with self.assertRaises((AccessDenied, ValueError)):
            self.run_preview()
        self.scope(A).set_active_connection(self.first)
        self.scope(A).disable_connection_and_take_credentials_ref(self.first)
        with self.assertRaises((AccessDenied, ValueError)):
            self.run_preview()

    def test_no_stale_result_if_selection_changes_during_evaluation(self):
        before = self.snapshot()

        def switch_then_preview(settings, sample):
            self.scope(A).set_active_connection(self.second)
            return preview_workflow(settings, sample)

        with patch("bot.services.notification_ops.preview_workflow", side_effect=switch_then_preview):
            with self.assertRaisesRegex(ValueError, "stale_preview"):
                self.run_preview()
        # Only our synthetic external selection change, not any preview state.
        self.assertEqual(self.snapshot()[:-1], before[:-1])

    def test_signed_http_requires_scope_origin_feature_and_mutates_nothing(self):
        cfg = replace(self.config, telegram_bot_token=TOKEN)
        before = self.snapshot()

        async def scenario():
            async with TestClient(TestServer(create_app(cfg, self.svc))) as client:
                headers = {"Authorization": "tma " + signed_init_data(A),
                           "Origin": str(client.make_url("/").origin())}
                body = {"connection_id": self.first, "settings": self.settings, "sample": self.sample}
                response = await client.post("/api/automations/workflow-preview", headers=headers, json=body)
                self.assertEqual(response.status, 200)
                result = await response.json()
                self.assertEqual((result["outcome"], result["projected_notifications"]), ("matched", 1))
                self.assertIn("no-store", response.headers.get("Cache-Control", ""))
                for bad in ({**body, "connection_id": self.other}, {**body, "extra": True}):
                    response = await client.post("/api/automations/workflow-preview", headers=headers, json=bad)
                    self.assertIn(response.status, (400, 403))
                response = await client.post("/api/automations/workflow-preview", headers={
                    **headers, "Origin": "https://example.invalid"}, json=body)
                self.assertEqual(response.status, 403)
                response = await client.post("/api/automations/workflow-preview", headers={
                    **headers, "Authorization": "tma " + signed_init_data(B)}, json={
                    **body, "connection_id": self.other})
                self.assertEqual(response.status, 403)
                response = await client.post("/api/automations/workflow-preview", json=body)
                self.assertEqual(response.status, 401)

        asyncio.run(scenario())
        self.assertEqual(self.snapshot(), before)
