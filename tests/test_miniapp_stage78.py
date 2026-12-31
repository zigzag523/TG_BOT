from __future__ import annotations

import asyncio
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from bot.service import BotService
from core.permissions import Feature
from tests.base import Base, A, B


class TestMiniAppStage78Isolation(Base):
    def test_active_account_switch_only_accepts_own_connection(self):
        first = self.connect_test_account(A, "seller-one")
        second = self.connect_test_account(A, "seller-two")
        foreign = self.connect_test_account(B, "seller-other")
        service = object.__new__(BotService)
        service._ctx = lambda telegram_id: self.perms.authorize_basic(telegram_id)

        result = service.miniapp_switch_connection(A, second)
        self.assertEqual(result["active_connection_id"], second)
        user_id = self.repo.find_user_by_telegram_id(A).id
        self.assertEqual(self.repo.active_connection_id(user_id), second)
        with self.assertRaises(ValueError):
            service.miniapp_switch_connection(A, foreign)
        self.assertEqual(self.repo.active_connection_id(user_id), second)
        self.assertNotEqual(first, second)

    def test_delivery_template_metadata_never_exposes_secret_reference(self):
        class Scope:
            connection_id = 5

            def customer_deliveries_needing_attention(self):
                return [{"playerok_deal_id": "deal-1", "item_id": "item-1", "status": "unknown",
                         "updated_at": "2026-12-01T12:00:00Z"}]

            def customer_delivery_stock_summary(self):
                return []

            def customer_delivery_stock_available_ids(self, _item_id, _limit=100):
                return []

            def items_cache_names(self, item_ids):
                return {"item-1": "Мой игровой аккаунт"} if "item-1" in item_ids else {}

        class Delivery:
            async def list_items(self, _ctx):
                return [{"item_id": "item-1", "enabled": True, "stock_left": 4,
                         "secret_ref": "private-secret-ref", "updated_at": "2026-12-01T12:00:00Z"}]

        service = object.__new__(BotService)
        service.perms = SimpleNamespace(authorize=lambda _tid, feature: self._feature_ctx(feature, Scope()))
        service.customer_delivery = Delivery()
        result = asyncio.run(service.miniapp_delivery_state(A))
        self.assertEqual(result["templates"][0]["item_id"], "item-1")
        self.assertEqual(result["templates"][0]["label"], "Мой игровой аккаунт")
        self.assertNotIn("secret_ref", result["templates"][0])
        self.assertNotIn("private-secret-ref", repr(result))
        self.assertEqual(result["attention"][0]["status"], "unknown")

    @staticmethod
    def _feature_ctx(feature, scope):
        from core.permissions import UserContext
        from database.models import Plan
        return UserContext(1, 1001, Plan.ULTRA, False, scope, frozenset({Feature.AUTO_DELIVERY}))


class TestMiniAppDeliveryActions(unittest.IsolatedAsyncioTestCase):
    async def test_save_rule_uses_customer_delivery_and_scoped_playerok_client(self):
        calls = []
        ctx, client = object(), object()

        class Delivery:
            async def add_by_name(self, received_ctx, received_client, part, payload):
                calls.append(("name", received_ctx, received_client, part, payload))
                return "gold account"

            async def add_item(self, received_ctx, received_client, item_id, payload):
                calls.append(("item", received_ctx, received_client, item_id, payload))

        service = object.__new__(BotService)
        service.customer_delivery = Delivery()

        async def api(telegram_id, feature):
            self.assertEqual(telegram_id, 1001)
            self.assertEqual(feature, Feature.AUTO_DELIVERY)
            return ctx, 8, client

        service._api = api
        named = await service.miniapp_delivery_save_template(1001, "name: Gold   Account ", "LOGIN/PASSWORD")
        self.assertEqual(named["item_id"], "name:gold account")
        self.assertEqual(calls[0], ("name", ctx, client, " Gold   Account", "LOGIN/PASSWORD"))

        await service.miniapp_delivery_save_template(1001, "*", "global text")
        self.assertEqual(calls[1], ("item", ctx, client, "*", "global text"))

    async def test_delivery_toggle_stock_and_remove_require_auto_delivery_feature(self):
        calls = []
        ctx = object()

        class Delivery:
            async def toggle_item(self, _ctx, item_id, enabled):
                calls.append(("toggle", item_id, enabled))
                return True

            async def set_limit(self, _ctx, item_id, left):
                calls.append(("stock", item_id, left))
                return True

            async def remove_item(self, _ctx, item_id):
                calls.append(("remove", item_id))
                return True

        service = object.__new__(BotService)
        service.customer_delivery = Delivery()
        def authorize(telegram_id, feature):
            self.assertEqual(telegram_id, 1001)
            self.assertEqual(feature, Feature.AUTO_DELIVERY)
            return ctx
        service.perms = SimpleNamespace(authorize=authorize)

        self.assertTrue((await service.miniapp_delivery_toggle_template(1001, "*", False))["changed"])
        self.assertTrue((await service.miniapp_delivery_set_limit(1001, "*", None))["changed"])
        self.assertTrue((await service.miniapp_delivery_remove_template(1001, "*"))["removed"])
        self.assertEqual(calls, [("toggle", "*", False), ("stock", "*", None), ("remove", "*")])


class TestMiniAppFinancialPeriod(unittest.IsolatedAsyncioTestCase):
    async def test_financial_period_uses_only_authorized_local_scope(self):
        calls = []

        class Scope:
            def get_settings(self):
                return {"stats_timezone": "UTC"}

            def period_summary(self, column, start, end):
                calls.append(("period", column, start, end))
                return {"success_at": (3, 120.0, 0), "refund_at": (1, 20.0, 0),
                        "cancel_at": (1, 10.0, 0)}[column]

            def active_summary(self):
                return 2, 75.0, 0

            def category_summary(self, category):
                return {"refund": (1, 20.0, 0, 0), "cancelled": (1, 10.0, 0, 0)}[category]

            def period_profit_summary(self, start, end):
                calls.append(("profit", start, end))
                return {"sales_count": 3, "revenue": 120.0, "recorded_cost": 60.0,
                        "gross_profit": 60.0, "costed_count": 2, "missing_cost": 1,
                        "missing_price": 0}

            def period_profit_rows(self, start, end):
                return [{"item_id": "i1", "price": 100.0, "cost_price": 40.0, "transaction_fee": 10.0}]

            def get_settings(self):
                return {"commission_default": 10}

        scope = Scope()
        ctx = SimpleNamespace(scope=scope)
        service = object.__new__(BotService)
        service.repo = SimpleNamespace(clock=lambda: datetime(2026, 12, 11, 12, tzinfo=timezone.utc))
        service._ctx = lambda _tid: ctx
        service._optional_feature_context = lambda _tid, feature: ctx if feature in {Feature.SALES_STATS, Feature.PROFIT} else None
        service._apply_costs = lambda _ctx: 0

        result = await service.miniapp_financials(1001, 7)
        self.assertEqual(result["period_days"], 7)
        self.assertEqual(result["sales"]["confirmed_count"], 3)
        self.assertEqual(result["refunds"]["amount"], 20.0)
        self.assertEqual(result["profit"]["gross_profit"], 60.0)
        self.assertEqual(result["profit"]["missing_cost"], 1)
        self.assertEqual(result["profit"]["net_profit"], 50.0)
        self.assertEqual(result["profit"]["commission"], 10.0)
        self.assertEqual(len(calls), 4)
        with self.assertRaises(ValueError):
            await service.miniapp_financials(1001, 31)
