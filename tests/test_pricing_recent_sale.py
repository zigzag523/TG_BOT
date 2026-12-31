"""Дисконт проверяет недавнюю продажу точечным SQL-запросом, а не загрузкой 500 сделок."""
from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace

from modules.pricing import PricingService


class _Scope:
    def __init__(self, found):
        self.found = found
        self.calls = []

    def has_recent_deal(self, item_id, since):
        self.calls.append((item_id, since))
        return self.found

    def list_deals(self, *args, **kwargs):  # pragma: no cover - вызов означает регресс N+1
        raise AssertionError("list_deals не должен вызываться при наличии has_recent_deal")


class PricingRecentSaleTests(unittest.IsolatedAsyncioTestCase):
    async def test_sold_recently_uses_point_lookup(self):
        scope = _Scope(True)
        ctx = SimpleNamespace(scope=scope)
        service = PricingService(None)
        self.assertTrue(await service._sold_recently(ctx, "item-1", "2026-11-30T00:00:00Z"))
        self.assertEqual(scope.calls, [("item-1", "2026-11-30T00:00:00Z")])

    async def test_sold_recently_returns_false(self):
        scope = _Scope(False)
        self.assertFalse(await PricingService(None)._sold_recently(
            SimpleNamespace(scope=scope), "item-1", "2026-11-30T00:00:00Z"))


if __name__ == "__main__":
    unittest.main()
