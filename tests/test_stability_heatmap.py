"""Read-only heatmap honours the same seller visibility preference as finance."""
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from bot.service import BotService


class HeatmapVisibilityTests(unittest.IsolatedAsyncioTestCase):
    async def test_hidden_statistics_do_not_read_history(self):
        scope = SimpleNamespace(get_settings=Mock(return_value={"stats_visible": False}),
                                confirmed_sale_times=Mock(return_value=["2026-12-29T12:00:00Z"]))
        service = SimpleNamespace(perms=SimpleNamespace(authorize=Mock(return_value=SimpleNamespace(scope=scope))),
                                  repo=SimpleNamespace(clock=lambda: datetime(2026, 12, 30, tzinfo=timezone.utc)))
        result = await BotService.miniapp_sales_heatmap(service, 123, 30)
        self.assertIs(result.get("available"), False)
        self.assertIsNone(result["sales_count"])
        self.assertEqual(result["weekdays"], [])
        scope.confirmed_sale_times.assert_not_called()

    async def test_visible_statistics_retains_real_counts(self):
        scope = SimpleNamespace(get_settings=Mock(return_value={"stats_visible": True, "stats_timezone": "UTC"}),
                                confirmed_sale_times=Mock(return_value=["2026-12-29T12:00:00Z"]))
        service = SimpleNamespace(perms=SimpleNamespace(authorize=Mock(return_value=SimpleNamespace(scope=scope))),
                                  repo=SimpleNamespace(clock=lambda: datetime(2026, 12, 30, tzinfo=timezone.utc)))
        result = await BotService.miniapp_sales_heatmap(service, 123, 30)
        self.assertIs(result.get("available"), True)
        self.assertEqual(result["sales_count"], 1)
        scope.confirmed_sale_times.assert_called_once()
