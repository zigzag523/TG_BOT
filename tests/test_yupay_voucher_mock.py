"""One offline acceptance scenario using the real encrypted stock and a disposable SQLite DB."""
import asyncio
import json
import sqlite3
from pathlib import Path

import httpx

from modules.yupay_voucher_mock import MockYuPayVouchers
from plugins.contracts import ProviderPlugin
from tests.test_stock_history import StockFixture


class VoucherFlow(StockFixture):
    def test_purchase_and_hold(self):
        c = sqlite3.connect(self.db.path)
        try:
            c.executescript(Path(__file__).with_name("yupay_mock.sql").read_text())
        finally:
            c.close()
        ctx = self.ctx
        item = "item-1"
        ctx.scope.set_customer_delivery_item(item, self.store.put(self.uid, "local-template"))
        paid = self.now.isoformat()
        snapshot = dict(id="paid-1", seller_id="dummy-shop", status="PAID", item_id=item, paid_at=paid)
        sku = "01a042ce-7bf4-7880-83bc-d9688237c93b"
        intent = dict(brand="gift", region="ru", sku_id=sku, max_price="4.00", item_id=item,
                      planned_net_usd="5.25")
        posts = []
        mode = "ok"

        def fake(request):
            self.assertEqual(request.url.host, "mock.invalid")
            path = request.url.path
            if request.method == "POST":
                self.assertEqual(path, "/merchant/v2/vouchers/orders")
                body = json.loads(request.content)
                self.assertEqual(body, dict(order_id=approval["order_id"], sku_id=sku, max_price="4.00"))
                self.assertNotIn(body["order_id"], posts)
                posts.append(body["order_id"])
                if mode == "timeout":
                    raise httpx.ReadTimeout("lost")
                if mode in ("price_changed", "insufficient_deposit"):
                    return httpx.Response(422 if mode == "price_changed" else 409, json=dict(code=mode))
                return httpx.Response(201, json=dict(body, status="paid"))
            if path == "/merchant/v2/vouchers/gift":
                return httpx.Response(200, json=dict(brand=dict(slug="gift", region="ru"),
                    skus=[dict(sku_id=sku, name="5 USD", price_usd="4.00", stock=3, in_stock=True)]))
            self.assertEqual(path, "/merchant/v2/orders/" + approval["order_id"])
            if mode == "timeout":
                return httpx.Response(404, json=dict(code="order_not_found"))
            result = dict(order_id=approval["order_id"], sku_id=sku, status="delivered", price_usd="3.95",
                          refunded_usd="0.00", paid_at=paid, delivered_at=paid, failure_reason=None,
                          delivery=dict(artifact_kind="voucher_code", delivered_at=paid,
                                        artifact=dict(code="private-" + mode)))
            if mode == "refund":
                result.update(status="failed", refunded_usd="3.95", failure_reason="fulfillment_failed_refunded")
            return httpx.Response(200, json=result)

        def run(action, data):
            plugin: ProviderPlugin = MockYuPayVouchers(self.delivery, httpx.MockTransport(fake),
                                                      lambda account, deal: snapshot)
            result = asyncio.run(plugin.execute(ctx, action, data, op))
            self.assertNotIn("private-", repr(result))
            return result

        op = "purchase"
        with self.assertRaises(ValueError):
            run("preview", dict(intent, region="us"))
        view = run("preview", intent)
        self.assertEqual((view["stock"], view["planned_margin_usd"]), (3, "1.25"))
        approval = dict(order_id=view["order_id"])
        with self.assertRaises(ValueError):
            run("approve_mock", dict(approval, sku_id=sku))
        receipt = run("approve_mock", approval)
        self.assertEqual((receipt["state"], receipt["actual_usd"]), ("stocked", "3.95"))
        self.assertEqual(run("approve_mock", approval), receipt)
        self.assertEqual(len(posts), 1)

        op = mode = "hold"
        linked = dict(intent, deal_id="paid-1")
        ctx.scope.record_deal("paid-1", "PAID", item_id=item)
        with self.assertRaises(ValueError):
            run("preview", linked)
        ctx.scope.record_deal("paid-1", "PAID", item_id=item, paid_at=paid)
        approval = dict(order_id=run("preview", linked)["order_id"])
        snapshot["status"] = "SENT"
        with self.assertRaises(ValueError):
            run("approve_mock", approval)
        snapshot["status"] = "PAID"
        self.assertEqual(run("approve_mock", approval)["state"], "reserved")
        self.assertEqual(run("poll", approval)["state"], "reserved")
        self.assertEqual(len(posts), 2)
        with self.assertRaises(sqlite3.IntegrityError):
            self.repo.begin_customer_delivery(self.uid, "paid-1", item, "chat", self.ref, item, self.cid)

        for mode, state in [("price_changed", "price_changed"), ("insufficient_deposit", "insufficient_deposit"),
                            ("refund", "refunded"), ("timeout", "uncertain")]:
            op = mode
            approval = dict(order_id=run("preview", intent)["order_id"])
            self.assertEqual(run("approve_mock", approval)["state"], state)
            self.assertEqual(run("approve_mock", approval)["state"], state)
        op = "new-id"
        approval = dict(order_id=run("preview", intent)["order_id"])
        with self.assertRaisesRegex(ValueError, "unresolved_purchase"):
            run("approve_mock", approval)
        self.assertEqual(len(posts), 6)
        self.assertEqual(self.rows("SELECT status,deal_id FROM customer_delivery_stock_items ORDER BY id"),
                         [("available", None), ("reserved", "paid-1")])
        self.assertFalse(self.rows("SELECT id FROM customer_deliveries"))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM customer_stock_history"), [(2,)])
        self.assertNotIn("private-", repr(self.rows("SELECT * FROM mock_vouchers")))
