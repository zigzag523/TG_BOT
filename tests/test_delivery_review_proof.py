"""Offline review of recorded fulfillment. A local marker never authorizes a write."""
import unittest
from unittest.mock import AsyncMock

from core.permissions import Feature
from modules.auto_confirm import AutoConfirm
from tests.base import A
from tests.test_stock_history import StockFixture


class DeliveryReviewProofTests(StockFixture, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.client = AsyncMock()
        self.cache_delivery_client(self.delivery.manager, self.ctx, self.client)
        self.review = AutoConfirm(self.delivery)
        self.ctx.scope.update_settings({"auto_confirm_enabled": True})
        self.deal = dict(id="shared", item_id="item", chat_id="chat", direction="OUT", status="PAID")
        self.ctx.scope.record_deal("shared", "PAID", "fixture", 100, item_id="item")
        self.client.get_deal.return_value = self.deal

    def sent(self):
        did, _ = self.reserve("shared")
        self.repo.finish_customer_delivery(did, self.uid, "sent", connection_id=self.cid)

    def rekey(self):
        old = self.ctx.scope.get_connection(self.cid)
        self.assertTrue(self.ctx.scope.replace_connection_credentials_ref(
            self.cid, old.credentials_ref, "other-ref", verified_id=old.playerok_account_id))
        self.cache_delivery_client(self.delivery.manager, self.ctx, self.client)

    async def assert_unproven(self):
        self.assertEqual(await self.review.handle(self.ctx, self.client, self.deal), "delivery_pending")
        self.assertEqual(await self.review.handle_delivered(self.ctx, self.client, self.deal), "delivery_pending")
        self.assertEqual(await self.review.recover_pending(self.ctx, self.client), [])
        self.client.get_deal.assert_not_awaited()
        self.client.confirm_deal.assert_not_awaited()
        self.client.mark_deal_sent.assert_not_awaited()

    async def test_rekeyed_sent_is_only_history(self):
        self.sent()
        self.rekey()
        self.assertEqual(self.ctx.scope.customer_delivery_status("shared"), "sent")
        await self.assert_unproven()

    async def test_legacy_candidate_and_marker_are_not_current(self):
        self.sent()
        with self.db.tx() as c:
            c.execute("DELETE FROM customer_delivery_bindings")
        self.ctx.scope.claim_event("auto_confirm_delivery_verified", "shared")
        self.assertEqual(self.ctx.scope.list_auto_confirm_candidates(), [])
        await self.assert_unproven()

    async def test_standalone_provider_marker_survives_as_history(self):
        self.ctx.scope.claim_event("auto_confirm_delivery_verified", "shared")
        self.rekey()
        await self.assert_unproven()
        self.assertTrue(self.ctx.scope.has_event("auto_confirm_delivery_verified", "shared"))

    async def test_reconnected_shop_is_not_a_candidate(self):
        self.sent()
        self.ctx.scope.disable_connection_and_take_credentials_ref(self.cid)
        self.cid = self.connect_test_account(A, "dummy-shop")
        self.ctx = self.ctx.for_connection(self.cid)
        self.cache_delivery_client(self.delivery.manager, self.ctx, self.client)
        self.assertEqual(self.ctx.scope.customer_delivery_status("shared"), "sent")
        self.assertEqual(self.ctx.scope.list_auto_confirm_candidates(), [])
        await self.assert_unproven()

    async def test_wrong_current_client_cannot_use_sent(self):
        self.sent()
        self.cache_delivery_client(self.delivery.manager, self.ctx, AsyncMock())
        await self.assert_unproven()

    async def test_grant_lost_before_review(self):
        self.sent()
        with self.db.tx() as c:
            c.execute("UPDATE subscriptions SET enabled_features='[]' WHERE user_id=?", (self.uid,))
        await self.assert_unproven()

    async def test_rotation_during_read_discards_observed_confirmation(self):
        self.sent()
        async def rotate(_):
            self.rekey()
            return dict(self.deal, status="CONFIRMED")
        self.client.get_deal.side_effect = rotate
        self.assertEqual(await self.review.recover_pending(self.ctx, self.client), [])
        self.client.get_deal.assert_awaited_once()
        self.client.confirm_deal.assert_not_awaited()

    async def test_sent_rekey_during_read_discards_confirmation_without_receipt(self):
        self.ctx.scope.record_deal("shared", "SENT", "fixture", 100, item_id="item")
        event = dict(self.deal, status="SENT")
        async def rotate(_):
            self.rekey()
            return dict(event, status="CONFIRMED")
        self.client.get_deal.side_effect = rotate
        self.assertEqual(await self.review.recover_pending(self.ctx, self.client), [])
        self.client.get_deal.assert_awaited_once()
        self.client.confirm_deal.assert_not_awaited()

    async def test_current_nonselected_customer_store_allows_only_review(self):
        self.sent()
        other = self.connect_test_account(A, "other-shop")
        self.ctx.scope.set_active_connection(other)
        self.assertNotEqual(self.perms.authorize(A, Feature.AUTO_CONFIRM).scope.connection_id, self.cid)
        self.assertEqual(len(self.ctx.scope.list_auto_confirm_candidates()), 1)
        self.assertEqual(await self.review.handle(self.ctx, self.client, self.deal), "needs_review")
        self.assertEqual(await self.review.handle_delivered(self.ctx, self.client, self.deal), "needs_review")
        self.client.get_deal.return_value = dict(self.deal, status="CONFIRMED")
        self.assertEqual(await self.review.recover_pending(self.ctx, self.client), ["shared"])
        self.client.confirm_deal.assert_not_awaited()
        self.client.mark_deal_sent.assert_not_awaited()
        self.assertFalse(self.ctx.scope.has_event("auto_confirm_delivery_verified", "shared"))
