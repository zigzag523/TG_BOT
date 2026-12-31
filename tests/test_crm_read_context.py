"""CRM conversation reads must never return stale buyer data after scope loss."""
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from core.connections import ClientForbidden
from core.permissions import AccessDenied, Feature
from database.models import Plan
from tests.base import A, B
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data


class CrmReadContextTests(ServiceBase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.cid = self.connect_test_account(A, "seller")
        self.other = self.connect_test_account(A, "other-seller")
        self.ctx = self.perms.authorize_basic(A).for_connection(self.cid)
        self.scope_a = self.ctx.scope
        self.scope_a.update_settings({"active_connection_id": self.cid})
        self.scope_a.record_deal("sale", "CONFIRMED", "Item", 100, buyer_id="buyer")
        self.deal = dict(id="sale", direction="OUT", buyer_id="buyer", chat_id="chat")
        self.chat = dict(id="chat", user_ids=["seller", "buyer"], texting_allowed=True,
                         messages=[{"sender_id": "buyer", "text": "Hello", "private": "hidden"}])
        self.client = SimpleNamespace(
            get_deal=AsyncMock(return_value=self.deal), get_chat=AsyncMock(return_value=self.chat),
            list_chats=AsyncMock(return_value={"items": [self.chat]}), send_message=AsyncMock())
        self.svc._api = AsyncMock(return_value=(self.ctx, self.cid, self.client))

    def switch(self):
        self.scope_a.update_settings({"active_connection_id": self.other})

    async def read(self, actor=A):
        return await self.svc.miniapp_buyer_conversation(actor, "buyer", self.cid)

    def tearDown(self):
        self.client.send_message.assert_not_awaited()

    async def deny(self, actor=A):
        with self.assertRaises((PermissionError, AccessDenied)):
            await self.read(actor)

    async def test_switch_at_chat_result_is_denied(self):
        async def changed(_):
            self.switch()
            return self.chat
        self.client.get_chat.side_effect = changed
        await self.deny()

    async def test_replaced_verified_account_is_denied(self):
        async def changed(_):
            self.scope_a.set_connection_status(self.cid, "active", "replacement")
            return self.chat
        self.client.get_chat.side_effect = changed
        await self.deny()

    async def test_disabled_shop_is_denied(self):
        async def changed(_):
            self.scope_a.set_connection_status(self.cid, "disabled")
            return self.chat
        self.client.get_chat.side_effect = changed
        await self.deny()

    async def test_rotated_opaque_ref_is_denied(self):
        async def changed(_):
            old = self.scope_a.get_connection(self.cid).credentials_ref
            self.assertTrue(self.scope_a.replace_connection_credentials_ref(
                self.cid, old, "new-synthetic-ref", verified_id="seller"))
            return self.chat
        self.client.get_chat.side_effect = changed
        await self.deny()

    async def test_entitlement_revocation_is_denied(self):
        async def changed(_):
            features = self.perms.authorize(A, Feature.NEW_MESSAGES).enabled_features
            self.assertTrue(self.repo.set_subscription_features(
                self.ctx.user_id, [f.value for f in features if f != Feature.NEW_MESSAGES]))
            return self.chat
        self.client.get_chat.side_effect = changed
        await self.deny()

    async def test_client_acquisition_switch_blocks_all_remote_reads(self):
        async def changed(*_):
            self.switch()
            return self.ctx, self.cid, self.client
        self.svc._api.side_effect = changed
        await self.deny()
        self.client.get_deal.assert_not_awaited()

    async def test_unavailable_deal_after_switch_does_not_return_history(self):
        async def changed(_):
            self.switch()
            raise ClientForbidden("synthetic")
        self.client.get_deal.side_effect = changed
        await self.deny()
        self.client.get_chat.assert_not_awaited()

    async def test_wrong_deal_after_switch_does_not_return_history(self):
        async def changed(_):
            self.switch()
            return {**self.deal, "buyer_id": "wrong"}
        self.client.get_deal.side_effect = changed
        await self.deny()
        self.client.get_chat.assert_not_awaited()

    async def test_valid_deal_after_switch_blocks_follow_on_chat(self):
        async def changed(_):
            self.switch()
            return self.deal
        self.client.get_deal.side_effect = changed
        await self.deny()
        self.client.get_chat.assert_not_awaited()

    async def test_chat_list_after_switch_blocks_follow_on_chat(self):
        self.deal["chat_id"] = ""
        async def changed(**_):
            self.switch()
            return {"items": [self.chat]}
        self.client.list_chats.side_effect = changed
        await self.deny()
        self.client.get_chat.assert_not_awaited()

    async def test_unchanged_scope_can_keep_history_only(self):
        self.client.get_deal.side_effect = ClientForbidden("synthetic")
        self.assertEqual(set(await self.read()), {"history"})

    async def test_unchanged_operator_read_then_revocation(self):
        member = self.scope_a.team_member_add(B, "operator")
        self.accept_team_invite(B, self.ctx.user_id)
        operator = self.perms.authorize(B, Feature.NEW_MESSAGES)
        self.svc._api.return_value = (operator, self.cid, self.client)
        self.assertEqual((await self.read(B))["messages"], [{"buyer": True, "text": "Hello"}])
        async def changed(_):
            self.assertTrue(self.scope_a.team_member_remove(member["id"]))
            return self.chat
        self.client.get_chat.side_effect = changed
        await self.deny(B)

    async def test_signed_existing_get_response_unchanged(self):
        config = replace(self.config, telegram_bot_token=TOKEN)
        async with TestClient(TestServer(create_app(config, self.svc))) as http:
            headers = {"Origin": str(http.make_url("/").origin()),
                       "Authorization": "tma " + signed_init_data(A)}
            url = f"/api/buyers/buyer/conversation?connection_id={self.cid}"
            response = await http.get(url, headers=headers)
            self.assertEqual(response.status, 200)
            self.assertEqual(set(await response.json()),
                             {"history", "chat_id", "texting_allowed", "messages"})
