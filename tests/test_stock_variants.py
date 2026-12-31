"""Seller-declared variants only. No upstream variant assertions or real transport."""
import asyncio
import sqlite3
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from bot.service import BotService
from core.permissions import Feature
from core.stock_identity import StockImportError, StockLot
from database.models import Plan
from database.repository import DeliveryStockEmpty, iso
from tests.base import A, B
from tests.test_miniapp_server import TOKEN, signed_init_data
from tests.test_stock_history import StockFixture

KZ = dict(platform="STORE", region="KZ", denomination="4000", currency="KZT")
TR = dict(platform="STORE", region="TR", denomination="1250", currency="TRY")


def declaration(revision, item=KZ, lot=KZ, **changes):
    return {**dict(version=3, currency="RUB", unit_cost="20", enable_expiry=True, expiry_kind="never",
                   expires_at=None, enable_variant=True, revision=revision, item_variant=item, lot_variant=lot),
            **changes}


class VariantTests(StockFixture):
    def setUp(self):
        super().setUp()
        self.scope = self.ctx.scope
        self.scope.set_customer_delivery_item("item", self.ref)
        self.client = AsyncMock()
        self.cache_delivery_client(self.delivery.manager, self.ctx, self.client)
        self.deal = dict(id="order", direction="OUT", status="PAID", item_id="item", item_name="Same", chat_id="chat")
        self.client.get_deal.return_value = self.deal

    def revision(self, item="item", ctx=None):
        return next(r["revision"] for r in (ctx or self.ctx).scope.list_customer_delivery_items()
                    if r["item_id"] == item)

    def publish(self, value="private-code", item="item", spec=KZ, ctx=None, **changes):
        lot = StockLot.parse(declaration(self.revision(item, ctx), spec, spec, **changes))
        return asyncio.run(self.delivery.add_stock(ctx or self.ctx, item, [value], require_selected=True, lot=lot))

    def begin(self, deal="order"):
        return self.repo.begin_customer_delivery(self.uid, deal, "item", "chat", self.ref, "item", self.cid)[0]

    def test_signed_import_uses_two_independent_declarations_and_current_revision(self):
        config = replace(self.config, telegram_bot_token=TOKEN)
        connections = Mock()
        service = BotService(self.repo, self.perms, self.users, self.lic, connections, config,
                             customer_delivery=self.delivery)
        self.scope.items_cache_upsert([{"id": "item", "name": "Same"}])

        async def scenario():
            async with TestClient(TestServer(create_app(config, service))) as client:
                headers = {"Authorization": "tma " + signed_init_data(A), "Origin": str(client.make_url("/").origin())}
                state = await (await client.get("/api/delivery", headers=headers)).json()
                revision = next(t["revision"] for t in state["templates"] if t["item_id"] == "item")
                outputs = [state]
                for spec, expected in [(declaration(revision, KZ, TR), 400),
                                       (declaration(revision, enable_variant=False), 400),
                                       (declaration(revision), 201), (declaration(revision, TR, TR), 400)]:
                    body = dict(connection_id=self.cid, item_id="item", entries="private-code", lot=spec)
                    response = await client.post("/api/delivery/stock/import", headers=headers, json=body)
                    outputs.append(await response.json())
                    self.assertEqual(response.status, expected, outputs[-1])
                response = await client.get(f"/api/delivery/stock/observed?connection_id={self.cid}", headers=headers)
                outputs.append(await response.json())
                self.assertEqual(outputs[-1]["pools"][0]["available"], 1)
                return repr(outputs)

        output = asyncio.run(scenario())
        self.assertFalse(connections.mock_calls)
        self.assertNotIn("private-code", output)
        self.assertNotIn(self.ref, output)
        for ref, tag in self.rows("SELECT secret_ref,fingerprint FROM customer_stock_history"):
            self.assertNotIn(ref, output)
            self.assertNotIn(tag.hex(), output)
        self.assertEqual(self.rows("SELECT region,currency,denomination_minor FROM customer_stock_variants"),
                         [("KZ", "KZT", 400000)])

    def test_required_unknown_na_and_exact_decimal(self):
        revision = self.revision()
        for bad in (None, {}, dict(KZ, platform="UNKNOWN"), dict(KZ, platform="*"), dict(KZ, region="GLOBAL"),
                    dict(KZ, region=None), dict(KZ, denomination="N/A"), dict(KZ, currency="N/A"),
                    dict(KZ, denomination=4000), dict(KZ, denomination="0.001"), dict(KZ, unknown=True)):
            with self.subTest(spec=bad), self.assertRaises(StockImportError):
                StockLot.parse(declaration(revision, bad, bad))
        for field in ("platform", "region", "currency", "denomination"):
            with self.assertRaisesRegex(StockImportError, "stock_variant_mismatch"):
                StockLot.parse(declaration(revision, KZ, dict(KZ, **{field: "OTHER" if field=="platform" else TR[field]})))
        na = dict(KZ, region="N/A", denomination="N/A", currency="N/A")
        self.publish(spec=na)
        with self.assertRaisesRegex(StockImportError, "stock_variant_mismatch"):
            self.publish("other")
        self.assertEqual(StockLot.parse(declaration(revision, KZ, dict(KZ, denomination="4000.00"))).lot_variant.minor,
                         400000)

    def test_same_title_distinct_pools_fefo_and_unknown_held(self):
        self.scope.set_customer_delivery_item("second", self.store.put(self.uid, "second-template"))
        self.publish("turkey", item="second", spec=TR)
        self.publish("unknown", expiry_kind="unknown")
        self.publish("permanent")
        self.publish("soon", expiry_kind="utc", expires_at=iso(self.now + timedelta(seconds=5)))
        for item, code in (("item", "soon"), ("second", "turkey"), ("item", "permanent")):
            deal = dict(self.deal, item_id=item, id=code+"-order")
            self.client.get_deal.return_value = deal
            self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, deal)), "sent")
            self.client.send_message.assert_awaited_with("chat", code)
        with self.assertRaises(DeliveryStockEmpty):
            self.begin()
        self.assertEqual(self.scope.customer_delivery_stock_available_ids("item"), [])

    def test_067_sql_rejected_before_reservation_claim_and_retry(self):
        self.publish()
        with self.assertRaisesRegex(sqlite3.IntegrityError, "variant_writer_required"), self.db.tx() as c:
            c.execute("UPDATE customer_delivery_stock_items SET status='reserved',expiry_writer=1,deal_id='order'")
        row = self.begin()
        for attempt in (0, 1):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "variant_writer_required"), self.db.tx() as c:
                c.execute("UPDATE customer_deliveries SET status='sending',expiry_attempt=attempts+1,attempts=attempts+1")
            if attempt == 0:
                self.assertTrue(self.repo.claim_customer_delivery(row, self.uid, connection_id=self.cid))
                self.repo.finish_customer_delivery(row, self.uid, "failed", "get_deal_failed",
                                                   connection_id=self.cid, expected_attempt=1)
        self.now += timedelta(minutes=11)
        self.assertEqual(asyncio.run(self.delivery.recover(self.ctx, self.client))["sent"], 1)
        self.client.send_message.assert_awaited_once_with("chat", "private-code")

    def test_reconnect_stale_generation_and_foreign_store(self):
        old = self.revision()
        self.publish()
        self.scope.disable_connection_and_take_credentials_ref(self.cid)
        self.cid = self.connect_test_account(A, "dummy-shop")
        self.ctx = self.perms.authorize(A, Feature.AUTO_DELIVERY)
        self.assertNotEqual(old, self.revision())
        with self.assertRaises(DeliveryStockEmpty):
            self.begin()
        report = self.ctx.scope.customer_delivery_stock_observed("a", iso(self.now), "dummy-shop")
        self.assertEqual(report["pools"][0]["available"], 0)
        self.assertEqual(report["expiry"][0]["held"], 1)
        with self.assertRaisesRegex(StockImportError, "stock_scope_changed"):
            asyncio.run(self.delivery.add_stock(self.ctx, "item", ["new"], require_selected=True,
                                                lot=StockLot.parse(declaration(old))))
        self.assertEqual(self.publish("fresh")["available"], 1)
        self.give(B, Plan.ULTRA)
        self.connect_test_account(B, "other")
        other = self.perms.authorize(B, Feature.AUTO_DELIVERY)
        other.scope.set_customer_delivery_item("item", self.store.put(other.user_id, "template"))
        self.assertEqual(self.publish(ctx=other, spec=TR)["available"], 1)

    def test_after_reserve_template_replacement_blocks_claim_and_recovery(self):
        self.publish()
        row = self.begin()
        self.scope.set_customer_delivery_item("item", self.store.put(self.uid, "replacement"))
        self.assertIsNone(self.repo.claim_customer_delivery(row, self.uid, connection_id=self.cid))
        self.now += timedelta(minutes=11)
        self.assertEqual(asyncio.run(self.delivery.recover(self.ctx, self.client))["sent"], 0)
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.rows("SELECT status FROM customer_delivery_stock_items"), [("reserved",)])

    def test_revision_rotated_during_secret_read_holds_claim(self):
        self.publish()
        read = self.store.get

        def replace_template(*args):
            self.scope.set_customer_delivery_item("item", self.ref)
            return read(*args)

        with patch.object(self.store, "get", side_effect=replace_template):
            self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "needs_review")
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.rows("SELECT status FROM customer_delivery_stock_items"), [("unknown",)])

    def test_no_fallback_or_v2_downgrade_and_legacy_unaffected(self):
        self.publish()
        with self.assertRaisesRegex(StockImportError, "stock_variant_required"):
            asyncio.run(self.delivery.add_stock(self.ctx, "item", ["extra"], require_selected=True,
                                                lot=StockLot(None, "never")))
        for sql in ("UPDATE customer_stock_variants SET region='TR'", "DELETE FROM customer_stock_variants",
                    "UPDATE customer_stock_lots SET variant_id=NULL"):
            with self.assertRaises(sqlite3.IntegrityError), self.db.tx() as c:
                c.execute(sql)
        self.scope.delete_customer_delivery_item("item")
        self.scope.set_customer_delivery_item("name:same", self.ref)
        for fallback in ("name:same", "*", "item"):
            if fallback == "*":
                self.scope.delete_customer_delivery_item("name:same")
            if fallback == "item":
                self.scope.set_customer_delivery_item("item", self.ref)
            self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "no_stock")
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.add("legacy")["available"], 1)

    def test_expiry_crossing_and_v2_inflight_cannot_be_reclassified(self):
        asyncio.run(self.delivery.add_stock(self.ctx, "item", ["old"], require_selected=True,
                                            lot=StockLot(None, "never")))
        row = self.begin()
        for status in ("reserved", "unknown"):
            if status == "unknown":
                self.repo.finish_customer_delivery(row, self.uid, "unknown", connection_id=self.cid)
            with self.assertRaisesRegex(StockImportError, "stock_expiry_busy"):
                self.publish()
        self.assertEqual(self.rows("SELECT COUNT(*) FROM customer_stock_variants"), [(0,)])
        self.scope.set_customer_delivery_item("second", self.store.put(self.uid, "new-template"))
        self.publish(item="second", expiry_kind="utc", expires_at=iso(self.now + timedelta(seconds=2)))
        deal = dict(self.deal, id="second-order", item_id="second")
        self.client.get_deal.return_value = deal
        read = self.store.get

        def advance(*args):
            self.now += timedelta(seconds=2)
            return read(*args)

        with patch.object(self.store, "get", side_effect=advance):
            self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, deal)), "needs_review")
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.rows("SELECT status FROM customer_delivery_stock_items"), [("unknown",), ("unknown",)])

    def test_reassignment_does_not_transfer_or_revive_eligibility(self):
        self.publish()
        for account in ("other", "dummy-shop"):
            with self.db.tx() as c:
                c.execute("UPDATE playerok_connections SET playerok_account_id=? WHERE id=?", (account, self.cid))
            with self.assertRaises(DeliveryStockEmpty):
                self.begin()
            self.assertEqual(self.scope.customer_delivery_stock_available_ids("item"), [])

    def test_existing_expiry_lot_not_backfilled_and_duplicate_opt_in_rolls_back(self):
        asyncio.run(self.delivery.add_stock(self.ctx, "item", ["old"], require_selected=True,
                                            lot=StockLot(45, "never")))
        with self.assertRaisesRegex(StockImportError, "stock_duplicate"):
            self.publish("old")
        self.assertEqual(self.rows("SELECT COUNT(*) FROM customer_stock_variants"), [(0,)])
        self.assertEqual(self.publish("new")["available"], 1)
        report = self.scope.customer_delivery_stock_observed("a", iso(self.now), "dummy-shop")
        self.assertEqual(report["pools"][0]["available"], 1)
        self.assertEqual(report["expiry"][0]["held"], 1)
        self.assertEqual({s["state"]: s["known_minor"] for s in report["stock_costs"]},
                         {"available": "2000", "held": "45"})
        self.assertEqual(self.rows("SELECT variant_id IS NULL FROM customer_stock_lots ORDER BY id"), [(1,), (0,)])
        self.assertEqual(asyncio.run(self.delivery.handle(self.ctx, self.client, self.deal)), "sent")
        self.client.send_message.assert_awaited_once_with("chat", "new")
        self.assertEqual(self.db.integrity_problems(), [])
