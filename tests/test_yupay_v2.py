import json
import unittest
import tempfile
from pathlib import Path
import multiprocessing
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import httpx

from plugins.order_journal import OrderJournal
from plugins.order_contracts import Order, Result
from plugins.yupay_v2 import ApprovedSKU, YuPayV2, quote


SKU = "01a042ce-7bf4-7880-83bc-d9688237c93b"
ORDER = Order("yupay_reseller", SKU, "intent-1", "2.00", "USD",
              {"player_id": "007", "server_id": "20"})
PLAYER = dict(key="player_id", type="number", required=True, pattern=r"^\d{3}$")
SERVER = dict(key="server_id", type="text", required=False, pattern="^[0-9]+$")
LINE = dict(sku_id=SKU, name="60 UC", in_stock=True, price_usd="1.10", fields=[PLAYER, SERVER])
BRAND = dict(slug="game", name="Game", region="br", fields=[PLAYER])
DETAIL = dict(brand=BRAND, skus=[LINE])
GAME = ApprovedSKU("topups", "game", "Game", "br", SKU, "60 UC",
                   (("player_id", "number", True, PLAYER["pattern"]),
                    ("server_id", "text", False, SERVER["pattern"])))
GIFT = ApprovedSKU("vouchers", "gift", "Gift", None, SKU, "10 EUR", ())
VALID = {"status": "valid"}
TIME = "2026-09-01T00:00:00Z"
ACK = dict(order_id=ORDER.operation_id, sku_id=SKU, yupay_order_id="yu1", status="paid",
           price_usd="1.09", balance_usd="0.00", created_at=TIME)
READ = dict(ACK, status="delivered", paid_at=TIME, delivered_at=TIME, timeline=[],
            failure_reason=None, refunded_usd="0.00", delivery=dict(artifact_kind="topup_receipt",
            artifact={"status": "completed"}, delivered_at=TIME))
del READ["balance_usd"]


def journal(path):
    return OrderJournal(path, tenant_id="tenant", seller_id="seller", connection_id="conn",
                        provider="yupay_reseller")


def crash_at_submit(path):
    def send(req):
        if req.url.path.endswith("/game"):
            return httpx.Response(200, json=DETAIL)
        if req.url.path.endswith("/check"):
            return httpx.Response(200, json=VALID)
        assert req.url.path == "/merchant/v2/topups/orders" and req.method == "POST"
        os._exit(23)

    YuPayV2(httpx.MockTransport(send), journal=journal(path), approved=(GAME,)).submit(
        "topups", "game", "br", ORDER)


def race(path, barrier, count):
    def send(req):
        if req.url.path.endswith("/game"):
            barrier.wait(timeout=10)
            return httpx.Response(200, json=DETAIL)
        if req.url.path.endswith("/check"):
            return httpx.Response(200, json=VALID)
        if req.method == "POST":
            with count.get_lock():
                count.value += 1
            assert journal(path).get("intent-1").state == "unknown"
            return httpx.Response(201, json=ACK)
        return httpx.Response(200, json=READ)

    YuPayV2(httpx.MockTransport(send), journal=journal(path), approved=(GAME,)).submit(
        "topups", "game", "br", ORDER)


