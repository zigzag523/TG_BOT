"""Synthetic raw SDK -> local ingestion -> financial reports. No upstream requests."""
import csv
import sqlite3
import unittest
from dataclasses import replace
from io import BytesIO, StringIO

from aiohttp.test_utils import TestClient, TestServer
from openpyxl import load_workbook
from PlayerokAPI.types import Deal

from bot.miniapp.server import create_app
from database.engine import MIGRATIONS_DIR
from database.models import Plan
from modules.profit import net_summary, sale_amounts
from playerok.client import PlayerokClient, _deal_dict
from playerok.listener import ingest_deal
from tests.base import A, B
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data

STAMP = "2026-11-30T12:00:00Z"


def dto(key, **transaction):
    return _deal_dict(Deal.from_dict({
        "id": key, "direction": "OUT", "status": "CONFIRMED", "completedAt": STAMP,
        "item": {"id": "listing", "price": 120}, "transaction": transaction,
    }))


class AmountBasisTests(ServiceBase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.PRO)
        self.shop = self.scope(A)
        self.shop.update_settings({"commission_default": 20, "commission_by_item": {"listing": 10},
                                   "withdraw_fee_percent": 10})

    def cost(self, key):
        deal = self.shop.get_deal_by_playerok_id(key)
        self.shop.set_profit(deal.id, 30)
        return deal.id

    async def report(self):
        return (await self.svc.miniapp_financials(A, 30))["profit"]

    async def csv_report(self):
        config = replace(self.config, telegram_bot_token=TOKEN)
        async with TestClient(TestServer(create_app(config, self.svc))) as client:
            response = await client.get("/api/export/finance.csv?days=30",
                                        headers={"Authorization": "tma " + signed_init_data(A)})
            self.assertEqual(response.status, 200)
            return dict(csv.reader(StringIO(await response.text()), delimiter=";"))

    async def test_net_only_reaches_bot_miniapp_csv_and_excel(self):
        sale = dto("credit", value="80")
        self.assertEqual(ingest_deal(self.shop, sale, historical=True), "new")
        self.cost("credit")
        self.assertEqual(ingest_deal(self.shop, sale, historical=True), "duplicate")
        for rate in (10, 20, None):
            self.shop.update_settings({"commission_default": rate, "commission_by_item": {}})
            result = await self.report()
            self.assertEqual((result["revenue_net"], result["cost_for_net"], result["net_profit"]), (80, 30, 50))
            self.assertEqual((result["net_only_count"], result["estimated_fee_count"], result["actual_fee_count"]),
                             (1, 0, 0))
            self.assertEqual(result["estimated_withdraw_fee"], 8)
            for key in ("commission", "revenue", "revenue_for_net", "gross_profit"):
                self.assertIsNone(result[key])
        text = self.svc.profit_report(A, "month").text
        self.assertIn("Чистая прибыль: 50", text)
        self.assertNotIn("Валовая прибыль", text)
        export = await self.csv_report()
        self.assertEqual(float(export["Чистая прибыль по учтённым сделкам"]), 50)
        self.assertEqual(float(export["Зачислено по учтённым сделкам"]), 80)
        self.assertEqual(export["Комиссия"], "недоступно")
        self.assertEqual(export["Выручка"], "недоступно")
        reply = await self.svc.excel_sales_export(A, "month", "ALL")
        workbook = load_workbook(BytesIO(reply.document), data_only=True)
        self.addCleanup(workbook.close)
        self.assertEqual([c.value for c in workbook["Сделки"][2][8:]], [None, 30, None, None, None, 50, 80])

    async def test_ambiguous_row_then_evidence_and_verified_pair(self):
        self.shop.record_deal("old", "CONFIRMED", price=80, historical=True, success_at=STAMP)
        pk = self.cost("old")
        result = await self.report()
        for field in ("gross_profit", "revenue_net", "commission", "net_profit", "estimated_withdraw_fee"):
            self.assertIsNone(result[field])
        self.assertEqual(result["no_commission"], 1)
        self.assertEqual(result["recorded_cost"], 30)
        self.assertEqual((await self.csv_report())["Чистая прибыль по учтённым сделкам"], "недоступно")
        self.assertEqual(ingest_deal(self.shop, dto("old", value=80), historical=True), "updated")
        self.assertEqual((await self.report())["net_profit"], 50)
        pair = dto("old", value=80, fee=20)
        self.assertEqual(ingest_deal(self.shop, pair, historical=True), "updated")
        self.assertEqual(ingest_deal(self.shop, pair, historical=True), "duplicate")
        self.assertEqual(ingest_deal(self.shop, dto("old", value=90), historical=True), "duplicate")
        result = await self.report()
        self.assertEqual((result["revenue_for_net"], result["commission"], result["net_profit"]), (100, 20, 50))
        self.assertEqual(self.shop.get_profit(pk)["cost_price"], 30)

    async def test_mixed_coverage_does_not_publish_partial_fee_as_total(self):
        for key, tx in (("one", {"value": 80}), ("two", {"value": 80, "fee": 20})):
            ingest_deal(self.shop, dto(key, **tx), historical=True)
            self.cost(key)
        self.shop.record_deal("old", "CONFIRMED", price=80, historical=True, success_at=STAMP)
        self.cost("old")
        ingest_deal(self.scope(B), dto("old", value=80), historical=True)
        result = await self.report()
        self.assertEqual((result["net_count"], result["no_commission"], result["net_only_count"]), (2, 1, 1))
        self.assertEqual((result["revenue_net"], result["net_profit"]), (160, 100))
        self.assertIsNone(result["commission"])
        self.assertIsNone(result["revenue_for_net"])

    async def test_confirmed_credit_replaces_provisional_amount_only(self):
        self.shop.record_deal("sale", "PAID", price=0, amount_basis="net")
        ingest_deal(self.shop, dto("sale", value=80), historical=True)
        self.cost("sale")
        self.assertEqual((await self.report())["net_profit"], 50)
        self.shop.record_deal("legacy", "CONFIRMED", price=120, success_at=STAMP, historical=True)
        ingest_deal(self.shop, dto("legacy", value=80), historical=True)
        self.cost("legacy")
        self.assertEqual(self.shop.get_deal_by_playerok_id("legacy").price, 120)
        self.assertEqual((await self.report())["no_commission"], 1)

    def test_missing_sdk_zero_real_zero_and_detail_priority(self):
        self.assertIsNone(dto("missing", fee=0)["item_price"])
        sale = dto("free", value=0)
        self.assertEqual((sale["item_price"], sale["amount_basis"]), (0, "net"))
        PlayerokClient._apply_deal_details(sale, {"item_price": 999})
        self.assertEqual(sale["item_price"], 0)
        PlayerokClient._apply_deal_details(sale, dto("free", value=0, fee=0))
        self.assertEqual((sale["item_price"], sale["transaction_fee"], sale["amount_basis"]), (0, 0, "gross"))
        self.assertIsNone(_deal_dict({"direction": "IN", "transaction": {"value": 80}}).get("amount_basis"))

    def test_explicit_legacy_evidence_and_ambiguous_migration(self):
        self.shop.record_deal("verified", "CONFIRMED", price=80, amount_basis="net",
                              success_at=STAMP, historical=True)
        self.cost("verified")
        rows = self.shop.period_profit_rows("2025-01-01", "2027-01-01")
        result = net_summary(rows, self.shop.get_settings())
        self.assertEqual((result["revenue_net"], result["net_profit"], result["estimated_fee_count"]), (80, 50, 0))
        with sqlite3.connect(":memory:") as db:
            db.row_factory = sqlite3.Row
            db.executescript("CREATE TABLE deals(price REAL, transaction_fee REAL);"
                             "INSERT INTO deals VALUES (80,NULL), (100,20);")
            db.executescript((MIGRATIONS_DIR / "055_deal_amount_basis.sql").read_text())
            old, pair = [dict(r) for r in db.execute("SELECT * FROM deals ORDER BY rowid")]
            self.assertEqual(old, {"price": 80, "transaction_fee": None, "amount_basis": None})
            self.assertEqual(sale_amounts(old), (None, None, None))
            self.assertEqual(sale_amounts(pair), (100, 20, 80))
