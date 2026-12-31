import json
import unittest
from dataclasses import replace

import httpx

from plugins.ogpixelpay_sandbox import OGPixelPaySandbox
from plugins.order_contracts import Item, Order, Result


BASE = "https://ogpixelpay.com/api/v1/wholesale"
KEY = "ogpp_test_fixture_only"
ID = "d2643725-1f59-41c3-862a-71dfda209a16"
MODE = dict(mode="sandbox", sandbox=True)
SKU = dict(slug="pubg-mobile", pkgId="60-uc", priceRub=95.25, region="EU", inStock=True)
CATALOG = dict(MODE, items=[SKU])
VALID = dict(ok=True, valid=True, supported=True, region="EU", server="EU1")
CHECK = (MODE, CATALOG, VALID)
ORDER = dict(id="sbx_123", sandbox=True, qty=1, total=95.25, status="delivered",
             code="TEST-AB12-CD34-EF56")
CREATED = dict(order=ORDER)


class SandboxTests(unittest.TestCase):
    def setUp(self):
        self.now = 1800000000
        fields = dict(playerId="5123456789", server="EU1", zone="2001")
        self.item = Item("ogpixelpay", "pubg-mobile:60-uc", "95.25", "RUB", tuple(fields), country="EU")
        self.order = Order("ogpixelpay", self.item.source_id, ID, "99.00", "RUB", fields)

    def adapter(self, *responses, **overrides):
        queue = iter(responses)
        self.calls = []

        def handle(request):
            self.calls.append(request)
            value = next(queue)
            if callable(value):
                value = value()
            if isinstance(value, Exception):
                raise value
            if isinstance(value, httpx.Response):
                return value
            return httpx.Response(200, json=value)

        config = dict(base_url=BASE, key=KEY, mode="sandbox", clock=lambda: self.now,
                      transport=httpx.MockTransport(handle))
        return OGPixelPaySandbox(**{**config, **overrides})

    def quoted(self, adapter):
        return adapter.quote(self.item, self.order, created_at=self.now)

    def test_entry_point_exact_wire_and_redaction(self):
        api = self.adapter(*CHECK, *CHECK, CREATED, MODE, CREATED)
        quote = self.quoted(api)
        self.assertEqual(quote.expires_at, self.now + 60)
        self.order.fields["playerId"] = "changed"
        created = api.submit(quote)
        self.assertEqual(created, Result("accepted", "sbx_123"))
        result = api.status(ID)
        self.assertEqual(result, Result("delivered", "sbx_123"))
        for secret in (KEY, "5123456789", ORDER["code"]):
            self.assertNotIn(secret, repr((api, quote, created, result)))
        check = [("GET", "/me"), ("GET", "/catalog?slug=pubg-mobile"), ("POST", "/validate")]
        self.assertEqual([(r.method, str(r.url)) for r in self.calls],
                         [(verb, BASE + path) for verb, path in check * 2 + [
                             ("POST", "/orders"), ("GET", "/me"), ("GET", "/orders/sbx_123")]])
        for i, request in enumerate(self.calls):
            self.assertEqual(request.headers["authorization"], "Bearer " + KEY)
            self.assertEqual(request.headers.get("idempotency-key"), ID if i == 6 else None)
            if request.method == "GET":
                self.assertEqual(request.content, b"")
        expected = dict(gameSlug="pubg-mobile", pkgId="60-uc", playerId="5123456789")
        for i in (2, 5):
            self.assertEqual(json.loads(self.calls[i].content), dict(expected, zoneId="2001"))
        self.assertEqual(json.loads(self.calls[6].content),
                         dict(expected, zone="2001", server="EU1", qty=1, maxPriceRub=95.25))

    def test_only_pinned_fixture_environment(self):
        for change in (dict(transport=object()), dict(mode="live"), dict(key="ogppwh_fake"),
                       dict(key="ogpp_ro_fake"), dict(key="ogpp_test_other"),
                       dict(base_url=BASE.replace("https:", "http:")), dict(base_url=BASE + "/../")):
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "mock_only|sandbox_only"):
                self.adapter(**change)
            self.assertFalse(self.calls)
        for mode in ({}, dict(mode="sandbox"), dict(MODE, sandbox=1), dict(MODE, mode="live"),
                     httpx.Response(302, headers={"Location": "https://example.invalid"}, json=MODE)):
            api = self.adapter(mode)
            with self.assertRaises(ValueError):
                self.quoted(api)
            self.assertEqual(len(self.calls), 1)

    def test_invalid_binding_no_dispatch(self):
        for change in (dict(source_id="pubg-mobile:other"), dict(provider="other"), dict(currency="USD"),
                       dict(unit_cap="95.24"), dict(quantity=True), dict(quantity=2), dict(fields={}),
                       dict(operation_id="a" * 81), dict(operation_id="a\nb"),
                       dict(fields=dict(self.order.fields, playerId=" "))):
            api = self.adapter()
            with self.subTest(change=change), self.assertRaises(ValueError):
                api.quote(self.item, replace(self.order, **change), created_at=self.now)
            self.assertFalse(self.calls)
        for started in (self.now - 7 * 86400, self.now + 1):
            api = self.adapter()
            with self.assertRaisesRegex(ValueError, "expired_attempt"):
                api.quote(self.item, self.order, created_at=started)
            self.assertFalse(self.calls)

    def test_catalog_and_recipient_fail_closed(self):
        invalid = [dict(CATALOG, sandbox=False), dict(CATALOG, items=[SKU, SKU]),
                   dict(CATALOG, hasMore=True), {}, dict(CATALOG, items=[None])]
        for change in (dict(region="US"), dict(pkgId="other"), dict(slug="other"), dict(inStock=1),
                       dict(inStock=None), dict(priceRub="95.25"), dict(priceRub=95.251),
                       dict(priceRub=95.26), dict(priceRub=92), dict(priceRub=False)):
            invalid.append(dict(CATALOG, items=[dict(SKU, **change)]))
        for catalog in invalid:
            api = self.adapter(MODE, catalog, VALID)
            with self.subTest(catalog=catalog), self.assertRaises(ValueError):
                self.quoted(api)
        for change in (dict(valid=None), dict(ok=1), dict(supported=False), dict(server="EU2"),
                       dict(region=None), dict(region="US"), dict(mode="live")):
            api = self.adapter(MODE, CATALOG, dict(VALID, **change))
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "player_unverified|mode_mismatch|unverified_response"):
                self.quoted(api)

    def test_invalid_transport_data_and_safe_errors(self):
        for response, reason in [(httpx.Response(i, json={"error": KEY}), f"http_{i}") for i in (401, 429)] + [
                (TimeoutError(KEY), "transport_or_json"),
                (httpx.Response(200, content=b'{"mode":"live","mode":"sandbox"}'), "transport_or_json"),
                (httpx.Response(200, text=KEY), "transport_or_json")]:
            api = self.adapter(response)
            with self.assertRaisesRegex(ValueError, "^" + reason + "$"):
                self.quoted(api)
            self.assertEqual(len(self.calls), 1)

    def test_expiry_including_during_revalidation_and_seven_day_boundary(self):
        def slow():
            self.now += 60
            return VALID

        for age, elapsed in [(0, 60), (0, 0), (7 * 86400 - 1, 1)]:
            api = self.adapter(*CHECK, MODE, CATALOG, slow)
            quote = api.quote(self.item, self.order, created_at=self.now - age)
            self.now += elapsed
            self.assertEqual(api.submit(quote), Result("unknown"))
            self.assertEqual(len(self.calls), 3 if elapsed else 6)

    def test_no_submission_on_forged_or_changed_quote(self):
        for check in [(dict(MODE, mode="live"),), (MODE, dict(CATALOG, items=[dict(SKU, priceRub=93)])),
                      (MODE, CATALOG, dict(VALID, supported=False))]:
            api = self.adapter(*CHECK, *check)
            quote = self.quoted(api)
            self.assertEqual(api.submit(replace(quote, expires_at=self.now + 100)), Result("unknown"))
            self.assertEqual(len(self.calls), 3)
            self.assertEqual(api.submit(quote), Result("unknown"))
            self.assertEqual(len(self.calls), 3 + len(check))

    def test_one_post_even_with_lost_reply_or_conflict(self):
        for reply in (httpx.Response(409, json=dict(code="idempotency_in_progress")),
                      httpx.Response(401, json={}), httpx.Response(429, json={}),
                      httpx.Response(502, json={}), httpx.Response(200, text="broken"),
                      TimeoutError(KEY), dict(CREATED, idempotent=True), {}, {"order": []},
                      {"order": dict(ORDER, total=97)}, {"order": dict(ORDER, sandbox=False)},
                      {"order": dict(ORDER, id="ord_live")}, {"order": dict(ORDER, id="sbx_../x")}):
            api = self.adapter(*CHECK, *CHECK, reply)
            quote = self.quoted(api)
            with self.subTest(reply=reply):
                self.assertEqual(api.submit(quote), Result("unknown"))
                self.assertEqual(api.submit(quote), Result("unknown"))
                self.assertEqual(api.status(ID), Result("unknown"))
                self.now += 7 * 86400
                with self.assertRaisesRegex(ValueError, "duplicate_attempt"):
                    self.quoted(api)
                self.assertEqual(len(self.calls), 7)

    def test_only_documented_price_rejection_is_declined(self):
        api = self.adapter(*CHECK, *CHECK, httpx.Response(409, json=dict(code="price_changed", priceRub=120)))
        quote = self.quoted(api)
        self.assertEqual(api.submit(quote), Result("declined"))
        self.assertEqual(api.submit(quote), Result("unknown"))
        self.assertEqual(len(self.calls), 7)

    def test_status_uses_only_correlated_order_and_exact_sandbox_code(self):
        cases = [(dict(status="processing", code=None), "pending"),
                 (dict(codes=[ORDER["code"]]), "delivered")]
        for change in (dict(id="sbx_other"), dict(status="refunded"), dict(status="cancelled"),
                       dict(status="failed"), dict(status="other"), dict(total=94), dict(qty=True),
                       dict(qty=2), dict(sandbox=1), dict(code=None), dict(code="real"),
                       dict(codes=["TEST-0000-1111-2222"]), dict(codes=[ORDER["code"]] * 2),
                       dict(region="US"), dict(playerId="other"), dict(pkgId="other")):
            cases.append((change, "unknown"))
        for change, state in cases:
            api = self.adapter(*CHECK, *CHECK, CREATED, MODE, dict(order=dict(ORDER, **change)))
            quote = self.quoted(api)
            api.submit(quote)
            self.assertEqual(api.status("other"), Result("unknown"))
            with self.subTest(change=change):
                self.assertEqual(api.status(ID), Result(state, "sbx_123"))
                self.assertEqual(api.submit(quote), Result("unknown"))
                self.assertEqual(len(self.calls), 9)
