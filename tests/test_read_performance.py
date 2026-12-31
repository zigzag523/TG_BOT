"""Offline feedback loop: python -m pytest -qs tests/test_read_performance.py.

Compare operation counts and medians on the same host. No wall-clock thresholds.
"""
import asyncio
import json
from statistics import median
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from bot.service import BotService
from core.permissions import Feature
from database.models import Plan
from modules.customer_delivery import CustomerDelivery
from playerok.client import PlayerokClientFactory
from tests.base import A, Base
from tests.test_connect_flow import KEY


class MemorySecrets:
    """Keep the large synthetic pool in memory for the read benchmark."""
    def __init__(self):
        self.entries = {}

    def put(self, uid, value):
        ref = str(len(self.entries))
        self.entries[uid, ref] = value
        return ref

    def get(self, ref, uid):
        return self.entries[uid, ref]


class TestReadPerformance(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.shop = self.connect_test_account(A, "seller")
        self.scope_ = scope = self.scope(A)
        self.service = service = object.__new__(BotService)
        service.repo, service.perms = self.repo, self.perms
        service.customer_delivery = CustomerDelivery(MemorySecrets(), self.repo, perms=self.perms, manager=self.delivery_manager())
        ctx = self.perms.authorize(A, Feature.AUTO_DELIVERY)
        service._ctx = self.perms.authorize_basic
        self.calls = []
        for index in range(40):
            key = f"name:product-{index}"
            scope.set_customer_delivery_item(key, "fixture")
            asyncio.run(service.customer_delivery.add_stock(ctx, key, [f"fixture-{index}-{n}" for n in range(80)]))
            watch = scope.competitor_watch_add(str(index), key, 100)
            with self.db.tx() as c:
                c.executemany(
                    "INSERT INTO competitor_price_history(watch_id,user_id,connection_id,price,recorded_at) "
                    "VALUES (?,?,?,?,?)",
                    [(watch, scope.user_id, self.shop, n, self.now.isoformat()) for n in range(101, 141)],
                )
        other = scope.bind(self.connect_test_account(A, "other"))
        other.set_customer_delivery_item("name:product-0", "fixture")
        asyncio.run(service.customer_delivery.add_stock(ctx.for_connection(other.connection_id), "name:product-0", ["private"]))
        other.competitor_watch_add("0", "other", 999)
        self.scope_.set_active_connection(self.shop)

    async def measure(self, label, read):
        connect = self.db._connect
        samples = []

        def counted_connect():
            db = connect()
            db.set_trace_callback(lambda sql: selects.append(1) if sql.startswith(("SELECT", "WITH")) else None)
            return db

        for _ in range(3):
            selects = []
            self.calls.clear()
            with patch.object(self.db, "_connect", counted_connect):
                start = perf_counter()
                result = await read()
                samples.append(1000 * (perf_counter() - start))
        print(f"{label}: {median(samples):.1f} ms, SELECT={len(selects)}, HTTP={len(self.calls)}")
        return result, len(selects)

    def test_screen_reads(self):
        asyncio.run(self.run_screens())

    async def run_screens(self):
        service = self.service
        delivery, stock_reads = await self.measure("delivery", lambda: service.miniapp_delivery_state(A))
        watches, history_reads = await self.measure("competitors", lambda: service.miniapp_competitors(A))
        self.assertEqual(len(delivery["templates"]), 40)
        for template in delivery["templates"]:
            self.assertEqual(template["pool"]["available"], 80)
            stock_ids = [row["id"] for row in template["available_stock"]]
            start = int(template["item_id"].split("-")[-1]) * 80 + 80
            self.assertEqual(stock_ids, list(range(start, start - 50, -1)))
        self.assertNotIn("fixture", repr(delivery))
        self.assertEqual(len(watches["items"]), 40)
        self.assertEqual(watches["comparison_connection_id"], self.shop)
        self.assertEqual(watches["comparison_as_of"], self.repo.now_iso())
        self.assertNotIn("other", repr(watches["items"]))
        for watch in watches["items"]:
            self.assertEqual([point["price"] for point in watch["history"]], list(range(129, 141)))
        client = await PlayerokClientFactory().create(KEY)
        service.connections = SimpleNamespace(get_client=AsyncMock(return_value=client))

        async def send(request, **kwargs):
            body = json.loads(request.content)
            op = body["operationName"]
            self.calls.append(op)
            await asyncio.sleep(0.025)
            if op == "viewer":
                data = {"viewer": {"id": "seller"}}
            else:
                self.assertIn(op, ("Testimonials", "Transactions"))
                self.assertEqual(body["variables"]["filter"], {"userId": "seller"})
                rows = [{"node": {"id": str(n), "rating": 5, "status": "APPROVED" if op == "Testimonials"
                                  else "CONFIRMED", "value": 10, "direction": "IN"}} for n in range(24)]
                data = {op.lower(): {"edges": rows, "totalCount": 24, "pageInfo": {"hasNextPage": False}}}
            return httpx.Response(200, request=request, json={"data": data})

        async def history():
            self.assertEqual(await client.whoami(), "seller")
            reviews = await service.miniapp_seller_reviews(A)
            wallet = await service.miniapp_seller_transactions(A)
            return len(reviews["items"]), len(wallet["items"])

        try:
            with patch.object(client._account.http.client, "send", send):
                counts, _ = await self.measure("identity + reviews + wallet", history)
            self.assertEqual(counts, (24, 24))
            self.assertEqual(self.calls, ["viewer", "Testimonials", "Transactions"])
            # Leave headroom for fixed permission checks but reject one query per row.
            self.assertLessEqual(stock_reads, 15)
            self.assertLessEqual(history_reads, 15)
        finally:
            await client.close()
