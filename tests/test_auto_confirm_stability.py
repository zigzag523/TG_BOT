"""No marketplace calls: irreversible status transitions must fail closed."""
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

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

    async def test_previous_unknown_confirmation_is_not_replayed_after_lease_expiry(self):
        # Existing uncertainty survives the pause and remains a manual matter.
        self.ctx.scope.claim_event("auto_confirm_unknown", self.deal["id"])
        client = SimpleNamespace(get_deal=AsyncMock(return_value=dict(self.deal)),
                                 mark_deal_sent=AsyncMock(), confirm_deal=AsyncMock())
        self.assertEqual(await self.service.handle(self.ctx, client, self.deal), "unknown")
        self.now += timedelta(minutes=6)
        self.assertEqual(await self.service.handle(self.ctx, client, self.deal), "unknown")
        client.mark_deal_sent.assert_not_awaited()
        client.confirm_deal.assert_not_awaited()
        self.assertTrue(self.ctx.scope.has_event("auto_confirm_unknown", self.deal["id"]))

    async def test_paid_delivery_signal_never_marks_sent(self):
        paid = dict(self.deal, status="PAID")
        client = SimpleNamespace(get_deal=AsyncMock(return_value=paid), mark_deal_sent=AsyncMock(),
                                 confirm_deal=AsyncMock())
        self.assertEqual(await self.service.handle_delivered(self.ctx, client, paid), "delivery_pending")
        client.mark_deal_sent.assert_not_awaited()
        client.confirm_deal.assert_not_awaited()
        self.assertFalse(self.ctx.scope.has_event("auto_confirm", paid["id"]))

    async def test_delivery_marker_from_other_store_or_static_template_is_not_proof(self):
        second = self.connect_test_account(A, "other-confirm-store")
        other = self.ctx.for_connection(second)
        paid = dict(self.deal, status="PAID")
        other.scope.claim_event("auto_confirm_delivery_verified", paid["id"])
        self.ctx.scope.set_customer_delivery_item("*", "static-greeting-ref")
        client = SimpleNamespace(get_deal=AsyncMock(return_value=paid),
                                 mark_deal_sent=AsyncMock(), confirm_deal=AsyncMock())
        self.assertEqual(await self.service.handle(self.ctx, client, paid), "delivery_pending")
        self.ctx.scope.claim_event("auto_confirm_delivery_verified", paid["id"])
        self.assertEqual(await self.service.handle(self.ctx, client, paid), "delivery_pending")
        self.assertEqual(await self.service.handle_delivered(self.ctx, client, paid), "delivery_pending")
        client.mark_deal_sent.assert_not_awaited()
        client.confirm_deal.assert_not_awaited()

    async def test_only_exact_observed_confirmation_is_reported(self):
        client = SimpleNamespace(get_deal=AsyncMock(return_value=dict(self.deal, status="CONFIRMED", id="other")),
                                 mark_deal_sent=AsyncMock(), confirm_deal=AsyncMock())
        self.assertEqual(await self.service.handle(self.ctx, client, self.deal), "stale")
        client.get_deal.return_value = dict(self.deal, status="CONFIRMED", item_id="other")
        self.assertEqual(await self.service.handle(self.ctx, client, self.deal), "stale")
        client.get_deal.return_value = dict(self.deal, status="CONFIRMED")
        self.assertEqual(await self.service.handle(self.ctx, client, self.deal), "confirmed")
        client.mark_deal_sent.assert_not_awaited()
        client.confirm_deal.assert_not_awaited()
