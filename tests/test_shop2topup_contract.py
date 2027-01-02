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

    def enriched(self, products, categories, requirements, prices=None):
        calls = []

        def respond(request):
            self.assertEqual(request.method, "GET")
            path = request.url.path.split("/catalog/")[1]
            calls.append(path)
            if path == "subcategories":
                return httpx.Response(200, json={"success": True, "data": products})
            if path == "categories":
                return httpx.Response(200, json={"success": True, "categories": categories})
            key = int(path.split("/")[1])
            if path.endswith("/requirements"):
                reply = requirements[key]
                if reply is None:
                    return httpx.Response(429)
                return httpx.Response(200, json={"success": True, "requirements": reply})
            if prices and key in prices:
                return httpx.Response(200, json=prices[key])
            return httpx.Response(200, json=self.quote(key))

        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                return await _shop2topup(client, "Free Fire")

        return asyncio.run(run()), calls

    def test_bounded_category_reads_and_null_is_not_global(self):
        products = [dict(self.item(i), category_id=(i + 1) // 2) for i in range(1, 11)]
        cats = [dict(id=i, name="Free Fire", region_note=None) for i in range(1, 6)]
        rows, calls = self.enriched(products, cats, {i: [] for i in range(1, 5)})
        self.assertEqual(calls.count("categories"), 1)
        self.assertEqual(calls.count("category/1/requirements"), 1)
        self.assertEqual(len(calls), 16)
        self.assertTrue(all(r["preview"] and not r["region"] and r["region_note"] is None for r in rows))
        self.assertEqual(rows[1]["required_fields"], [])
        self.assertIsNone(rows[9]["required_fields"])

    def test_ambiguous_category_and_wrong_game_never_supply_metadata(self):
        products = [dict(self.item(i), category_id=i) for i in range(1, 4)]
        cat = dict(id=1, name="Free Fire", region_note="Only selected accounts")
        rows, calls = self.enriched(products, [cat, cat, dict(cat, id=2, name="Free Fire MAX")], {})
        self.assertFalse(any("requirements" in path for path in calls))
        self.assertTrue(all(r["required_fields"] is None and r["region_note"] is None for r in rows))

    def test_partial_metadata_keeps_only_verified_quotes(self):
        products = [dict(self.item(i), category_id=i, price=99) for i in range(1, 5)]
        cats = [dict(id=i, name="Free Fire", region_note="CIS bonus packs only") for i in range(1, 5)]
        rows, _ = self.enriched(products, cats, {
            1: None, 2: [dict(field_name="server", data_type="single_select")],
            3: [dict(field_name="player_id", data_type="text", category_id=2)]},
            {4: self.quote(99)})
        self.assertEqual([r["required_fields"] for r in rows], [None, ["server"], None])
        self.assertTrue(all(r["price"] == "0.95" and not r["region"] for r in rows))
