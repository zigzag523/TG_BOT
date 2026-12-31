import json
import unittest
from dataclasses import replace

import httpx

from plugins.order_contracts import Item, Order, Result, create, poll


SKU = "01a042ce-7bf4-7880-83bc-d9688237c93b"
KEY = "01912345-6789-7abc-8def-0123456789ab"


def pair(provider, sku, fields, currency="USD", qty=1):
    kind = ("topups" if fields else "vouchers") if provider == "yupay_reseller" else ""
    return (Item(provider, sku, "1.25", currency, tuple(fields), yupay_kind=kind),
            Order(provider, sku, KEY, "1.50", currency, fields, qty))


class Contracts(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.item, self.order = pair("yupay_reseller", SKU, {"player_id": "123"})

    def fake(self, *responses):
        queue = iter(responses)

        def handle(request):
            self.assertEqual(request.url.host, "mock.invalid")
            self.assertNotIn("authorization", request.headers)
            self.calls.append((request.method, request.url.raw_path.decode(),
                               json.loads(request.content or b"null"), request.headers))
            data = next(queue)
            if isinstance(data, Exception):
                raise data
            return httpx.Response(200, json=data)
        return httpx.MockTransport(handle)

    def test_reject_before_dispatch(self):
        for change in (dict(source_id=SKU.upper()), dict(provider="gamesdrop"), dict(currency="RUB"),
                       dict(fields={}), dict(fields={"player_id": "  "}), dict(quantity=True),
                       dict(quantity=2), dict(unit_cap="1.249999"), dict(unit_cap="NaN"),
                       dict(operation_id="../other")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                create(self.item, replace(self.order, **change), self.fake())
        self.assertFalse(self.calls)
        with self.assertRaisesRegex(ValueError, "mock_only"):
            create(self.item, self.order, object())
        with self.assertRaisesRegex(ValueError, "mock_only"):
            poll(self.order, None)

    def test_yupay_topup_and_status_pairs(self):
        base = dict(order_id=KEY, sku_id=SKU)
        result = create(self.item, self.order, self.fake(dict(base, status="paid")))
        self.assertEqual(result, Result("accepted", KEY))
        self.assertEqual(self.calls[0][:3], ("POST", "/merchant/v2/topups/orders",
                         dict(base, max_price="1.50", fields={"player_id": "123"})))
        for status, reason, state in (("fulfilling", "fulfillment_failed", "pending"),
                                      ("failed", "fulfillment_failed_refunded", "refunded"),
                                      ("failed", "order_failed", "unknown"),
                                      ("delivered", "new_reason", "unknown"),
                                      ("delivered", None, "delivered")):
            response = dict(base, fields=self.order.fields, status=status, failure_reason=reason, price_usd="1.25", paid_at="t",
                            refunded_usd="1.25" if state == "refunded" else "0.00",
                            delivered_at="t" if status == "delivered" else None)
            self.assertEqual(poll(self.order, self.fake(response)).state, state)
            self.assertEqual(self.calls[-1][:2], ("GET", "/merchant/v2/orders/" + KEY))

    def test_voucher_timeout_no_retry_and_wrong_sku(self):
        item, order = pair("yupay_reseller", SKU, {})
        self.assertEqual(create(item, order, self.fake(httpx.ReadTimeout("lost"))).state, "unknown")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1], "/merchant/v2/vouchers/orders")
        self.assertNotIn("fields", self.calls[0][2])
        data = dict(order_id=KEY, sku_id="other", status="delivered")
        self.assertEqual(poll(order, self.fake(data)).state, "unknown")

    def test_inconsistent_amount_or_missing_reason(self):
        data = dict(order_id=KEY, sku_id=SKU, status="delivered")
        for extra in ({}, dict(failure_reason=None, price_usd="1.51"), dict(failure_reason=None, currency="RUB")):
            self.assertEqual(poll(self.order, self.fake(dict(data, **extra))).state, "unknown")
        with self.assertRaises(ValueError):
            create(replace(self.item, yupay_kind="vouchers"), self.order, self.fake())

    def test_shop_uuid_double_envelope_and_partial(self):
        item, order = pair("shop2topup", "123", {"server": "Asia"})
        for change in (dict(operation_id="not-uuid"), dict(quantity=101)):
            with self.assertRaises(ValueError):
                create(item, replace(order, **change), self.fake())
        pending = dict(success=True, data=dict(order_id=KEY, status="pending"))
        fake = self.fake(dict(success=True, data=pending),
                         dict(success=True, data=dict(order_id=KEY, status="partial")))
        self.assertEqual(create(item, order, fake).state, "pending")
        self.assertEqual(self.calls[0][2], dict(order_id=KEY, sub_category_id=123, quantity=1,
                         requirements={"server": "Asia"}, expected_unit_price="1.50"))
        self.assertEqual(poll(order, fake), Result("unknown", KEY, partial=True))
        self.assertEqual(self.calls[-1][1], "/api/endpoints/v1/orders/" + KEY)

    def test_og_validation_and_reference(self):
        item, order = pair("ogpixelpay", "game:pack", {"playerId": "123", "zone": "5"}, "RUB")
        with self.assertRaisesRegex(ValueError, "player_unverified"):
            create(item, order, self.fake({"valid": False}))
        fake = self.fake(dict(ok=True, supported=True, valid=True), dict(id="ord_1", status="new", qty=1, gameSlug="game", pkgId="pack"),
                         dict(id="ord_1", status="done", qty=1, gameSlug="game", pkgId="pack"),
                         dict(id="ord_2", status="processing", qty=1, gameSlug="game", pkgId="pack"),
                         dict(id="ord_1", status="cancelled"))
        result = create(item, order, fake)
        self.assertEqual(result, Result("accepted", "ord_1"))
        self.assertEqual(self.calls[-2][2]["zoneId"], "5")
        self.assertEqual(self.calls[-1][3]["Idempotency-Key"], KEY)
        self.assertEqual(self.calls[-1][2], dict(gameSlug="game", pkgId="pack", qty=1,
                         playerId="123", zone="5", maxPriceRub=1.5))
        for state in ("unknown", "unknown", "unknown"):
            self.assertEqual(poll(order, fake, reference=result.reference).state, state)
            self.assertEqual(self.calls[-1][1], "/api/v1/wholesale/orders?id=ord_1")

    def games(self):
        item, order = pair("gamesdrop", "1001", {"gameUserId": "123"})
        quote = dict(offerId=1001, offerGroupId=1001, productOfferId=22, quantity=1,
                     productName="Game", offerName="Pack", currency="USD", selectedKeyFormat="text",
                     excludedCountryCodes=[], isReturnDataForCustomer=False, countryCompatibility="allowed", isRequiredGameUserId=True,
                     isRequiredGameServerId=False, canFulfillQuantity=True, isPriceFresh=True,
                     isSettlementCompatible=True, quoteExpiresAt="2099-01-01T00:00:00Z",
                     price=1.33, unitPrice=1.33, totalPrice=1.33)
        return replace(item, product="Game", variant="Pack", country="DE"), order, quote

    def test_games_quote_rechecked(self):
        item, order, quote = self.games()
        for change in (dict(isPriceFresh=False), dict(quoteExpiresAt="2000-01-01T00:00:00Z"),
                       dict(price=2, unitPrice=2, totalPrice=2), dict(offerName="Different"),
                       dict(offerId="1001"), dict(excludedCountryCodes=["DE"]),
                       dict(isRequiredGameServerId=True), dict(error="WRONG_PRICE")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                create(item, order, self.fake(dict(quote, **change)))
        self.assertTrue(all(call[1].endswith("/find-one") for call in self.calls))

    def test_games_price_and_recovery(self):
        item, order, quote = self.games()
        data = dict(transactionId=KEY, orderId=123, offerGroupId=1001, status="COMPLETED",
                    count=1, price=1.33, currency="USD", isReturnDataForCustomer=False, customer=order.fields)
        fake = self.fake(quote, dict(data, error="WRONG_PRICE"), data,
                         dict(data, transactionId="other"), dict(data, status="REFUND"))
        self.assertEqual(create(item, order, fake).state, "unknown")
        self.assertEqual(self.calls[1][1], "/api/v1/offers/create-order")
        self.assertEqual(self.calls[1][2], dict(offerId=1001, price=1.33, quantity=1,
                         transactionId=KEY, countryCode="DE", keyFormat="text",
                         customer={"gameUserId": "123"}, productOfferId=22))
        for state in ("delivered", "unknown", "unknown"):
            self.assertEqual(poll(order, fake).state, state)
            self.assertEqual(self.calls[-1][1:3], ("/api/v1/offers/order-status", {"transactionId": KEY}))

    def test_single_only_and_games_bulk_evidence(self):
        item, order, _ = self.games()
        for quantity in (True, 2):
            bulk = replace(order, quantity=quantity)
            with self.assertRaises(ValueError):
                create(item, bulk, self.fake())
            with self.assertRaises(ValueError):
                poll(bulk, self.fake())
        self.assertFalse(self.calls)
        code = replace(order, fields={})
        data = dict(transactionId=KEY, orderId=123, offerGroupId=1001, status="COMPLETED",
                    count=1, price=1.33, currency="USD", isReturnDataForCustomer=True,
                    selectedKeyFormat="text", key="synthetic")
        self.assertEqual(poll(code, self.fake(data)), Result("delivered", KEY))
        for change in (dict(count=True), dict(count=2), dict(bulkOrder=True), dict(batchId="b"),
                       dict(orders=[{"status": "PROCESSING"}]), dict(status="REFUND"),
                       dict(key=" "), dict(key=None), dict(isReturnDataForCustomer=False)):
            with self.subTest(change=change):
                self.assertEqual(poll(code, self.fake(dict(data, **change))).state, "unknown")
        self.assertEqual(poll(order, self.fake(data)).state, "unknown")

    def test_yupay_voucher_and_refund_proof(self):
        _, order = pair("yupay_reseller", SKU, {})
        data = dict(order_id=KEY, sku_id=SKU, paid_at="t", price_usd="1.25", refunded_usd="0.00",
                    status="delivered", failure_reason=None, delivered_at="t")
        self.assertEqual(poll(order, self.fake(data)).state, "unknown")
        delivery = dict(artifact_kind="voucher_code", delivered_at="t", artifact={"code": "synthetic"})
        self.assertEqual(poll(order, self.fake(dict(data, delivery=delivery))), Result("delivered", KEY))
        refund = dict(data, status="failed", failure_reason="fulfillment_failed_refunded", delivered_at=None)
        for value in (None, "1.20", "1.26"):
            self.assertEqual(poll(order, self.fake(dict(refund, refunded_usd=value))).state, "unknown")

    def test_shop_child_and_unconfirmed_refund(self):
        _, order = pair("shop2topup", "123", {"player_id": "p"})
        child = dict(id=1, status="completed", completed_at="t", player_id="p", amount="1.25")
        summary = dict(total=1, completed=1, pending=0, refunded=0, failed=0, processing=0, retrying=0)
        data = dict(order_id=KEY, sub_category_id=123, player_id="p", quantity=1, status="completed",
                    completed_at="t", currency="USD", charged_amount="1.25",
                    sub_transactions=[child], sub_transaction_summary=summary)
        self.assertEqual(poll(order, self.fake(dict(success=True, data=data))).state, "delivered")
        for change in (dict(sub_transactions=[]), dict(status="refunded"), dict(sub_category_id=None),
                       dict(sub_transactions=[dict(child, status="pending")]), dict(player_id="other")):
            response = dict(success=True, data=dict(data, **change))
            self.assertEqual(poll(order, self.fake(response)).state, "unknown")
