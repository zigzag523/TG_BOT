"""Synthetic events through ListenerManager.start with two shops and real permission checks."""
import asyncio
from unittest.mock import AsyncMock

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

    async def test_replaced_client_cannot_dispatch_late_message(self):
        _, on_message = await self.listen()
        await self.mgr.reconnect(self.ctx1, self.source)
        await on_message({"id": "late", "chat_id": "chat"})
        self.lm.auto_replies.handle_incoming.assert_not_awaited()

    async def test_missing_or_foreign_connection_cannot_start(self):
        for invalid in (None, self.cid[B]):
            with self.subTest(connection=invalid):
                self.assertFalse(await self.lm.start(self.ctx1, invalid))
