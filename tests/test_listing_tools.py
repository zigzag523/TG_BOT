from __future__ import annotations

import unittest

from tests.base import A, B, Base


class ListingRepositoryScopeTests(Base):
    def test_listing_drafts_and_competitor_watches_are_user_scoped(self):
        a, b = self.scope(A), self.scope(B)
        draft_id = a.listing_draft_create(11, "source-A", "secret-A")
        self.assertIsNone(b.listing_draft_get(draft_id))
        self.assertTrue(a.listing_draft_update(draft_id, source_item_id="source-A-updated"))
        self.assertEqual(a.listing_draft_get(draft_id)["source_item_id"], "source-A-updated")
        self.assertFalse(b.listing_draft_update(draft_id, status="created"))

        watch_id = a.competitor_watch_add("competitor-1", "Конкурент", 100, 5)
        self.assertIsNotNone(watch_id)
        self.assertIsNone(a.competitor_watch_add("competitor-1", "Дубль", 100, 5))
        self.assertEqual(b.competitor_watches(), [])
        self.assertFalse(b.competitor_watch_remove(watch_id))
        self.assertTrue(a.competitor_watch_remove(watch_id))

    def test_concurrent_draft_editor_cannot_overwrite_newer_secret_ref(self):
        import asyncio
        import json
        from pathlib import Path
        from types import SimpleNamespace
        from cryptography.fernet import Fernet
        from bot.service import BotService
        from core.secret_store import EncryptedFileSecretStore

        scope = self.scope(A)
        secrets = EncryptedFileSecretStore(Path(self.tmp.name) / "draft-secrets", Fernet.generate_key())
        original_ref = secrets.put(scope.user_id, json.dumps({"name": "original"}))
        draft_id = scope.listing_draft_create(11, "", original_ref)
        stale = scope.listing_draft_get(draft_id)
        service = object.__new__(BotService)
        service.connections = SimpleNamespace(secrets=secrets)
        ctx = SimpleNamespace(user_id=scope.user_id, scope=scope)

        async def scenario():
            await service._listing_save_payload(ctx, stale, {"name": "newer edit"})
            with self.assertRaisesRegex(RuntimeError, "изменён"):
                await service._listing_save_payload(ctx, stale, {"name": "stale edit"})
        asyncio.run(scenario())
        saved = scope.listing_draft_get(draft_id)
        self.assertEqual(json.loads(secrets.get(saved["secret_ref"], scope.user_id))["name"], "newer edit")

    def test_catalog_cost_key_is_variant_specific(self):
        from bot.service import BotService
        base = ("game-1", "category-1", "obtaining-1")
        eu = [{"id": "region-eu", "field": "region", "value": "eu"}]
        us = [{"id": "region-us", "field": "region", "value": "us"}]
        self.assertNotEqual(BotService._catalog_cost_key(*base, eu), BotService._catalog_cost_key(*base, us))
        self.assertEqual(BotService._catalog_cost_key(*base, eu), BotService._catalog_cost_key(*base, list(reversed(eu))))

    def test_duplicate_fingerprint_does_not_include_secret_field_values(self):
        from modules.listing import listing_fingerprint
        first = {"game_category_id": "cat", "obtaining_type_id": "obt", "name": "Товар", "price": 100,
                 "data_fields": [{"id": "f1", "label": "Логин", "type": "ITEM_DATA", "input_type": "INPUT", "value": "alice"}]}
        second = {**first, "data_fields": [{**first["data_fields"][0], "value": "different-password"}]}
        self.assertEqual(listing_fingerprint(first), listing_fingerprint(second))

    def test_metric_snapshots_are_scoped_and_sorted_by_time(self):
        a, b = self.scope(A), self.scope(B)
        self.assertEqual(a.save_item_metric_snapshots([{
            "id": "item-a", "name": "Карточка", "price": 100, "status": "APPROVED",
            "views_counter": 10, "deals_counter": 2,
        }]), 1)
        self.assertEqual(b.item_metric_history(), [])
        history = a.item_metric_history()
        self.assertEqual(history[0]["item_id"], "item-a")
        self.assertEqual(history[0]["views"], 10)
        self.assertEqual(history[0]["deals"], 2)

    def test_item_success_counts_are_scoped_to_account_and_card(self):
        a, b = self.scope(A), self.scope(B)
        a.record_deal("sale-1", "CONFIRMED", "Товар A", 100, item_id="item-a")
        a.record_deal("sale-2", "CONFIRMED", "Товар A", 100, item_id="item-a")
        a.record_deal("refund-1", "ROLLED_BACK", "Товар B", 100, item_id="item-b")
        b.record_deal("foreign-sale", "CONFIRMED", "Чужой товар", 100, item_id="item-x")
        self.assertEqual(a.item_success_counts(), {"item-a": 2})
        self.assertEqual(b.item_success_counts(), {"item-x": 1})

    def test_metric_summary_uses_latest_snapshot_per_item_and_is_scoped(self):
        a, b = self.scope(A), self.scope(B)
        a.save_item_metric_snapshots([
            {"id": "item-a", "name": "Карточка A", "status": "APPROVED", "views_counter": 10, "deals_counter": 1},
            {"id": "item-b", "name": "Карточка B", "status": "EXPIRED", "views_counter": 40, "deals_counter": 0},
        ])
        a.save_item_metric_snapshots([
            {"id": "item-a", "name": "Карточка A", "status": "APPROVED", "views_counter": 20, "deals_counter": 3},
        ])
        b.save_item_metric_snapshots([
            {"id": "item-x", "name": "Чужая карточка", "status": "APPROVED", "views_counter": 999, "deals_counter": 9},
        ])
        summary = a.item_metric_summary()
        # Свежесть кэша видна в ответе: время последней контрольной точки (P2-05).
        self.assertIsInstance(summary.pop("collected_at"), str)
        self.assertEqual(summary, {
            "items_count": 2, "views_known_count": 2, "deals_known_count": 2,
            "views_sum": 60, "deals_sum": 3, "high_views_no_deals_count": 1, "expired_count": 1,
        })
        self.assertEqual(b.item_metric_summary()["items_count"], 1)


if __name__ == "__main__":
    unittest.main()
