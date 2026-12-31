"""Both documented localized API envelopes; read-only isolated fixtures."""
import asyncio
import unittest

import httpx

from modules.partner_catalogs import _shop2topup


class TestShop2TopupContract(unittest.TestCase):
    def exercise(self, payload, quotes):
        calls = []

        def respond(request):
            self.assertEqual(request.method, "GET")
            calls.append(request.url.path)
            if request.url.path.endswith("/subcategories"):
                return httpx.Response(200, json=payload)
            identifier = int(request.url.path.split("/")[-2])
            return httpx.Response(200, json=quotes[identifier])

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                return await _shop2topup(client, "Free Fire")

        return asyncio.run(run()), calls

    @staticmethod
    def item(identifier):
        return {"item_id": identifier, "name": f"{identifier} Diamonds", "category_name": "Free Fire",
                "product_type": "topup", "conditions": {}}

    @staticmethod
    def quote(identifier, field="price"):
        return {"success": True, field: {"item_id": identifier, "item_name": f"{identifier} Diamonds",
                "unit_price": "0.95", "currency": "USD"}}

    def test_ru_legacy_envelopes_and_unknown_stock(self):
        rows, calls = self.exercise({"success": True, "subcategories": [self.item(1)]},
                                    {1: self.quote(1)})
        self.assertEqual(len(calls), 2)
        self.assertEqual((rows[0]["source_id"], rows[0]["price"], rows[0]["delivery"]), ("1", "0.95", "direct_topup"))
        self.assertTrue(rows[0]["preview"])
        self.assertIsNone(rows[0]["stock"])

    def test_mismatched_quote_does_not_hide_remaining_products(self):
        items = [self.item(1), self.item(2), self.item(2), dict(self.item(3), id=99)]
        rows, calls = self.exercise({"success": True, "data": items},
                                    {1: self.quote(9, "data"), 2: self.quote(2, "data")})
        self.assertEqual([row["source_id"] for row in rows], ["2"])
        self.assertEqual(len(calls), 3)

    def test_conflicting_envelope_and_all_mismatches_are_errors(self):
        with self.assertRaisesRegex(ValueError, "payload"):
            self.exercise({"success": True, "data": [self.item(1)], "subcategories": [self.item(2)]}, {})
        with self.assertRaisesRegex(ValueError, "quote_mismatch"):
            self.exercise({"success": True, "data": [self.item(1)]}, {1: self.quote(9, "data")})
        bad = self.quote(1)
        bad["price"]["unit_price"] = "not a price"
        with self.assertRaisesRegex(ValueError, "quote_mismatch"):
            self.exercise({"success": True, "data": [self.item(1)]}, {1: bad})

    def test_at_most_ten_quote_requests_even_if_mismatched(self):
        items = [self.item(i) for i in range(1, 20)]
        quotes = {i: self.quote(i if i == 10 else 99) for i in range(1, 11)}
        rows, calls = self.exercise({"success": True, "data": items}, quotes)
        self.assertEqual(len(calls), 11)
        self.assertEqual([row["source_id"] for row in rows], ["10"])
