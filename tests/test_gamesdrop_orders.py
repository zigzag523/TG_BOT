import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone

import httpx

from plugins.gamesdrop_orders import GamesDropOfflineOrders
from plugins.order_contracts import Item, Order


class GamesDropOrders(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 31, 20, 30, tzinfo=timezone.utc)
        self.item = Item("gamesdrop", "1001", "10.57", "USD", (), product="Example", variant="Base", country="DE")
        self.order = Order("gamesdrop", "1001", "purchase-synthetic", "11", "USD", {})
        self.wallet = dict(shopId=70, balance=500, isPostpaid=False, balanceProfile="MIXED", currency={"code":"USD"})
        self.quote = dict(offerId=1001, offerGroupId=1001, productOfferId=77881, quantity=1,
                          unitPrice=10.57, totalPrice=10.57, price=10.57, currency="USD", productName="Example",
                          offerName="Base", countryCompatibility="allowed", excludedCountryCodes=["JP"],
                          selectedKeyFormat="text", balanceProfile="MIXED", settlementMethod="USDT",
                          isSettlementCompatible=True, isReturnDataForCustomer=True, isRequiredGameUserId=False,
                          isRequiredGameServerId=False, canFulfillQuantity=True, isPriceFresh=True,
                          quoteCheckedAt="2026-12-31T20:29:50Z", quoteExpiresAt="2026-12-31T20:30:35Z")
        self.created = dict(orderId=10222502, transactionId=self.order.operation_id, count=1, price=10.57,
                            currency="USD", offerGroupId=1001, productOfferId=77881, productName="Example",
                            offerName="Base", status="PROCESSING", isReturnDataForCustomer=True,
                            selectedKeyFormat="text", paidWithBalance=True)
        self.status = dict(self.created, status="COMPLETED", key="synthetic-code", createdAt="2026-12-31T20:30:00Z")
        self.debit = dict(id=12, orderId="10222502", orderTransactionId=self.order.operation_id, shopId="70",
                          currency="USD", type="PURCHASE", amountExact="-10.57000000", amount=-10.57)
        self.credit = dict(self.debit, id=13, type="REFUND", amountExact="10.57000000", amount=10.57)
        self.rows = [self.debit]
        self.calls = []
        self.timeout = False
        self.total_override = None
        self.adapter = self.new_adapter()

    def new_adapter(self):
        return GamesDropOfflineOrders(70, httpx.MockTransport(self.handle), clock=lambda: self.now)

    def handle(self, request):
        self.assertEqual(request.url.host, "mock.invalid")
        path = request.url.path
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, path, body, dict(request.url.params)))
        if path.endswith("/balance"):
            return httpx.Response(200, json=self.wallet)
        if path.endswith("/find-one"):
            return httpx.Response(200, json=self.quote)
        if path.endswith("/create-order"):
            if self.timeout:
                raise httpx.ReadTimeout("synthetic loss", request=request)
            return httpx.Response(200, json=self.created)
        if path.endswith("/order-status"):
            self.assertEqual(body, {"transactionId": self.order.operation_id})
            return httpx.Response(200, json=self.status)
        if path.endswith("/transactions"):
            self.assertEqual(dict(request.url.params), {"page":"1", "limit":"25", "search":self.order.operation_id,
                                                       "type":"PURCHASE,REFUND"})
            return httpx.Response(200, json=dict(transactions=self.rows, page=1, limit=25,
                                  total=len(self.rows) if self.total_override is None else self.total_override))
        raise AssertionError(path)

    def count(self, name):
        return sum(path.endswith(name) for _, path, _, _ in self.calls)

    def test_one_order_pin_and_exact_ledger(self):
        self.assertEqual(self.adapter.submit(self.item, self.order).state, "pending")
        body = next(body for _, path, body, _ in self.calls if path.endswith("/create-order"))
        self.assertEqual(body, dict(offerId=1001, quantity=1, countryCode="DE", keyFormat="text", price=10.57,
                                    productOfferId=77881, transactionId=self.order.operation_id))
        result = self.adapter.submit(self.item, self.order)
        self.assertEqual(result.state, "delivered")
        self.assertNotIn("synthetic-code", repr(result))
        self.assertEqual(self.adapter.status(self.order.operation_id), result)
        self.assertEqual(self.count("/create-order"), 1)
        self.assertEqual(self.count("/transactions"), 1)
        with self.assertRaises(ValueError):
            self.adapter.submit(self.item, replace(self.order, unit_cap="12"))

    def test_balance_currency_scope_quote_and_expiry_before_submit(self):
        cases=[(self.wallet, "currency", {"code":"RUB"}), (self.wallet, "shopId", 71),
               (self.wallet, "isPostpaid", True), (self.wallet, "balance", 1),
               (self.quote, "balanceProfile", "FIAT"), (self.quote, "quoteCheckedAt", "2026-12-31T20:30:01Z"),
               (self.quote, "quoteExpiresAt", "2026-12-31T20:30:00Z"),
               (self.quote, "quoteCheckedAt", "2026-12-31T20:28:00Z"),
               (self.quote, "excludedCountryCodes", ["DE"]), (self.quote, "accountForm", {"fields":[]}),
               (self.quote, "totalPrice", 11), (self.quote, "unitPrice", 10.99)]
        for row, key, value in cases:
            old, row[key] = row.get(key), value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                self.new_adapter().submit(self.item, self.order)
            if old is None:
                del row[key]
            else:
                row[key]=old
        self.assertEqual(self.count("/create-order"), 0)
        for invalid in (replace(self.order, quantity=2), replace(self.order, fields={"gameUserId":"fake"})):
            with self.assertRaises(ValueError):
                self.adapter.submit(self.item, invalid)

    def test_lost_response_same_id_concurrent_reconcile(self):
        self.timeout = True
        self.assertEqual(self.adapter.submit(self.item, self.order).state, "unknown")
        with ThreadPoolExecutor(max_workers=2) as pool:
            states = [r.state for r in pool.map(lambda _: self.adapter.submit(self.item, self.order), range(2))]
        self.assertEqual(states, ["delivered", "delivered"])
        self.assertEqual(self.count("/create-order"), 1)
        self.assertEqual(self.count("/order-status"), 1)
        self.assertEqual(self.adapter.status("never-submitted").state, "unknown")

    def test_ledger_mismatches_hold_and_no_fallback(self):
        self.assertEqual(self.adapter.submit(self.item, self.order).state, "pending")
        for rows in ([], [dict(self.debit, currency="EUR")], [dict(self.debit, shopId=None)],
                     [dict(self.debit, shopId="71")], [dict(self.debit, amountExact="-10.50")],
                     [self.debit, self.debit], [self.debit, self.credit]):
            self.rows = rows
            self.assertEqual(self.adapter.status(self.order.operation_id).state, "unknown")
        self.rows = [self.debit]
        self.total_override = 26
        self.assertEqual(self.adapter.status(self.order.operation_id).state, "unknown")
        self.total_override = None
        self.assertEqual(self.adapter.status(self.order.operation_id).state, "delivered")
        self.assertEqual(self.count("/create-order"), 1)

    def test_refund_requires_debit_and_credit_and_no_delivery(self):
        self.adapter.submit(self.item, self.order)
        self.status.update(status="REFUND", key=None)
        self.assertEqual(self.adapter.status(self.order.operation_id).state, "unknown")
        self.rows = [self.debit, dict(self.credit, amountExact="10.00", amount=10)]
        self.assertEqual(self.adapter.status(self.order.operation_id).state, "unknown")
        self.rows = [self.debit, self.credit]
        self.assertEqual(self.adapter.status(self.order.operation_id).state, "refunded")

    def test_contradictory_order_or_terminal_is_held(self):
        self.adapter.submit(self.item, self.order)
        self.status["orderId"] = 10222503
        self.assertEqual(self.adapter.status(self.order.operation_id).state, "unknown")
        self.status["orderId"] = 10222502
        self.assertEqual(self.adapter.status(self.order.operation_id).state, "unknown")
        self.created.update(status="COMPLETED", key="synthetic-code")
        self.adapter = self.new_adapter()
        self.adapter.submit(self.item, self.order)
        self.status.update(status="REFUND", key=None)
        self.rows = [self.debit, self.credit]
        self.assertEqual(self.adapter.status(self.order.operation_id).state, "unknown")

    def test_no_price_drift_or_changed_seller_allowed(self):
        self.adapter.submit(self.item, self.order)
        self.status.update(price=10.5)
        self.assertEqual(self.adapter.status(self.order.operation_id).state, "unknown")
        self.status.update(price=10.57, productOfferId=77882)
        self.assertEqual(self.adapter.status(self.order.operation_id).state, "unknown")
        self.assertEqual(self.count("/create-order"), 1)


    def test_explicit_non_prepaid_status_holds_even_with_exact_ledger(self):
        for lost in (False, True):
            for terminal in ("COMPLETED", "REFUND"):
                for contradictory in (False, None, 1, "true"):
                    with self.subTest(lost=lost, terminal=terminal, value=contradictory):
                        self.timeout = lost
                        self.adapter = self.new_adapter()
                        before = self.count("/create-order")
                        self.adapter.submit(self.item, self.order)
                        self.status = dict(self.created, status=terminal, createdAt="2026-12-31T20:30:00Z",
                                           key="synthetic-code" if terminal == "COMPLETED" else None,
                                           paidWithBalance=contradictory)
                        self.rows = [self.debit] if terminal == "COMPLETED" else [self.debit, self.credit]
                        self.assertEqual(self.adapter.status(self.order.operation_id).state, "unknown")
                        del self.status["paidWithBalance"]
                        self.assertEqual(self.adapter.submit(self.item, self.order).state, "unknown")
                        self.assertEqual(self.count("/create-order"), before + 1)

    def test_status_omission_can_be_resolved_by_exact_prepaid_ledger(self):
        for lost in (False, True):
            self.timeout = lost
            self.adapter = self.new_adapter()
            self.adapter.submit(self.item, self.order)
            self.status.pop("paidWithBalance", None)
            self.assertEqual(self.adapter.status(self.order.operation_id).state, "delivered")
