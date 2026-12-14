from __future__ import annotations

import asyncio
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet

from core.permissions import Feature
from core.identifiers import is_uuid
from core.secret_store import EncryptedFileSecretStore, SecretNotFound
from database.models import Plan
from modules.plugin_manager import KOSellClient, PluginManager, PluginError
from modules.telegram_stars import TelegramStarsPayments
from tests.base import A, B, Base


class TestPluginManagerStage87(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.secrets = EncryptedFileSecretStore(Path(self.tmp.name) / "secrets", Fernet.generate_key())
        self.plugins = PluginManager(self.repo, self.secrets)
        self.ctx = self.perms.authorize(A, Feature.PLUGINS)

    def test_password_rotation_and_full_logout_are_one_shot(self):
        class Fake:
            calls = []
            async def rotate_password(self, uid):
                self.calls.append(("rotate", uid)); return {"status": "started"}
            async def full_logout(self, uid):
                self.calls.append(("logout", uid)); return {"status": "started"}
        fake = Fake()
        self.plugins._kosell = lambda ctx: fake
        rotate_key = "66666666-6666-4666-8666-666666666666"
        logout_key = "77777777-7777-4777-8777-777777777777"
        result = asyncio.run(self.plugins.kosell_rotate_password(self.ctx, "rental-1", rotate_key))
        reused = asyncio.run(self.plugins.kosell_rotate_password(self.ctx, "rental-1", rotate_key))
        self.assertEqual(result["status"], "started")
        self.assertTrue(reused["reused"])
        with self.assertRaises(PluginError):
            asyncio.run(self.plugins.kosell_rotate_password(self.ctx, "rental-1", "88888888-8888-4888-8888-888888888888"))
        asyncio.run(self.plugins.kosell_full_logout(self.ctx, "rental-1", logout_key))
        with self.assertRaises(PluginError):
            asyncio.run(self.plugins.kosell_full_logout(self.ctx, "rental-1", "99999999-9999-4999-8999-999999999999"))
        self.assertEqual(fake.calls, [("rotate", "rental-1"), ("logout", "rental-1")])

    def test_guard_code_cooldown_and_secret_not_persisted(self):
        class Fake:
            calls = 0
            async def guard_code(self, uid):
                self.calls += 1
                return {"status": "found", "code": "123456", "retry_after": 30}
        fake = Fake()
        self.plugins._kosell = lambda ctx: fake
        key = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        result = asyncio.run(self.plugins.kosell_guard_code(self.ctx, "rental-guard", key))
        self.assertEqual(result["code"], "123456")
        with self.assertRaises(PluginError) as cooldown:
            asyncio.run(self.plugins.kosell_guard_code(self.ctx, "rental-guard", "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"))
        self.assertEqual(cooldown.exception.code, "code_cooldown")
        ops = self.repo.list_plugin_operations(self.ctx.user_id, "kosell_rentals")
        self.assertNotIn("123456", json.dumps(ops))
        from datetime import timedelta
        self.now += timedelta(seconds=31)
        again = asyncio.run(self.plugins.kosell_guard_code(self.ctx, "rental-guard", "cccccccc-cccc-4ccc-8ccc-cccccccccccc"))
        self.assertEqual(again["code"], "123456")
        self.assertEqual(fake.calls, 2)

    def test_kosell_catalog_normalizes_nested_response_and_uses_fresh_cache(self):
        from datetime import datetime, timezone
        self.now = datetime.now(timezone.utc)
        self.ctx.scope.save_provider_catalog_cache("kosell_rentals", {
            "data": {"items": [{"id": 17, "name": "Example game", "price_rub": "120"}]}
        })

        class UnexpectedClient:
            async def catalog(self, search, currency):
                raise AssertionError("fresh cache should avoid another upstream request")

        self.plugins._kosell = lambda ctx: UnexpectedClient()
        result = asyncio.run(self.plugins.kosell_catalog(self.ctx, currency="RUB"))
        self.assertEqual(result["products"][0]["id"], 17)
        self.assertTrue(result["sync"]["cached"])
        self.assertFalse(result["sync"]["stale"])

    def test_kosell_catalog_falls_back_to_user_scoped_snapshot_after_502(self):
        self.ctx.scope.save_provider_catalog_cache("kosell_rentals", {
            "products": [{"id": 25, "name": "Cached rental game", "price_rub": "99"}]
        })

        class BrokenClient:
            async def catalog(self, search, currency):
                raise PluginError("upstream_error", "KOSell 502", status=502)

        self.plugins._kosell = lambda ctx: BrokenClient()
        result = asyncio.run(self.plugins.kosell_catalog(self.ctx, currency="RUB", force_refresh=True))
        self.assertEqual(result["products"][0]["id"], 25)
        self.assertTrue(result["sync"]["stale"])
        self.assertEqual(result["sync"]["last_error_code"], "HTTP_502")
        self.assertEqual(self.ctx.scope.get_provider_catalog_cache("kosell_rentals")["payload"]["products"][0]["id"], 25)

    def test_kosell_catalog_retries_one_transient_502_on_get(self):
        calls = []

        class Response:
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self.headers = {}
                self._payload = payload
            def json(self):
                return self._payload

        class FakeHttp:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def request(self, method, url, **kwargs):
                calls.append((method, url, kwargs))
                if len(calls) == 1:
                    return Response(502, {})
                return Response(200, {"products": [{"id": 1, "name": "PUBG"}]})

        with patch("modules.plugin_manager.httpx.AsyncClient", return_value=FakeHttp()), \
             patch("modules.plugin_manager.asyncio.sleep", return_value=None):
            result = asyncio.run(KOSellClient("kosell-secret-abcdef").catalog())
        self.assertEqual(result["products"][0]["id"], 1)
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(call[0] == "GET" for call in calls))

    def test_kosell_balance_retries_one_transient_502_during_key_validation(self):
        calls = []

        class Response:
            headers = {}
            def __init__(self, status_code, payload):
                self.status_code = status_code
                self._payload = payload
            def json(self):
                return self._payload

        class FakeHttp:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def request(self, method, url, **kwargs):
                calls.append((method, url, kwargs))
                return Response(502, {}) if len(calls) == 1 else Response(200, {"rub": "10.00", "usd": "1.00"})

        with patch("modules.plugin_manager.httpx.AsyncClient", return_value=FakeHttp()), \
             patch("modules.plugin_manager.asyncio.sleep", return_value=None):
            result = asyncio.run(KOSellClient("kosell-secret-abcdef").balance())
        self.assertEqual(result, {"rub": "10.00", "usd": "1.00"})
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(call[0] == "GET" for call in calls))

    def test_kosell_rent_sends_provider_idempotency_key_and_no_retry(self):
        captured = {}
        class Response:
            status_code = 200
            headers = {}
            def json(self):
                return {"rental_uid": "r-9", "status": "ready"}
        class FakeHttp:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def request(self, method, url, **kwargs):
                captured.update(method=method, url=url, kwargs=kwargs)
                return Response()
        with patch("modules.plugin_manager.httpx.AsyncClient", return_value=FakeHttp()):
            result = asyncio.run(KOSellClient("kosell-secret-abcdef").rent(
                9, 24, "RUB", "33333333-3333-4333-8333-333333333333"))
        self.assertEqual(result["rental_uid"], "r-9")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["url"], "https://ru.kosell.store/api/v1/rental/rent")
        self.assertEqual(captured["kwargs"]["headers"]["X-API-Key"], "kosell-secret-abcdef")
        self.assertEqual(captured["kwargs"]["headers"]["Idempotency-Key"], "33333333-3333-4333-8333-333333333333")
        self.assertTrue(captured["kwargs"]["json"]["verify_before_issue"])

    def test_provider_idempotency_requires_canonical_uuid(self):
        self.assertTrue(is_uuid("33333333-3333-4333-8333-333333333333"))
        self.assertFalse(is_uuid("33333333333343338333333333333333"))
        self.assertFalse(is_uuid("33333333-3333-4333-8333-33333333333z"))
        with self.assertRaises(ValueError):
            asyncio.run(self.plugins.kosell_rent(self.ctx, 1, 24, "RUB", "33333333333343338333333333333333"))

    def test_kosell_key_encrypted_and_user_scoped(self):
        async def fake_balance(self):
            return {"rub": {"balance": "100.00"}, "usd": {"balance": "2.00"}}
        with patch("modules.plugin_manager.KOSellClient.balance", fake_balance):
            result = asyncio.run(self.plugins.connect_kosell(self.ctx, "kosell-test-key-123456"))
        self.assertTrue(result["connected"])
        row = self.repo.get_plugin_connection(self.ctx.user_id, "kosell_rentals")
        self.assertIsNotNone(row)
        self.assertIn("secret_ref", row)  # internal repository only
        self.assertNotIn("secret_ref", self.repo.list_plugin_connections(self.ctx.user_id)[0])
        self.assertEqual(self.secrets.get(row["secret_ref"], self.ctx.user_id), "kosell-test-key-123456")
        self.assertIsNone(self.repo.get_plugin_connection(self.repo.find_user_by_telegram_id(B).id, "kosell_rentals"))
        self.assertTrue(self.plugins.disconnect(self.ctx, "kosell_rentals"))
        self.assertIsNone(self.repo.get_plugin_connection(self.ctx.user_id, "kosell_rentals"))

    def test_rent_idempotency_and_secret_stripping(self):
        async def fake_rent(self, product_id, hours, currency, operation_key):
            self.calls += 1
            return {"rental_uid": "r-123", "rental_number": 4, "status": "ready", "login": "secret-user", "password": "secret-pass"}
        class Fake:
            calls = 0
            rent = fake_rent
        fake = Fake()
        self.plugins._kosell = lambda ctx: fake
        first = asyncio.run(self.plugins.kosell_rent(self.ctx, 12, 24, "RUB", "11111111-1111-4111-8111-111111111111"))
        second = asyncio.run(self.plugins.kosell_rent(self.ctx, 12, 24, "RUB", "11111111-1111-4111-8111-111111111111"))
        self.assertEqual(fake.calls, 1)
        self.assertTrue(second["reused"])
        self.assertNotIn("login", first)
        self.assertNotIn("password", first)
        operations = self.repo.list_plugin_operations(self.ctx.user_id, "kosell_rentals")
        self.assertEqual(operations[0]["status"], "succeeded")
        self.assertNotIn("secret-pass", json.dumps(operations))

    def test_paid_playerok_deal_auto_rents_and_sends_once(self):
        connection_id = self.connect_test_account(A, "kosell-auto-fulfill")
        self.repo.save_kosell_mapping(self.ctx.user_id, connection_id, "listing-1", 123, 24, "RUB")
        ctx = self.perms.authorize(A, Feature.PLUGINS).for_connection(connection_id)
        ctx.scope.record_deal("deal-1", "PAID", "Rental item", 100, item_id="listing-1",
                              paid_at="2026-12-01T12:00:00Z", buyer_id="buyer-1")
        class Provider:
            rent_calls = 0
            async def rent(self, product_id, hours, currency, operation_key):
                self.rent_calls += 1
                return {"rental_uid": "rental-abc", "status": "ready"}
            async def delivery(self, rental_uid):
                return {"status": "ready"}
            async def credentials(self, rental_uid):
                return {"credentials": {"login": "test-login", "password": "test-password"}}
        provider = Provider()
        self.plugins._kosell = lambda ctx: provider
        sent = []
        class Playerok:
            async def send_message(self, chat_id, text):
                sent.append((chat_id, text))
        deal = {"direction": "OUT", "status": "PAID", "item_id": "listing-1", "playerok_deal_id": "deal-1",
                "chat_id": "chat-1", "buyer_id": "buyer-1", "item_name": "Rental item"}
        result = asyncio.run(self.plugins.kosell_auto_fulfill(ctx, Playerok(), deal))
        replay = asyncio.run(self.plugins.kosell_auto_fulfill(ctx, Playerok(), deal))
        self.assertEqual(result["status"], "sent")
        self.assertEqual(replay["status"], "duplicate")
        self.assertEqual(provider.rent_calls, 1)
        self.assertEqual(len(sent), 1)
        self.assertIn("test-login", sent[0][1])
        self.assertIn("test-password", sent[0][1])
        history = self.repo.list_kosell_fulfillments(self.ctx.user_id, connection_id)
        self.assertEqual(history[0]["status"], "sent")
        self.assertNotIn("test-password", json.dumps(history))

    def test_fulfillment_send_claim_is_atomic(self):
        connection_id = self.connect_test_account(A, "kosell-send-claim")
        self.repo.save_kosell_mapping(self.ctx.user_id, connection_id, "listing-claim", 123, 24, "RUB")
        mapping = self.repo.get_kosell_mapping(self.ctx.user_id, connection_id, "listing-claim")
        key = "12345678-1234-4234-8234-123456789012"
        row, created = self.repo.begin_kosell_fulfillment(self.ctx.user_id, connection_id, "deal-claim", "listing-claim",
                                                           "chat-claim", "buyer", mapping, key)
        self.assertTrue(created)
        self.assertTrue(self.repo.update_kosell_fulfillment(self.ctx.user_id, connection_id, "deal-claim", "rented", rental_uid="r-claim"))
        self.assertTrue(self.repo.claim_kosell_fulfillment_send(self.ctx.user_id, connection_id, "deal-claim", "r-claim"))
        self.assertFalse(self.repo.claim_kosell_fulfillment_send(self.ctx.user_id, connection_id, "deal-claim", "r-claim"))

    def test_new_mapping_does_not_auto_buy_for_old_paid_deal(self):
        connection_id = self.connect_test_account(A, "kosell-old-deal")
        ctx = self.perms.authorize(A, Feature.PLUGINS).for_connection(connection_id)
        ctx.scope.record_deal("old-deal", "PAID", "Old item", 100, item_id="old-listing",
                              paid_at="2026-11-30T12:00:00Z", buyer_id="buyer-old")
        self.repo.save_kosell_mapping(self.ctx.user_id, connection_id, "old-listing", 123, 24, "RUB")
        class Provider:
            calls = 0
            async def rent(self, *args):
                self.calls += 1
                return {"rental_uid": "should-not-rent"}
        provider = Provider()
        self.plugins._kosell = lambda ctx: provider
        result = asyncio.run(self.plugins.kosell_auto_fulfill(ctx, object(), {
            "direction": "OUT", "status": "PAID", "item_id": "old-listing", "playerok_deal_id": "old-deal", "chat_id": "old-chat"}))
        self.assertEqual(result["reason"], "mapping_created_after_payment")
        self.assertEqual(provider.calls, 0)

    def test_auto_fulfillment_unknown_message_send_never_replays_credentials(self):
        connection_id = self.connect_test_account(A, "kosell-auto-unknown")
        self.repo.save_kosell_mapping(self.ctx.user_id, connection_id, "listing-2", 123, 24, "RUB")
        ctx = self.perms.authorize(A, Feature.PLUGINS).for_connection(connection_id)
        ctx.scope.record_deal("deal-2", "PAID", "Rental item", 100, item_id="listing-2",
                              paid_at="2026-12-01T12:00:00Z", buyer_id="buyer-2")
        class Provider:
            async def rent(self, *args): return {"rental_uid": "rental-unknown", "status": "ready"}
            async def delivery(self, *args): return {"status": "ready"}
            async def credentials(self, *args): return {"login": "login", "password": "password"}
        self.plugins._kosell = lambda ctx: Provider()
        class Playerok:
            calls = 0
            async def send_message(self, chat_id, text):
                self.calls += 1
                raise RuntimeError("send result uncertain")
        playerok = Playerok()
        deal = {"direction": "OUT", "status": "PAID", "item_id": "listing-2", "playerok_deal_id": "deal-2", "chat_id": "chat-2"}
        first = asyncio.run(self.plugins.kosell_auto_fulfill(ctx, playerok, deal))
        second = asyncio.run(self.plugins.kosell_auto_fulfill(ctx, playerok, deal))
        self.assertEqual(first["status"], "unknown")
        self.assertEqual(second["status"], "unknown")
        self.assertEqual(playerok.calls, 1)

    def test_unknown_rent_retries_with_same_provider_idempotency_key(self):
        class Fake:
            calls = 0
            async def rent(self, product_id, hours, currency, operation_key):
                self.calls += 1
                if self.calls == 1:
                    raise PluginError("network_unknown")
                return {"rental_uid": "r-123", "status": "ready"}
        fake = Fake()
        self.plugins._kosell = lambda ctx: fake
        key = "22222222-2222-4222-8222-222222222222"
        with self.assertRaises(PluginError):
            asyncio.run(self.plugins.kosell_rent(self.ctx, 12, 24, "RUB", key))
        with self.assertRaises(PluginError) as unresolved:
            asyncio.run(self.plugins.kosell_rent(self.ctx, 12, 24, "RUB", "44444444-4444-4444-8444-444444444444"))
        self.assertEqual(unresolved.exception.code, "unresolved_same_rent")
        result = asyncio.run(self.plugins.kosell_retry_operation(self.ctx, key))
        self.assertEqual(fake.calls, 2)
        self.assertEqual(result["rental_uid"], "r-123")


