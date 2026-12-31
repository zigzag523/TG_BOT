from __future__ import annotations

import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from bot.service import BotService, Reply
from core.permissions import Feature, AccessDenied


class _Pricing:
    def __init__(self):
        self.calls = []

    async def enqueue(self, ctx, client, item_id, price, reason="manual"):
        self.calls.append((ctx, client, item_id, price, reason))
        return 51


class _Automation:
    def __init__(self):
        self.calls = []

    async def set_enabled(self, ctx, task_id, enabled):
        self.calls.append(("toggle", task_id, enabled))
        return True

    async def delete(self, ctx, task_id):
        self.calls.append(("delete", task_id))
        return True

    async def list_tasks(self, ctx):
        return self.tasks


class TestMiniAppWriteService(unittest.IsolatedAsyncioTestCase):
    async def test_price_write_uses_server_authorized_edit_feature_and_queue(self):
        service = object.__new__(BotService)
        ctx, client = object(), object()
        calls = []

        async def api(telegram_id, feature):
            calls.append((telegram_id, feature))
            return ctx, 5, client

        service._api = api
        service.pricing = _Pricing()
        result = await service.miniapp_set_price(777, "item-123", 350)

        self.assertEqual(calls, [(777, Feature.EDIT_ITEMS)])
        self.assertEqual(service.pricing.calls[0], (ctx, client, "item-123", 350, "manual"))
        self.assertEqual(result["change_id"], 51)
        self.assertEqual(result["status"], "queued")

    async def test_item_testimonial_stats_use_authorized_local_history(self):
        service = object.__new__(BotService)
        scope = SimpleNamespace(item_review_summary=lambda item_id: {
            "available": False, "reviews_count": None, "rating": None})
        service.perms = SimpleNamespace(authorize=lambda *_: SimpleNamespace(scope=scope))
        result = await service.miniapp_item_testimonial_stats(777, "item-1")
        self.assertIsNone(result["reviews_count"])
        self.assertFalse(result["available"])

    async def test_reviews_ignore_malformed_ratings_without_breaking_the_page(self):
        service = object.__new__(BotService)
        ctx = SimpleNamespace(scope=SimpleNamespace(get_settings=lambda: {}, update_settings=lambda *_: None))
        class Client:
            async def list_my_reviews(self, cursor=None, first=20):
                return {"items": [{"id": "1", "rating": "5"}, {"id": "2", "rating": "not-a-number"},
                                  {"id": "3", "rating": "NaN"}, {"id": "4", "rating": 3}],
                        "has_next": False, "total": 4}
        async def api(_telegram_id, _feature): return ctx, 8, Client()
        service._api = api
        result = await service.miniapp_seller_reviews(777)
        self.assertEqual(result["average_rating_page"], 4.0)
        self.assertEqual(result["rating_count_page"], 2)
        self.assertEqual(result["invalid_rating_count"], 2)
        self.assertIsNone(result["items"][1]["rating"])

    async def test_reviews_return_last_successful_snapshot_on_upstream_failure(self):
        from core.connections import ClientTransientError
        cached = {"items": [{"id": "review-old", "rating": 5}], "total": 1}
        ctx = SimpleNamespace(scope=SimpleNamespace(get_settings=lambda: {"seller_reviews_cache": cached}))
        class Client:
            async def list_my_reviews(self, cursor=None, first=20):
                raise ClientTransientError("upstream 502")
        async def api(_telegram_id, _feature): return ctx, 8, Client()
        service = object.__new__(BotService); service._api = api
        result = await service.miniapp_seller_reviews(777)
        self.assertTrue(result["stale"])
        self.assertEqual(result["items"][0]["id"], "review-old")

    async def test_cached_reviews_have_a_real_local_next_cursor(self):
        service = object.__new__(BotService)
        reviews = [{"id": f"r-{i}", "rating": 5, "text": "ok"} for i in range(30)]
        scope = SimpleNamespace(
            list_seller_reviews=lambda limit, offset: reviews[offset:offset + limit],
            seller_review_count=lambda: len(reviews),
            seller_review_sync_status=lambda: {"synced_at": "2026-12-12T00:00:00Z"},
        )
        ctx = SimpleNamespace(scope=scope)
        class Client:
            async def list_my_reviews(self, **kwargs):
                raise AssertionError("local cursor must not call upstream API")
        async def api(_telegram_id, _feature): return ctx, 8, Client()
        service._api = api
        second = await service.miniapp_seller_reviews(777, "local-cache:24")
        self.assertEqual(len(second["items"]), 6)
        self.assertFalse(second["has_next"])
        self.assertIsNone(second["end_cursor"])
        self.assertTrue(second["stale"])

    async def test_reviews_use_complete_local_history_when_upstream_stops_after_first_page(self):
        service = object.__new__(BotService)
        saved = [{"id": f"local-{i}", "rating": 5, "text": "saved"} for i in range(80)]
        scope = SimpleNamespace(
            list_seller_reviews=lambda limit, offset: saved[offset:offset + limit],
            seller_review_count=lambda: len(saved),
            seller_review_sync_status=lambda: {"synced_at": "2026-12-12T00:00:00Z", "partial": False},
            get_settings=lambda: {},
        )
        ctx = SimpleNamespace(scope=scope)
        class Client:
            async def list_my_reviews(self, cursor=None, first=24):
                return {"items": [{"id": f"api-{i}", "rating": 5} for i in range(24)],
                        "has_next": False, "end_cursor": None, "total": 80}
        async def api(_telegram_id, _feature): return ctx, 8, Client()
        service._api = api
        result = await service.miniapp_seller_reviews(777)
        self.assertEqual(result["items"][0]["id"], "local-0")
        self.assertEqual(result["total"], 80)
        self.assertTrue(result["has_next"])
        self.assertEqual(result["end_cursor"], "local-cache:24")
        self.assertTrue(result["stale"])

    async def test_reviews_follow_cursor_when_playerok_has_next_flag_is_false_but_total_is_larger(self):
        service = object.__new__(BotService)
        saved = {}
        settings = {}
        pages = {
            None: (0, 24, "cursor-1"),
            "cursor-1": (24, 24, "cursor-2"),
            "cursor-2": (48, 24, "cursor-3"),
            "cursor-3": (72, 8, None),
        }

        def upsert(rows):
            for row in rows:
                saved[row["id"]] = dict(row)
            return len(rows)

        scope = SimpleNamespace(
            upsert_seller_reviews=upsert,
            seller_review_count=lambda: len(saved),
            list_seller_reviews=lambda limit, offset: list(saved.values())[offset:offset + limit],
            seller_review_sync_status=lambda: None,
            get_settings=lambda: dict(settings),
            update_settings=lambda values: settings.update(values),
        )
        ctx = SimpleNamespace(scope=scope)
        calls = []

        class Client:
            async def list_my_reviews(self, cursor=None, first=24):
                calls.append(cursor)
                start, count, next_cursor = pages[cursor]
                return {
                    "items": [{"id": f"review-{i}", "rating": 5, "text": "review"}
                              for i in range(start, start + count)],
                    "has_next": False,  # Playerok reports this incorrectly on intermediate pages.
                    "end_cursor": next_cursor,
                    "total": 80,
                }

        async def api(_telegram_id, _feature):
            return ctx, 8, Client()

        service._api = api
        first = await service.miniapp_seller_reviews(777)
        self.assertTrue(first["has_next"])
        self.assertEqual(first["end_cursor"], "cursor-1")
        self.assertNotIn("seller_review_sync_at", settings)

        second = await service.miniapp_seller_reviews(777, first["end_cursor"])
        self.assertTrue(second["has_next"])
        third = await service.miniapp_seller_reviews(777, second["end_cursor"])
        self.assertTrue(third["has_next"])
        fourth = await service.miniapp_seller_reviews(777, third["end_cursor"])
        self.assertFalse(fourth["has_next"])
        self.assertEqual(fourth["total"], 80)
        self.assertEqual(len(saved), 80)
        self.assertEqual(calls, [None, "cursor-1", "cursor-2", "cursor-3"])
        self.assertIs(settings.get("seller_review_sync_partial"), False)

    async def test_reviews_follow_full_page_cursor_when_total_count_is_missing(self):
        service = object.__new__(BotService)
        saved = {}
        settings = {}
        calls = []

        def upsert(rows):
            for row in rows:
                saved[row["id"]] = dict(row)
            return len(rows)

        scope = SimpleNamespace(
            upsert_seller_reviews=upsert,
            seller_review_count=lambda: len(saved),
            list_seller_reviews=lambda limit, offset: list(saved.values())[offset:offset + limit],
            seller_review_sync_status=lambda: None,
            get_settings=lambda: dict(settings),
            update_settings=lambda values: settings.update(values),
        )
        ctx = SimpleNamespace(scope=scope)

        class Client:
            async def list_my_reviews(self, cursor=None, first=24):
                calls.append(cursor)
                if cursor is None:
                    return {
                        "items": [{"id": f"review-{i}", "rating": 5} for i in range(24)],
                        "has_next": False, "end_cursor": "cursor-1",
                    }
                return {
                    "items": [{"id": f"review-{i}", "rating": 4} for i in range(24, 27)],
                    "has_next": False, "end_cursor": None,
                }

        async def api(_telegram_id, _feature):
            return ctx, 8, Client()

        service._api = api
        first = await service.miniapp_seller_reviews(777)
        self.assertTrue(first["has_next"])
        self.assertEqual(first["end_cursor"], "cursor-1")
        second = await service.miniapp_seller_reviews(777, first["end_cursor"])
        self.assertFalse(second["has_next"])
        self.assertEqual(len(saved), 27)
        self.assertEqual(calls, [None, "cursor-1"])
        self.assertIs(settings.get("seller_review_sync_partial"), False)

    async def test_competitor_own_item_search_uses_active_account_cache_or_bounded_api(self):
        from core.permissions import Feature
        service = object.__new__(BotService)
        calls = []
        scope = SimpleNamespace(items_cache_search=lambda query, limit: [])
        ctx = SimpleNamespace(scope=scope)
        class Client:
            async def list_my_items(self, status=None, cursor=None, first=24):
                calls.append((status, cursor, first))
                return {"items": [{"id": "own-1", "name": "Golden account", "price": 100, "status": "APPROVED"}],
                        "has_next": False, "end_cursor": None}
        async def api(telegram_id, feature):
            self.assertEqual(feature, Feature.COMPETITOR_PRICES)
            return ctx, 12, Client()
        service._api = api
        result = await service.miniapp_competitor_own_items(777, "GOLDEN")
        self.assertEqual(result["items"][0]["id"], "own-1")
        self.assertEqual(result["source"], "playerok")
        self.assertEqual(calls, [(None, None, 24)])

    async def test_competitor_search_follows_total_count_and_caches_late_page_match(self):
        service = object.__new__(BotService)
        saved = {}
        settings = {}
        pages = {
            None: (0, 24, "c1"),
            "c1": (24, 24, "c2"),
            "c2": (48, 24, "c3"),
            "c3": (72, 8, None),
        }
        calls = []

        def upsert(rows):
            for row in rows:
                saved[str(row["id"])] = dict(row)

        scope = SimpleNamespace(
            items_cache_search=lambda query, limit: [],
            items_cache_upsert=upsert,
            items_cache_clock=lambda: "2026-12-13T10:00:00Z",
            items_cache_prune=lambda status, before: 0,
            update_settings=lambda values: settings.update(values),
        )
        ctx = SimpleNamespace(scope=scope)

        class Client:
            async def list_my_items(self, status=None, cursor=None, first=24):
                calls.append(cursor)
                start, count, next_cursor = pages[cursor]
                rows = [{"id": f"own-{i}", "name": f"Product {i}", "price": 10 + i,
                         "status": "APPROVED"} for i in range(start, start + count)]
                if start == 72:
                    rows[-1]["name"] = "Golden account late page"
                return {"items": rows, "has_next": False, "end_cursor": next_cursor, "total": 80}

        async def api(_telegram_id, feature):
            self.assertEqual(feature, Feature.COMPETITOR_PRICES)
            return ctx, 8, Client()

        service._api = api
        result = await service.miniapp_competitor_own_items(777, "GOLDEN")
        self.assertEqual(calls, [None, "c1", "c2", "c3"])
        self.assertEqual(result["items"][0]["id"], "own-79")
        self.assertEqual(result["count"], 1)
        self.assertEqual(len(saved), 80)
        self.assertEqual(settings["own_items_catalog_synced_at"], "2026-12-13T10:00:00Z")

    async def test_competitor_search_follows_full_page_cursor_without_total_count(self):
        from core.permissions import Feature
        service = object.__new__(BotService)
        saved = {}
        settings = {}
        calls = []

        def upsert(rows):
            for row in rows:
                saved[str(row["id"])] = dict(row)

        scope = SimpleNamespace(
            items_cache_search=lambda query, limit: [],
            items_cache_upsert=upsert,
            items_cache_clock=lambda: "2026-12-13T10:00:00Z",
            items_cache_prune=lambda status, before: 0,
            get_settings=lambda: dict(settings),
            update_settings=lambda values: settings.update(values),
        )
        ctx = SimpleNamespace(scope=scope)

        class Client:
            async def list_my_items(self, status=None, cursor=None, first=24):
                calls.append(cursor)
                if cursor is None:
                    rows = [{"id": f"own-{i}", "name": f"Product {i}", "status": "APPROVED"}
                            for i in range(24)]
                    return {"items": rows, "has_next": False, "end_cursor": "c1"}
                rows = [{"id": f"own-{i}", "name": f"Product {i}", "status": "APPROVED"}
                        for i in range(24, 27)]
                rows[-1]["name"] = "Golden late listing"
                return {"items": rows, "has_next": False, "end_cursor": None}

        async def api(_telegram_id, feature):
            self.assertEqual(feature, Feature.COMPETITOR_PRICES)
            return ctx, 8, Client()

        service._api = api
        result = await service.miniapp_competitor_own_items(777, "GOLDEN")
        self.assertEqual(calls, [None, "c1"])
        self.assertEqual(result["items"][0]["id"], "own-26")
        self.assertEqual(len(saved), 27)
        self.assertIn("own_items_catalog_synced_at", settings)

    async def test_competitor_search_uses_only_fresh_complete_account_cache(self):
        service = object.__new__(BotService)
        cached = [{"id": "own-1", "name": "Golden account", "price": 100, "status": "APPROVED"}]
        scope = SimpleNamespace(
            items_cache_search=lambda query, limit: cached,
            get_settings=lambda: {"own_items_catalog_synced_at": datetime.now(timezone.utc).isoformat()},
        )
        ctx = SimpleNamespace(scope=scope)

        class Client:
            async def list_my_items(self, **_kwargs):
                raise AssertionError("fresh full catalog cache must avoid API reads")

        async def api(_telegram_id, _feature):
            return ctx, 8, Client()

        service._api = api
        result = await service.miniapp_competitor_own_items(777, "GOLDEN")
        self.assertEqual(result["source"], "cache")
        self.assertFalse(result["stale"])
        self.assertEqual(result["items"][0]["id"], "own-1")

    async def test_wallet_transactions_ignore_non_finite_amounts(self):
        service = object.__new__(BotService)
        ctx = SimpleNamespace(team_role=None, scope=SimpleNamespace(get_settings=lambda: {}, update_settings=lambda *_: None))
        class Client:
            async def list_transactions(self, cursor=None, first=20):
                return {"items": [{"status": "CONFIRMED", "direction": "IN", "value": "100", "fee": "2"},
                                  {"status": "CONFIRMED", "direction": "OUT", "value": "NaN", "fee": "Infinity"}],
                        "has_next": False, "total": 2}
        async def api(_telegram_id, _feature): return ctx, 8, Client()
        service._api = api
        service._ctx = lambda _telegram_id: None
        service.perms = SimpleNamespace(authorize=lambda _telegram_id, _feature: ctx)
        result = await service.miniapp_seller_transactions(777)
        self.assertEqual(result["page_summary"], {"inflow": "100", "outflow": "0", "fees": "2"})
        self.assertEqual(result["invalid_amount_count"], 2)
        self.assertIsNone(result["items"][1]["value"])

    async def test_wallet_summary_uses_signed_direction_and_requires_a_cursor_for_next_page(self):
        service = object.__new__(BotService)
        settings = {}
        ctx = SimpleNamespace(team_role=None, scope=SimpleNamespace(
            get_settings=lambda: settings, update_settings=lambda values: settings.update(values)))

        class Client:
            async def list_transactions(self, cursor=None, first=24):
                return {
                    "items": [
                        {"id": "in", "status": "CONFIRMED", "direction": "IN", "value": "10", "fee": None},
                        {"id": "in", "status": "CONFIRMED", "direction": "IN", "value": "10", "fee": None},
                        {"id": "failed", "status": "FAILED", "direction": "OUT", "value": "75", "fee": "9"},
                        {"id": "pending", "status": "PENDING", "direction": "IN", "value": "91"},
                        {"id": "out", "status": "CONFIRMED", "direction": "OUT", "value": "-20", "fee": "-1"},
                    ],
                    "has_next": True, "end_cursor": None, "total": 4,
                }

        async def api(_telegram_id, _feature): return ctx, 8, Client()
        service._api = api
        service._ctx = lambda _telegram_id: None
        service.perms = SimpleNamespace(authorize=lambda _telegram_id, _feature: ctx)
        result = await service.miniapp_seller_transactions(777)
        self.assertEqual(result["page_summary"], {"inflow": "10", "outflow": "20", "fees": "1"})
        self.assertEqual(result["invalid_amount_count"], 0)
        self.assertFalse(result["has_next"])
        self.assertTrue(result["incomplete"])
        self.assertEqual(len(result["items"]), 4)

    async def test_wallet_forbidden_does_not_fall_back_to_cached_snapshot(self):
        from core.connections import ClientForbidden
        cached = {"items": [{"id": "tx-old", "value": "100"}], "page_summary": {"inflow": "100"}}
        ctx = SimpleNamespace(team_role=None, scope=SimpleNamespace(
            get_settings=lambda: {"seller_transactions_cache": cached}))

        class Client:
            async def list_transactions(self, cursor=None, first=24):
                raise ClientForbidden("transactions.search returned HTTP 403")

        async def api(_telegram_id, _feature):
            return ctx, 8, Client()

        service = object.__new__(BotService)
        service._api = api
        service._ctx = lambda _telegram_id: None
        service.perms = SimpleNamespace(authorize=lambda _telegram_id, _feature: ctx)
        with self.assertRaises(ClientForbidden):
            await service.miniapp_seller_transactions(777)

    async def test_wallet_returns_last_successful_snapshot_on_upstream_failure(self):
        from core.connections import ClientTransientError
        cached = {"items": [{"id": "tx-old", "value": "100"}], "page_summary": {"inflow": "100"}}
        ctx = SimpleNamespace(team_role=None, scope=SimpleNamespace(get_settings=lambda: {"seller_transactions_cache": cached}))
        class Client:
            async def list_transactions(self, cursor=None, first=20):
                raise ClientTransientError("upstream 502")
        async def api(_telegram_id, _feature): return ctx, 8, Client()
        service = object.__new__(BotService); service._api = api
        service._ctx = lambda _telegram_id: None
        service.perms = SimpleNamespace(authorize=lambda _telegram_id, _feature: ctx)
        result = await service.miniapp_seller_transactions(777)
        self.assertTrue(result["stale"])
        self.assertEqual(result["items"][0]["id"], "tx-old")

    async def test_promotion_purchase_checks_price_balance_and_claims_once(self):
        service = object.__new__(BotService)
        service._miniapp_promotion_pending = {}
        ctx = SimpleNamespace(user_id=31, scope=SimpleNamespace(
            claim_event=lambda event, key: True,
            log=lambda *args: None,
        ))
        calls = []
        class Client:
            async def get_item(self, item_id):
                self.asserted_item = item_id
                return {"id": item_id, "status": "APPROVED", "name": "Test item"}
            async def get_promotion_options(self, item_id):
                return {"options": [{"id": "boost-1", "price": "25", "is_free": False, "name": "Boost"}]}
            async def get_balance(self):
                return {"available": "100"}
            async def purchase_promotion(self, item_id, status_id):
                calls.append((item_id, status_id))
                return {"status": "confirmed", "item_name": "Test item"}
        client = Client()
        async def api(telegram_id, feature):
            self.assertEqual(telegram_id, 777)
            self.assertEqual(feature, Feature.EDIT_ITEMS)
            return ctx, 8, client
        service._api = api
        preview = await service.miniapp_promotion_preview(777, "item-1", "boost-1")
        self.assertEqual(preview["price"], "25")
        self.assertRegex(preview["confirmation_token"], r"^[a-f0-9]{32}$")
        result = await service.miniapp_promotion_purchase(
            777, "item-1", preview["confirmation_token"], "a" * 32)
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(calls, [("item-1", "boost-1")])

    async def test_promotion_purchase_refuses_when_balance_is_insufficient(self):
        service = object.__new__(BotService)
        service._miniapp_promotion_pending = {}
        claimed = []
        ctx = SimpleNamespace(user_id=31, scope=SimpleNamespace(
            claim_event=lambda *args: claimed.append(args) or True,
            log=lambda *args: None,
        ))
        class Client:
            async def get_item(self, item_id): return {"id": item_id, "status": "APPROVED"}
            async def get_promotion_options(self, item_id):
                return {"options": [{"id": "boost-1", "price": "250", "is_free": False}]}
            async def get_balance(self): return {"available": "100"}
            async def purchase_promotion(self, *_args): self.fail("must not purchase")
        async def api(_telegram_id, _feature): return ctx, 8, Client()
        service._api = api
        with self.assertRaisesRegex(ValueError, "Недостаточно"):
            await service.miniapp_promotion_preview(777, "item-1", "boost-1")
        self.assertEqual(claimed, [])

    async def test_promotion_purchase_requires_one_shot_preview_matching_everything(self):
        service = object.__new__(BotService)
        service._miniapp_promotion_pending = {}
        purchases, logs = [], []
        ctx = SimpleNamespace(user_id=31, scope=SimpleNamespace(
            claim_event=lambda *args: True,
            log=lambda *args: logs.append(args),
        ))
        price = ["25"]
        connection = ["8"]
        class Client:
            async def get_item(self, item_id):
                return {"id": item_id, "status": "APPROVED", "name": "Item"}
            async def get_promotion_options(self, item_id):
                return {"options": [{"id": "boost-1", "price": price[0], "is_free": False}]}
            async def get_balance(self):
                return {"available": "1000"}
            async def purchase_promotion(self, item_id, status_id):
                purchases.append((item_id, status_id))
                return {"status": "confirmed"}
        client = Client()
        async def api(_telegram_id, _feature):
            return ctx, connection[0], client
        service._api = api
        preview = await service.miniapp_promotion_preview(777, "item-1", "boost-1")
        token = preview["confirmation_token"]

        # No token / legacy payload cannot trigger a purchase.
        with self.assertRaisesRegex(ValueError, "invalid_promotion_purchase"):
            await service.miniapp_promotion_purchase(777, "item-1", "boost-1", "a" * 32)
        # Another Telegram identity cannot use this token.
        with self.assertRaisesRegex(ValueError, "promotion_preview_missing"):
            await service.miniapp_promotion_purchase(888, "item-1", token, "b" * 32)
        # Price changed after preview -> nothing charged, token consumed.
        price[0] = "40"
        with self.assertRaisesRegex(ValueError, "promotion_price_changed"):
            await service.miniapp_promotion_purchase(777, "item-1", token, "c" * 32)
        self.assertEqual(purchases, [])
        # Same token cannot be replayed and price is fresh again for a new preview.
        price[0] = "25"
        with self.assertRaisesRegex(ValueError, "promotion_preview_missing"):
            await service.miniapp_promotion_purchase(777, "item-1", token, "d" * 32)
        # Wrong object path is rejected.
        preview2 = await service.miniapp_promotion_preview(777, "item-1", "boost-1")
        with self.assertRaisesRegex(ValueError, "promotion_preview_mismatch"):
            await service.miniapp_promotion_purchase(777, "item-2", preview2["confirmation_token"], "e" * 32)
        # Wrong active Playerok account invalidates the preview.
        preview3 = await service.miniapp_promotion_preview(777, "item-1", "boost-1")
        connection[0] = "9"
        with self.assertRaisesRegex(ValueError, "promotion_preview_stale"):
            await service.miniapp_promotion_purchase(777, "item-1", preview3["confirmation_token"], "f" * 32)
        self.assertEqual(purchases, [])

    async def test_bulk_promotion_preview_calculates_common_tariff_for_all_cards(self):
        service = object.__new__(BotService)
        service._miniapp_bulk_promotion_pending = {}
        service.api_pause = 0
        ctx = SimpleNamespace(user_id=31, scope=SimpleNamespace(claim_event=lambda *_: True, log=lambda *_: None))

        class Client:
            async def get_item(self, item_id):
                return {"id": item_id, "name": f"Item {item_id}", "status": "APPROVED"}
            async def get_promotion_options(self, item_id):
                price = "10" if item_id == "one" else "20"
                return {"options": [{"id": "premium", "name": "Premium", "type": "PREMIUM",
                                     "price": price, "is_free": False}]}
            async def get_balance(self):
                return {"available": "100"}

        client = Client()
        async def api(telegram_id, feature):
            self.assertEqual((telegram_id, feature), (777, Feature.EDIT_ITEMS))
            return ctx, 8, client
        service._api = api

        preview = await service.miniapp_bulk_promotion_preview(777, ["one", "two"])
        self.assertTrue(preview["ready"])
        self.assertEqual(preview["count"], 2)
        self.assertEqual(preview["options"][0]["total_price"], "30")
        self.assertEqual([row["price"] for row in preview["options"][0]["items"]], ["10", "20"])
        self.assertEqual(len(service._miniapp_bulk_promotion_pending), 1)

    async def test_bulk_promotion_confirm_revalidates_and_purchases_all_once(self):
        service = object.__new__(BotService)
        service._miniapp_bulk_promotion_pending = {}
        service.api_pause = 0
        events, logs, purchases = [], [], []
        ctx = SimpleNamespace(user_id=31, scope=SimpleNamespace(
            claim_event=lambda event, key: events.append((event, key)) or True,
            log=lambda *args: logs.append(args),
        ))
        class Client:
            async def get_item(self, item_id):
                return {"id": item_id, "name": f"Item {item_id}", "status": "APPROVED"}
            async def get_promotion_options(self, item_id):
                price = "10" if item_id == "one" else "20"
                return {"options": [{"id": "premium", "name": "Premium", "type": "PREMIUM",
                                     "price": price, "is_free": False}]}
            async def get_balance(self): return {"available": "100"}
            async def purchase_promotion(self, item_id, status_id):
                purchases.append((item_id, status_id))
                return {"status": "confirmed"}
        client = Client()
        async def api(_telegram_id, _feature): return ctx, 8, client
        service._api = api
        preview = await service.miniapp_bulk_promotion_preview(777, ["one", "two"])

        result = await service.miniapp_bulk_promotion_confirm(777, preview["confirmation_token"], "premium", "r" * 32)
        self.assertEqual(result["status"], "confirmed")
        self.assertEqual(result["succeeded"], 2)
        self.assertEqual(purchases, [("one", "premium"), ("two", "premium")])
        self.assertEqual(events, [("miniapp_bulk_promotion", "r" * 32)])
        self.assertEqual(len(logs), 2)
        with self.assertRaisesRegex(ValueError, "истёк"):
            await service.miniapp_bulk_promotion_confirm(777, preview["confirmation_token"], "premium", "s" * 32)

    async def test_bulk_promotion_confirm_refuses_changed_price_before_any_purchase(self):
        service = object.__new__(BotService)
        service._miniapp_bulk_promotion_pending = {}
        service.api_pause = 0
        claimed, purchases = [], []
        ctx = SimpleNamespace(user_id=31, scope=SimpleNamespace(
            claim_event=lambda *args: claimed.append(args) or True, log=lambda *_: None,
        ))
        price = {"value": "10"}
        class Client:
            async def get_item(self, item_id): return {"id": item_id, "status": "APPROVED"}
            async def get_promotion_options(self, item_id):
                return {"options": [{"id": "premium", "name": "Premium", "type": "PREMIUM",
                                     "price": price["value"], "is_free": False}]}
            async def get_balance(self): return {"available": "100"}
            async def purchase_promotion(self, *args): purchases.append(args); return {"status": "confirmed"}
        client = Client()
        async def api(_telegram_id, _feature): return ctx, 8, client
        service._api = api
        preview = await service.miniapp_bulk_promotion_preview(777, ["one"])
        price["value"] = "15"
        with self.assertRaisesRegex(ValueError, "Цена продвижения изменилась"):
            await service.miniapp_bulk_promotion_confirm(777, preview["confirmation_token"], "premium", "t" * 32)
        self.assertEqual(claimed, [])
        self.assertEqual(purchases, [])

    async def test_bulk_promotion_confirm_refuses_when_balance_drops_after_preview(self):
        service = object.__new__(BotService)
        service._miniapp_bulk_promotion_pending = {}
        service.api_pause = 0
        claimed, purchases = [], []
        ctx = SimpleNamespace(user_id=31, scope=SimpleNamespace(
            claim_event=lambda *args: claimed.append(args) or True, log=lambda *_: None,
        ))
        balance = {"available": "100"}
        class Client:
            async def get_item(self, item_id): return {"id": item_id, "status": "APPROVED"}
            async def get_promotion_options(self, item_id):
                return {"options": [{"id": "premium", "name": "Premium", "type": "PREMIUM",
                                     "price": "30", "is_free": False}]}
            async def get_balance(self): return balance
            async def purchase_promotion(self, *args): purchases.append(args); return {"status": "confirmed"}
        client = Client()
        async def api(_telegram_id, _feature): return ctx, 8, client
        service._api = api
        preview = await service.miniapp_bulk_promotion_preview(777, ["one"])
        balance["available"] = "10"
        with self.assertRaisesRegex(ValueError, "Недостаточно баланса"):
            await service.miniapp_bulk_promotion_confirm(777, preview["confirmation_token"], "premium", "u" * 32)
        self.assertEqual(claimed, [])
        self.assertEqual(purchases, [])

    async def test_deal_problem_report_uses_authorized_scope_and_claims_idempotency(self):
        service = object.__new__(BotService)
        events, reports = [], []
        scope = SimpleNamespace(claim_event=lambda event, key: events.append((event, key)) or True,
                                 log=lambda *args: None)
        ctx = SimpleNamespace(scope=scope)
        class Client:
            async def list_deal_problem_templates(self, deal_id):
                return {"items": [{"id": "problem-1"}]}
            async def report_deal_problem(self, deal_id, description, problem_type_id):
                reports.append((deal_id, description, problem_type_id))
                return {"status": "submitted"}
        client = Client()
        async def api(telegram_id, feature):
            self.assertEqual((telegram_id, feature), (777, Feature.RECONCILE))
            return ctx, 9, client
        service._api = api
        result = await service.miniapp_report_deal_problem(
            777, "deal-1", "Покупатель не отвечает", "problem-1", "r" * 32,
        )
        self.assertEqual(result["status"], "submitted")
        self.assertEqual(events, [("miniapp_deal_problem", "r" * 32)])
        self.assertEqual(reports, [("deal-1", "Покупатель не отвечает", "problem-1")])

    async def test_deal_problem_report_does_not_repeat_duplicate_request(self):
        service = object.__new__(BotService)
        ctx = SimpleNamespace(scope=SimpleNamespace(claim_event=lambda *_: False, log=lambda *_: None))
        class Client:
            async def list_deal_problem_templates(self, deal_id): return {"items": [{"id": "p1"}]}
            async def report_deal_problem(self, *_args): self.fail("duplicate must not report twice")
        async def api(_telegram_id, _feature): return ctx, 9, Client()
        service._api = api
        result = await service.miniapp_report_deal_problem(777, "deal-1", "Подробное описание", "p1", "d" * 32)
        self.assertEqual(result["status"], "duplicate")

    async def test_price_write_rejects_invalid_item_id_before_playerok_access(self):
        service = object.__new__(BotService)
        service._api = lambda *_args: self.fail("API must not be called")
        service.pricing = _Pricing()
        with self.assertRaises(ValueError):
            await service.miniapp_set_price(777, "item id with spaces", 350)

    async def test_auto_discount_uses_existing_pricing_service_and_authorizes_both_features(self):
        service = object.__new__(BotService)
        ctx, client = object(), object()
        authorized = []
        class Pricing:
            async def add_discount(self, received_ctx, received_client, item_id, percent, hours, floor, *, min_profit=None):
                self.asserted = (received_ctx, received_client, item_id, percent, hours, floor, min_profit)
                return SimpleNamespace(id=31, task_type="auto_discount", enabled=True)
        service.pricing = Pricing()
        service.perms = SimpleNamespace(authorize=lambda _tid, feature: authorized.append(feature) or ctx)

        async def api(telegram_id, feature):
            self.assertEqual(telegram_id, 777)
            self.assertEqual(feature, Feature.EDIT_ITEMS)
            return ctx, 5, client

        service._api = api
        result = await service.miniapp_create_automation(777, "auto_discount", {
            "item_id": "item-31", "percent": 5, "interval_hours": 24,
            "min_price": 400, "min_profit": 150,
        })
        self.assertEqual(authorized, [Feature.AUTOMATION_REPEAT])
        self.assertEqual(service.pricing.asserted, (ctx, client, "item-31", 5, 24, 400, 150))
        self.assertEqual(result["id"], 31)
        self.assertIn("защитой", result["message"])

    async def test_relist_preview_is_single_use_and_bound_to_same_connection(self):
        service = object.__new__(BotService)
        service._miniapp_relist_pending = {}
        service._relist_running = set()
        service._relist_stop = set()
        ctx = SimpleNamespace(user_id=10)
        current_connection = {"id": 3}
        calls = []

        class Relist:
            async def find_expired(self, _client):
                return ([{"id": "p1", "name": "Expired item", "price": 100},
                         {"id": "p2", "name": "Other expired", "price": 200}], False)

            def effective_limit(self, _ctx, requested):
                # The first real relist run is deliberately capped at one card.
                return min(requested, 1)

            async def run(self, _ctx, _client, requested, should_stop=None, *, selected_item_ids=None):
                calls.append((requested, should_stop(), selected_item_ids))
                return {"found": 1, "limit": 1, "verified": ["Expired item"], "failed": [],
                        "skipped": [], "stopped": ""}

        service.relist = Relist()

        async def api(_telegram_id, feature):
            self.assertEqual(feature, Feature.RELIST_EXPIRED)
            return ctx, current_connection["id"], object()

        service._api = api
        preview = await service.miniapp_relist_preview(777)
        token = preview["confirmation_token"]
        report = await service.miniapp_relist_run(777, token)
        self.assertTrue(report["success"])
        self.assertEqual(calls, [(1, False, {"p1"})])
        with self.assertRaises(ValueError):
            await service.miniapp_relist_run(777, token)

    async def test_relist_preview_rejects_connection_switch(self):
        service = object.__new__(BotService)
        service._miniapp_relist_pending = {}
        service._relist_running = set()
        service._relist_stop = set()
        ctx = SimpleNamespace(user_id=10)

        class Relist:
            async def find_expired(self, _client):
                return ([{"id": "p1", "name": "Expired item", "price": 100}], False)

            def effective_limit(self, _ctx, requested):
                return requested

            async def run(self, *_args, **_kwargs):
                self.fail("relist must not run after switching the active account")

        service.relist = Relist()
        connection = {"id": 3}
        async def api(_telegram_id, _feature):
            return ctx, connection["id"], object()
        service._api = api

        preview = await service.miniapp_relist_preview(777)
        connection["id"] = 4
        with self.assertRaises(ValueError):
            await service.miniapp_relist_run(777, preview["confirmation_token"])

    async def test_automation_toggle_checks_task_type_features_and_user_scope(self):
        service = object.__new__(BotService)
        task = SimpleNamespace(id=7, task_type="relist_expired", settings={"connection_id": 3})
        scope = SimpleNamespace(connection_id=3, get_task=lambda task_id: task if task_id == 7 else None)
        ctx = SimpleNamespace(scope=scope)
        service.perms = SimpleNamespace(authorize=lambda tid, feature: (self.assertEqual(tid, 777), ctx)[1])
        service.automation = _Automation()

        result = await service.miniapp_change_automation(777, 7, enabled=False)
        self.assertTrue(result["changed"])
        self.assertEqual(service.automation.calls, [("toggle", 7, False)])

    async def test_automation_task_for_another_connection_is_rejected(self):
        service = object.__new__(BotService)
        task = SimpleNamespace(id=7, task_type="relist_expired", settings={"connection_id": 99})
        scope = SimpleNamespace(connection_id=3, get_task=lambda _task_id: task)
        ctx = SimpleNamespace(scope=scope)
        service.perms = SimpleNamespace(authorize=lambda _tid, _feature: ctx)
        service.automation = _Automation()
        with self.assertRaises(ValueError):
            await service.miniapp_change_automation(777, 7, enabled=False)
        self.assertEqual(service.automation.calls, [])

    async def test_recreate_confirm_token_is_single_use(self):
        service = object.__new__(BotService)
        service._recreate_old_pending = {777: {"user_id": 10, "connection_id": 3}}
        service._miniapp_recreate_pending = {}
        confirmed = []

        async def preview(_telegram_id, _limit):
            return Reply("Preview", (("Confirm", "confirm"),))

        async def confirm(_telegram_id):
            confirmed.append(True)
            return Reply("♻️ Пересоздание старых товаров завершено.\n✅ Новая карточка проверена, старая удалена: 1.\n⚠️ Не завершено: 0.\n⏭ Пропущено: 0.")

        service.recreate_old_preview = preview
        service.recreate_old_confirm = confirm
        result = await service.miniapp_recreate_preview(777)
        self.assertTrue(result["can_confirm"])
        self.assertTrue(result["confirmation_token"])
        completed = await service.miniapp_recreate_confirm(777, result["confirmation_token"])
        self.assertTrue(completed["success"])
        self.assertEqual(confirmed, [True])
        with self.assertRaises(ValueError):
            await service.miniapp_recreate_confirm(777, result["confirmation_token"])
