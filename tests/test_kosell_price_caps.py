"""Offline contract fixtures: explicit owner price caps, no provider writes."""
from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, patch

from modules.plugin_manager import KOSellClient, PluginError, normalize_kosell_cap


KEY = "11111111-1111-4111-8111-111111111111"


class PriceCapTests(unittest.IsolatedAsyncioTestCase):
    async def test_attempt_uses_only_documented_capped_endpoint_and_identical_uuid(self):
        provider = KOSellClient("mock-api-key-123")
        provider._request = AsyncMock(return_value={"rental_uid": "r-1"})
        await provider.rent(123, 24, "RUB", KEY, max_price="15.0000")
        await provider.rent(123, 24, "RUB", KEY, max_price="15.00")
        first, repeat = provider._request.await_args_list
        self.assertEqual(first, repeat)
        self.assertEqual(first.args, ("POST", "/rental/rent-capped"))
        self.assertEqual(first.kwargs, {"body": {"product_id": 123, "duration_hours": 24, "currency": "RUB",
                                                 "verify_before_issue": True, "max_price": "15"},
                                        "idempotency_key": KEY})
        await provider.extend("r-1", 1, "USD", max_price="2.25", operation_key=KEY)
        provider._request.assert_awaited_with("POST", "/rental/r-1/extend-once",
            body={"hours": 1, "currency": "USD", "max_price": "2.25"}, idempotency_key=KEY)

    async def test_invalid_caps_and_incomplete_extension_stop_before_transport(self):
        provider = KOSellClient("mock-api-key-123")
        provider._request = AsyncMock()
        for cap in ("", "0", "-2", "NaN", "1.00001", "1e5", 2.5):
            with self.subTest(cap=cap), self.assertRaises(ValueError):
                normalize_kosell_cap(cap)
            with self.assertRaises(ValueError):
                await provider.rent(1, 1, "USD", KEY, max_price=cap)
        with self.assertRaises(ValueError):
            await provider.extend("r-1", 1, "USD", max_price="2")
        provider._request.assert_not_awaited()

    async def test_provider_explicit_price_changed_is_not_retried(self):
        calls = []
        class Response:
            status_code = 409
            headers = {}
            def json(self):
                return {"code": "price_changed"}
        class FakeHttp:
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def request(self, method, url, **kwargs):
                calls.append((method, url, kwargs))
                return Response()
        with patch("modules.plugin_manager.httpx.AsyncClient", return_value=FakeHttp()):
            with self.assertRaises(PluginError) as exc:
                await KOSellClient("mock-api-key-123").rent(123, 24, "RUB", KEY, max_price="15")
        self.assertEqual(exc.exception.code, "price_changed")
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][1].endswith("/rental/rent-capped"))
