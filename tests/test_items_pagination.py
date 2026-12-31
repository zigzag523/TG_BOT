"""Пагинация Mini App: тёплый переход по страницам не повторяет предыдущие страницы."""
from __future__ import annotations

import asyncio
import unittest

from bot.service import BotService
from core.permissions import Feature
from database.models import Plan
from tests.base import A
from tests.test_bot_service import ServiceBase


class _CountingItemsClient:
    def __init__(self):
        self.calls = 0

    async def list_my_items(self, status, cursor, first=20):
        self.calls += 1
        items = [{"id": f"item-{self.calls}-{i}", "name": "Товар", "price": 10,
                  "photo_url": f"https://cdn.playerok.com/{i}.jpg",
                  "status": "APPROVED", "views_counter": 1, "deals_counter": 0}
                 for i in range(first)]
        return {"items": items, "has_next": True, "end_cursor": f"cursor-{self.calls}", "total": 10_000}


class ItemsPaginationTests(ServiceBase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA, 30)
        self.shop = self.connect_test_account(A, "seller")
        self.scope = self.perms.authorize_basic(A).scope.bind(self.shop)
        self.svc = object.__new__(BotService)
        self.svc.repo, self.svc.perms = self.repo, self.perms
        self.svc._ctx = self.perms.authorize_basic
        self.svc._local_previews = {}
        self.client = _CountingItemsClient()
        ctx = self.perms.authorize(A, Feature.ITEMS_LIST).for_connection(self.shop)

        async def fake_api(_telegram_id, _feature):
            return ctx, self.shop, self.client

        self.svc._api = fake_api

    async def test_warm_page_navigation_uses_one_upstream_request_per_page(self):
        first = await self.svc.miniapp_items(A, status="ALL", page=1)
        self.assertEqual(first["items"][0]["photo_url"], "https://cdn.playerok.com/0.jpg")
        self.assertEqual(self.scope.items_cache_list()[0]["photo_url"], first["items"][0]["photo_url"])
        self.assertEqual(self.client.calls, 1)
        before = self.client.calls
        await self.svc.miniapp_items(A, status="ALL", page=2)
        self.assertEqual(self.client.calls - before, 1)
        before = self.client.calls
        await self.svc.miniapp_items(A, status="ALL", page=3)
        self.assertEqual(self.client.calls - before, 1)

    async def test_cold_jump_walks_pages_once_then_returns_to_single_requests(self):
        data = await self.svc.miniapp_items(A, status="ALL", page=5)
        self.assertEqual(self.client.calls, 5)
        self.assertEqual(data["page"], 5)
        before = self.client.calls
        await self.svc.miniapp_items(A, status="ALL", page=6)
        self.assertEqual(self.client.calls - before, 1)

    async def test_telegram_items_command_also_uses_cursor_cache(self):
        await self.svc.items_list(A, "ALL", 1)
        before = self.client.calls
        await self.svc.items_list(A, "ALL", 2)
        self.assertEqual(self.client.calls - before, 1)

    async def test_cache_is_scoped_by_status_and_expires(self):
        await self.svc.miniapp_items(A, status="APPROVED", page=1)
        before = self.client.calls
        # Другой статус не должен переиспользовать чужой курсор.
        await self.svc.miniapp_items(A, status="EXPIRED", page=1)
        self.assertEqual(self.client.calls - before, 1)
        # Истёкший кэш заставляет пройти страницы заново.
        for entry in self.svc._items_cursors.values():
            entry["expires"] = 0
        before = self.client.calls
        await self.svc.miniapp_items(A, status="APPROVED", page=2)
        self.assertEqual(self.client.calls - before, 2)


if __name__ == "__main__":
    unittest.main()
