from __future__ import annotations

import asyncio
import unittest

from core.permissions import AccessDenied, Feature
from database.models import Plan
from tests.base import A, B, OWNER
from tests.test_bot_service import ServiceBase


class TestOperationsHealth(ServiceBase):
    def test_feature_is_available_on_every_plan(self):
        for telegram_id, plan in ((A, Plan.START), (B, Plan.PRO)):
            self.give(telegram_id, plan)
            ctx = self.perms.authorize(telegram_id, Feature.OPERATIONS_HEALTH)
            self.assertIn(Feature.OPERATIONS_HEALTH, ctx.enabled_features)
            self.assertTrue(self.perms.allows(ctx, Feature.OPERATIONS_HEALTH))

    def test_snapshot_reports_only_current_users_own_aggregates(self):
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.ULTRA)
        connection_id = self.connect_test_account(A, "playerok-A")
        scope_a = self.perms.authorize(A, Feature.OPERATIONS_HEALTH).scope
        scope_b = self.perms.authorize(B, Feature.OPERATIONS_HEALTH).scope

        self.assertTrue(scope_a.relist_begin("A-expired"))
        state, _ = scope_a.recreate_begin("A-old", "{}")
        self.assertEqual(state, "new")
        scope_a.recreate_update("A-old", "unknown", error="timeout")
        self.assertIsNotNone(scope_a.price_enqueue("A-price", 100, 90, "manual"))
        scope_a.create_task("scheduled_relist", {
            "connection_id": connection_id,
            "last_result": {"error": "TimeoutError"},
        }, True)
        draft_id = scope_a.listing_draft_create(connection_id, "A-source", "secret-ref-placeholder")
        scope_a.listing_draft_update(draft_id, status="unknown", safe_error="timeout")
        scope_a.competitor_watch_add("competitor-1", "Конкурент", 150, 5)
        scope_a.log("test_operation", "fail", "token=private-secret")

        report_a = asyncio.run(self.svc.operations_status(A))
        report_b = asyncio.run(self.svc.operations_status(B))
        self.assertIn("EXPIRED: запущенных/неясных операций 1", report_a.text)
        self.assertIn("Пересоздание: незавершённых операций 1", report_a.text)
        self.assertIn("Очередь цен: ожидают 1", report_a.text)
        self.assertIn("Последний запуск с ошибкой: 1", report_a.text)
        self.assertIn("Выставление: неизвестный результат 1", report_a.text)
        self.assertIn("активных наблюдений 1", report_a.text)
        self.assertIn("Неуспешных записей в журнале за 24 ч: 1", report_a.text)
        self.assertIn("test_operation: 1", report_a.text)
        self.assertIn("SELLER RADAR", report_a.text)
        self.assertIn("Незавершённое перевыставление EXPIRED", report_a.text)
        self.assertNotIn("A-expired", report_a.text)
        self.assertNotIn("private-secret", report_a.text)
        self.assertIn("EXPIRED: запущенных/неясных операций 0", report_b.text)
        self.assertIn("Пересоздание: незавершённых операций 0", report_b.text)
        self.assertIn("Очередь цен: ожидают 0", report_b.text)
        self.assertNotIn("A-old", report_b.text)

    def test_access_and_kill_switch_are_enforced_server_side(self):
        self.assertIn("🚫", asyncio.run(self.svc.operations_status(A)).text)
        self.give(A, Plan.START)
        blocked = self.repo.find_user_by_telegram_id(A)
        self.users.set_blocked(OWNER, blocked.id, True)
        self.assertIn("🚫", asyncio.run(self.svc.operations_status(A)).text)

        self.users.set_blocked(OWNER, blocked.id, False)
        from config import Config
        disabled_config = Config(
            db_path=self.db.path,
            owner_telegram_id=OWNER,
            license_pepper="p" * 32,
            disabled_features=frozenset({Feature.OPERATIONS_HEALTH.value}),
        )
        disabled_service = self.make(disabled_config)
        self.assertIn("🚫", asyncio.run(disabled_service.operations_status(A)).text)

    def test_history_hides_details_and_secrets(self):
        self.give(A, Plan.START)
        scope = self.perms.authorize(A, Feature.OPERATIONS_HEALTH).scope
        scope.log("test_operation", "fail", "token=private-secret and private details")
        summaries = scope.recent_operation_summaries(5)
        self.assertTrue(summaries)
        self.assertEqual(set(summaries[0]), {"operation", "result", "created_at"})
        result = asyncio.run(self.svc.operations_history(A))
        self.assertIn("test operation", result.text)
        self.assertIn("ошибка", result.text)
        self.assertNotIn("private-secret", result.text)
        self.assertNotIn("private details", result.text)
        self.assertIn("m:operations:open:", [key for _, key in result.menu])

    def test_incident_diagnosis_is_actionable_read_only_and_scoped(self):
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.ULTRA)
        scope_a = self.perms.authorize(A, Feature.OPERATIONS_HEALTH).scope
        scope_b = self.perms.authorize(B, Feature.OPERATIONS_HEALTH).scope
        self.assertTrue(scope_a.relist_begin("A-expired"))

        radar = asyncio.run(self.svc.operations_status(A))
        self.assertTrue(any("m:operations:diagnose:relist_attention" == key for _, key in radar.menu))
        detail = asyncio.run(self.svc.operations_diagnose(A, "relist_attention"))
        self.assertIn("ДИАГНОСТИКА ПРОБЛЕМЫ", detail.text)
        self.assertIn("не появилась ли новая версия той же карточки", detail.text)
        self.assertIn("Повторный запуск такой карточки заблокирован", detail.text)
        self.assertIn("ничего не меняет", detail.text)
        self.assertIn("Впервые обнаружена:", detail.text)
        self.assertIn("Последний раз подтверждена локально:", detail.text)
        self.assertIn("m:relist:open:", [key for _, key in detail.menu])
        self.assertIn("m:operations:diagnose:relist_attention", [key for _, key in detail.menu])

        # Инцидент другого пользователя недоступен даже при знании его ключа.
        foreign = asyncio.run(self.svc.operations_diagnose(B, "relist_attention"))
        self.assertIn("больше не обнаружена", foreign.text)
        self.assertNotIn("A-expired", foreign.text)

    def test_miniapp_control_center_is_scoped_and_hides_operation_details(self):
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.ULTRA)
        scope_a = self.perms.authorize(A, Feature.OPERATIONS_HEALTH).scope
        scope_b = self.perms.authorize(B, Feature.OPERATIONS_HEALTH).scope
        scope_a.relist_begin("private-item-a")
        scope_a.log("test_operation", "fail", "secret=private-payload")
        scope_b.log("other_operation", "ok", "foreign-details")

        result_a = asyncio.run(self.svc.miniapp_operations(A))
        result_b = asyncio.run(self.svc.miniapp_operations(B))
        self.assertEqual(result_a["source"], "local_database")
        self.assertEqual(result_a["snapshot"]["relist_attention"], 1)
        self.assertEqual(result_b["snapshot"]["relist_attention"], 0)
        self.assertIn(("test_operation", 1), result_a["snapshot"]["failure_breakdown"])
        self.assertEqual(result_b["snapshot"]["failure_breakdown"], ())
        self.assertIn("test_operation", [row["operation"] for row in result_a["history"]])
        self.assertNotIn("other_operation", [row["operation"] for row in result_a["history"]])
        self.assertNotIn("details", result_a["history"][0])
        self.assertNotIn("private-payload", str(result_a))
        self.assertNotIn("private-item-a", str(result_a))
        self.assertNotIn("foreign-details", str(result_a))
        self.assertTrue(result_a["incidents"])

    def test_miniapp_control_center_requires_operations_feature(self):
        with self.assertRaises(AccessDenied):
            asyncio.run(self.svc.miniapp_operations(A))

    def test_miniapp_control_center_keeps_snapshot_when_radar_or_history_fails(self):
        self.give(A, Plan.START)

        async def fail_radar(_ctx, _snapshot):
            raise RuntimeError("private database detail")

        async def fail_history(_ctx, _limit=15):
            raise RuntimeError("private history detail")

        original_radar = self.svc.operations_health.refresh_radar
        original_history = self.svc.operations_health.recent_history
        self.svc.operations_health.refresh_radar = fail_radar
        self.svc.operations_health.recent_history = fail_history
        try:
            result = asyncio.run(self.svc.miniapp_operations(A))
        finally:
            self.svc.operations_health.refresh_radar = original_radar
            self.svc.operations_health.recent_history = original_history

        self.assertIn("snapshot", result)
        self.assertEqual(result["incidents"], [])
        self.assertEqual(result["history"], [])
        self.assertEqual(len(result["warnings"]), 2)
        self.assertNotIn("private database detail", str(result))
        self.assertNotIn("private history detail", str(result))

    def test_miniapp_control_center_survives_snapshot_failure_without_leaking_details(self):
        self.give(A, Plan.START)
        async def fail_snapshot(_ctx):
            raise RuntimeError("private sqlite details")
        original = self.svc.operations_health.snapshot
        self.svc.operations_health.snapshot = fail_snapshot
        try:
            result = asyncio.run(self.svc.miniapp_operations(A))
        finally:
            self.svc.operations_health.snapshot = original
        self.assertEqual(result["snapshot"]["connection_status"], "не удалось прочитать")
        self.assertTrue(any("основную сводку" in warning for warning in result["warnings"]))
        self.assertNotIn("private sqlite details", str(result))

    def test_output_is_local_snapshot_and_explains_limitation(self):
        self.give(A, Plan.START)
        result = asyncio.run(self.svc.operations_status(A))
        self.assertIn("не выполняет запрос к Playerok", result.text)
        self.assertTrue(any(key == "m:operations:open:" for _, key in result.menu))


if __name__ == "__main__":
    unittest.main()
