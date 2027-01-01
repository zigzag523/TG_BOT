"""End-to-end ordinary SQLite models, synthetic operator and mock.invalid transport only."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
import json
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from core.permissions import AccessDenied, PermissionService
from database.engine import Database
from database.procurement_credit import record_manual_credit
from database.procurement_settlement import PurchaseLedger
from database.repository import Repository
from modules.yupay_purchase import CardProduct, Intent, OfflineYuPay
from plugins.yupay_v2 import ApprovedSKU
from plugins.order_journal import OrderJournal
from tests.base import A, B, OWNER, Base
from tests.test_yupay_v2 import ACK, BRAND, GAME, LINE, ORDER, READ, VALID


DETAIL = dict(brand=BRAND, skus=[dict(LINE, currency="USD")])


class Flow(Base):
    config_overrides = {"manual_procurement_credit": True}

    def setUp(self):
        super().setUp()
        self.calls = []
        self.actions = {}
        self.restart()
        self.a, self.b = [self.seller(t) for t in (A, B)]

    def restart(self):
        self.db = Database(self.db.path)
        self.db.migrate()
        self.repo = Repository(self.db, clock=lambda: self.now)
        self.perms = PermissionService(self.repo, self.config)
        self.svc = OfflineYuPay(self.perms, "fixture", httpx.MockTransport(self.send), fixture_dir=self.tmp)

    def seller(self, tid):
        account = f"shop-{tid}"
        cid = self.connect_test_account(tid, account)
        scope = self.scope(tid)
        scope.items_cache_upsert([dict(id="card", name="Game", status="ACTIVE")])
        record_manual_credit(self.perms, OWNER, dict(
            seller_telegram_id=tid, amount_minor=15000, currency="RUB", payment_id=f"TEST-{tid}",
            attestation="external_payment_received_and_checked"))
        i = Intent("sale1", scope.user_id, account, cid, "card", "fixture",
                   CardProduct("Game", "game", "60 UC", "br", "topup_receipt"), GAME,
                   tuple(sorted(ORDER.fields.items())), 110, 9000, 100, 10000, int(self.now.timestamp())+300)
        self.actions[i.terms()[0].purchase_id] = tid
        return i

    def send(self, req):
        self.assertEqual(req.url.host, "mock.invalid")
        self.assertNotIn("authorization", req.headers)
        self.calls.append((req.method, req.url.path))
        if req.url.path.endswith("/game"):
            return httpx.Response(200, json=DETAIL)
        if req.url.path.endswith("/check"):
            return httpx.Response(200, json=VALID)
        create = req.method == "POST"
        key = json.loads(req.content)["order_id"] if create else req.url.path.split("/")[-1]
        tid = self.actions[key]
        self.balance(tid, 5000, 10000, 0)
        row = dict(ACK if create else READ, order_id=key, yupay_order_id=f"yu-{tid}", price_usd="1.10",
                   fields=ORDER.fields, currency="USD")
        return self.reply(create, row)

    def reply(self, create, row):
        return httpx.Response(201 if create else 200, json=row)

    def balance(self, actor, free, held, spent):
        view = self.scope(actor).procurement_balance()
        self.assertEqual((view["available_minor"], view["reserved_minor"], view["spent_minor"]),
                         (free, held, spent))

    def submit(self, actor, intent):
        return self.svc.submit(actor, intent, consent_digest=intent.terms()[0].fingerprint)

    def test_restart_two_sellers_and_single_dispatch(self):
        for i in (self.a, self.b):
            self.svc.review_fixture(OWNER, i, DETAIL)
        with ThreadPoolExecutor(max_workers=4) as pool:
            self.assertEqual(list(pool.map(lambda _: self.submit(A, self.a), range(4))), ["UNKNOWN"]*4)
        self.assertEqual(self.submit(B, self.b), "UNKNOWN")
        self.assertEqual(self.calls.count(("POST", "/merchant/v2/topups/orders")), 2)
        self.restart()
        self.assertEqual(self.svc.reconcile(A, self.a), "SUCCESS")
        self.balance(A, 5000, 0, 10000)
        self.balance(B, 5000, 10000, 0)
        with self.assertRaises(PermissionError):
            self.svc.reconcile(B, self.a)
        self.assertEqual(self.svc.reconcile(B, self.b), "SUCCESS")
        self.assertEqual(self.submit(A, self.a), "SUCCESS")
        self.assertEqual(len(self.calls), 8)

    def test_exact_review_consent_and_expiry(self):
        self.assertEqual(self.submit(A, self.a), "BLOCKED")
        with self.assertRaises(AccessDenied):
            self.svc.review_fixture(A, self.a, DETAIL)
        for bad in (replace(self.a, item_id="missing"), replace(self.a, total_minor=1),
                    replace(self.a, sku=replace(GAME, denomination="other")), replace(self.a, usd_cents=5)):
            with self.assertRaises(ValueError):
                self.svc.review_fixture(OWNER, bad, DETAIL)
        with self.assertRaises(ValueError):
            self.svc.review_fixture(OWNER, self.a, dict(DETAIL, skus=[dict(LINE, currency="RUB")]))
        self.svc.review_fixture(OWNER, self.a, DETAIL)
        self.assertEqual(self.svc.submit(A, self.a, consent_digest="stale"), "BLOCKED")
        self.assertEqual(self.submit(A, replace(self.a, recipient=(("player_id", "009"),))), "BLOCKED")
        self.assertEqual(self.submit(A, replace(self.a, fee_minor=1, total_minor=9901)), "BLOCKED")
        self.now += timedelta(hours=1)
        self.assertEqual(self.submit(A, self.a), "BLOCKED")
        self.assertEqual(self.calls, [])
        self.balance(A, 15000, 0, 0)

    def test_only_exact_decline_releases(self):
        self.svc.review_fixture(OWNER, self.a, DETAIL)
        self.reply = lambda *_: httpx.Response(422, json={"code": "price_changed", "status": 422})
        self.assertEqual(self.submit(A, self.a), "DECLINED")
        self.balance(A, 15000, 0, 0)
        self.restart()
        self.assertEqual(self.submit(A, self.a), "DECLINED")
        self.assertEqual(len(self.calls), 3)

    def test_ambiguous_rejection_no_repost(self):
        self.svc.review_fixture(OWNER, self.a, DETAIL)
        self.reply = lambda *_: httpx.Response(422, json={"code": "price_changed", "status": 422, "paid_at": "x"})
        self.assertEqual(self.submit(A, self.a), "UNKNOWN")
        self.restart()
        self.assertEqual(self.submit(A, self.a), "UNKNOWN")
        self.assertEqual(len(self.calls), 3)
        self.balance(A, 5000, 10000, 0)

    def test_price_below_cap_is_not_exact(self):
        self.svc.review_fixture(OWNER, self.a, DETAIL)
        self.reply = lambda create, row: httpx.Response(201 if create else 200, json=dict(row, price_usd="1.09"))
        self.assertEqual(self.submit(A, self.a), "UNKNOWN")
        self.assertEqual(self.svc.reconcile(A, self.a), "UNKNOWN")
        self.balance(A, 5000, 10000, 0)

    def test_scoped_journal_state_without_validated_receipt_is_insufficient(self):
        self.svc.review_fixture(OWNER, self.a, DETAIL)
        self.submit(A, self.a)
        j = OrderJournal(self.db.path, tenant_id=str(self.a.user_id), seller_id=self.a.account_id,
                         connection_id=str(self.a.connection_id), provider="yupay_reseller")
        j.record(j.get(self.a.terms()[1].operation_id), "delivered")
        self.assertEqual(self.svc.reconcile(A, self.a), "BLOCKED")
        self.balance(A, 5000, 10000, 0)

    def test_crash_after_remote_final_replays_from_sqlite(self):
        self.svc.review_fixture(OWNER, self.a, DETAIL)
        self.submit(A, self.a)
        with patch.object(PurchaseLedger, "reconcile", side_effect=RuntimeError("crash")), self.assertRaises(RuntimeError):
            self.svc.reconcile(A, self.a)
        self.restart()
        self.balance(A, 5000, 10000, 0)
        self.assertEqual(self.svc.reconcile(A, self.a), "SUCCESS")
        self.assertEqual(len(self.calls), 4)
        self.balance(A, 5000, 0, 10000)

    def test_full_provider_refund(self):
        self.svc.review_fixture(OWNER, self.a, DETAIL)
        self.submit(A, self.a)
        self.reply = lambda _, row: httpx.Response(200, json=dict(
            row, status="failed", failure_reason="fulfillment_failed_refunded", delivery=None,
            delivered_at=None, refunded_usd="1.10"))
        self.assertEqual(self.svc.reconcile(A, self.a), "REFUNDED")
        self.balance(A, 15000, 0, 0)

    def test_only_disposable_fixture_and_no_unapproved_repricing(self):
        with TemporaryDirectory() as other, self.assertRaises(ValueError):
            OfflineYuPay(self.perms, "fixture", httpx.MockTransport(self.send), fixture_dir=other)
        with self.assertRaises(ValueError):
            OfflineYuPay(self.perms, "fixture", object(), fixture_dir=self.tmp)
        self.svc.review_fixture(OWNER, self.a, DETAIL)
        self.svc.review_fixture(OWNER, self.a, DETAIL)
        with self.assertRaises(ValueError):
            self.svc.review_fixture(OWNER, replace(self.a, fee_minor=101, total_minor=10001), DETAIL)
        self.scope(A).items_cache_upsert([dict(id="card", status="INACTIVE")])
        self.assertEqual(self.submit(A, self.a), "BLOCKED")
        self.balance(A, 15000, 0, 0)
        self.assertFalse(self.calls)

    def test_unreviewed_cost_and_wrong_recipient_keep_hold(self):
        self.svc.review_fixture(OWNER, self.a, DETAIL)
        self.submit(A, self.a)
        for delta in (dict(fee_usd="0.01"), dict(fields={"player_id": "999"}), dict(currency="EUR"),
                      dict(yupay_order_id="other"), dict(price_usd="1.01")):
            self.reply = lambda _, row: httpx.Response(200, json=dict(row, **delta))
            self.assertEqual(self.svc.reconcile(A, self.a), "UNKNOWN")
            self.balance(A, 5000, 10000, 0)

    def test_operator_debit_cannot_be_used_for_two_tenants(self):
        self.reply = lambda create, row: httpx.Response(
            201 if create else 200, json=dict(row, yupay_order_id="shared"))
        for actor, i in ((A, self.a), (B, self.b)):
            self.svc.review_fixture(OWNER, i, DETAIL)
            self.assertEqual(self.submit(actor, i), "UNKNOWN")
        self.assertEqual(self.svc.reconcile(A, self.a), "SUCCESS")
        self.assertEqual(self.svc.reconcile(B, self.b), "UNKNOWN")
        self.balance(B, 5000, 10000, 0)

    def test_timeout_after_claim_no_second_attempt(self):
        self.svc.review_fixture(OWNER, self.a, DETAIL)
        with patch.object(self, "reply", side_effect=httpx.ReadTimeout("timeout")):
            self.assertEqual(self.submit(A, self.a), "UNKNOWN")
        self.restart()
        self.assertEqual(self.submit(A, self.a), "UNKNOWN")
        self.assertEqual(self.svc.reconcile(A, self.a), "UNKNOWN")
        self.assertEqual(self.calls.count(("POST", "/merchant/v2/topups/orders")), 1)
        self.balance(A, 5000, 10000, 0)

    def voucher(self):
        # Invented SKU and price. No real merchant account, public catalog or gift code.
        sku = ApprovedSKU("vouchers", "fixture-robux", "Synthetic Robux", "global",
                          "00000000-0000-4000-8000-000000000050", "50 Robux", ())
        card = CardProduct("Fixture 50 Robux Global code", sku.brand, "50 Robux", "global", "voucher_code")
        self.scope(A).items_cache_upsert([dict(id="gift", name=card.title, status="ACTIVE")])
        intent = replace(self.a, item_id="gift", product=card, sku=sku, recipient=())
        detail = dict(brand=dict(slug=sku.brand, name=sku.brand_name, region=sku.region),
                      skus=[dict(LINE, sku_id=sku.sku_id, name=sku.denomination,
                                 fields=None, stock=10, currency="USD")])
        return intent, detail

    def test_synthetic_verified_50_global_voucher(self):
        intent, detail = self.voucher()

        def send(req):
            self.assertEqual(req.url.host, "mock.invalid")
            self.calls.append(req.url.path)
            self.balance(A, 5000, 10000, 0)
            if req.url.path.endswith("/fixture-robux"):
                return httpx.Response(200, json=detail)
            create = req.method == "POST"
            row = dict(ACK if create else READ, sku_id=intent.sku.sku_id, currency="USD", price_usd="1.10",
                       order_id=intent.terms()[0].purchase_id, yupay_order_id="fake-voucher")
            if create:
                self.assertEqual(req.url.path, "/merchant/v2/vouchers/orders")
                self.assertNotIn("fields", json.loads(req.content))
            else:
                row["delivery"] = dict(READ["delivery"], artifact_kind="voucher_code",
                                       artifact={"code": "fixture-only-never-release"})
            return httpx.Response(201 if create else 200, json=row)

        self.svc.transport = httpx.MockTransport(send)
        approved = self.svc.review_fixture(OWNER, intent, detail)
        self.assertEqual(self.svc.submit(A, intent, consent_digest=approved), "UNKNOWN")
        self.restart()
        self.svc.transport = httpx.MockTransport(send)
        self.assertEqual(self.svc.reconcile(A, intent), "SUCCESS")
        self.assertEqual(self.submit(A, intent), "SUCCESS")
        self.balance(A, 5000, 0, 10000)
        self.assertEqual(len(self.calls), 3)
        with self.db.tx(write=False) as c:
            row = c.execute("SELECT * FROM provider_order_journal").fetchone()
            self.assertIsNone(row["claimed_at"])
            self.assertEqual(len(row["artifact_digest"]), 64)
            self.assertNotIn("fixture-only-never-release", str(dict(row)))

    def test_exact_42_or_wrong_delivery_or_region_never_reserves(self):
        i, detail = self.voucher()
        approved = self.svc.review_fixture(OWNER, i, detail)
        for change in (dict(denomination="42 Robux"), dict(fulfillment="topup_receipt"), dict(region="US")):
            bad = replace(i, product=replace(i.product, **change))
            with self.assertRaises(ValueError):
                self.svc.review_fixture(OWNER, bad, detail)
            self.assertEqual(self.svc.submit(A, bad, consent_digest=approved), "BLOCKED")
        self.scope(A).items_cache_upsert([dict(id="gift", name="42 Robux", status="ACTIVE")])
        self.assertEqual(self.svc.submit(A, i, consent_digest=approved), "BLOCKED")
        self.balance(A, 15000, 0, 0)
        self.assertFalse(self.calls)

    def test_insufficient_rub_and_unreviewed_fee_never_order(self):
        expensive = replace(self.a, fee_minor=6100, total_minor=16000)
        with self.assertRaises(ValueError):
            self.svc.review_fixture(OWNER, expensive, dict(DETAIL, skus=[dict(DETAIL["skus"][0], fee_usd="1")]))
        self.svc.review_fixture(OWNER, expensive, DETAIL)
        self.assertEqual(self.submit(A, expensive), "BLOCKED")
        self.balance(A, 15000, 0, 0)
        self.assertFalse(self.calls)

    def test_crash_between_reservation_and_claim_remains_held(self):
        self.svc.review_fixture(OWNER, self.a, DETAIL)
        with patch("modules.yupay_purchase.YuPayV2.submit", side_effect=RuntimeError("stop")), self.assertRaises(RuntimeError):
            self.submit(A, self.a)
        self.restart()
        self.assertEqual(self.submit(A, self.a), "UNKNOWN")
        self.assertEqual(self.svc.reconcile(A, self.a), "UNKNOWN")
        self.balance(A, 5000, 10000, 0)
        self.assertFalse(self.calls)
