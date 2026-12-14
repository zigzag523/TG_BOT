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
        self.customer_delivery = CustomerDelivery(self.secrets, self.repo)
        template_ref = self.secrets.put(self.ctx.user_id, "secret-template-data")
        self.ctx.scope.set_customer_delivery_item("*", template_ref)
        self.service = object.__new__(BotService)
        self.service.perms = self.perms
        self.service.customer_delivery = self.customer_delivery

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
