import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from database.models import Plan
from tests.base import A
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data


class SellerTests(ServiceBase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.cid = self.connect_test_account(A, "seller")
        self.ctx = self.perms.authorize_basic(A).for_connection(self.cid)
        self.scope_a = self.ctx.scope
        self.scope_a.record_deal("sale", "CONFIRMED", "Item", 100, buyer_id="buyer")
        self.chat = dict(id="chat", user_ids=["seller", "buyer"], texting_allowed=True,
                         messages=[{"sender_id": "buyer", "text": "Hello", "private": "hidden"}])
        self.client = SimpleNamespace(
            get_deal=AsyncMock(return_value=dict(id="sale", direction="OUT", buyer_id="buyer", chat_id="chat")),
            get_chat=AsyncMock(return_value=self.chat), send_message=AsyncMock(),
            list_chats=AsyncMock(return_value={"items": []}))
        self.svc._api = AsyncMock(return_value=(self.ctx, self.cid, self.client))
        self.incidents = [dict(incident_key="delivery_attention", item_count=1, severity="critical")]

    async def test_repeat_alert(self):
        scope = self.scope_a
        scope.sync_seller_radar_incidents(self.incidents)
        scope.mark_seller_radar_notified(["delivery_attention"])
        scope.sync_seller_radar_incidents(self.incidents)
        self.assertFalse(scope.pending_seller_radar_notifications())
        scope.sync_seller_radar_incidents([])
        scope.sync_seller_radar_incidents(self.incidents)
        self.assertTrue(scope.pending_seller_radar_notifications())

    async def test_snapshot_failure_preserves_alert(self):
        self.scope_a.sync_seller_radar_incidents(self.incidents)
        self.svc.operations_health.snapshot = AsyncMock(side_effect=RuntimeError())
        await self.svc.miniapp_operations(A)
        self.assertTrue(self.scope_a.pending_seller_radar_notifications())

    async def test_signed_reply(self):
        config = replace(self.config, telegram_bot_token=TOKEN)
        async with TestClient(TestServer(create_app(config, self.svc))) as http:
            headers = {"Origin": str(http.make_url("/").origin()), "Authorization": "tma " + signed_init_data(A)}
            url = f"/api/buyers/buyer/conversation?connection_id={self.cid}"
            response = await http.get(url, headers=headers)
            self.assertEqual(response.status, 200)
            data = await response.json()
            self.assertEqual(data["history"][0]["item_name"], "Item")
            self.assertEqual(data["messages"][0]["text"], "Hello")
            self.assertNotIn("hidden", str(data))
            self.client.send_message.assert_not_awaited()
            body = dict(text="Здравствуйте", request_id="crm-unique-request-1",
                        buyer_id="buyer", connection_id=self.cid, confirm=True)

            async def send(**changes):
                return await http.post("/api/chats/chat/messages", headers=headers, json={**body, **changes})

            for change in (dict(confirm=False), dict(connection_id=self.cid+1), dict(buyer_id="other")):
                self.assertGreaterEqual((await send(**change)).status, 400)
            for users in (["seller", "other"], ["buyer", "seller", "other"], []):
                self.chat["user_ids"] = users
                self.assertGreaterEqual((await send()).status, 400)
            self.chat["user_ids"] = ["seller", "buyer"]
            for allowed in (False, None):
                self.chat["texting_allowed"] = allowed
                self.assertGreaterEqual((await send()).status, 400)
            self.client.send_message.assert_not_awaited()
            self.chat["texting_allowed"] = True
            self.assertEqual((await (await send()).json())["status"], "sent")
            self.assertEqual((await (await send()).json())["status"], "duplicate")
            self.client.send_message.assert_awaited_once_with("chat", "Здравствуйте")

    async def test_unverified_or_ambiguous_recipient(self):
        self.client.get_deal.return_value["chat_id"] = ""
        self.client.list_chats.return_value["items"] = [self.chat, dict(self.chat, id="other")]
        result = await self.svc.miniapp_buyer_conversation(A, "buyer", self.cid)
        self.assertNotIn("chat_id", result)
        self.assertIn("history", result)
        self.client.get_chat.assert_not_awaited()
        with self.assertRaises(PermissionError):
            await self.svc.miniapp_buyer_conversation(A, "foreign", self.cid)
        self.client.send_message.assert_not_awaited()

    async def test_unavailable_lookup_keeps_local_history(self):
        from core.connections import ClientForbidden
        self.client.get_deal.side_effect = ClientForbidden("private")
        result = await self.svc.miniapp_buyer_conversation(A, "buyer", self.cid)
        self.assertEqual(set(result), {"history"})
        self.assertEqual(result["history"][0]["item_name"], "Item")
        self.client.list_chats.assert_not_awaited()
