"""Mini App key submission uses signed Telegram identity and same-origin writes."""
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from database.models import Plan
from tests.base import A, B
from tests.test_bot_service import ServiceBase
from tests.test_connect_flow import KEY
from tests.test_miniapp_server import TOKEN, signed_init_data


class TestMiniAppKey(ServiceBase, unittest.IsolatedAsyncioTestCase):
    async def test_key_submission(self):
        self.give(A, Plan.START)
        cfg = replace(self.config, telegram_bot_token=TOKEN, mini_app_url="https://panel.example")
        client = TestClient(TestServer(create_app(cfg, self.svc)))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        url = "/api/accounts/key"
        body = {"api_key": KEY, "connection_id": None}
        headers = {"Authorization": "tma " + signed_init_data(A)}
        self.assertEqual((await client.post(url, json=body)).status, 401)
        self.assertEqual((await client.post(url, headers=headers, json=body)).status, 403)
        headers["Origin"] = cfg.mini_app_url
        self.assertEqual((await client.post(url, headers=headers, json=dict(body, telegram_id=B))).status, 400)
        self.assertFalse(self.mgr.factory.calls)
        with patch("tests.test_connections.FakeClient.whoami", AsyncMock(return_value="seller")):
            response = await client.post(url, headers=headers, json=body)
        self.assertNotIn(KEY, await response.text())
        self.assertTrue((await response.json())["ok"])
        self.assertEqual(self.scope(A).list_connections()[0].playerok_account_id, "seller")
        self.assertFalse(self.scope(B).list_connections())
