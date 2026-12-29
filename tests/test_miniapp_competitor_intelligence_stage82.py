from __future__ import annotations

import asyncio
from types import SimpleNamespace
import unittest

from bot.service import BotService
from core.permissions import AccessDenied, Feature
from database.models import Plan
from modules.pricing import PricingService
from tests.base import A, B, Base


class CompetitorClient:
    def __init__(self):
        self.public_price = 80
        self.own_price = 100
        self.edits = []

    async def get_public_item_summary(self, item_id):
        return {"id": item_id, "name": "Публичный конкурент", "price": self.public_price}

    async def get_item(self, item_id):
        if item_id != "own-item":
            raise ValueError("foreign_item")
        return {"id": item_id, "name": "Мой товар", "price": self.own_price, "status": "ACTIVE"}

    async def edit_item(self, item_id, payload):
        self.edits.append((item_id, payload))
        raise AssertionError("Mini App must enqueue, not edit directly")


class TestMiniAppCompetitorIntelligenceStage82(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.give(B, Plan.ULTRA)
        self.connection_a = self.connect_test_account(A, "competitor-stage82-a")
        self.connection_b = self.connect_test_account(B, "competitor-stage82-b")
        self.client = CompetitorClient()
        service = object.__new__(BotService)
        service.perms = self.perms
        service.repo = self.repo
        service._ctx = self.perms.authorize_basic
        service._active_conn = BotService._active_conn
        service.pricing = PricingService(self.repo, sleep=lambda _seconds: asyncio.sleep(0))

        async def get_client(ctx, connection_id):
            self.assertEqual(ctx.scope.connection_id, connection_id)
            return self.client

        service.connections = SimpleNamespace(get_client=get_client)
        self.service = service
        uid = self.repo.find_user_by_telegram_id(A).id
        self.scope = self.repo.scope(uid, self.connection_a)
        self.watch_id = self.scope.competitor_watch_add("aaaaaaaaaaaa-competitor", "Конкурент", 90, 5)
        self.scope.competitor_price_rule_save(self.watch_id, "own-item", "undercut", 2, 70, None)

    def test_single_link_preview_by_url_and_id_never_edits_or_replaces_rule(self):
        from unittest.mock import AsyncMock

        self.service._local_previews = {}
        rival = "12345678-1234-1234-1234-123456789abc"
        data = {"id": rival, "price": 80, "name": "Другой", "status": "APPROVED"}
        self.client.get_public_item_summary = AsyncMock(return_value=data)
        preview = self.service.miniapp_link_preview
        confirm = self.service.miniapp_link_confirm
        for value in ("https://playerok.com.evil/products/aaaaaaaaaaaa-x", "https://user@playerok.com/products/aaaaaaaaaaaa-x",
                      "https://playerok.com/users/aaaaaaaaaaaa-x", "https://playerok.com/products/aaaaaaaaaaaa-x/extra",
                      "https://playerok.com/products/aaaaaaaaaaaa-%2F", "wrong", "file:///products/aaaaaaaaaaaa-x"):
            with self.assertRaises(ValueError):
                asyncio.run(preview(A, "own-item", value))
        self.client.get_public_item_summary.assert_not_awaited()
        with self.assertRaises(ValueError):
            asyncio.run(preview(A, "foreign", rival))
        pair = asyncio.run(preview(A, "own-item", "https://playerok.com/products/aaaaaaaaaaaa-x"))
        self.assertEqual(pair["competitor"]["id"], rival)
        self.assertEqual(len(self.scope.competitor_watches()), 1)
        with self.assertRaises(ValueError):
            asyncio.run(confirm(B, pair["confirmation_token"]))
        saved = asyncio.run(confirm(A, pair["confirmation_token"]))
        rule = self.scope.competitor_price_rule_get(saved["watch_id"])
        self.assertEqual(rule["own_item_id"], "own-item")
        self.assertFalse(rule["auto_apply"])
        with self.assertRaises(ValueError):
            asyncio.run(confirm(A, pair["confirmation_token"]))
        pair = asyncio.run(preview(A, "own-item", rival))
        with self.assertRaisesRegex(ValueError, "duplicate_link"):
            asyncio.run(confirm(A, pair["confirmation_token"]))
        self.assertEqual(rule, self.scope.competitor_price_rule_get(saved["watch_id"]))
        data["quantity"] = {}
        with self.assertRaises(ValueError):
            asyncio.run(preview(A, "own-item", rival))
        self.assertFalse(self.client.edits)

    def test_cost_preview_atomic_and_scoped_with_zero_and_missing(self):
        from unittest.mock import AsyncMock

        self.service._local_previews = {}
        single = self.service.miniapp_item_cost_set
        preview = self.service.miniapp_cost_preview
        confirm = self.service.miniapp_cost_confirm
        asyncio.run(single(A, "own-item", "0"))
        self.assertEqual(self.scope.catalog_item_cost_defaults(), {"own-item": 0})
        rows = [{"id": "own-item", "cost_price": "3,45"}, {"id": "second", "cost_price": "0"}]
        with self.assertRaises(ValueError):
            asyncio.run(preview(A, rows))
        for bad in ("1.001", "1e3", "-1", "", None, True, "NaN"):
            with self.assertRaises(ValueError):
                asyncio.run(preview(A, [{"id": "own-item", "cost_price": bad}]))
        with self.assertRaises(ValueError):
            asyncio.run(preview(A, rows[:1] * 2))
        self.client.get_item = AsyncMock(side_effect=lambda key: {"id": key, "name": "Same"})
        batch = asyncio.run(preview(A, rows))
        self.assertEqual([r["old_cost"] for r in batch["items"]], [0, None])
        with self.assertRaises(ValueError):
            asyncio.run(confirm(B, batch["confirmation_token"]))
        asyncio.run(single(A, "second", "8"))
        with self.assertRaisesRegex(ValueError, "stale_cost"):
            asyncio.run(confirm(A, batch["confirmation_token"]))
        self.assertEqual(self.scope.catalog_item_cost_defaults(), {"own-item": 0, "second": 8})
        batch = asyncio.run(preview(A, rows))
        asyncio.run(confirm(A, batch["confirmation_token"]))
        self.assertEqual(self.scope.catalog_item_cost_defaults(), {"own-item": 3.45, "second": 0})
        self.assertEqual(self.scope.bind(self.connection_b).catalog_item_cost_defaults(), {})
        asyncio.run(single(A, "second", None))
        self.assertIsNone(self.scope.catalog_item_cost("second"))
        self.assertFalse(self.client.edits)

    def test_quantity_invalidates_cached_competitor_or_own_price(self):
        from unittest.mock import AsyncMock, patch

        for method in ("get_public_item_summary", "get_item"):
            result = {"quantity": {}, "price": 80, "status": "ACTIVE"}
            with patch.object(self.client, method, AsyncMock(return_value=result)):
                row = asyncio.run(self.service.miniapp_competitor_recommendations(A))["items"][0]
                self.assertEqual(row["status"], "unavailable")
                self.assertIn("Playerok", row["message"])
                with self.assertRaisesRegex(ValueError, "Playerok"):
                    asyncio.run(self.service.miniapp_competitor_apply(A, self.watch_id))
        self.assertEqual(self.client.edits, [])
        self.assertEqual(self.scope.price_list(10), [])

    def test_recommendation_uses_fresh_own_price_and_cached_competitor_price(self):
        result = asyncio.run(self.service.miniapp_competitor_recommendations(A))
        item = result["items"][0]
        self.assertEqual(item["status"], "ready")
        self.assertEqual((item["current_price"], item["competitor_price"], item["suggested_price"]), (100, 90, 88))
        self.assertEqual(self.client.edits, [])

    def test_apply_refreshes_competitor_and_only_adds_to_checked_price_queue(self):
        self.client.public_price = 80
        result = asyncio.run(self.service.miniapp_competitor_apply(A, self.watch_id))
        self.assertTrue(result["queued"])
        self.assertEqual(result["suggested_price"], 78)
        self.assertEqual(self.client.edits, [])
        with self.db.tx(write=False) as conn:
            row = conn.execute(
                "SELECT old_price,new_price,status,reason FROM price_changes WHERE user_id=? AND connection_id=?",
                (self.repo.find_user_by_telegram_id(A).id, self.connection_a),
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual((row["old_price"], row["new_price"], row["status"]), (100, 78, "queued"))
        self.assertEqual(row["reason"], "competitor_recommendation")

    def test_fractional_prices_are_not_silently_truncated(self):
        self.client.own_price = 100.5
        result = asyncio.run(self.service.miniapp_competitor_recommendations(A))
        self.assertEqual(result["items"][0]["status"], "unavailable")
        self.assertEqual(self.client.edits, [])

    def test_watch_from_another_user_or_connection_cannot_be_applied(self):
        with self.assertRaises(ValueError):
            asyncio.run(self.service.miniapp_competitor_apply(B, self.watch_id))
        other_connection = self.connect_test_account(A, "competitor-stage82-other")
        other_ctx = self.perms.authorize(A, Feature.COMPETITOR_PRICES).for_connection(other_connection)
        self.assertEqual(other_ctx.scope.competitor_watches(20), [])
        self.assertIsNone(other_ctx.scope.competitor_price_rule_get(self.watch_id))

    def test_invalid_target_price_is_rejected_before_queue(self):
        self.client.public_price = 80.5
        with self.assertRaises(ValueError):
            asyncio.run(self.service.miniapp_competitor_apply(A, self.watch_id))
        with self.db.tx(write=False) as conn:
            count = conn.execute("SELECT COUNT(*) AS n FROM price_changes WHERE user_id=?", (self.scope.user_id,)).fetchone()["n"]
        self.assertEqual(count, 0)

    def test_auto_reprice_rule_requires_opt_in_and_is_saved_scoped(self):
        result = asyncio.run(self.service.miniapp_competitor_save_rule(A, self.watch_id, {
            "own_item_id": "own-item", "strategy": "undercut", "adjustment": 1,
            "min_price": 60, "target_profit": None, "auto_apply": True, "max_drop_percent": 7,
        }))
        self.assertTrue(result["saved"])
        rule = self.scope.competitor_price_rule_get(self.watch_id)
        self.assertEqual((rule["auto_apply"], rule["max_drop_percent"]), (1, 7))
        watch = next(item for item in self.scope.competitor_watches() if item["id"] == self.watch_id)
        self.assertEqual(watch["last_auto_price"], 90.0)
        self.assertIn("Автоснижение включено", result["message"])
        self.assertEqual(self.scope_a_isolation(), [])

    def scope_a_isolation(self):
        uid_b = self.repo.find_user_by_telegram_id(B).id
        return self.repo.scope(uid_b, self.connection_a).competitor_price_rules()

    def _insert_applied_auto_drop(self, *, updated_at="2026-12-01T11:30:00Z"):
        now = self.repo.now_iso()
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO price_changes(user_id,connection_id,item_id,old_price,new_price,reason,status,"
                "attempts,next_attempt_at,error,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (self.scope.user_id, self.connection_a, "own-item", 100, 95,
                 "competitor_auto_reprice", "applied", 1, now, "", updated_at, updated_at),
            )

    def test_first_automatic_reprice_obeys_daily_cap(self):
        self.scope.competitor_price_rule_save(
            self.watch_id, "own-item", "undercut", 1, 50, None, True, 25, 5, 15)
        context = self.perms.authorize(A, Feature.COMPETITOR_PRICES).for_connection(self.connection_a)
        result = asyncio.run(self.service._auto_reprice_competitor(
            context, self.client, {"id": self.watch_id}, competitor_price=50, baseline_price=90))
        self.assertEqual(result["status"], "queued")
        self.assertEqual((result["old_price"], result["new_price"]), (100, 95))

    def test_automatic_reprice_respects_daily_drop_ceiling(self):
        self.scope.competitor_price_rule_save(
            self.watch_id, "own-item", "undercut", 1, 50, None, True, 10, 5, 15)
        self._insert_applied_auto_drop(updated_at="2026-12-01T11:40:00Z")
        context = self.perms.authorize(A, Feature.COMPETITOR_PRICES).for_connection(self.connection_a)
        result = asyncio.run(self.service._auto_reprice_competitor(
            context, self.client, {"id": self.watch_id}, competitor_price=70, baseline_price=90))
        self.assertEqual(result["status"], "queued")
        self.assertEqual((result["old_price"], result["new_price"]), (100, 95))

    def test_automatic_reprice_respects_cooldown(self):
        self.scope.competitor_price_rule_save(
            self.watch_id, "own-item", "undercut", 1, 50, None, True, 10, 15, 60)
        self._insert_applied_auto_drop(updated_at="2026-12-01T11:45:00Z")
        context = self.perms.authorize(A, Feature.COMPETITOR_PRICES).for_connection(self.connection_a)
        result = asyncio.run(self.service._auto_reprice_competitor(
            context, self.client, {"id": self.watch_id}, competitor_price=70, baseline_price=90))
        self.assertEqual(result["status"], "skipped_cooldown")

    def test_automatic_price_drop_uses_cap_and_queue_not_direct_write(self):
        self.scope.competitor_price_rule_save(
            self.watch_id, "own-item", "undercut", 1, 60, None, True, 10)
        result = asyncio.run(self.service._auto_reprice_competitor(
            self.perms.authorize(A, Feature.COMPETITOR_PRICES).for_connection(self.connection_a),
            self.client, {"id": self.watch_id}, competitor_price=70, baseline_price=90))
        self.assertEqual(result["status"], "queued", msg=str(result))
        self.assertEqual((result["old_price"], result["new_price"]), (100, 90))
        self.assertEqual(self.client.edits, [])
        with self.db.tx(write=False) as conn:
            row = conn.execute(
                "SELECT old_price,new_price,status,reason FROM price_changes WHERE user_id=? AND connection_id=?",
                (self.scope.user_id, self.connection_a),
            ).fetchone()
        self.assertEqual((row["old_price"], row["new_price"], row["status"], row["reason"]),
                         (100, 90, "queued", "competitor_auto_reprice"))

    def test_automatic_reprice_skips_recent_sale_and_competitor_price_increase(self):
        self.scope.competitor_price_rule_save(
            self.watch_id, "own-item", "undercut", 1, 60, None, True, 10)
        self.scope.record_deal("fresh-sale", "PAID", "Мой товар", 100,
                               item_id="own-item", buyer_id="buyer-1", paid_at="2026-12-01T11:30:00Z")
        context = self.perms.authorize(A, Feature.COMPETITOR_PRICES).for_connection(self.connection_a)
        result = asyncio.run(self.service._auto_reprice_competitor(
            context, self.client, {"id": self.watch_id}, competitor_price=70, baseline_price=90))
        self.assertEqual(result["status"], "skipped_recent_sale")
        result = asyncio.run(self.service._auto_reprice_competitor(
            context, self.client, {"id": self.watch_id}, competitor_price=95, baseline_price=90))
        self.assertIsNone(result)


if __name__ == "__main__":
    unittest.main()