class YuPayTest(unittest.TestCase):
    def start(self, *responses, approved=(GAME,), reopen=False):
        if not reopen:
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
            self.path = Path(tmp.name) / "journal.db"
            with sqlite3.connect(self.path) as db:
                db.executescript(Path("database/migrations/077_provider_order_journal.sql").read_text())
            db.close()
        self.calls = []
        replies = iter(responses)

        def send(req):
            self.assertEqual(req.url.host, "mock.invalid")
            self.assertNotIn("authorization", req.headers)
            self.calls.append((req.method, req.url.path, json.loads(req.content or b"null")))
            response = next(replies)
            if isinstance(response, Exception):
                raise response
            if isinstance(response, httpx.Response):
                return response
            return httpx.Response(201 if req.url.path.endswith("/orders") else 200, json=response)

        return YuPayV2(httpx.MockTransport(send), approved=approved, journal=journal(self.path))

    def test_exact_fields_and_concurrent_replay(self):
        client = self.start(DETAIL, VALID, ACK, READ)
        with ThreadPoolExecutor(4) as pool:
            states = list(pool.map(lambda _: client.submit("topups", "game", "br", ORDER).state, range(8)))
        self.assertCountEqual(states, ["accepted"] + ["delivered"] * 7)
        self.assertEqual(self.calls, [
            ("GET", "/merchant/v2/topups/game", None),
            ("POST", "/merchant/v2/topups/game/check", ORDER.fields),
            ("POST", "/merchant/v2/topups/orders", dict(order_id="intent-1", sku_id=SKU,
                                                       max_price="1.10", fields=ORDER.fields)),
            ("GET", "/merchant/v2/orders/intent-1", None)])
        for order in (replace(ORDER, fields={"player_id": "008"}), replace(ORDER, unit_cap="3.00")):
            with self.assertRaisesRegex(ValueError, "operation_conflict"):
                client.submit("topups", "game", "br", order)

    def test_no_inferred_roblox_product_or_section_fallback(self):
        client = self.start(approved=())
        for section in ("topups", "vouchers"):
            with self.assertRaisesRegex(ValueError, "unapproved_sku"):
                client.submit(section, "roblox", None, ORDER)
        self.assertEqual(self.calls, [])
        for binding in (replace(GAME, denomination="80 Robux"), replace(GAME, fields=()),
                        replace(GAME, brand_name="Roblox")):
            client = self.start(DETAIL, approved=(binding,))
            with self.assertRaisesRegex(ValueError, "catalog_changed"):
                client.submit("topups", "game", "br", ORDER)
            self.assertEqual(len(self.calls), 1)
        with self.assertRaisesRegex(ValueError, "duplicate_binding"):
            self.start(approved=(GAME, GIFT))

    def test_catalog(self):
        def parse(detail=DETAIL, order=ORDER):
            return quote(detail, "topups", "game", "br", order)

        self.assertEqual(parse(order=replace(ORDER, fields={"player_id": "007"})).required, ("player_id",))
        for patch in (dict(currency="RUB"), dict(price_usd="2.01"), dict(price_usd=1.1),
                      dict(price_usd="1.001"), dict(stock=0), dict(in_stock=1), dict(fields=None),
                      dict(fields=[PLAYER, PLAYER]), dict(fields=[PLAYER]),
                      dict(fields=[dict(PLAYER, pattern="(.*)+"), SERVER])):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                parse(dict(DETAIL, skus=[dict(LINE, **patch)]))
        for detail in (dict(DETAIL, skus=[LINE, LINE]), dict(DETAIL, brand=dict(BRAND, region="ru")),
                       dict(DETAIL, skus=[]), dict(DETAIL, brand=dict(BRAND, slug="another"))):
            with self.assertRaises(ValueError):
                parse(detail)
        for change in (dict(currency="RUB"), dict(quantity=True), dict(fields={"player_id": "7"}),
                       dict(fields={"player_id": "００７"}), dict(fields={"server_id": "20"}),
                       dict(fields=dict(ORDER.fields, zone="20"))):
            with self.assertRaises(ValueError):
                parse(order=replace(ORDER, **change))

    def test_preflight_blocks(self):
        with self.assertRaisesRegex(ValueError, "mock_only"):
            YuPayV2(None)
        for status in ("invalid", "error", "unsupported", "new", "valid"):
            client = self.start(DETAIL, dict(status=status, reason="wrong_region" if status == "valid" else None))
            with self.assertRaisesRegex(ValueError, "player_unverified"):
                client.submit("topups", "game", "br", ORDER)
            self.assertEqual(len(self.calls), 2)

    def test_unconfirmed_never_reposts_or_assumes_delivery(self):
        for ack in (httpx.ReadTimeout("timeout"), httpx.Response(409, json={"code": "order_id_reused"}),
                    httpx.Response(422, json={"code": "price_changed"}), dict(ACK, price_usd="1.11"),
                    httpx.Response(201, content=b'{"status":"paid","status":"paid"}')):
            client = self.start(DETAIL, VALID, ack, READ)
            for _ in range(2):
                self.assertEqual(client.submit("topups", "game", "br", ORDER), Result("unknown", "intent-1"))
            self.assertEqual(self.calls[-1][0], "GET")
            self.assertEqual(len(self.calls), 4)

    def test_voucher_once_after_verified_read(self):
        detail = dict(brand=dict(slug="gift", name="Gift"), skus=[dict(LINE, name="10 EUR", fields=None, stock=1)])
        delivery = dict(READ["delivery"], artifact_kind="voucher_code", artifact={"codes": ["synthetic"]})
        for artifact in ({"code": "synthetic"}, {"codes": ["synthetic"]}):
            client = self.start(detail, ACK, dict(READ, delivery=dict(delivery, artifact={"codes": ["a", "b"]})),
                                dict(READ, delivery=dict(delivery, artifact=artifact)), approved=(GIFT,))
            voucher = replace(ORDER, fields={})
            client.submit("vouchers", "gift", None, replace(ORDER, fields={}))
            self.assertEqual(self.calls[1], ("POST", "/merchant/v2/vouchers/orders",
                                             dict(order_id="intent-1", sku_id=SKU, max_price="1.10")))
            self.assertEqual(client.reconcile(voucher).state, "unknown")
            self.assertIsNone(client.take_code(voucher))
            self.assertEqual(client.reconcile(voucher), Result("delivered", "intent-1"))
            client = self.start(dict(READ, delivery=dict(delivery, artifact={"code": "changed"})),
                                dict(READ, delivery=delivery), approved=(GIFT,), reopen=True)
            self.assertIsNone(client.take_code(voucher))
            self.assertEqual(client.take_code(voucher), "synthetic")
            client = self.start(approved=(GIFT,), reopen=True)
            self.assertNotIn(b"synthetic", self.path.read_bytes())
            self.assertEqual(client.reconcile(voucher).state, "delivered")
            self.assertIsNone(client.take_code(voucher))

    def test_pending_and_refund(self):
        base = dict(READ, delivery=None, delivered_at=None)
        delayed = dict(base, status="fulfilling", failure_reason="fulfillment_delayed")
        failed = dict(base, status="failed", failure_reason="fulfillment_failed_refunded")
        client = self.start(DETAIL, VALID, ACK, delayed, dict(READ, yupay_order_id="other"),
                            dict(failed, refunded_usd="0.99"), dict(failed, refunded_usd="1.09"))
        client.submit("topups", "game", "br", ORDER)
        self.assertEqual([client.reconcile(ORDER).state for _ in range(5)],
                         ["pending", "unknown", "unknown", "refunded", "refunded"])

    def test_restart(self):
        for response, state in [(httpx.ReadTimeout("timeout"), "unknown"),
                                (httpx.Response(422, json={"code": "price_changed", "status": 422}), "declined"),
                                (ACK, "accepted")]:
            client = self.start(DETAIL, VALID, response)
            self.assertEqual(client.submit("topups", "game", "br", ORDER).state, state)
            reopened = self.start(READ, reopen=True)
            self.assertEqual(reopened.status("intent-1").state, state)
            with self.assertRaisesRegex(ValueError, "operation_conflict"):
                reopened.submit("topups", "game", "br", replace(ORDER, unit_cap="1.11"))
            result = reopened.submit("topups", "game", "br", ORDER)
            self.assertEqual(result.state, "delivered" if state == "accepted" else state)
            self.assertEqual([c[0] for c in self.calls], [] if state == "declined" else ["GET"])

    def test_two_processes(self):
        self.start()
        ctx = multiprocessing.get_context("spawn")
        barrier = ctx.Barrier(2)
        count = ctx.Value("i", 0)
        workers = [ctx.Process(target=race, args=(self.path, barrier, count)) for _ in range(2)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(20)
            self.assertEqual(worker.exitcode, 0)
        self.assertEqual(count.value, 1)
        self.assertEqual(journal(self.path).get("intent-1").remote_ref, "yu1")
        reopened = self.start(READ, reopen=True)
        self.assertEqual(reopened.submit("topups", "game", "br", ORDER).state, "delivered")
        self.assertTrue(all(c[0] == "GET" for c in self.calls))

    def test_process_dies_inside_transport(self):
        self.start()
        worker = multiprocessing.get_context("spawn").Process(target=crash_at_submit, args=(self.path,))
        worker.start()
        worker.join(20)
        self.assertEqual(worker.exitcode, 23)
        reopened = self.start(READ, reopen=True)
        self.assertEqual(reopened.submit("topups", "game", "br", ORDER).state, "unknown")
        self.assertEqual(self.calls, [("GET", "/merchant/v2/orders/intent-1", None)])
