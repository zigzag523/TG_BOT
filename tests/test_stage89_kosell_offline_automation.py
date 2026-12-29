from __future__ import annotations

import asyncio
import json
import unittest

from cryptography.fernet import Fernet
from pathlib import Path

from core.permissions import Feature
from database.models import Plan
from core.secret_store import EncryptedFileSecretStore
from modules.plugin_manager import PluginManager, PluginError
from tests.base import A, Base


class TestKOSellOfflineAutomationStage89(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.connection_id = self.connect_test_account(A, "kosell-offline-stage89")
        self.ctx = self.perms.authorize(A, Feature.PLUGINS).for_connection(self.connection_id)
        self.plugins = PluginManager(
            self.repo,
            EncryptedFileSecretStore(Path(self.tmp.name) / "secrets", Fernet.generate_key()),
        )
        self.repo.save_kosell_offline_mapping(self.ctx.user_id, self.connection_id, "offline-listing", 77)
        self.ctx.scope.record_deal(
            "offline-deal", "PAID", "Offline account", 100, item_id="offline-listing",
            paid_at="2026-12-01T12:00:00Z", buyer_id="buyer-private-1",
        )
        self.deal = {
            "direction": "OUT", "status": "PAID", "item_id": "offline-listing",
            "playerok_deal_id": "offline-deal", "chat_id": "chat-77", "buyer_id": "buyer-private-1",
        }

    def test_quantity_blocks_offline_recovery_and_rental(self):
        class Playerok:
            async def get_deal(self, deal_id):
                return {"id": deal_id, "direction": "OUT", "status": "PAID", "quantity": 0}

        self.plugins._kosell = lambda ctx: self.fail("provider must not be contacted")
        client = Playerok()
        for method in (self.plugins.kosell_auto_fulfill, self.plugins.kosell_offline_auto_fulfill):
            result = asyncio.run(method(self.ctx, client, dict(self.deal, quantity={})))
            self.assertEqual(result["status"], "needs_review")
        self.assertEqual(asyncio.run(self.plugins.kosell_auto_fulfill(self.ctx, client, self.deal))["status"],
                         "needs_review")
        key = (self.ctx.user_id, self.connection_id, "offline-deal")
        self.assertIsNone(self.repo.get_kosell_offline_fulfillment(*key))
        mapping = self.repo.get_kosell_offline_mapping(self.ctx.user_id, self.connection_id, "offline-listing")
        self.repo.begin_kosell_offline_fulfillment(*key, "offline-listing", "chat-77", "buyer", mapping, "op")
        before = self.repo.get_kosell_offline_fulfillment(*key)
        result = asyncio.run(self.plugins.kosell_offline_resume_fulfillment(self.ctx, client, "offline-deal"))
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(self.repo.get_kosell_offline_fulfillment(*key), before)
        self.repo.save_kosell_mapping(self.ctx.user_id, self.connection_id, "offline-listing", 123, 24, "RUB")
        result = asyncio.run(self.plugins.kosell_auto_fulfill(self.ctx, client, self.deal))
        self.assertEqual(result["status"], "needs_review")
        self.assertIsNone(self.repo.get_kosell_fulfillment(*key))

    def test_offline_issue_is_customer_scoped_delivered_once_and_secrets_not_persisted(self):
        class Provider:
            issue_calls = 0
            buyer_refs = []
            operation_keys = []

            async def offline_issue(self, product_id, buyer_ref, operation_key):
                self.issue_calls += 1
                self.buyer_refs.append(buyer_ref)
                self.operation_keys.append(operation_key)
                return {"committed": True, "data": {"issue": {"id": 901}}}

            async def offline_issue_details(self, issue_id, buyer_ref):
                return {"account": {"login": "private-login", "password": "private-password"}}

        class Playerok:
            async def get_deal(self, deal_id):
                return {"id": deal_id, "direction": "OUT", "status": "PAID"}

            sent = []

            async def send_message(self, chat_id, message):
                self.sent.append((chat_id, message))

        provider, playerok = Provider(), Playerok()
        self.plugins._kosell = lambda _ctx: provider
        first = asyncio.run(self.plugins.kosell_auto_fulfill(self.ctx, playerok, self.deal))
        replay = asyncio.run(self.plugins.kosell_auto_fulfill(self.ctx, playerok, self.deal))

        self.assertEqual(first["status"], "sent")
        self.assertEqual(replay["status"], "duplicate")
        self.assertEqual(provider.issue_calls, 1)
        self.assertEqual(len(playerok.sent), 1)
        self.assertIn("private-login", playerok.sent[0][1])
        self.assertIn("private-password", playerok.sent[0][1])
        self.assertNotIn("buyer-private-1", provider.buyer_refs[0])
        self.assertTrue(provider.buyer_refs[0].startswith("po_"))
        row = self.repo.get_kosell_offline_fulfillment(self.ctx.user_id, self.connection_id, "offline-deal")
        self.assertEqual(row["status"], "sent")
        self.assertEqual(row["issue_id"], 901)
        self.assertNotIn("private-login", json.dumps(row))
        self.assertNotIn("private-password", json.dumps(row))

    def test_unknown_provider_attempt_reconciles_with_same_uuid(self):
        class Provider:
            calls = 0
            keys = []

            async def offline_issue(self, product_id, buyer_ref, operation_key):
                self.calls += 1
                self.keys.append(operation_key)
                if self.calls == 1:
                    raise PluginError("network_unknown", "unknown")
                return {"committed": True, "issue": {"issue_id": 902}}

            async def offline_issue_attempt(self, operation_key, buyer_ref):
                self.keys.append(operation_key)
                return {"committed": False}

            async def offline_issue_details(self, issue_id, buyer_ref):
                return {"data": {"credentials": {"username": "login-2", "password": "pass-2"}}}

        class Playerok:
            async def get_deal(self, deal_id):
                return {"id": deal_id, "direction": "OUT", "status": "PAID"}

            sent = []

            async def send_message(self, chat_id, message):
                self.sent.append(message)

        provider, playerok = Provider(), Playerok()
        self.plugins._kosell = lambda _ctx: provider
        first = asyncio.run(self.plugins.kosell_auto_fulfill(self.ctx, playerok, self.deal))
        second = asyncio.run(self.plugins.kosell_auto_fulfill(self.ctx, playerok, self.deal))

        self.assertEqual(first["status"], "unknown")
        self.assertEqual(second["status"], "sent")
        self.assertEqual(provider.calls, 2)
        self.assertEqual(len(set(provider.keys)), 1)
        self.assertEqual(len(playerok.sent), 1)

    def test_uncertain_playerok_message_is_never_sent_twice(self):
        class Provider:
            issue_calls = 0

            async def offline_issue(self, product_id, buyer_ref, operation_key):
                self.issue_calls += 1
                return {"committed": True, "issue_id": 903}

            async def offline_issue_details(self, issue_id, buyer_ref):
                return {"login": "login-3", "password": "pass-3"}

        class Playerok:
            async def get_deal(self, deal_id):
                return {"id": deal_id, "direction": "OUT", "status": "PAID"}

            calls = 0

            async def send_message(self, chat_id, message):
                self.calls += 1
                raise RuntimeError("response dropped")

        provider, playerok = Provider(), Playerok()
        self.plugins._kosell = lambda _ctx: provider
        first = asyncio.run(self.plugins.kosell_auto_fulfill(self.ctx, playerok, self.deal))
        second = asyncio.run(self.plugins.kosell_auto_fulfill(self.ctx, playerok, self.deal))

        self.assertEqual(first["status"], "unknown")
        self.assertEqual(second["status"], "unknown")
        self.assertEqual(provider.issue_calls, 1)
        self.assertEqual(playerok.calls, 1)

    def test_delivery_falls_back_to_customer_scoped_current_account(self):
        class Provider:
            async def offline_issue(self, product_id, buyer_ref, operation_key):
                return {"committed": True, "issue_id": 904}

            async def offline_issue_details(self, issue_id, buyer_ref):
                return {"issue": {"id": issue_id, "status": "active"}}

            async def offline_account(self, product_id, buyer_ref):
                return {"data": {"issue_id": 904, "account": {"email": "fallback-login", "password": "fallback-pass"}}}

        class Playerok:
            async def get_deal(self, deal_id):
                return {"id": deal_id, "direction": "OUT", "status": "PAID"}

            sent = []

            async def send_message(self, chat_id, message):
                self.sent.append(message)

        provider, playerok = Provider(), Playerok()
        self.plugins._kosell = lambda _ctx: provider
        result = asyncio.run(self.plugins.kosell_auto_fulfill(self.ctx, playerok, self.deal))
        self.assertEqual(result["status"], "sent")
        self.assertIn("fallback-login", playerok.sent[0])
        self.assertIn("fallback-pass", playerok.sent[0])

    def test_offline_mapping_is_used_when_rental_mapping_was_created_after_payment(self):
        from datetime import timedelta

        self.now += timedelta(seconds=5)
        self.repo.save_kosell_mapping(self.ctx.user_id, self.connection_id, "offline-listing", 123, 24, "RUB")
        self.assertTrue(asyncio.run(self.plugins.is_kosell_mapped(self.ctx, self.deal)))

        class Provider:
            async def offline_issue(self, product_id, buyer_ref, operation_key):
                self.assert_product = product_id
                return {"committed": True, "issue_id": 905}

            async def offline_issue_details(self, issue_id, buyer_ref):
                return {"account": {"login": "login-5", "password": "pass-5"}}

        class Playerok:
            async def get_deal(self, deal_id):
                return {"id": deal_id, "direction": "OUT", "status": "PAID"}

            sent = []

            async def send_message(self, chat_id, message):
                self.sent.append(message)

        provider, playerok = Provider(), Playerok()
        self.plugins._kosell = lambda _ctx: provider
        result = asyncio.run(self.plugins.kosell_auto_fulfill(self.ctx, playerok, self.deal))
        self.assertEqual(result["status"], "sent")
        self.assertEqual(provider.assert_product, 77)

    def test_uncommitted_subscription_purchase_is_not_recorded_as_success(self):
        class Provider:
            async def offline_subscription_purchase(self, quote_id, operation_key):
                return {"committed": False, "status": "not_paid"}

        self.plugins._kosell = lambda _ctx: Provider()
        operation_key = "56565656-5656-4565-8565-565656565656"
        with self.assertRaises(PluginError) as error:
            asyncio.run(self.plugins.kosell_offline_subscription_purchase(self.ctx, "quote-not-paid", operation_key))
        self.assertEqual(error.exception.code, "subscription_not_committed")
        operations = self.repo.list_plugin_operations(self.ctx.user_id, "kosell_rentals")
        operation = next(row for row in operations if row["operation_key"] == operation_key)
        self.assertEqual(operation["status"], "failed")
        self.assertIn("subscription_not_committed", operation["result_json"])

    def test_customer_history_api_is_forwarded_with_search_and_limit(self):
        class Provider:
            async def offline_buyers(self, **kwargs):
                return {"buyers": [{"buyer_ref": "po_opaque", "issues_count": 2}], "cursor": None, **kwargs}

        provider = Provider()
        self.plugins._kosell = lambda _ctx: provider
        result = asyncio.run(self.plugins.kosell_offline_buyers(self.ctx, search="po_", limit=25))
        self.assertEqual(result["buyers"][0]["buyer_ref"], "po_opaque")
        self.assertEqual(result["search"], "po_")
        self.assertEqual(result["limit"], 25)

    def test_offline_mapping_is_user_and_connection_scoped(self):
        self.assertIsNone(self.repo.get_kosell_offline_mapping(
            self.repo.find_user_by_telegram_id(A).id + 9999, self.connection_id, "offline-listing"))
        other_connection = self.connect_test_account(1002, "other-user-offline")
        with self.assertRaises(ValueError):
            self.repo.save_kosell_offline_mapping(self.ctx.user_id, other_connection, "foreign-listing", 99)


if __name__ == "__main__":
    unittest.main()
