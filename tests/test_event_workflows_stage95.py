from __future__ import annotations

import asyncio
import unittest
from datetime import timedelta

from core.permissions import Feature
from database.models import Plan
from database.repository import iso, parse_iso
from modules.event_workflows import EventWorkflowRunner, validate_workflow
from tests.base import A, Base


class TestEventWorkflowValidation(unittest.TestCase):
    def test_defaults_and_limits(self):
        clean = validate_workflow({"trigger": "deal_paid"})
        self.assertEqual(clean["trigger"], "deal_paid")
        self.assertEqual(clean["min_price"], 0)
        self.assertIn("{deal_id}", clean["message"])


    def test_conditions_and_multi_step_validation(self):
        clean = validate_workflow({
            "trigger": "deal_paid", "item_id": "item-1", "buyer_id": "buyer-7",
            "min_price": 100, "max_price": 500,
            "actions": [
                {"type": "notify_owner", "delay_minutes": 0, "message": "Оплата {deal_id}"},
                {"type": "notify_owner", "delay_minutes": 60, "message": "Напоминание {buyer_id}"},
                {"type": "notify_owner", "delay_minutes": 30, "message": "Финальный шаг {deal_id}"},
            ],
        })
        self.assertEqual(clean["buyer_id"], "buyer-7")
        self.assertEqual(clean["max_price"], 500)
        self.assertEqual(len(clean["actions"]), 3)
        with self.assertRaises(ValueError):
            validate_workflow({"trigger": "deal_paid", "actions": [{"type": "execute_code"}]})
        with self.assertRaises(ValueError):
            validate_workflow({"trigger": "deal_paid", "max_price": 50, "min_price": 100})

    def test_rejects_unknown_trigger_or_settings(self):
        for payload in ({"trigger": "arbitrary"}, {"trigger": "deal_paid", "command": "rm -rf"}):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                validate_workflow(payload)


