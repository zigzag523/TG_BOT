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
        self.assertIn("скрыл данные", result["message"])
        self.assertNotIn("SECRET_DO_NOT_RETURN", result["message"])
        self.assertNotIn(B, self.svc._recreate_old_pending)
        client.get_recreate_snapshot.assert_awaited_once_with("old")

    def test_confirm_is_single_shot_and_log_never_raises(self):
        self.give(B, Plan.ULTRA)
        self.svc._recreate_old_pending[B] = {"user_id": 0, "connection_id": 0, "items": [], "expires_at": time.monotonic() + 60}

        async def twice():
            return await asyncio.gather(self.svc.recreate_old_confirm(B), self.svc.recreate_old_confirm(B))
        first, second = self.run_(twice())
        self.assertEqual(sum("Предпросмотр не найден" in r.text for r in (first, second)), 1)   # второй тап не получил pending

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
    def test_not_sent_skips_item_and_allows_retry(self):
        import asyncio as aio
        from core.connections import ClientNotSent
        from modules.recreate import RecreateService
        self.give(B, Plan.ULTRA)
        scope = self.scope(B)

        class Client:
            async def get_recreate_snapshot(self, item_id):
                return {"status": "APPROVED", "approval_date": "2020-01-01T00:00:00Z", "blockers": [], "id": item_id,
                        "name": "n", "price": 10, "description": "d"}

            async def create_recreated_item(self, snapshot):
                raise ClientNotSent("Не удалось безопасно скачать фото 1.")

        from tests.base import B as _B  # noqa: F401
        ctx = self.svc.perms.authorize(B, Feature.RECREATE_ITEMS)
        state, detail = aio.run(RecreateService()._recreate_old_one(ctx, Client(), "item1"))
        self.assertEqual(state, "skipped")
        self.assertIn("скачать фото", detail)
        self.assertEqual(scope.recreate_get("item1")["status"], "failed")   # recreate_begin разрешит повтор


class TestRecreateMissingOriginal(ServiceBase):
    def test_missing_original_is_handled_after_copy_is_verified(self):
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

        class Client:
            async def get_item(self, item_id):
                if item_id == new_id:
                    return {"id": new_id, "status": "APPROVED"}
                raise ClientItemNotFound("original card no longer exists")

            async def get_recreate_snapshot(self, item_id):
                return {**old_snapshot, "id": item_id}

            async def remove_item(self, item_id, expected_status=None):
                return False

        result, detail = asyncio.run(
            RecreateService(sleep=lambda _seconds: asyncio.sleep(0))._continue_old(
                ctx, Client(), old_id, new_id, "approved", old_snapshot
            )
        )
        self.assertEqual(result, "failed")
        self.assertIn("DELETED", detail)
        saved = ctx.scope.recreate_get(old_id)
        self.assertEqual(saved["status"], "approved")
        self.assertIn("remove_not_verified:DELETED", saved["error"])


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
