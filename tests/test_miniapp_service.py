from __future__ import annotations

import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from bot.service import BotService
from core.permissions import AccessDenied, Feature
from database.models import Plan


class _Scope:
    def current_subscription(self):
        return None

    def list_connections(self):
        return []

    def get_settings(self):
        return {"stats_visible": True, "stats_timezone": "Asia/Bishkek"}

    def trial_eligible(self):
        return False


class _Permissions:
    def __init__(self, ctx):
        self.ctx = ctx
        self.authorize_calls = []

    def authorize_basic(self, telegram_id):
        return self.ctx

    def authorize(self, telegram_id, feature):
        self.authorize_calls.append((telegram_id, feature))
        if feature == Feature.SALES_STATS:
            raise AccessDenied("feature_not_enabled", "Нет доступа")
        return self.ctx

    def allows(self, ctx, feature):
        # UI may show an entry, but this must never grant API data access.
        return True


class _Users:
    def register(self, telegram_id):
        return None


class _Repository:
    @staticmethod
    def clock():
        return datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)


class TestMiniAppServiceAuthorization(unittest.TestCase):
    def test_dashboard_uses_authorize_for_sales_not_ui_allows(self):
        scope = _Scope()
        ctx = SimpleNamespace(
            scope=scope,
            plan=Plan.PRO,
            is_owner=False,
            enabled_features=frozenset({Feature.ITEMS_LIST}),
        )
        service = object.__new__(BotService)
        service.users = _Users()
        service.perms = _Permissions(ctx)
        service.repo = _Repository()
        service.config = SimpleNamespace(trial_days=0)

        result = service.miniapp_dashboard(telegram_id=456)

        self.assertIsNone(result["sales"])
        self.assertIn((456, Feature.SALES_STATS), service.perms.authorize_calls)
        self.assertEqual(result["connections"], [])
        self.assertFalse(result["wallet_history_available"])

    def test_wallet_navigation_requires_sales_authorization_and_operator_or_owner_role(self):
        scope = _Scope()
        scope.get_settings = lambda: {"stats_visible": False, "stats_timezone": "Asia/Bishkek"}
        ctx = SimpleNamespace(
            scope=scope, plan=Plan.PRO, is_owner=False, enabled_features=frozenset({Feature.SALES_STATS}),
            team_role="operator",
        )

        class AllowedPermissions(_Permissions):
            def authorize(self, telegram_id, feature):
                self.authorize_calls.append((telegram_id, feature))
                return self.ctx

        service = object.__new__(BotService)
        service.users = _Users()
        service.perms = AllowedPermissions(ctx)
        service.repo = _Repository()
        service.config = SimpleNamespace(trial_days=0)
        result = service.miniapp_dashboard(456)
        self.assertTrue(result["wallet_history_available"])

        ctx.team_role = "analyst"
        result = service.miniapp_dashboard(456)
        self.assertFalse(result["wallet_history_available"])

    def test_dashboard_uses_all_time_deal_totals(self):
        scope = _Scope()
        scope.category_summary = lambda category: (84, 12500.0, 2, 3)
        scope.active_summary = lambda: (4, 900.0, 1)
        ctx = SimpleNamespace(
            scope=scope, plan=Plan.PRO, is_owner=False,
            enabled_features=frozenset({Feature.ITEMS_LIST, Feature.SALES_STATS}),
        )

        class AllowedPermissions(_Permissions):
            def authorize(self, telegram_id, feature):
                self.authorize_calls.append((telegram_id, feature))
                return self.ctx

        service = object.__new__(BotService)
        service.users = _Users()
        service.perms = AllowedPermissions(ctx)
        service.repo = _Repository()
        service.config = SimpleNamespace(trial_days=0)

        result = service.miniapp_dashboard(456)

        self.assertEqual(result["sales"]["period"], "all_time")
        self.assertIsNone(result["sales"]["period_days"])
        self.assertEqual(result["sales"]["confirmed_count"], 84)
        self.assertEqual(result["sales"]["revenue"], 12500.0)
        self.assertEqual(result["sales"]["unknown_date_count"], 3)

    def test_optional_feature_context_returns_none_on_authorization_denial(self):
        ctx = object()
        service = object.__new__(BotService)
        service.perms = _Permissions(ctx)

        result = service._optional_feature_context(telegram_id=123, feature=Feature.PROFIT)

        # This fake rejects only SALES_STATS, so PROFIT is authorized.
        self.assertIs(result, ctx)

        service.perms.authorize = lambda telegram_id, feature: (_ for _ in ()).throw(
            AccessDenied("feature_not_enabled", "Нет доступа")
        )
        self.assertIsNone(service._optional_feature_context(123, Feature.PROFIT))


if __name__ == "__main__":
    unittest.main()
