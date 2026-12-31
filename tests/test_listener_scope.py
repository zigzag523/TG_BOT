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

        async def stream(on_deal, on_message):
            ready.set_result((on_deal, on_message))
            await asyncio.Event().wait()

        self.client.run_deal_events = stream
        self.assertTrue(await self.lm.start(self.ctx1, self.source))
        return await asyncio.wait_for(ready, 3)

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
            (self.lm.customer_delivery.handle, 2), (confirm.handle_delivered, 1), (confirm.handle, 1),
            (self.lm.plugin_manager.kosell_auto_fulfill, 1),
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
        await on_deal(dict(deal("paid", "PAID"), chat_id="chat"))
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
        await on_deal(dict(deal("paid", "PAID"), chat_id="chat"))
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
        self.seed_receipt()
        self.client.get_deal = AsyncMock()
        on_deal, _ = await self.listen()

        async def rotate(*args):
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
