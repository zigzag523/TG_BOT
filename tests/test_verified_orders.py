import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import httpx

from plugins.verified_orders import Item, OfflineOrders, Order, Result

SKU = "01a042ce-7bf4-7880-83bc-d9688237c93b"
KEY = "01912345-6789-7abc-8def-0123456789ab"
TIME = "2026-12-01T01:00:00Z"
YU = Item("yupay_reseller", SKU, "1.20", "USD", ("player_id",), "topups")
SHOP = Item("shop2topup", "123", "1.200001", "USD", ("player_id",), variant="Pack 60")
POST = dict(order_id=KEY, sku_id=SKU, yupay_order_id="yp-1", created_at=TIME, price_usd="1.21",
            balance_usd="0.00", status="paid")
GET = dict(POST, paid_at=TIME, refunded_usd="0.00", status="delivered", failure_reason=None,
           delivered_at=TIME, timeline=[], delivery=dict(artifact_kind="topup_receipt",
           artifact={"status": "completed"}, delivered_at=TIME))
del GET["balance_usd"]
PENDING = dict(order_id=KEY, player_id="007", subcategory_name="Pack 60", quantity=1, currency="USD",
               charged_amount="1.210000", created_at=TIME, completed_at=None, status="pending")
DONE = dict(PENDING, status="completed", completed_at=TIME, sub_category_id=123,
            sub_transactions=[dict(id=1, status="completed", player_id="007", amount="1.21", completed_at=TIME)],
            sub_transaction_summary=dict(total=1, completed=1, pending=0, processing=0, retrying=0, failed=0, refunded=0))


def envelope(data):
    return dict(success=True, data=data)


