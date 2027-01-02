"""Synthetic events through ListenerManager.start with two shops and real permission checks."""
import asyncio
from unittest.mock import AsyncMock, patch

from database.models import Plan
from tests.base import A, B, OWNER
from tests.test_listener import ListenerBase, deal


class ListenerScopeTests(ListenerBase):
    async def asyncSetUp(self):
        self.give(A, Plan.ULTRA)
        self.source = self.cid[A]
        self.ctx1 = self.perms.authorize_basic(A).for_connection(self.source)
        self.client = await self.mgr.get_client(self.ctx1, self.source)
        self.other = await self.mgr.add_connection_async(self.ctx1, "other")
        self.ctx2 = self.ctx1.for_connection(self.other)
        self.client2 = await self.mgr.get_client(self.ctx2, self.other)
        self.lm.auto_replies = AsyncMock()
        self.lm.customer_delivery = AsyncMock()
        self.lm.customer_delivery.handle.return_value = "sent"
        self.lm.auto_confirm = AsyncMock()
        self.lm.auto_confirm.requires_external_verification.return_value = False
        self.lm.auto_confirm.current_delivery.return_value = True

    async def listen(self):
        ready = asyncio.get_running_loop().create_future()

        async def stream(on_deal, on_message=None):
            ready.set_result((on_deal, on_message))
            await asyncio.Event().wait()

        self.client.run_deal_events = stream
        self.assertTrue(await self.lm.start(self.ctx1, self.source))
        return await asyncio.wait_for(ready, 3)

    def paid_dispatch(self):
        from modules.plugin_manager import PluginManager

        self.lm.plugin_manager = PluginManager(self.repo, self.secrets)
        self.lm.plugin_manager.kosell_auto_fulfill = AsyncMock(return_value={"status": "sent"})
        return dict(deal("exact", "PAID"), item_id="item", chat_id="chat", paid_at=self.now.isoformat())

    def map_item(self):
        self.repo.save_kosell_mapping(self.ctx1.user_id, self.source, "item", 42, 1, "USD")

    def route_claims(self):
        with self.db.tx(write=False) as c:
            return [row["event_type"] for row in c.execute(
                "SELECT event_type FROM processed_events WHERE user_id=? AND event_type LIKE 'fulfillment_%'",
                (self.ctx1.user_id,))]

    async def test_mapping_error_holds_through_reconnect_sent_and_retention(self):
        event = self.paid_dispatch()
        self.map_item()
        receive, _ = await self.listen()
        with patch.object(self.repo, "get_kosell_mapping", side_effect=TimeoutError):
            await receive(event)
        self.lm.auto_replies.handle_paid.assert_awaited_once()
        self.assertEqual(self.route_claims(), ["fulfillment_hold"])
        await self.lm.stop_connection(self.source)
        self.client = await self.mgr.reconnect(self.ctx1, self.source)
        self.repo.prune_processed_events_batch("2099-01-01T00:00:00Z")
        receive, _ = await self.listen()
        await receive(event)
        self.repo.delete_kosell_mapping(self.ctx1.user_id, self.source, "item")
        await receive(dict(event, status="SENT"))
        self.lm.customer_delivery.handle.assert_not_awaited()
        self.lm.plugin_manager.kosell_auto_fulfill.assert_not_awaited()
        self.assertEqual(self.route_claims(), ["fulfillment_hold"])

    async def test_existing_paid_purchase_blocks_listener_and_survives_retention(self):
        from database.procurement_settlement import Purchase,PurchaseLedger
        event=self.paid_dispatch()
        account=self.ctx1.scope.get_connection(self.source).playerok_account_id
        uid=self.ctx1.user_id
        with self.db.tx() as c:
            c.execute("INSERT INTO procurement_accounts VALUES (?,'RUB','fixture')",(uid,))
            c.execute("INSERT INTO procurement_entries(user_id,currency,kind,amount_minor,evidence_ref) "
                      "VALUES (?,'RUB','credit',1000,'fixture-paid')",(uid,))
        ledger=PurchaseLedger(self.db,lambda c,ref:None)
        p=Purchase("fixture-op",uid,account,event["id"],"a"*64,200,"RUB")
        self.assertTrue(ledger.reserve(p)[1])
        receive,_=await self.listen()
        for status in ("PAID","SENT"):
            await receive(dict(event,status=status))
        self.repo.prune_processed_events_batch("2099-01-01T00:00:00Z")
        await receive(event)
        self.assertEqual(self.route_claims(),["fulfillment_procurement"])
        self.lm.customer_delivery.handle.assert_not_awaited()
        self.lm.plugin_manager.kosell_auto_fulfill.assert_not_awaited()
        self.assertEqual(ledger.status(p).status,"UNKNOWN")

    async def test_overlapping_listener_workers_share_claim_before_lookup(self):
        from playerok.listener import ListenerManager

        event = self.paid_dispatch()
        first, _ = await self.listen()
        worker = ListenerManager(self.repo, self.mgr, self.perms, plugin_manager=self.lm.plugin_manager,
                                 customer_delivery=self.lm.customer_delivery)
        self.addAsyncCleanup(worker.stop_all)
        ready = asyncio.get_running_loop().create_future()

        async def stream(on_deal, on_message=None):
            ready.set_result(on_deal)
            await asyncio.Event().wait()

        self.client.run_deal_events = stream
        self.assertTrue(await worker.start(self.ctx1, self.source))
        second = await asyncio.wait_for(ready, 3)
        started, release = asyncio.Event(), asyncio.Event()

        async def lookup(*args):
            started.set()
            await release.wait()
            return False

        self.lm.plugin_manager.is_kosell_mapped = AsyncMock(side_effect=lookup)
        task = asyncio.create_task(first(event))
        try:
            await asyncio.wait_for(started.wait(), 5)
            self.assertEqual(self.route_claims(), ["fulfillment_hold"])
            await asyncio.wait_for(second(event), 5)
        finally:
            release.set()
            await task
        self.assertEqual(self.route_claims(), ["fulfillment_local"])
        self.lm.plugin_manager.is_kosell_mapped.assert_awaited_once()
        self.lm.customer_delivery.handle.assert_awaited_once()
        self.lm.plugin_manager.kosell_auto_fulfill.assert_not_awaited()

    async def test_cancelled_lookup_is_held_and_offline_mapping_dispatches_once(self):
        event = self.paid_dispatch()
        receive, _ = await self.listen()
        with patch.object(self.lm.plugin_manager, "is_kosell_mapped", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await receive(event)
        self.repo.save_kosell_offline_mapping(self.ctx1.user_id, self.source, "item", 42)
        await receive(event)
        self.lm.plugin_manager.kosell_auto_fulfill.assert_not_awaited()
        await receive(dict(event, id="offline"))
        await receive(dict(event, id="offline"))
        self.lm.plugin_manager.kosell_auto_fulfill.assert_awaited_once()
        self.lm.customer_delivery.handle.assert_not_awaited()
        self.assertCountEqual(self.route_claims(), ["fulfillment_hold", "fulfillment_kosell"])

    async def test_kosell_timeout_never_falls_back_after_mapping_removed(self):
        event = self.paid_dispatch()
        self.map_item()
        receive, _ = await self.listen()
        provider = self.lm.plugin_manager.kosell_auto_fulfill
        provider.side_effect = TimeoutError
        await receive(event)
        self.assertEqual(self.route_claims(), ["fulfillment_kosell"])
        await self.mgr.reconnect(self.ctx2, self.other)
        self.repo.prune_processed_events_batch("2099-01-01T00:00:00Z")
        self.repo.delete_kosell_mapping(self.ctx1.user_id, self.source, "item")
        await receive(event)
        await receive(dict(event, status="SENT"))
        provider.assert_awaited_once()
        self.lm.customer_delivery.handle.assert_not_awaited()

    async def test_local_unknown_cannot_switch_to_provider_same_deal_other_shop_independent(self):
        event = self.paid_dispatch()
        receive, _ = await self.listen()
        self.lm.customer_delivery.handle.return_value = "unknown"
        await receive(event)
        self.map_item()
        await receive(event)
        self.lm.customer_delivery.handle.assert_awaited_once()
        self.lm.plugin_manager.kosell_auto_fulfill.assert_not_awaited()
        self.source, self.client, self.ctx1 = self.other, self.client2, self.ctx2
        other, _ = await self.listen()
        await other(event)
        self.assertEqual(self.lm.customer_delivery.handle.await_count, 2)
        self.assertEqual(self.route_claims(), ["fulfillment_local", "fulfillment_local"])

    async def test_same_verified_account_new_connection_row_cannot_replay(self):
        event = self.paid_dispatch()
        receive, _ = await self.listen()
        await receive(event)
        await self.lm.stop_connection(self.source)
        old = self.source
        await self.mgr.disconnect(self.ctx1, old)
        self.source = await self.mgr.add_connection_async(self.ctx2, "tokA")
        self.assertNotEqual(self.source, old)
        self.ctx1 = self.ctx2.for_connection(self.source)
        self.client = await self.mgr.get_client(self.ctx1, self.source)
        self.map_item()
        receive, _ = await self.listen()
        await receive(event)
        self.lm.customer_delivery.handle.assert_awaited_once()
        self.lm.plugin_manager.kosell_auto_fulfill.assert_not_awaited()
        self.assertEqual(self.route_claims(), ["fulfillment_local"])

    def legacy_kosell_attempts(self):
        uid, cid = self.ctx1.user_id, self.source
        rental = self.repo.save_kosell_mapping(uid, cid, "item", 42, 1, "USD")
        offline = self.repo.save_kosell_offline_mapping(uid, cid, "item", 43)
        for status in ("unknown", "started", "sent"):
            for kind in ("rental", "offline"):
                deal_id = f"{kind}-{status}"
                key = (uid, cid, deal_id)
                if kind == "rental":
                    self.repo.begin_kosell_fulfillment(*key, "item", "chat", "buyer", rental, deal_id)
                    self.repo.update_kosell_fulfillment(*key, status, rental_uid="receipt" if status == "sent" else None)
                else:
                    self.repo.begin_kosell_offline_fulfillment(*key, "item", "chat", "ref", offline, deal_id)
                    self.repo.update_kosell_offline_fulfillment(*key, status, issue_id=43 if status == "sent" else None)
                yield deal_id

    async def test_legacy_journals_hold_on_active_connection(self):
        event = self.paid_dispatch()
        ids = list(self.legacy_kosell_attempts())
        receive, _ = await self.listen()
        for deal_id in ids:
            await receive(dict(event, id=deal_id))
        self.assertEqual(self.route_claims(), ["fulfillment_hold"] * len(ids))
        self.lm.customer_delivery.handle.assert_not_awaited()
        self.lm.plugin_manager.kosell_auto_fulfill.assert_not_awaited()

    async def test_legacy_journals_hold_after_readd_with_and_without_mapping(self):
        event = self.paid_dispatch()
        ids = list(self.legacy_kosell_attempts())
        old = self.source
        await self.mgr.disconnect(self.ctx1, old)
        self.source = await self.mgr.add_connection_async(self.ctx2, "tokA")
        self.assertNotEqual(old, self.source)
        self.ctx1 = self.ctx2.for_connection(self.source)
        self.client = await self.mgr.get_client(self.ctx1, self.source)
        self.assertEqual(self.route_claims(), [])
        receive, _ = await self.listen()
        self.map_item()
        for i, deal_id in enumerate(ids):
            if i == 4:
                self.repo.delete_kosell_mapping(self.ctx1.user_id, self.source, "item")
            await receive(dict(event, id=deal_id))
        self.repo.prune_processed_events_batch("2099-01-01T00:00:00Z")
        self.assertEqual(self.route_claims(), ["fulfillment_hold"] * len(ids))
        self.lm.customer_delivery.handle.assert_not_awaited()
        self.lm.plugin_manager.kosell_auto_fulfill.assert_not_awaited()

    async def test_legacy_journals_do_not_hold_another_verified_account(self):
        event = self.paid_dispatch()
        ids = list(self.legacy_kosell_attempts())
        await self.mgr.disconnect(self.ctx1, self.source)
        self.source, self.client, self.ctx1 = self.other, self.client2, self.ctx2
        receive, _ = await self.listen()
        await receive(dict(event, id=ids[0]))
        self.map_item()
        await receive(dict(event, id=ids[1]))
        self.lm.customer_delivery.handle.assert_awaited_once()
        self.lm.plugin_manager.kosell_auto_fulfill.assert_awaited_once()
        self.assertCountEqual(self.route_claims(), ["fulfillment_local", "fulfillment_kosell"])

    async def test_prior_local_attempt_blocks_new_provider_and_stale_handler(self):
        event = self.paid_dispatch()
        self.map_item()
        self.repo.begin_customer_delivery(self.ctx1.user_id, "exact", "item", "chat",
                                          "fixture", "*", self.source)
        receive, _ = await self.listen()
        await receive(event)
        self.assertEqual(self.route_claims(), ["fulfillment_hold"])
        self.lm.customer_delivery.handle.assert_not_awaited()
        self.lm.plugin_manager.kosell_auto_fulfill.assert_not_awaited()

    async def test_uncertain_mapping_or_identity_never_dispatches(self):
        event = self.paid_dispatch()
        self.map_item()
        receive, _ = await self.listen()
        await receive(dict(event, paid_at=None))
        await receive(dict(event, id="another", playerok_deal_id="different"))
        await receive(dict(event, id="incoming", direction="IN"))
        self.assertEqual(self.route_claims(), ["fulfillment_hold", "fulfillment_hold"])
        self.lm.customer_delivery.handle.assert_not_awaited()
        self.lm.plugin_manager.kosell_auto_fulfill.assert_not_awaited()

    async def test_event_handlers_keep_origin_when_ui_switches(self):
        self.lm.event_workflows = AsyncMock()
        self.lm.plugin_manager = AsyncMock()
        self.lm.plugin_manager.is_kosell_mapped.return_value = False
        self.lm.plugin_manager.kosell_auto_fulfill.return_value = {"status": "not_mapped"}
        on_deal, on_message = await self.listen()
        self.assertTrue(self.ctx1.scope.set_active_connection(self.other))
        await on_message({"id": "message", "chat_id": "chat"})
        paid = dict(deal("shared", "PAID"), item_id="item", chat_id="chat", review={"rating": 5})
        await on_deal(paid)
        await on_deal(dict(paid, status="SENT", review=None))

        replies, confirm = self.lm.auto_replies, self.lm.auto_confirm
        for handler, count in (
            (replies.handle_incoming, 1), (replies.handle_review, 1),
            (replies.handle_paid, 1), (replies.handle_deal_event, 1),
            (self.lm.customer_delivery.handle, 1), (confirm.handle_delivered, 1), (confirm.handle, 1),
            (self.lm.plugin_manager.kosell_auto_fulfill, 0),
            (confirm.requires_external_verification, 2), (self.lm.event_workflows.handle_deal, 2),
        ):
            with self.subTest(handler=handler):
                self.assertEqual(handler.await_count, count)
                for call in handler.await_args_list:
                    ctx = call.args[0]
                    self.assertEqual((ctx.user_id, ctx.scope.connection_id), (self.ctx1.user_id, self.source))
                    if len(call.args) == 3:
                        self.assertIs(call.args[1], self.client)
        self.assertEqual(self.perms.authorize_basic(A).scope.connection_id, self.other)
        self.assertIsNone(self.ctx2.scope.get_deal_by_playerok_id("shared"))

    async def test_chat_hits_and_misses_are_local_to_connection(self):
        self.client.list_chats = AsyncMock(return_value={"items": [{"id": "first", "deal_ids": ["hit"]}]})
        self.client2.list_chats = AsyncMock(return_value={"items": [{"id": "second", "deal_ids": ["hit", "miss"]}]})
        for key, expected in (("hit", "first"), ("miss", None)):
            with self.subTest(key=key):
                payload = {"id": key}
                self.assertEqual(await self.lm._resolve_chat(self.ctx1, self.client, payload), expected)
                self.assertEqual(await self.lm._resolve_chat(self.ctx2, self.client2, payload), "second")

    async def test_blocked_during_event_cannot_confirm_or_reply(self):
        on_deal, on_message = await self.listen()
        self.lm.plugin_manager = AsyncMock()
        self.lm.plugin_manager.is_kosell_mapped.return_value = False
        self.lm.plugin_manager.kosell_auto_fulfill.return_value = {"status": "not_mapped"}

        async def revoke(*args):
            self.users.set_blocked(OWNER, self.ctx1.user_id, True)
            return "sent"

        self.lm.customer_delivery.handle.side_effect = revoke
        await on_deal(dict(deal("paid", "PAID"), chat_id="chat", item_id="item"))
        await on_message({"id": "message", "chat_id": "chat"})
        self.lm.customer_delivery.handle.assert_awaited_once()
        self.lm.plugin_manager.kosell_auto_fulfill.assert_not_awaited()
        self.lm.auto_confirm.handle_delivered.assert_not_awaited()
        self.lm.auto_replies.handle_incoming.assert_not_awaited()

    async def test_disabled_during_event_cannot_deliver_or_confirm(self):
        on_deal, _ = await self.listen()

        async def disable(*args, **kwargs):
            self.ctx1.scope.set_connection_status(self.source, "disabled")

        self.lm.auto_replies.handle_paid.side_effect = disable
        await on_deal(dict(deal("paid", "PAID"), chat_id="chat", item_id="item"))
        self.lm.auto_replies.handle_paid.assert_awaited_once()
        self.lm.customer_delivery.handle.assert_not_awaited()
        self.lm.auto_confirm.handle_delivered.assert_not_awaited()

    def seed_receipt(self):
        from modules.auto_confirm import AutoConfirm
        from modules.customer_delivery import CustomerDelivery

        self.ctx1.scope.update_settings({"auto_confirm_enabled": True})
        self.client.verified_account_id = lambda: "acc-tokA"
        self.lm.auto_confirm = AutoConfirm(CustomerDelivery(
            self.secrets, self.repo, perms=self.perms, manager=self.mgr))
        self.ctx1.scope.set_customer_delivery_item("*", "fixture")
        did, _ = self.repo.begin_customer_delivery(self.ctx1.user_id, "paid", "item", "chat",
                                                   "fixture", "*", self.source)
        self.repo.finish_customer_delivery(did, self.ctx1.user_id, "sent", connection_id=self.source)

    async def test_current_receipt_allows_only_read_only_review(self):
        self.seed_receipt()
        event = dict(deal("paid", "PAID"), chat_id="chat", item_id="item")
        self.client.get_deal = AsyncMock(return_value=event)
        self.lm.customer_delivery.handle.return_value = "sent"
        on_deal, _ = await self.listen()
        await on_deal(event)
        self.client.get_deal.assert_awaited_once_with("paid")
        self.assertFalse(self.ctx1.scope.has_event("auto_confirm_delivery_verified", "paid"))
        self.assertEqual(self.ctx1.scope.get_deal_by_playerok_id("paid").status, "PAID")

    async def test_rekey_during_final_read_cannot_ingest_confirmation(self):
        self.seed_receipt()
        self.ctx1.scope.record_deal("paid", "PAID", "fixture", 100, item_id="item")

        async def rotate(_):
            connection = self.ctx1.scope.get_connection(self.source)
            self.assertTrue(self.ctx1.scope.replace_connection_credentials_ref(
                self.source, connection.credentials_ref, "replacement", verified_id=connection.playerok_account_id))
            return dict(deal("paid", "CONFIRMED"), chat_id="chat", item_id="item")

        self.client.get_deal = AsyncMock(side_effect=rotate)
        self.assertFalse(await self.lm._sync_review(self.ctx1, self.client, "paid", "item", paid=True))
        self.client.get_deal.assert_awaited_once()
        self.assertEqual(self.ctx1.scope.get_deal_by_playerok_id("paid").status, "PAID")

    async def test_sent_review_rekey_during_read_cannot_ingest_confirmation(self):
        self.seed_receipt()
        self.ctx1.scope.record_deal("paid", "SENT", "fixture", 100, item_id="item")
        async def rotate(_):
            connection = self.ctx1.scope.get_connection(self.source)
            self.assertTrue(self.ctx1.scope.replace_connection_credentials_ref(
                self.source, connection.credentials_ref, "replacement", verified_id=connection.playerok_account_id))
            return dict(deal("paid", "CONFIRMED"), chat_id="chat", item_id="item")
        self.client.get_deal = AsyncMock(side_effect=rotate)
        self.assertFalse(await self.lm._sync_review(self.ctx1, self.client, "paid", "item", paid=False))
        self.client.get_deal.assert_awaited_once()
        self.assertEqual(self.ctx1.scope.get_deal_by_playerok_id("paid").status, "SENT")

    async def test_sent_review_binding_guard_rejects_rekey_at_record_boundary(self):
        self.seed_receipt()
        self.ctx1.scope.record_deal("paid", "SENT", "fixture", 100, item_id="item")
        self.client.get_deal = AsyncMock(return_value=dict(deal("paid", "CONFIRMED"), chat_id="chat", item_id="item"))
        scope_type=type(self.ctx1.scope)
        original=scope_type.record_deal
        def rotate_before_record(scope, *args, **kwargs):
            connection = self.ctx1.scope.get_connection(self.source)
            self.assertTrue(self.ctx1.scope.replace_connection_credentials_ref(
                self.source, connection.credentials_ref, "replacement", verified_id=connection.playerok_account_id))
            return original(scope, *args, **kwargs)
        with patch.object(scope_type, "record_deal", rotate_before_record):
            self.assertFalse(await self.lm._sync_review(self.ctx1, self.client, "paid", "item", paid=False))
        self.assertEqual(self.ctx1.scope.get_deal_by_playerok_id("paid").status, "SENT")

    async def test_rekey_after_callback_does_not_promote_old_success(self):
        self.client.get_deal = AsyncMock()
        on_deal, _ = await self.listen()

        async def rotate(*args):
            self.seed_receipt()
            connection = self.ctx1.scope.get_connection(self.source)
            self.assertTrue(self.ctx1.scope.replace_connection_credentials_ref(
                self.source, connection.credentials_ref, "replacement", verified_id=connection.playerok_account_id))
            return "sent"

        self.lm.customer_delivery.handle.side_effect = rotate
        await on_deal(dict(deal("paid", "PAID"), chat_id="chat", item_id="item"))
        self.lm.customer_delivery.handle.assert_awaited_once()
        self.assertEqual(self.ctx1.scope.get_connection(self.source).credentials_ref, "replacement")
        self.assertFalse(self.ctx1.scope.has_event("auto_confirm_delivery_verified", "paid"))
        self.client.get_deal.assert_not_awaited()

    async def test_replaced_client_cannot_dispatch_late_message(self):
        _, on_message = await self.listen()
        await self.mgr.reconnect(self.ctx1, self.source)
        await on_message({"id": "late", "chat_id": "chat"})
        self.lm.auto_replies.handle_incoming.assert_not_awaited()

    async def test_missing_or_foreign_connection_cannot_start(self):
        for invalid in (None, self.cid[B]):
            with self.subTest(connection=invalid):
                self.assertFalse(await self.lm.start(self.ctx1, invalid))
