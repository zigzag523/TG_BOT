from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace

from bot.service import BotService
from core.identifiers import is_uuid
from core.permissions import Feature
from modules.plugin_manager import kosell_connection_revision
from database.models import Plan
from tests.base import A, B, Base


class TestKOSellConfirmation(Base):
    """P1-2: KOSell rent/extend require one-shot price-bound confirmation; rotate needs confirm."""

    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.service = object.__new__(BotService)
        self.service.perms = self.perms
        self.service.repo = self.repo
        self.service.config = self.config
        self.service._kosell_confirmation_pending = {}
        self.perms.authorize(A, Feature.PLUGINS).scope.save_plugin_connection("kosell_rentals", "a" * 32)

        class Provider:
            def __init__(self):
                self.rent_calls = []
                self.extend_calls = []
                self.quote_price = {"total_price": "100", "currency": "RUB"}

            async def quote(self, product_id, hours):
                return dict(self.quote_price)

            async def rent(self, product_id, hours, currency, operation_key):
                self.rent_calls.append((product_id, hours, currency, operation_key))
                return {"rental_uid": "rental-1", "status": "ready"}

            async def extend_quote(self, rental_uid, hours):
                return dict(self.quote_price)

            async def extend(self, rental_uid, hours, currency):
                self.extend_calls.append((rental_uid, hours, currency))
                return {"rental_uid": rental_uid, "status": "ready"}

        class Manager:
            def __init__(self):
                self.provider = Provider()

            async def kosell_quote(self, ctx, product_id, hours):
                return await self.provider.quote(product_id, hours)

            async def kosell_rent(self, ctx, product_id, hours, currency, operation_key, *, expected_revision, max_price):
                assert len(expected_revision) == 64 and max_price == "100"
                return await self.provider.rent(product_id, hours, currency, operation_key)

            async def kosell_extend_quote(self, ctx, rental_uid, hours):
                return await self.provider.extend_quote(rental_uid, hours)

            async def kosell_extend(self, ctx, rental_uid, hours, currency, operation_key, *, expected_revision, max_price):
                assert len(expected_revision) == 64 and max_price == "100"
                return await self.provider.extend(rental_uid, hours, currency)

            async def kosell_rotate_password(self, ctx, rental_uid, operation_key):
                return {"status": "started"}

        self.manager = Manager()
        self.service.plugin_manager = self.manager

    def test_rent_requires_preview_token_bound_to_user_and_price(self):
        preview = asyncio.run(self.service.miniapp_plugin_kosell_rent_preview(A, 12, 24, "RUB"))
        token = preview["confirmation_token"]
        self.assertRegex(token, r"^[a-f0-9]{32}$")
        key = "11111111-1111-4111-8111-111111111111"

        # Legacy/direct payload without token cannot trigger a paid rent.
        with self.assertRaises((TypeError, ValueError)):
            asyncio.run(self.service.miniapp_plugin_kosell_rent(A, 12, 24, "RUB", key))
        # Another seller cannot use the token.
        self.give(B, Plan.ULTRA)
        with self.assertRaisesRegex(ValueError, "kosell_confirmation_missing"):
            asyncio.run(self.service.miniapp_plugin_kosell_rent(B, token, key, "100"))

        # Price changes after preview -> no provider call and token consumed.
        self.manager.provider.quote_price["total_price"] = "250"
        with self.assertRaisesRegex(ValueError, "kosell_price_changed"):
            asyncio.run(self.service.miniapp_plugin_kosell_rent(A, token, key, "100"))
        self.assertEqual(self.manager.provider.rent_calls, [])
        # Replay of the consumed token is rejected even if the old price returns.
        self.manager.provider.quote_price["total_price"] = "100"
        with self.assertRaisesRegex(ValueError, "kosell_confirmation_missing"):
            asyncio.run(self.service.miniapp_plugin_kosell_rent(A, token, key, "100"))
        self.assertEqual(self.manager.provider.rent_calls, [])

        # Fresh preview + matching price charges once.
        preview2 = asyncio.run(self.service.miniapp_plugin_kosell_rent_preview(A, 12, 24, "RUB"))
        result = asyncio.run(self.service.miniapp_plugin_kosell_rent(
            A, preview2["confirmation_token"], key, "100"))
        self.assertEqual(result["rental_uid"], "rental-1")
        self.assertEqual(len(self.manager.provider.rent_calls), 1)

    def test_confirmation_rejects_changed_key_before_or_during_requote(self):
        scope = self.perms.authorize(A, Feature.PLUGINS).scope
        key = "11111111-1111-4111-8111-111111111111"
        preview = asyncio.run(self.service.miniapp_plugin_kosell_rent_preview(A, 12, 24, "RUB"))
        scope.save_plugin_connection("kosell_rentals", "b" * 32)
        with self.assertRaisesRegex(ValueError, "kosell_confirmation_stale"):
            asyncio.run(self.service.miniapp_plugin_kosell_rent(A, preview["confirmation_token"], key, "100"))
        self.assertFalse(self.manager.provider.rent_calls)
        preview = asyncio.run(self.service.miniapp_plugin_kosell_rent_preview(A, 12, 24, "RUB"))
        async def rotated_quote(product_id, hours):
            scope.save_plugin_connection("kosell_rentals", "c" * 32)
            return dict(self.manager.provider.quote_price)
        self.manager.provider.quote = rotated_quote
        with self.assertRaisesRegex(ValueError, "kosell_confirmation_stale"):
            asyncio.run(self.service.miniapp_plugin_kosell_rent(A, preview["confirmation_token"], key, "100"))
        self.assertFalse(self.manager.provider.rent_calls)

    def test_confirmation_rejects_shop_switch_and_hides_unbound_retry(self):
        first = self.connect_test_account(A, "first-kosell-shop")
        second = self.connect_test_account(A, "second-kosell-shop")
        scope = self.perms.authorize(A, Feature.PLUGINS).scope
        scope.update_settings({"active_connection_id": first})
        ctx = self.service._plugin_ctx(A)
        self.assertEqual(ctx.scope.connection_id, first)
        revision = kosell_connection_revision(ctx)
        preview = asyncio.run(self.service.miniapp_plugin_kosell_rent_preview(A, 12, 24, "RUB"))
        old = "55555555-5555-4555-8555-555555555555"
        current = "66666666-6666-4666-8666-666666666666"
        self.repo.begin_plugin_operation(ctx.user_id, "kosell_rentals", old, "rent:12:24:RUB")
        self.repo.begin_plugin_operation(ctx.user_id, "kosell_rentals", current, f"rent:13:24:RUB:{revision}:100")
        rows = {row["operation_key"]: row for row in self.service.miniapp_plugin_operations(A)["operations"]}
        self.assertFalse(rows[old]["retryable"])
        self.assertTrue(rows[current]["retryable"])
        self.assertNotIn(revision, rows[current]["action"])
        scope.update_settings({"active_connection_id": second})
        with self.assertRaisesRegex(ValueError, "kosell_confirmation_stale"):
            asyncio.run(self.service.miniapp_plugin_kosell_rent(A, preview["confirmation_token"], current, "100"))
        self.assertFalse(self.manager.provider.rent_calls)
        rows = {row["operation_key"]: row for row in self.service.miniapp_plugin_operations(A)["operations"]}
        self.assertFalse(rows[current]["retryable"])

    def test_manual_cap_is_required_and_extension_token_cannot_change_rental(self):
        key = "77777777-7777-4777-8777-777777777777"
        preview = asyncio.run(self.service.miniapp_plugin_kosell_rent_preview(A, 12, 24, "RUB"))
        with self.assertRaises(ValueError):
            asyncio.run(self.service.miniapp_plugin_kosell_rent(A, preview["confirmation_token"], key, "0"))
        self.assertFalse(self.manager.provider.rent_calls)
        result = asyncio.run(self.service.miniapp_plugin_kosell_rent(A, preview["confirmation_token"], key, "100.0000"))
        self.assertEqual(result["rental_uid"], "rental-1")
        extend = asyncio.run(self.service.miniapp_plugin_kosell_extend_preview(A, "rental-1", 1, "RUB"))
        with self.assertRaisesRegex(ValueError, "kosell_confirmation_mismatch"):
            asyncio.run(self.service.miniapp_plugin_kosell_extend(A, extend["confirmation_token"], key, "100",
                                                                 expected_rental_uid="wrong"))
        self.assertFalse(self.manager.provider.extend_calls)

    def test_extend_requires_preview_token_and_rechecks_price(self):
        preview = asyncio.run(self.service.miniapp_plugin_kosell_extend_preview(A, "rental-1", 1, "RUB"))
        token = preview["confirmation_token"]
        key = "22222222-2222-4222-8222-222222222222"
        # Direct legacy payload is rejected.
        with self.assertRaises((TypeError, ValueError)):
            asyncio.run(self.service.miniapp_plugin_kosell_extend(A, "rental-1", 1, "RUB", key))
        # Token is bound to its action: an extend token cannot start a rent.
        with self.assertRaisesRegex(ValueError, "kosell_confirmation_mismatch"):
            asyncio.run(self.service.miniapp_plugin_kosell_rent(
                A, token, "11111111-1111-4111-8111-111111111111", "100"))
        # Fresh preview; price change aborts before calling provider.
        preview2 = asyncio.run(self.service.miniapp_plugin_kosell_extend_preview(A, "rental-1", 1, "RUB"))
        self.manager.provider.quote_price["total_price"] = "150"
        with self.assertRaisesRegex(ValueError, "kosell_price_changed"):
            asyncio.run(self.service.miniapp_plugin_kosell_extend(
                A, preview2["confirmation_token"], key, "100"))
        self.assertEqual(self.manager.provider.extend_calls, [])
        # Matching price succeeds once.
        self.manager.provider.quote_price["total_price"] = "100"
        preview3 = asyncio.run(self.service.miniapp_plugin_kosell_extend_preview(A, "rental-1", 1, "RUB"))
        result = asyncio.run(self.service.miniapp_plugin_kosell_extend(
            A, preview3["confirmation_token"], key, "100"))
        self.assertEqual(result["rental_uid"], "rental-1")
        self.assertEqual(self.manager.provider.extend_calls, [("rental-1", 1, "RUB")])

    def test_rotate_password_requires_explicit_confirmation(self):
        key = "33333333-3333-4333-8333-333333333333"
        with self.assertRaisesRegex(ValueError, "explicit_rotation_confirmation_required"):
            asyncio.run(self.service.miniapp_plugin_kosell_rotate_password(A, "rental-1", key))
        result = asyncio.run(self.service.miniapp_plugin_kosell_rotate_password(A, "rental-1", key, confirm=True))
        self.assertEqual(result["status"], "started")


if __name__ == "__main__":
    unittest.main()
