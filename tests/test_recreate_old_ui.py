import asyncio
import time
import unittest

from core.permissions import Feature
from database.models import Plan
from tests.base import A, B
from tests.test_bot_service import ServiceBase


class TestRecreateOldPreviewAndConfirm(ServiceBase):
    def run_(self, coro):
        return asyncio.run(coro)

    def logs(self, tg):
        return self.scope(tg).list_logs()

    def test_plan_denial_is_message_not_silence(self):
        self.give(A, Plan.PRO)
        r = self.run_(self.svc.recreate_old_preview(A, "5"))
        self.assertIn("ULTRA", r.text)

    def test_bad_args_have_messages_and_fail_log(self):
        self.give(B, Plan.ULTRA)
        for raw, word in (("abc", "не число"), ("0", "от 1 до 30"), ("31", "от 1 до 30"), ("1-15", "не число")):
            self.assertIn(word, self.run_(self.svc.recreate_old_preview(B, raw)).text)
        self.assertEqual({row["result"] for row in self.logs(B) if row["operation"] == "recreate_old_preview"}, {"fail"})

    def test_masked_copy_preflight_never_offers_confirmation(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        self.give(B, Plan.ULTRA)
        self.connect_test_account(B)
        ctx = self.svc.perms.authorize(B, Feature.RECREATE_ITEMS)
        client = SimpleNamespace(get_recreate_snapshot=AsyncMock(return_value={
            "masked": True, "blockers": ["hidden"], "data_fields": ["SECRET_DO_NOT_RETURN"]
        }))
        self.svc._api = AsyncMock(return_value=(ctx, ctx.scope.connection_id, client))
        self.svc.recreate.find_older_than = AsyncMock(return_value=([
            {"id": "old", "name": "Old", "approval_date": "2025-01-01", "remaining_days": 1}
        ], 1, False))
        result = self.run_(self.svc.miniapp_recreate_preview(B))
        self.assertFalse(result["can_confirm"])
        self.assertIn("вручную", result["message"])
        self.assertNotIn("SECRET_DO_NOT_RETURN", result["message"])
        self.assertNotIn(B, self.svc._recreate_old_pending)
        self.svc._api.assert_not_called()
        self.svc.recreate.find_older_than.assert_not_called()
        client.get_recreate_snapshot.assert_not_called()

    def test_confirm_and_retry_block_before_acquisition_and_preserve_pending(self):
        from unittest.mock import AsyncMock
        self.give(B, Plan.ULTRA)
        self.connect_test_account(B)
        ctx = self.svc.perms.authorize(B, Feature.RECREATE_ITEMS)
        pending = {"user_id": ctx.user_id, "connection_id": ctx.scope.connection_id,
                   "items": [{"id": "old"}], "expires_at": time.monotonic() + 60}
        self.svc._recreate_old_pending[B] = dict(pending)
        self.svc._api = AsyncMock()
        for method in (self.svc.recreate_old_confirm, self.svc.recreate_retry, self.svc.recreate_old_confirm):
            self.assertIn("вручную", self.run_(method(B)).text)
        self.assertEqual(self.svc._recreate_old_pending[B], pending)
        self.svc._api.assert_not_called()

    def test_repo_log_coerces_invalid_result(self):
        self.give(B, Plan.ULTRA)
        self.scope(B).log("x", "partial", "d")
        self.assertEqual(self.logs(B)[0]["result"], "fail")

    def test_ui_state_hides_unavailable(self):
        self.give(A, Plan.START)
        st = self.svc.ui_state(A)
        self.assertNotIn(Feature.RECREATE_ITEMS, st.allowed)
        self.assertEqual(st.plan, "START")


class TestNotSentIsSafe(ServiceBase):
    def test_block_before_downloading_photos_or_claiming(self):
        from unittest.mock import AsyncMock
        from modules.recreate import RecreateService
        self.give(B, Plan.ULTRA)
        ctx = self.svc.perms.authorize(B, Feature.RECREATE_ITEMS)
        client = AsyncMock()
        state, detail = asyncio.run(RecreateService()._recreate_old_one(ctx, client, "item1"))
        self.assertEqual(state, "blocked")
        self.assertIn("вручную", detail)
        self.assertIsNone(ctx.scope.recreate_get("item1"))
        self.assertEqual(client.mock_calls, [])


class TestRecreateMissingOriginal(ServiceBase):
    def test_approved_copy_does_not_trigger_original_lookup_or_cleanup(self):
        import asyncio
        import json
        from core.connections import ClientItemNotFound
        from core.permissions import Feature
        from modules.recreate import RecreateService

        self.give(B, Plan.ULTRA)
        ctx = self.svc.perms.authorize(B, Feature.RECREATE_ITEMS)
        old_id, new_id = "old-card", "new-card"
        old_snapshot = {
            "id": old_id, "name": "Card", "price": 10, "status": "APPROVED",
            "description": "Description", "approval_date": "2026-10-01T00:00:00Z",
            "category_id": "cat", "obtaining_id": "obt", "attributes": {},
            "fields": [], "photo_urls": [], "masked": False, "blockers": [],
        }
        backup = json.dumps({"old": {"id": old_id}})
        mode, _ = ctx.scope.recreate_begin(old_id, backup)
        self.assertEqual(mode, "new")
        ctx.scope.recreate_update(old_id, "approved", new_id)

        from unittest.mock import AsyncMock
        client = AsyncMock()
        client.get_item.side_effect = ClientItemNotFound("original card no longer exists")
        before = ctx.scope.recreate_get(old_id)
        result, detail = asyncio.run(RecreateService()._continue_old(
            ctx, client, old_id, new_id, "approved", old_snapshot))
        self.assertEqual(result, "blocked")
        self.assertIn("вручную", detail)
        self.assertEqual(client.mock_calls, [])
        self.assertEqual(ctx.scope.recreate_get(old_id), before)


class TestRecreateAckDialog(ServiceBase):
    def test_ack_requires_second_explicit_confirmation_and_keeps_scope(self):
        self.give(B, Plan.ULTRA)
        ctx = self.svc.perms.authorize(B, Feature.RECREATE_ITEMS)
        mode, _ = ctx.scope.recreate_begin("old-card", '{"expected":{}}')
        self.assertEqual(mode, "new")

        start = asyncio.run(self.svc.dialog_start(B, "recreate_ack"))
        self.assertIn("копии (черновика) не должно быть", start.text)
        review = asyncio.run(self.svc.dialog_input(B, "old-card"))
        self.assertIn("Вы проверили на Playerok", review.text)
        self.assertEqual(review.menu[0][1], "m:recreate:ack_confirm:")
        self.assertEqual(ctx.scope.recreate_get("old-card")["status"], "started")

        result = asyncio.run(self.svc.recreate_ack_dialog_confirm(B))
        self.assertIn("Операция закрыта", result.text)
        saved = ctx.scope.recreate_get("old-card")
        self.assertEqual(saved["status"], "failed")
        self.assertIsNone(saved["new_item_id"])


if __name__ == "__main__":
    unittest.main()