class TestTelegramStarsStage87(Base):
    def setUp(self):
        super().setUp()
        self.stars = TelegramStarsPayments(self.repo, "p" * 32,
            {Plan.START: 50, Plan.PRO: 150, Plan.ULTRA: 300}, duration_days=30)

    def test_invoice_signed_precheckout_and_atomic_subscription(self):
        invoice = self.stars.create_invoice(A, Plan.PRO)
        self.assertEqual(invoice.amount, 150)
        self.assertTrue(self.stars.validate_pre_checkout(A, invoice.payload, "XTR", 150))
        self.assertFalse(self.stars.validate_pre_checkout(B, invoice.payload, "XTR", 150))
        self.assertFalse(self.stars.validate_pre_checkout(A, invoice.payload, "RUB", 150))
        self.assertFalse(self.stars.validate_pre_checkout(A, invoice.payload, "XTR", 151))
        # Price configuration may change after an invoice was issued; its signed amount/duration stay valid.
        self.stars.prices[Plan.PRO] = 250
        self.assertTrue(self.stars.validate_pre_checkout(A, invoice.payload, "XTR", 150))
        self.assertTrue(self.stars.process_successful_payment(A, invoice.payload, "charge-unique-1", "XTR", 150))
        sub = self.repo.current_subscription(self.repo.find_user_by_telegram_id(A).id)
        self.assertEqual(sub.plan, Plan.PRO)
        self.assertTrue(self.stars.process_successful_payment(A, invoice.payload, "charge-unique-1", "XTR", 150))
        self.assertEqual(len(self.repo.list_telegram_star_payments(self.repo.find_user_by_telegram_id(A).id)), 1)

    def test_migration_032_adds_plugin_flag_to_existing_ultra_subscription(self):
        self.give(A, Plan.ULTRA)
        user_id = self.repo.find_user_by_telegram_id(A).id
        self.assertTrue(self.repo.set_subscription_features(user_id, ("items_list", "operations_health")))
        # Execute the feature-upgrade statement from migration 032 against a pre-existing ULTRA subscription.
        with self.db.tx() as conn:
            conn.execute("UPDATE subscriptions SET enabled_features = substr(enabled_features, 1, length(enabled_features) - 1) "
                         "|| ',\"plugins\"]' WHERE plan='ULTRA' AND enabled_features LIKE '%]' "
                         "AND enabled_features NOT LIKE '%\"plugins\"%'")
        current = self.repo.current_subscription(user_id)
        self.assertIn("plugins", current.enabled_features)
        other = self.repo.current_subscription(self.repo.find_user_by_telegram_id(B).id)
        self.assertIsNone(other)

    def test_refund_ledger_is_one_shot_and_user_scoped(self):
        invoice = self.stars.create_invoice(A, Plan.START)
        self.assertTrue(self.stars.process_successful_payment(A, invoice.payload, "charge-refund-1", "XTR", 50))
        user_id = self.repo.find_user_by_telegram_id(A).id
        prepared = self.repo.begin_star_refund(user_id, "charge-refund-1")
        self.assertIsNotNone(prepared)
        self.assertIsNone(self.repo.begin_star_refund(user_id, "charge-refund-1"))
        self.assertTrue(self.repo.finish_star_refund("charge-refund-1", "refunded"))
        self.assertIsNone(self.repo.current_subscription(user_id))
        payment = self.repo.get_star_payment_for_refund("charge-refund-1")
        self.assertEqual(payment["refund_status"], "refunded")
        self.assertIsNotNone(payment["refunded_at"])
        self.assertIsNone(self.repo.begin_star_refund(user_id, "charge-refund-1"))

    def test_refund_is_blocked_after_subscription_state_changes(self):
        invoice = self.stars.create_invoice(A, Plan.START)
        self.assertTrue(self.stars.process_successful_payment(A, invoice.payload, "charge-refund-conflict", "XTR", 50))
        user_id = self.repo.find_user_by_telegram_id(A).id
        self.repo.grant_subscription(user_id, Plan.PRO, 30)
        self.assertIsNone(self.repo.begin_star_refund(user_id, "charge-refund-conflict"))

    def test_tampered_payload_and_disabled_price_rejected(self):
        invoice = self.stars.create_invoice(A, Plan.START)
        tampered = invoice.payload[:-1] + ("0" if invoice.payload[-1] != "0" else "1")
        self.assertFalse(self.stars.validate_pre_checkout(A, tampered, "XTR", 50))
        disabled = TelegramStarsPayments(self.repo, "p" * 32, {Plan.START: 0, Plan.PRO: 150, Plan.ULTRA: 300})
        with self.assertRaises(ValueError):
            disabled.create_invoice(A, Plan.START)


if __name__ == "__main__":
    unittest.main()
