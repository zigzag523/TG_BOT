"""Offline SDK integration. No live credentials or requests."""
import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from PlayerokAPI import Account
from PlayerokAPI.updater.listener import Listener

from core.connections import ClientAuthError, ClientForbidden, ClientRateLimited, ClientTransientError
from playerok.client import PlayerokClientFactory
from tests.test_connect_flow import KEY


class TestSdkKey(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with patch("PlayerokAPI.Account", Account):
            self.client = await PlayerokClientFactory().create(KEY)
        self.addAsyncCleanup(self.client.close)
        self.sdk = self.client._account

    async def test_v2_account_items_deals_chats_and_listener(self):
        calls = []

        async def send(request, **kwargs):
            self.assertEqual(str(request.url), "https://public-api.playerok.com/v2/graphql")
            self.assertEqual(request.headers["Authorization"], "Bearer " + KEY)
            op = json.loads(request.content)["operationName"]
            calls.append(op)
            page = {"edges": [], "pageInfo": {"hasNextPage": False}, "totalCount": 0}
            viewer = {"id": "seller", "username": "shop", "balance": {"value": 10, "available": 10, "frozen": 0}}
            return httpx.Response(200, request=request, json={"data": {
                "viewer": viewer, "items": page, "deals": page, "chats": page, "transactions": page,
                "chat": {"id": "chat"}, "chatMessages": page,
            }})

        self.assertFalse(self.sdk.http.client.follow_redirects)
        with patch.object(self.sdk.http.client, "send", send):
            self.assertEqual(await self.client.whoami(), "seller")
            self.assertEqual((await self.client.get_account_snapshot())["username"], "shop")
            self.assertEqual(float((await self.client.get_balance())["available"]), 10)
            await self.client.list_my_items(None, None)
            await self.client.list_my_deals()
            await self.client.list_chats()
            self.assertEqual((await self.client.get_chat("chat"))["messages"], [])
            await self.client.list_transactions()
            with patch.object(Listener, "run", new_callable=AsyncMock) as run:
                await self.client.run_deal_events(AsyncMock(), AsyncMock())
                run.assert_awaited_once()
            self.assertEqual(self.sdk.ws.url, "wss://public-api.playerok.com/v2/graphql")
            self.assertEqual(self.sdk.ws._init_params()["Authorization"], "Bearer " + KEY)
        self.assertTrue({"viewer", "viewerBalance", "MyItemsWithMetrics", "DealsWithUpdatedAt", "Chats"} <= set(calls))

    async def test_statuses_do_not_replay_or_leak(self):
        for status, kind in [(401, ClientAuthError), (403, ClientForbidden),
                             (503, ClientTransientError), (429, ClientRateLimited)]:
            async def send(request, **kwargs):
                return httpx.Response(status, request=request, json={"message": KEY})
            with patch.object(self.sdk.http.client, "send", side_effect=send) as transport:
                with self.assertRaises(kind) as result:
                    await self.client.whoami()
                self.assertEqual(transport.await_count, 2 if status == 503 else 1)  # SDK short viewer fallback
                self.assertNotIn(KEY, str(result.exception))

    async def test_foreign_socket_gets_no_init_frame(self):
        from types import SimpleNamespace
        socket = AsyncMock()
        socket.request = SimpleNamespace(headers={"Host": "example.org"}, path="/v2/graphql")
        with patch("websockets.asyncio.client.connect.__await__", lambda _: self._socket(socket).__await__()):
            with self.assertRaises(ClientAuthError):
                await self.sdk.ws._connect()
        socket.send.assert_not_awaited()
        socket.close.assert_awaited_once()

    async def _socket(self, value):
        return value
