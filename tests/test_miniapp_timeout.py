"""Mini App: зависший HTTP-обработчик ограничен таймаутом и отменяется."""
from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from config import Config
from tests.test_miniapp_server import FakeService, TOKEN, signed_init_data


class MiniAppTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config = Config(db_path=":memory:", owner_telegram_id=1, license_pepper="p" * 32,
                             telegram_bot_token=TOKEN, mini_app_auth_max_age_seconds=3600)
        self.service = FakeService()
        self.client = TestClient(TestServer(create_app(self.config, self.service)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def test_slow_handler_is_cancelled_and_returns_504(self):
        cancelled = asyncio.Event()

        async def slow(_telegram_id):
            try:
                await asyncio.sleep(5)
                return {"unexpected": True}
            except asyncio.CancelledError:
                cancelled.set()
                raise

        self.service.miniapp_operations = slow
        headers = {"Authorization": "tma " + signed_init_data()}
        with patch("bot.miniapp.server.MINIAPP_REQUEST_TIMEOUT_SECONDS", 0.05):
            response = await self.client.get("/api/operations", headers=headers)
        self.assertEqual(response.status, 504)
        body = await response.json()
        self.assertEqual(body["error"], "request_timeout")
        await asyncio.wait_for(cancelled.wait(), timeout=1)


if __name__ == "__main__":
    unittest.main()