class TestEventWorkflowRunner(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.connection_id = self.connect_test_account(A, "workflow-account")
        self.ctx = self.perms.authorize(A, Feature.AUTOMATION_REPEAT).for_connection(self.connection_id)

    def test_trigger_filters_and_idempotency(self):
        scope = self.ctx.scope
        scope.create_task("event_workflow", {
            "connection_id": self.connection_id,
            "trigger": "deal_paid",
            "item_id": "item-1",
            "min_price": 100,
            "message": "Оплата {item}: {price} ₽ (#{deal_id})",
        }, True)
        sent = []

        async def notify(telegram_id, text):
            sent.append((telegram_id, text))

        runner = EventWorkflowRunner(notify=notify)
        deal = {"id": "deal-1", "direction": "OUT", "status": "PAID", "item_id": "item-1",
                "item_name": "Account", "item_price": 150}
        self.assertEqual(asyncio.run(runner.handle_deal(self.ctx, deal)), 1)
        self.assertEqual(asyncio.run(runner.handle_deal(self.ctx, deal)), 0)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], A)
        self.assertIn("150 ₽", sent[0][1])

    def test_other_trigger_and_minimum_are_ignored(self):
        self.ctx.scope.create_task("event_workflow", {
            "connection_id": self.connection_id, "trigger": "deal_confirmed", "min_price": 500,
        }, True)
        sent = []
        runner = EventWorkflowRunner(notify=lambda user, text: sent.append(text) or asyncio.sleep(0))
        deal = {"id": "deal-2", "direction": "OUT", "status": "PAID", "item_price": 10}
        self.assertEqual(asyncio.run(runner.handle_deal(self.ctx, deal)), 0)
        deal["status"] = "CONFIRMED"
        self.assertEqual(asyncio.run(runner.handle_deal(self.ctx, deal)), 0)
        self.assertEqual(sent, [])

    def test_notification_failure_releases_pending_and_retry_is_safe(self):
        self.ctx.scope.create_task("event_workflow", {
            "connection_id": self.connection_id, "trigger": "deal_paid",
        }, True)
        attempts = {"count": 0}

        async def notify(_user, _message):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise RuntimeError("temporary Telegram error")

        runner = EventWorkflowRunner(notify=notify)
        deal = {"id": "deal-retry", "direction": "OUT", "status": "PAID", "item_price": 10}
        self.assertEqual(asyncio.run(runner.handle_deal(self.ctx, deal)), 0)
        self.assertEqual(asyncio.run(runner.handle_deal(self.ctx, deal)), 1)
        self.assertEqual(asyncio.run(runner.handle_deal(self.ctx, deal)), 0)
        self.assertEqual(attempts["count"], 2)


    def test_multi_step_workflow_schedules_delayed_notification_and_recovers(self):
        scope = self.ctx.scope
        workflow = scope.create_task("event_workflow", {
            "connection_id": self.connection_id,
            "trigger": "deal_paid", "item_id": "item-1", "buyer_id": "buyer-7",
            "min_price": 10, "max_price": 500,
            "actions": [
                {"type": "notify_owner", "delay_minutes": 0, "message": "Оплата {deal_id}"},
                {"type": "notify_owner", "delay_minutes": 60, "message": "Напоминание {buyer_id}"},
                {"type": "notify_owner", "delay_minutes": 30, "message": "Финальный шаг {deal_id}"},
            ],
        }, True)
        sent = []

        async def notify(user, message):
            sent.append((user, message))

        runner = EventWorkflowRunner(notify=notify)
        deal = {"id": "deal-chain", "direction": "OUT", "status": "PAID", "item_id": "item-1",
                "buyer_id": "buyer-7", "item_name": "Account", "item_price": 100}
        self.assertEqual(asyncio.run(runner.handle_deal(self.ctx, deal)), 3)
        self.assertEqual(len(sent), 1)
        self.assertIn("deal-chain", sent[0][1])
        queued = [task for task in scope.list_tasks() if task.task_type == "workflow_action"]
        self.assertEqual(len(queued), 2)
        first_at = parse_iso(queued[0].settings["run_at"])
        second_at = parse_iso(queued[1].settings["run_at"])
        self.assertEqual(int((second_at - first_at).total_seconds()), 30 * 60)
        for pending in queued:
            queue_settings = dict(pending.settings)
            queue_settings["run_at"] = iso(parse_iso(scope.now_iso()) - timedelta(minutes=1))
            scope.update_task_settings(pending.id, queue_settings)
        self.assertEqual(asyncio.run(runner.run_due_actions(self.ctx)), 2)
        self.assertEqual(asyncio.run(runner.run_due_actions(self.ctx)), 0)
        self.assertEqual(len(sent), 3)
        self.assertIn("buyer-7", sent[1][1])
        self.assertIn("Финальный шаг", sent[2][1])
        self.assertFalse(any(task.task_type == "workflow_action" for task in scope.list_tasks()))
        self.assertIsNotNone(scope.get_task(workflow.id))


    def test_delayed_step_is_cancelled_when_parent_workflow_is_paused(self):
        scope = self.ctx.scope
        workflow = scope.create_task("event_workflow", {
            "connection_id": self.connection_id, "trigger": "deal_paid",
            "actions": [{"type": "notify_owner", "delay_minutes": 15, "message": "Later {deal_id}"}],
        }, True)
        sent = []
        runner = EventWorkflowRunner(notify=lambda user, message: sent.append(message) or asyncio.sleep(0))
        deal = {"id": "deal-cancel", "direction": "OUT", "status": "PAID", "item_price": 10}
        self.assertEqual(asyncio.run(runner.handle_deal(self.ctx, deal)), 1)
        queued = next(task for task in scope.list_tasks() if task.task_type == "workflow_action")
        settings = dict(queued.settings)
        settings["run_at"] = iso(parse_iso(scope._now()) - timedelta(minutes=1))
        scope.update_task_settings(queued.id, settings)
        scope.set_task_enabled(workflow.id, False)
        self.assertEqual(asyncio.run(runner.run_due_actions(self.ctx)), 0)
        self.assertEqual(sent, [])
        self.assertFalse(any(task.task_type == "workflow_action" for task in scope.list_tasks()))

    def test_workflow_conditions_filter_by_buyer_and_price(self):
        self.ctx.scope.create_task("event_workflow", {
            "connection_id": self.connection_id, "trigger": "deal_paid", "buyer_id": "buyer-7",
            "min_price": 50, "max_price": 100,
        }, True)
        sent = []
        runner = EventWorkflowRunner(notify=lambda user, message: sent.append(message) or asyncio.sleep(0))
        deal = {"id": "deal-filter", "direction": "OUT", "status": "PAID", "buyer_id": "other", "item_price": 75}
        self.assertEqual(asyncio.run(runner.handle_deal(self.ctx, deal)), 0)
        deal["buyer_id"] = "buyer-7"; deal["item_price"] = 101
        self.assertEqual(asyncio.run(runner.handle_deal(self.ctx, deal)), 0)
        deal["item_price"] = 75
        self.assertEqual(asyncio.run(runner.handle_deal(self.ctx, deal)), 1)
        self.assertEqual(len(sent), 1)

    def test_workflow_does_not_fire_for_another_connection(self):
        self.ctx.scope.create_task("event_workflow", {
            "connection_id": self.connection_id, "trigger": "deal_paid",
        }, True)
        other = self.connect_test_account(A, "other-account")
        other_ctx = self.perms.authorize(A, Feature.AUTOMATION_REPEAT).for_connection(other)
        sent = []
        runner = EventWorkflowRunner(notify=lambda user, text: sent.append(text) or asyncio.sleep(0))
        deal = {"id": "deal-3", "direction": "OUT", "status": "PAID", "item_price": 100}
        self.assertEqual(asyncio.run(runner.handle_deal(other_ctx, deal)), 0)
        self.assertEqual(sent, [])


if __name__ == "__main__":
    unittest.main()
