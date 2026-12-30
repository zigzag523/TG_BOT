"""No marketplace calls: irreversible status transitions must fail closed."""
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from core.connections import ClientTransientError
from core.permissions import Feature
from database.models import Plan
from modules.auto_confirm import AutoConfirm
from tests.base import A, Base


class AutoConfirmStabilityTests(Base, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        Base.setUp(self)
        self.give(A, Plan.PRO)
        self.connection = self.connect_test_account(A, "confirm-stability")
        self.ctx = self.perms.authorize(A, Feature.AUTO_CONFIRM).for_connection(self.connection)
        self.service = AutoConfirm()
        self.ctx.scope.update_settings({"auto_confirm_enabled": True})
        self.deal = {"id":"d1","direction":"OUT","status":"SENT","item_id":"item"}

    async def test_pause_while_checking_deal_stops_next_mutation(self):
        async def read(_):
            self.ctx.scope.update_settings({"auto_confirm_enabled": False})
            return dict(self.deal)
        client = SimpleNamespace(get_deal=read, confirm_deal=AsyncMock(return_value={"status":"CONFIRMED"}))
        self.assertEqual(await self.service.handle(self.ctx, client, self.deal), "off")
        client.confirm_deal.assert_not_awaited()

    async def test_ambiguous_confirmation_is_not_replayed_after_lease_expiry(self):
        client = SimpleNamespace(get_deal=AsyncMock(return_value=dict(self.deal)),
                                 confirm_deal=AsyncMock(side_effect=ClientTransientError("timeout")))
        self.assertEqual(await self.service.handle(self.ctx, client, self.deal), "unknown")
        self.now += timedelta(minutes=6)
        self.assertEqual(await self.service.handle(self.ctx, client, self.deal), "unknown")
        self.assertEqual(client.confirm_deal.await_count, 1)

    async def test_pause_after_mark_sent_does_not_confirm(self):
        paid = dict(self.deal, status="PAID")
        current = dict(paid)
        async def read(_): return dict(current)
        async def sent(_):
            current["status"] = "SENT"
            self.ctx.scope.update_settings({"auto_confirm_enabled": False})
            return dict(current)
        client = SimpleNamespace(get_deal=read, mark_deal_sent=sent,
                                 confirm_deal=AsyncMock(return_value={"status":"CONFIRMED"}))
        self.assertEqual(await self.service.handle(self.ctx, client, paid), "off")
        client.confirm_deal.assert_not_awaited()
