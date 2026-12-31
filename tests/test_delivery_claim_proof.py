"""Offline stock and static delivery eligibility on either side of a claim."""
import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from database.engine import Database
from database.repository import Repository
from modules.customer_delivery import CustomerDelivery
from tests.base import A
from tests.test_stock_history import StockFixture


class DeliveryProofTests(StockFixture):
    def setUp(self):
        super().setUp()
        self.deal = dict(id="order", direction="OUT", status="PAID", item_id="item",
                         item_name="Dummy", chat_id="chat")
        self.client = AsyncMock()
        self.client.get_deal.return_value = self.deal

    def current(self):
        return self.repo.get_customer_delivery(self.uid, "order", self.cid)

    def restart(self):
        self.now += timedelta(minutes=11)
        repo = Repository(Database(self.db.path), clock=lambda: self.now)
        ctx = replace(self.ctx, scope=repo.scope(self.uid, self.cid))
        return asyncio.run(CustomerDelivery(self.store, repo).recover(ctx, self.client))

    def assert_held(self):
        row = self.current()
        with patch.object(self.store, "get", side_effect=AssertionError) as read:
            self.assertIsNone(self.repo.claim_customer_delivery(row["id"], self.uid, connection_id=self.cid))
            self.assertEqual(self.restart(), {"interrupted": 0, "sent": 0})
            asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal))
            read.assert_not_called()
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.current(), row)

    def test_verified_pending_then_deal_lookup_failure_and_safe_retry(self):
        self.add("synthetic-pool")
        self.reserve("order")
        self.client.get_deal.side_effect = [TimeoutError(), self.deal]
        self.assertEqual(self.restart(), {"interrupted": 1, "sent": 0})
        self.assertEqual(self.current()["error"], "get_deal_failed")
        self.assertEqual(self.restart()["sent"], 1)
        self.assertEqual(self.restart()["sent"], 0)
        self.client.send_message.assert_awaited_once_with("chat", "synthetic-pool")
        self.assertEqual(self.current()["attempts"], 2)

    def test_static_pending_with_exact_template(self):
        self.reserve("order")
        self.assertEqual(self.restart()["sent"], 1)
        self.client.send_message.assert_awaited_once_with("chat", "dummy-template")

    def test_static_without_matching_template_is_held(self):
        self.reserve("order")
        self.ctx.scope.set_customer_delivery_item("*", "different")
        self.assert_held()

    def test_history_link_lost_before_claim(self):
        self.add("synthetic-pool")
        self.reserve("order")
        with self.db.tx() as c:
            c.execute("UPDATE customer_delivery_stock_items SET history_id=NULL")
        self.assert_held()

    def test_missing_reservation_cannot_be_reclassified_as_static(self):
        self.add("synthetic-pool")
        self.reserve("order")
        ref = self.current()["secret_ref"]
        with self.db.tx() as c:
            c.execute("DELETE FROM customer_delivery_stock_items")
            c.execute("UPDATE customer_delivery_items SET stock_mode='static',secret_ref=?",
                      (ref,))
        self.assert_held()

    def test_same_deal_and_secret_in_other_store_do_not_authorize(self):
        self.add("synthetic-pool")
        self.reserve("order")
        original = self.ctx
        other = self.connect_test_account(A, "second")
        ref = self.current()["secret_ref"]
        self.ctx = original.for_connection(other)
        self.cid = other
        self.ctx.scope.set_customer_delivery_item("*", ref)
        self.repo.begin_customer_delivery(self.uid, "order", "item", "chat", ref, "*", other)
        self.assert_held()

    def test_changed_account_invalidates_pool(self):
        self.add("synthetic-pool")
        self.reserve("order")
        self.ctx.scope.set_connection_status(self.cid, "active", "replaced-account")
        self.assert_held()

    def test_mismatched_deal_or_ref_or_state_and_ambiguous_failures(self):
        self.add("synthetic-pool")
        did, _ = self.reserve("order")
        ref = self.current()["secret_ref"]
        for change in ("deal_id='another'", "secret_ref='different'", "status='unknown'"):
            with self.subTest(change=change):
                with self.db.tx() as c:
                    c.execute("UPDATE customer_delivery_stock_items SET " + change)
                self.assert_held()
                with self.db.tx() as c:
                    c.execute("UPDATE customer_delivery_stock_items SET deal_id='order',status='reserved',secret_ref=?",
                              (ref,))
        self.assertIsNotNone(self.repo.claim_customer_delivery(did, self.uid, connection_id=self.cid))
        for error in ("", "TimeoutError", "interrupted_before_send"):
            self.repo.finish_customer_delivery(did, self.uid, "failed", error, connection_id=self.cid)
            self.assert_held()

    def test_race_after_due_scan_before_claim(self):
        self.add("synthetic-pool")
        did, _ = self.reserve("order")
        self.repo.finish_customer_delivery(did, self.uid, "failed", "interrupted_before_send", connection_id=self.cid)
        before = self.current()
        claim = self.repo.claim_customer_delivery

        def invalidate(*args):
            with self.db.tx() as c:
                c.execute("UPDATE customer_delivery_stock_items SET history_id=NULL")
            return claim(*args)

        with patch.object(self.repo, "claim_customer_delivery", side_effect=invalidate) as called:
            self.assertEqual(asyncio.run(self.delivery.retry_failed(self.ctx, self.client)), 0)
            called.assert_called_once()
        self.assertEqual(self.current(), before)
        self.assertEqual(self.client.mock_calls, [])

    def test_recovery_wins_while_looking_up_deal(self):
        self.add("synthetic-pool")
        self.reserve("order")

        async def expire(_):
            self.now += timedelta(minutes=11)
            self.ctx.scope.recover_stale_customer_sending(self.repo.now_iso())
            return self.deal

        self.client.get_deal.side_effect = expire
        with patch.object(self.store, "get") as read:
            self.assertEqual(self.restart()["sent"], 0)
            read.assert_not_called()
        self.assertEqual(self.current()["status"], "unknown")
        self.assert_held()

    def test_lost_claim_while_decrypting_cannot_send(self):
        self.add("synthetic-pool")

        def expire(*args):
            self.now += timedelta(minutes=11)
            self.ctx.scope.recover_stale_customer_sending(self.repo.now_iso())
            return "synthetic"

        with patch.object(self.store, "get", side_effect=expire) as read:
            asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal))
            read.assert_called_once()
        self.assertEqual(self.current()["status"], "unknown")
        self.assert_held()

    def limit_static(self, left=1):
        self.ctx.scope.update_settings({"stock_auto_pause": True})
        self.ctx.scope.set_customer_delivery_stock("*", left)

    def test_last_static_unit_sends_once_then_pauses(self):
        self.limit_static()
        self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "sent")
        template = self.ctx.scope.get_customer_delivery_item("*")
        self.assertEqual((template["stock_left"], template["enabled"]), (0, 0))
        following = dict(self.deal, id="next")
        self.client.get_deal.return_value = following
        self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, following)), "not_configured")
        self.assertIsNone(self.repo.get_customer_delivery(self.uid, "next", self.cid))
        self.client.send_message.assert_awaited_once_with("chat", "dummy-template")

    def test_static_pause_waits_for_earlier_reservation_and_recovery(self):
        self.limit_static(2)
        self.reserve("order")
        later = dict(self.deal, id="later")
        self.client.get_deal.return_value = later
        self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, later)), "sent")
        self.assertTrue(self.ctx.scope.get_customer_delivery_item("*")["enabled"])
        self.client.get_deal.return_value = self.deal
        self.assertEqual(self.restart()["sent"], 1)
        self.assertFalse(self.ctx.scope.get_customer_delivery_item("*")["enabled"])
        self.assertEqual(self.client.send_message.await_count, 2)

    def test_manual_pause_between_reservation_and_claim_holds_last_unit(self):
        self.limit_static()
        claim = self.repo.claim_customer_delivery

        def pause(*args):
            self.ctx.scope.toggle_customer_delivery_item("*", False)
            return claim(*args)

        with patch.object(self.repo, "claim_customer_delivery", side_effect=pause), patch.object(self.store, "get") as read:
            self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "needs_review")
            read.assert_not_called()
        self.assertEqual(self.current()["attempts"], 0)
        self.assert_held()

    def test_unbound_or_disabled_cannot_consume_static_limit(self):
        self.limit_static()
        self.ctx.scope.disable_connection_and_take_credentials_ref(self.cid)
        with (patch.object(self.store, "get") as read,
              patch.object(self.repo, "begin_customer_delivery", wraps=self.repo.begin_customer_delivery) as reserve):
            for ctx in (self.ctx.for_connection(None), self.ctx):
                for name in ("Dummy", ""):
                    asyncio.run(self.delivery.handle(ctx, self.client, dict(self.deal, item_name=name)))
                    self.client.get_deal.assert_not_awaited()
                    self.assertIsNone(self.current())
                    self.assertEqual(self.ctx.scope.get_customer_delivery_item("*")["stock_left"], 1)
            read.assert_not_called()
            reserve.assert_not_called()
        self.client.send_message.assert_not_awaited()

    def test_disabled_during_name_lookup_stops_before_refresh(self):
        self.limit_static()

        async def disable(_):
            self.ctx.scope.disable_connection_and_take_credentials_ref(self.cid)
            return self.deal

        self.client.get_deal.side_effect = disable
        result = asyncio.run(self.delivery.handle(self.ctx, self.client, dict(self.deal, item_name="")))
        self.assertEqual(result, "needs_review")
        self.client.get_deal.assert_awaited_once_with("order")
        self.client.send_message.assert_not_awaited()
        self.assertIsNone(self.current())
        self.assertEqual(self.ctx.scope.get_customer_delivery_item("*")["stock_left"], 1)

    def test_disabled_during_final_read_rolls_back_reservation(self):
        self.limit_static()

        async def disable(_):
            self.ctx.scope.disable_connection_and_take_credentials_ref(self.cid)
            return self.deal

        self.client.get_deal.side_effect = disable
        with patch.object(self.store, "get") as read:
            asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal))
            read.assert_not_called()
        self.client.get_deal.assert_awaited_once_with("order")
        self.client.send_message.assert_not_awaited()
        self.assertIsNone(self.current())
        self.assertEqual(self.ctx.scope.get_customer_delivery_item("*")["stock_left"], 1)

    def test_unknown_static_last_send_not_retried(self):
        self.limit_static()
        self.client.send_message.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal))
        self.assertEqual(self.current()["status"], "unknown")
        self.assertEqual(self.restart()["sent"], 0)
        self.client.send_message.assert_awaited_once()

    def test_replacement_after_reservation_cannot_send_or_pause_new_template(self):
        self.limit_static()
        claim = self.repo.claim_customer_delivery

        def replace_template(*args):
            self.ctx.scope.set_customer_delivery_item("*", "replacement-ref")
            return claim(*args)

        with patch.object(self.repo, "claim_customer_delivery", side_effect=replace_template), patch.object(self.store, "get") as read:
            self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "needs_review")
            read.assert_not_called()
        self.assertTrue(self.ctx.scope.get_customer_delivery_item("*")["enabled"])
        self.assert_held()

    def test_replenished_static_template_is_not_paused_by_late_completion(self):
        self.limit_static()

        async def replenish(*args):
            self.ctx.scope.set_customer_delivery_stock("*", 3)

        self.client.send_message.side_effect = replenish
        self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "sent")
        template = self.ctx.scope.get_customer_delivery_item("*")
        self.assertEqual((template["stock_left"], template["enabled"]), (3, 1))
