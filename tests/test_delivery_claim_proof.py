"""Offline stock and static delivery eligibility on either side of a claim."""
import asyncio
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, patch

from core.permissions import Feature, PermissionService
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
        self.cache_delivery_client(self.delivery.manager, self.ctx, self.client)
        self.client.get_deal.return_value = self.deal

    def current(self):
        return self.repo.get_customer_delivery(self.uid, "order", self.cid)

    def restart(self):
        self.now += timedelta(minutes=11)
        repo = Repository(Database(self.db.path), clock=lambda: self.now)
        ctx = replace(self.ctx, scope=repo.scope(self.uid, self.cid))
        manager = self.delivery_manager(repo)
        self.cache_delivery_client(manager, ctx, self.client)
        service = CustomerDelivery(self.store, repo, perms=PermissionService(repo, self.config), manager=manager)
        return asyncio.run(service.recover(ctx, self.client))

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

    def fail_before_send(self):
        did, _ = self.reserve("order")
        self.repo.finish_customer_delivery(did, self.uid, "failed", "interrupted_before_send", connection_id=self.cid)
        return did

    def assert_restart_held(self):
        before = self.current()
        with patch.object(self.store, "get") as read:
            self.assertEqual(self.restart(), {"interrupted": 0, "sent": 0})
            read.assert_not_called()
        self.client.get_deal.assert_not_awaited()
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.current(), before)
        self.assertIsNone(self.repo.claim_customer_delivery(before["id"], self.uid, connection_id=self.cid))

    def test_new_handle_cannot_infer_missing_fresh_deal_or_chat(self):
        for field in ("id", "chat_id"):
            with self.subTest(field=field):
                self.client.get_deal.return_value = {**self.deal, field: None}
                self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "stale")
                self.assertIsNone(self.current())
        self.client.send_message.assert_not_awaited()

    def test_owner_does_not_recover_or_create_attempt_for_operator_pending(self):
        invite = self.ctx.scope.team_member_add(771002, "operator")
        self.accept_team_invite(771002, self.uid)
        operator = self.perms.authorize(771002, Feature.AUTO_DELIVERY).for_connection(self.cid)
        self.repo.begin_customer_delivery(self.uid, "order", "item", "chat", self.ref, "*", self.cid,
                                          actor_telegram_id=operator.telegram_id)
        self.assertTrue(self.ctx.scope.team_member_remove(invite["id"]))
        with patch.object(self.repo, "claim_customer_delivery") as claim, \
             patch.object(type(self.ctx.scope), "operation_attempt_begin") as audit:
            self.assertEqual(self.restart(), {"interrupted": 0, "sent": 0})
            claim.assert_not_called()
            audit.assert_not_called()
        self.assertEqual(self.current()["status"], "pending")
        self.client.get_deal.assert_not_awaited()
        self.client.send_message.assert_not_awaited()

    def test_durable_pending_account_replaced(self):
        self.reserve("order")
        self.ctx.scope.set_connection_status(self.cid, "active", "replacement")
        self.assert_restart_held()

    def test_durable_failed_rekey(self):
        self.add("fixture")
        self.fail_before_send()
        self.rekey()
        self.assert_restart_held()
        self.assertEqual(self.ctx.scope.customer_delivery_stock_summary()[0]["reserved"], 1)

    def test_durable_sent_rekey_is_not_current_evidence(self):
        did, _ = self.reserve("order")
        self.repo.finish_customer_delivery(did, self.uid, "sent", connection_id=self.cid)
        self.rekey()
        self.cache_delivery_client(self.delivery.manager, self.ctx, self.client)
        self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "needs_review")
        self.assertEqual(self.current()["status"], "sent")
        self.client.send_message.assert_not_awaited()

    def test_durable_failed_revoked_before_retry(self):
        self.fail_before_send()
        self.revoke_feature()
        with patch.object(self.repo, "claim_customer_delivery") as claim:
            self.assertEqual(asyncio.run(self.delivery.retry_failed(self.ctx, self.client)), 0)
            claim.assert_not_called()
        self.client.get_deal.assert_not_awaited()
        self.assertEqual(self.current()["attempts"], 0)

    def test_durable_failed_replaced_client(self):
        self.fail_before_send()
        self.cache_delivery_client(self.delivery.manager, self.ctx, AsyncMock())
        self.assertEqual(asyncio.run(self.delivery.retry_failed(self.ctx, self.client)), 0)
        self.client.get_deal.assert_not_awaited()
        self.assertEqual(self.current()["attempts"], 0)

    def test_durable_failed_revoked_during_read(self):
        self.fail_before_send()
        async def revoke(_):
            self.revoke_feature()
            return self.deal
        self.client.get_deal.side_effect = revoke
        with patch.object(self.store, "get") as read:
            self.assertEqual(asyncio.run(self.delivery.retry_failed(self.ctx, self.client)), 0)
            read.assert_not_called()
        self.client.send_message.assert_not_awaited()

    def test_durable_failed_rekey_after_secret(self):
        self.fail_before_send()
        def rotate(*args):
            self.rekey()
            return "fixture"
        with patch.object(self.store, "get", side_effect=rotate) as read:
            self.assertEqual(asyncio.run(self.delivery.retry_failed(self.ctx, self.client)), 0)
            read.assert_called_once()
        self.client.send_message.assert_not_awaited()

    def test_durable_retry_revoked_operator_cannot_run_as_owner(self):
        invite = self.ctx.scope.team_member_add(771001, "operator")
        self.accept_team_invite(771001, self.uid)
        operator = self.perms.authorize(771001, Feature.AUTO_DELIVERY).for_connection(self.cid)
        did, _ = self.repo.begin_customer_delivery(
            self.uid, "order", "item", "chat", self.ref, "*", self.cid, actor_telegram_id=operator.telegram_id)
        self.repo.finish_customer_delivery(did, self.uid, "failed", "interrupted_before_send", connection_id=self.cid)
        self.assertTrue(self.ctx.scope.team_member_remove(invite["id"]))
        for ctx in (operator, self.ctx):
            self.assertEqual(asyncio.run(self.delivery.retry_failed(ctx, self.client)), 0)
        self.assertEqual(self.current()["attempts"], 0)
        self.client.get_deal.assert_not_awaited()
        self.client.send_message.assert_not_awaited()

    def test_durable_reconnect_same_shop_does_not_rebind_proof(self):
        self.fail_before_send()
        self.ctx.scope.disable_connection_and_take_credentials_ref(self.cid)
        self.cid = self.connect_test_account(A, "dummy-shop")
        self.ctx = self.ctx.for_connection(self.cid)
        self.assertEqual(self.current()["connection_id"], self.cid)
        self.assert_restart_held()

    def test_durable_proof_captured_only_on_insert_and_kept_out_of_dto(self):
        did, _ = self.reserve("order")
        before = self.rows("SELECT delivery_id,user_id,connection_id,playerok_deal_id,playerok_account_id,"
                           "credentials_ref,actor_telegram_id FROM customer_delivery_bindings")
        connection = self.ctx.scope.get_connection(self.cid)
        self.assertEqual(before, [(did, self.uid, self.cid, "order", "dummy-shop", connection.credentials_ref, A)])
        self.assertNotIn(connection.credentials_ref, str(self.current()))
        self.rekey()
        self.assertEqual(self.reserve("order"), (did, False))
        self.assertEqual(self.rows("SELECT * FROM customer_delivery_bindings"), before)

    def test_durable_same_deal_retry_in_nonselected_store(self):
        self.fail_before_send()
        other = self.connect_test_account(A, "alternate")
        other_ctx = self.ctx.for_connection(other)
        ref = self.store.put(self.uid, "other-template")
        other_ctx.scope.set_customer_delivery_item("*", ref)
        self.repo.begin_customer_delivery(self.uid, "order", "item", "chat", ref, "*", other)
        self.assertTrue(self.ctx.scope.set_active_connection(other))
        self.assertEqual(self.restart(), {"interrupted": 0, "sent": 1})
        self.client.send_message.assert_awaited_once_with("chat", "dummy-template")
        self.assertEqual(self.repo.get_customer_delivery(self.uid, "order", other)["attempts"], 0)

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

        def invalidate(*args, **kwargs):
            with self.db.tx() as c:
                c.execute("UPDATE customer_delivery_stock_items SET history_id=NULL")
            return claim(*args, **kwargs)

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

        def pause(*args, **kwargs):
            self.ctx.scope.toggle_customer_delivery_item("*", False)
            return claim(*args, **kwargs)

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

    def revoke_feature(self):
        with self.db.tx() as c:
            c.execute("UPDATE subscriptions SET enabled_features='[]' WHERE user_id=?", (self.uid,))

    def rekey(self):
        original = self.ctx.scope.get_connection(self.cid)
        self.assertTrue(self.ctx.scope.replace_connection_credentials_ref(
            self.cid, original.credentials_ref, "replacement-fixture-ref", verified_id=original.playerok_account_id))

    def deny_during_read(self, change, ctx=None):
        self.limit_static()

        async def changed(_):
            change()
            return self.deal

        self.client.get_deal.side_effect = changed
        with patch.object(self.store, "get") as read:
            result = asyncio.run(self.delivery.handle(ctx or self.ctx, self.client, self.deal))
            read.assert_not_called()
        self.assertEqual(result, "needs_review")
        self.client.get_deal.assert_awaited_once()
        self.client.send_message.assert_not_awaited()
        self.assertIsNone(self.current())
        self.assertEqual(self.ctx.scope.get_customer_delivery_item("*")["stock_left"], 1)

    def test_stale_client_on_entry_cannot_read_reserve_or_send(self):
        replacement = AsyncMock()
        self.cache_delivery_client(self.delivery.manager, self.ctx, replacement)
        self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "needs_review")
        self.client.get_deal.assert_not_awaited()
        self.client.send_message.assert_not_awaited()
        replacement.get_deal.assert_not_awaited()
        replacement.send_message.assert_not_awaited()
        self.assertIsNone(self.current())

    def test_unverified_adapter_on_entry_cannot_read_or_send(self):
        self.client.verified_account_id = lambda: "another-account"
        self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "needs_review")
        self.client.get_deal.assert_not_awaited()
        self.client.send_message.assert_not_awaited()
        self.assertIsNone(self.current())

    def test_client_replaced_without_db_change_during_final_read(self):
        self.deny_during_read(lambda: self.cache_delivery_client(self.delivery.manager, self.ctx, AsyncMock()))

    def test_client_and_ref_replaced_during_final_read(self):
        def replace_both():
            self.rekey()
            self.cache_delivery_client(self.delivery.manager, self.ctx, AsyncMock())

        self.deny_during_read(replace_both)

    def test_client_replaced_during_secret_read(self):
        def replace_client(*args):
            self.cache_delivery_client(self.delivery.manager, self.ctx, AsyncMock())
            return "fixture"

        with patch.object(self.store, "get", side_effect=replace_client) as read:
            self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "needs_review")
            read.assert_called_once()
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.current()["status"], "unknown")

    def check_duplicate(self, status):
        self.limit_static(2)
        did, _ = self.reserve(self.deal["id"])
        if status == "sending":
            self.repo.claim_customer_delivery(did, self.uid, connection_id=self.cid)
        elif status != "pending":
            self.repo.finish_customer_delivery(did, self.uid, status, "interrupted_before_send", connection_id=self.cid)
        before = self.repo.get_customer_delivery(self.uid, self.deal["id"], self.cid)
        self.assertEqual(before["status"], status)
        with (patch.object(self.repo, "claim_customer_delivery", wraps=self.repo.claim_customer_delivery) as claim,
              patch.object(self.store, "get") as read):
            result = asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal))
            claim.assert_not_called()
            read.assert_not_called()
        self.assertEqual(result, "needs_review" if status in ("pending", "failed") else status)
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.repo.get_customer_delivery(self.uid, self.deal["id"], self.cid), before)
        self.assertEqual(self.ctx.scope.get_customer_delivery_item("*")["stock_left"], 1)

    def test_duplicate_pending_is_not_a_new_dispatch(self):
        self.check_duplicate("pending")

    def test_duplicate_failed_is_not_a_new_dispatch(self):
        self.check_duplicate("failed")

    def test_duplicate_pending_created_during_read_is_not_claimed(self):
        async def concurrent_reservation(_):
            self.reserve("order")
            return self.deal

        self.client.get_deal.side_effect = concurrent_reservation
        with patch.object(self.repo, "claim_customer_delivery") as claim:
            self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "needs_review")
            claim.assert_not_called()
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.current()["attempts"], 0)

    def test_new_reservation_changed_to_failed_cannot_be_retried_by_handle(self):
        claim = self.repo.claim_customer_delivery

        def interrupt(did, *args, **kwargs):
            self.repo.finish_customer_delivery(did, self.uid, "failed", "interrupted_before_send", connection_id=self.cid)
            return claim(did, *args, **kwargs)

        with patch.object(self.repo, "claim_customer_delivery", side_effect=interrupt):
            self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "needs_review")
        self.assertEqual(self.current()["status"], "failed")
        self.assertEqual(self.current()["attempts"], 0)
        self.client.send_message.assert_not_awaited()

    def test_stale_cache_reference_before_first_snapshot(self):
        self.rekey()
        self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "needs_review")
        self.client.get_deal.assert_not_awaited()
        self.assertIsNone(self.current())

    def test_duplicate_terminal_states_are_reported(self):
        for status in ("sent", "sending", "unknown", "abandoned"):
            with self.subTest(status=status):
                self.deal["id"] = status
                self.check_duplicate(status)

    def test_grant_revoked_during_final_read(self):
        self.deny_during_read(self.revoke_feature)

    def test_account_reassigned_during_final_read(self):
        self.deny_during_read(lambda: self.ctx.scope.set_connection_status(self.cid, "active", "other-shop"))

    def test_same_store_rekey_during_final_read(self):
        self.deny_during_read(self.rekey)

    def test_operator_removed_during_final_read(self):
        invite = self.ctx.scope.team_member_add(771001, "operator")
        self.accept_team_invite(771001, self.uid)
        ctx = self.perms.authorize(771001, Feature.AUTO_DELIVERY).for_connection(self.cid)
        self.deny_during_read(lambda: self.ctx.scope.team_member_remove(invite["id"]), ctx)

    def test_valid_background_store_survives_selection_change(self):
        other = self.connect_test_account(A, "other-shop")
        self.assertTrue(self.ctx.scope.set_active_connection(other))
        self.assertNotEqual(self.perms.authorize(A, Feature.AUTO_DELIVERY).scope.connection_id, self.cid)
        self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "sent")
        self.client.send_message.assert_awaited_once_with("chat", "dummy-template")
        self.assertEqual(self.current()["status"], "sent")
        self.assertIsNone(self.repo.get_customer_delivery(self.uid, "order", other))

    def test_rekey_at_reservation_keeps_pool_available(self):
        self.add("fixture-pool")
        begin = self.repo.begin_customer_delivery

        def rekey_then_begin(*args, **kwargs):
            self.rekey()
            return begin(*args, **kwargs)

        with patch.object(self.repo, "begin_customer_delivery", side_effect=rekey_then_begin) as reserve:
            self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "needs_review")
            reserve.assert_called_once()
        self.client.send_message.assert_not_awaited()
        self.assertIsNone(self.current())
        self.assertEqual(self.rows("SELECT status FROM customer_delivery_stock_items"), [("available",)])

    def test_blocked_actor_at_claim_does_not_claim_or_write_nested_audit(self):
        claim = self.repo.claim_customer_delivery

        def block_then_claim(*args, **kwargs):
            self.repo.set_user_status(self.uid, "blocked")
            return claim(*args, **kwargs)

        with (patch.object(self.repo, "claim_customer_delivery", side_effect=block_then_claim),
              patch.object(self.repo, "log", side_effect=AssertionError), patch.object(self.store, "get") as read):
            self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "needs_review")
            read.assert_not_called()
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.current()["attempts"], 0)

    def test_rekey_during_secret_read_prevents_send_and_stock_alerts(self):
        self.limit_static()

        def rekey_and_return(*args):
            self.rekey()
            return "synthetic"

        with (patch.object(self.store, "get", side_effect=rekey_and_return),
              patch.object(self.delivery, "_after_consume") as after):
            self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "needs_review")
            after.assert_not_awaited()
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.current()["status"], "unknown")

    def test_authorization_lost_after_decryption_holds_claim_without_sending(self):
        def revoke_and_return(*args):
            self.revoke_feature()
            return "synthetic"

        with patch.object(self.store, "get", side_effect=revoke_and_return) as read:
            self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "needs_review")
            read.assert_called_once()
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.current()["status"], "unknown")
        self.assertFalse(self.current()["sent_at"])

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

        def replace_template(*args, **kwargs):
            self.ctx.scope.set_customer_delivery_item("*", "replacement-ref")
            return claim(*args, **kwargs)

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