class Contracts(unittest.TestCase):
    def start(self, item, *replies):
        self.calls = []
        self.now = 0
        responses = iter(replies)

        def handle(req):
            self.assertEqual(req.url.host, "mock.invalid")
            self.assertNotIn("authorization", req.headers)
            self.calls.append((req.method, req.url.path, json.loads(req.content or b"null")))
            response = next(responses)
            if isinstance(response, Exception):
                raise response
            if isinstance(response, httpx.Response):
                return response
            return httpx.Response(201 if req.method == "POST" else 200, json=response)

        client = OfflineOrders(item.provider, httpx.MockTransport(handle), clock=lambda: self.now)
        order = Order(item.provider, item.source_id, KEY, "1.21", "USD", {"player_id": "007"} if item.required else {})
        return client, order

    def test_yu_receipt_and_repeat(self):
        c, o = self.start(YU, POST, GET)
        self.assertEqual(c.submit(YU, o), Result("accepted", KEY))
        self.assertEqual(c.submit(YU, o), Result("delivered", KEY))
        self.assertEqual(c.status(KEY), Result("delivered", KEY))
        self.assertEqual(self.calls, [("POST", "/merchant/v2/topups/orders",
                         dict(order_id=KEY, sku_id=SKU, fields=o.fields, max_price="1.21")),
                         ("GET", "/merchant/v2/orders/" + KEY, None)])

    def test_yu_inconsistent_status(self):
        for change in (dict(yupay_order_id="other"), dict(order_id="other"), dict(sku_id=KEY),
                       dict(price_usd="1.20"), dict(price_usd="1.22"), dict(price_usd=1.21),
                       dict(refunded_usd="0.01"), dict(fields={"player_id": "7"}),
                       dict(delivery=dict(GET["delivery"], artifact=dict(status="completed", player_id="7"))),
                       dict(delivery=None), dict(delivery=dict(GET["delivery"], artifact={})),
                       dict(delivery=dict(GET["delivery"], artifact_kind="voucher_code"))):
            with self.subTest(change=change):
                c, o = self.start(YU, POST, dict(GET, **change))
                c.submit(YU, o)
                self.assertEqual(c.status(KEY).state, "unknown")

    def test_voucher_one_artifact_no_leak(self):
        item = replace(YU, yupay_kind="vouchers", required=())
        delivery = dict(artifact_kind="voucher_code", artifact={"code": "synthetic"}, delivered_at=TIME)
        c, o = self.start(item, POST, GET, dict(GET, delivery=delivery))
        c.submit(item, o)
        self.assertEqual(self.calls[0][1:], ("/merchant/v2/vouchers/orders",
                         dict(order_id=KEY, sku_id=SKU, max_price="1.21")))
        self.assertEqual(c.status(KEY).state, "unknown")
        self.assertEqual(c.status(KEY), Result("delivered", KEY))

    def test_yu_delay_and_full_refund_only(self):
        failure = dict(GET, status="failed", delivered_at=None, delivery=None,
                       failure_reason="fulfillment_failed_refunded")
        c, o = self.start(YU, POST, dict(failure, status="fulfilling", failure_reason="fulfillment_failed"),
                          dict(failure, refunded_usd="0.01"), dict(failure, refunded_usd="1.21"))
        c.submit(YU, o)
        self.assertEqual([c.status(KEY).state for _ in range(3)], ["pending", "unknown", "refunded"])

    def test_shop_envelopes_and_pack(self):
        public = DONE.copy()
        del public["sub_category_id"]
        c, o = self.start(SHOP, envelope(envelope(PENDING)), envelope(public),
                          envelope(dict(DONE, subcategory_name="Pack 600")), envelope(DONE))
        self.assertEqual(c.submit(SHOP, o).state, "pending")
        self.assertEqual(self.calls[0], ("POST", "/api/endpoints/v1/orders/create",
                         dict(order_id=KEY, sub_category_id=123, quantity=1,
                              expected_unit_price="1.21", requirements=o.fields)))
        self.assertEqual([c.status(KEY).state for _ in range(3)], ["unknown", "unknown", "delivered"])
        self.assertEqual(self.calls[-1], ("GET", "/api/endpoints/v1/orders/" + KEY, None))

    def test_shop_conflicts(self):
        for change in (dict(player_id="7"), dict(sub_category_id=124), dict(quantity=True), dict(currency="RUB"),
                       dict(charged_amount="1.210001"), dict(sub_transactions=[]), dict(status="refunded")):
            c, o = self.start(SHOP, envelope(envelope(PENDING)), envelope(dict(DONE, **change)))
            c.submit(SHOP, o)
            self.assertEqual(c.status(KEY).state, "unknown")

    def test_duplicate_and_read_limit(self):
        c, o = self.start(SHOP, httpx.Response(409, json={"code": "DUPLICATE_ORDER"}),
                          envelope(dict(PENDING, status="partial")), *[envelope(PENDING)] * 3)
        self.assertEqual(c.submit(SHOP, o).state, "unknown")
        self.assertTrue(c.submit(SHOP, o).partial)
        self.assertEqual([c.status(KEY).state for _ in range(3)], ["pending", "pending", "unknown"])
        self.now = 60
        self.assertEqual(c.status(KEY).state, "pending")
        self.assertEqual([r[0] for r in self.calls], ["POST"] + ["GET"] * 4)

    def test_timeout_conflict_and_concurrency(self):
        c, o = self.start(YU, httpx.ReadTimeout("lost"), GET, GET)
        with ThreadPoolExecutor(3) as pool:
            results = list(pool.map(lambda _: c.submit(YU, o).state, range(3)))
        self.assertEqual(results, ["unknown"] * 3)
        o.fields["player_id"] = "changed"
        with self.assertRaisesRegex(ValueError, "operation_conflict"):
            c.submit(YU, o)
        self.assertEqual([r[0] for r in self.calls], ["POST", "GET", "GET"])

    def test_cap_and_malformed_response(self):
        for response in (httpx.Response(422, json={"code": "price_changed"}),
                         httpx.Response(201, content=b'{"order_id":"a","order_id":"b"}'),
                         dict(POST, price_usd="1.22"), dict(POST, balance_usd=None)):
            c, o = self.start(YU, response, GET)
            self.assertEqual(c.submit(YU, o).state, "unknown")
            self.assertEqual(c.submit(YU, o).state, "unknown")
            self.assertEqual(len(self.calls), 2)

    def test_refuse_before_transport(self):
        with self.assertRaises(ValueError):
            OfflineOrders(SHOP.provider, object())
        for item in (SHOP, YU):
            c, o = self.start(item)
            for change in (dict(quantity=True), dict(currency="EUR"), dict(source_id="42"), dict(fields={}),
                           dict(unit_cap="1.19"), dict(unit_cap="1.2100001"), dict(operation_id="../a")):
                with self.assertRaises(ValueError):
                    c.submit(item, replace(o, **change))
            self.assertEqual(c.status(KEY).state, "unknown")
            self.assertFalse(self.calls)

    def test_shop_reject_unbound_delivery_and_invalid_uuid(self):
        c, o = self.start(SHOP, httpx.ReadTimeout("lost"), envelope(DONE))
        with self.assertRaises(ValueError):
            c.submit(SHOP, replace(o, operation_id="non-uuid"))
        with self.assertRaises(ValueError):
            c.submit(replace(SHOP, required=("player_id", "server")), replace(o, fields=dict(o.fields, server="x")))
        self.assertFalse(self.calls)
        self.assertEqual(c.submit(SHOP, o).state, "unknown")
        self.assertEqual(c.status(KEY).state, "unknown")
