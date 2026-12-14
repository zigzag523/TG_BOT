from __future__ import annotations

import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from bot.service import BotService
from core.permissions import Feature


class TestStage128FrozenBalance(unittest.TestCase):
    def test_dashboard_uses_cached_frozen_balance_not_active_deals_total(self):
        scope = SimpleNamespace(
            current_subscription=lambda: None,
            list_connections=lambda: [],
            get_settings=lambda: {
                "stats_visible": True,
                "balance": {"available": "50", "frozen": "123.45", "at": "2026-12-13T10:00:00Z"},
            },
            trial_eligible=lambda: False,
        )
        ctx = SimpleNamespace(scope=scope, team_role=None, is_owner=False,
                              plan=SimpleNamespace(value="PRO"))
        sales_scope = SimpleNamespace(
            category_summary=lambda _category: (10, 500.0, 0, 0),
            active_summary=lambda: (3, 999.0, 0),
        )
        service = object.__new__(BotService)
        service._ctx = lambda _telegram_id: ctx
        service._active_conn = lambda _ctx: None
        service._optional_feature_context = lambda _telegram_id, _feature: SimpleNamespace(scope=sales_scope)
        service.perms = SimpleNamespace(allows=lambda _ctx, _feature: True)
        service.config = SimpleNamespace(trial_days=0)
        service.repo = SimpleNamespace(clock=lambda: datetime.now(timezone.utc))

        result = service.miniapp_dashboard(777)
        self.assertEqual(result["sales"]["waiting_total"], 999.0)
        self.assertEqual(result["sales"]["frozen_balance"], 123.45)
        self.assertEqual(result["sales"]["balance_at"], "2026-12-13T10:00:00Z")

    def test_missing_frozen_balance_is_not_replaced_by_waiting_total(self):
        scope = SimpleNamespace(
            current_subscription=lambda: None,
            list_connections=lambda: [],
            get_settings=lambda: {"stats_visible": True, "balance": {"available": "50"}},
            trial_eligible=lambda: False,
        )
        ctx = SimpleNamespace(scope=scope, team_role=None, is_owner=False,
                              plan=SimpleNamespace(value="PRO"))
        sales_scope = SimpleNamespace(
            category_summary=lambda _category: (0, 0.0, 0, 0),
            active_summary=lambda: (4, 400.0, 0),
        )
        service = object.__new__(BotService)
        service._ctx = lambda _telegram_id: ctx
        service._active_conn = lambda _ctx: None
        service._optional_feature_context = lambda _telegram_id, _feature: SimpleNamespace(scope=sales_scope)
        service.perms = SimpleNamespace(allows=lambda _ctx, _feature: True)
        service.config = SimpleNamespace(trial_days=0)
        service.repo = SimpleNamespace(clock=lambda: datetime.now(timezone.utc))

        result = service.miniapp_dashboard(777)
        self.assertEqual(result["sales"]["waiting_total"], 400.0)
        self.assertIsNone(result["sales"]["frozen_balance"])


if __name__ == "__main__":
    unittest.main()
