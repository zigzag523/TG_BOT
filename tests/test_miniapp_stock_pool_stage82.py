from __future__ import annotations

import asyncio
from pathlib import Path
import unittest

from cryptography.fernet import Fernet

from bot.service import BotService
from core.permissions import Feature
from core.secret_store import EncryptedFileSecretStore
from database.models import Plan
from modules.customer_delivery import CustomerDelivery
from tests.base import A, Base


class TestMiniAppStockPoolStage82(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.connection_id = self.connect_test_account(A, "stage82-miniapp-stock")
        self.ctx = self.perms.authorize(A, Feature.AUTO_DELIVERY).for_connection(self.connection_id)
        self.secrets = EncryptedFileSecretStore(Path(self.tmp.name) / "secrets", Fernet.generate_key().decode())
        self.customer_delivery = CustomerDelivery(self.secrets, self.repo, perms=self.perms, manager=self.delivery_manager())
        template_ref = self.secrets.put(self.ctx.user_id, "secret-template-data")
        self.ctx.scope.set_customer_delivery_item("*", template_ref)
        self.service = object.__new__(BotService)
        self.service.perms = self.perms
        self.service.customer_delivery = self.customer_delivery

    def test_verified_reconnect_moves_template_stock_and_profile_only_for_same_shop(self):
        scope = self.ctx.scope
        asyncio.run(self.customer_delivery.add_stock(self.ctx, "*", ["PRIVATE-CODE"]))
        scope.record_deal("done", "CONFIRMED", "Товар", 100, buyer_id="buyer-42")
        scope.buyer_profile_save("buyer-42", "vip", [], "shop note")
        scope.disable_connection_and_take_credentials_ref(self.connection_id)
        self.assertFalse(asyncio.run(self.service.miniapp_delivery_state(A))["available"])
        other = self.connect_test_account(A, "different-shop")
        self.assertEqual(asyncio.run(self.service.miniapp_delivery_state(A))["templates"], [])
        self.assertEqual(scope.bind(other).buyer_crm_list(), [])
        scope.disable_connection_and_take_credentials_ref(other)
        restored = self.connect_test_account(A, "stage82-miniapp-stock")
        state = asyncio.run(self.service.miniapp_delivery_state(A))
        self.assertEqual(state["templates"][0]["pool"]["available"], 1)
        self.assertNotIn("PRIVATE-CODE", repr(state))
        self.assertEqual(scope.bind(restored).buyer_crm_list()[0]["note"], "shop note")
        self.assertEqual(scope.customer_delivery_stock_summary(), [])

    def test_slow_playerok_does_not_hide_local_templates_or_buyers(self):
        from unittest.mock import patch

        self.service.repo = self.repo
        self.ctx.scope.record_deal("done", "CONFIRMED", "Товар", 100, buyer_id="buyer-42")
        self.ctx.scope.record_deal("legacy", "CONFIRMED", "Товар", 200)
        self.ctx.scope.set_customer_delivery_item("old", self.secrets.put(self.ctx.user_id, "private-data"))
        calls = []

        class Client:
            async def get_item(self, key):
                calls.append(key)
                await asyncio.sleep(60)

            get_deal = get_item

        async def api(*args):
            return self.ctx, self.connection_id, Client()

        self.service._api = api
        with (patch("bot.services.delivery_ops.NAME_LOOKUP_SECONDS", 0.1),
              patch("bot.services.buyer_ops.CRM_LOOKUP_SECONDS", 0.1)):
            delivery = asyncio.run(asyncio.wait_for(self.service.miniapp_delivery_state(A), 2))
            buyers = asyncio.run(asyncio.wait_for(self.service.miniapp_buyers(A), 2))
        self.assertEqual(calls, ["old", "legacy"])
        self.assertEqual({item["item_id"] for item in delivery["templates"]}, {"*", "old"})
        self.assertNotIn("private-data", repr(delivery))
        self.assertEqual(buyers["items"][0]["buyer_id"], "buyer-42")
        self.assertEqual(buyers["coverage"]["without_buyer"], 1)
        self.assertFalse(self.ctx.scope.get_settings().get("buyer_crm_sync_at"))

    def test_miniapp_stock_state_exposes_only_safe_inventory_metadata(self):
        asyncio.run(self.customer_delivery.add_stock(self.ctx, "*", ["UNIQUE-CODE-1", "UNIQUE-CODE-2"]))
        result = asyncio.run(self.service.miniapp_delivery_state(A))
        template = result["templates"][0]
        self.assertEqual(template["pool"]["available"], 2)
        self.assertEqual(len(template["available_stock"]), 2)
        self.assertNotIn("secret_ref", repr(result))
        self.assertNotIn("UNIQUE-CODE", repr(result))

    def test_miniapp_resolves_old_template_id_to_owned_product_name(self):
        template_ref = self.secrets.put(self.ctx.user_id, "private-payload")
        self.ctx.scope.set_customer_delivery_item("old-item-1", template_ref)

        class Client:
            async def get_item(self, item_id):
                return {"id": item_id, "name": "Старый товар с названием", "price": 500,
                        "status": "APPROVED"}

        async def api(telegram_id, feature):
            self.assertEqual(telegram_id, A)
            from core.permissions import Feature
            self.assertEqual(feature, Feature.AUTO_DELIVERY)
            return self.ctx, self.connection_id, Client()

        self.service._api = api
        result = asyncio.run(self.service.miniapp_delivery_state(A))
        template = next(row for row in result["templates"] if row["item_id"] == "old-item-1")
        self.assertEqual(template["label"], "Старый товар с названием")
        self.assertEqual(self.ctx.scope.items_cache_names(["old-item-1"]),
                         {"old-item-1": "Старый товар с названием"})
        self.assertNotIn("private-payload", repr(result))

    def test_miniapp_clear_removes_only_unused_stock(self):
        asyncio.run(self.customer_delivery.add_stock(self.ctx, "*", ["UNUSED-1", "UNUSED-2", "RESERVED-1"]))
        self.repo.begin_customer_delivery(
            self.ctx.user_id, "deal-1", "actual-item", "chat-1", self.ctx.scope.get_customer_delivery_item("*")["secret_ref"],
            "*", self.connection_id,
        )
        result = asyncio.run(self.service.miniapp_delivery_stock_clear(A, "*"))
        self.assertEqual(result["removed"], 2)
        state = asyncio.run(self.service.miniapp_delivery_state(A))
        pool = state["templates"][0]["pool"]
        self.assertEqual((pool["available"], pool["reserved"]), (0, 1))
        self.assertEqual(state["templates"][0]["available_stock"], [])

    def test_clear_rejects_non_pool_template(self):
        with self.assertRaises(ValueError):
            asyncio.run(self.service.miniapp_delivery_stock_clear(A, "missing-template"))


if __name__ == "__main__":
    unittest.main()
