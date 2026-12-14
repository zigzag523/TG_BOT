from __future__ import annotations

import asyncio
import unittest

from bot.service import BotService
from core.permissions import Feature
from database.models import Plan
from tests.base import A, B, Base


class TestMiniAppItemOrganizationStage95(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.START)
        self.connection_id = self.connect_test_account(A, "catalog-organization")
        self.scope_a = self.perms.authorize(A, Feature.ITEMS_LIST).for_connection(self.connection_id).scope
        self.scope_a.items_cache_upsert([{"id": "own-item", "name": "Own item", "status": "APPROVED"}])
        self.service = object.__new__(BotService)
        self.service.perms = self.perms

    def test_save_folder_tags_note_favorite(self):
        result = asyncio.run(self.service.miniapp_item_organization_save(A, "own-item", {
            "name": "Own item", "folder": "Accounts", "tags": ["ready", "gmail"],
            "note": "Checked", "favorite": True,
        }))
        self.assertEqual(result["item"]["folder"], "Accounts")
        self.assertEqual(result["item"]["tags"], ["ready", "gmail"])
        self.assertTrue(result["item"]["favorite"])
        listing = asyncio.run(self.service.miniapp_item_organization(A))
        self.assertEqual(listing["favorites_count"], 1)

    def test_non_cached_or_foreign_item_is_rejected(self):
        with self.assertRaises(ValueError):
            asyncio.run(self.service.miniapp_item_organization_save(A, "unknown", {
                "name": "Unknown", "folder": "", "tags": [], "note": "", "favorite": False,
            }))
        self.give(B, Plan.START)
        with self.assertRaises(ValueError):
            asyncio.run(self.service.miniapp_item_organization_save(B, "own-item", {
                "name": "Own item", "folder": "", "tags": [], "note": "", "favorite": False,
            }))


if __name__ == "__main__":
    unittest.main()
