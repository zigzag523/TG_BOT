import asyncio
from uuid import UUID

from core.permissions import Feature
from database.models import Plan
from modules.item_sync import ItemSync
from tests.base import A, Base


class TestFunnelMetricCoverage(Base):
    def test_full_catalog_sync_persists_bounded_exact_metric_pairs(self):
        self.give(A, Plan.ULTRA)
        cid = self.connect_test_account(A)
        ctx = self.perms.authorize(A, Feature.ITEMS_LIST).for_connection(cid)
        ids = [str(UUID(int=n)) for n in range(1, 13)]
        calls = []

        class Client:
            async def list_my_items(self, status, cursor, first):
                items = [{"id": item_id, "name": "Fixture", "status": "APPROVED",
                          "approval_date": "2026-11-01T00:00:00Z",
                          "views_counter": None, "deals_counter": None} for item_id in ids] if status == "APPROVED" else []
                if items:
                    items[-1].update(views_counter=100, deals_counter=2)
                return {"items": items, "total": len(items), "has_next": False}

            async def get_item(self, item_id):
                calls.append(item_id)
                if len(calls) == 8:
                    return {"id": "other", "views_counter": 99, "deals_counter": 99}
                return {"id": item_id, "views_counter": 10, "deals_counter": 1}

        asyncio.run(ItemSync().run(ctx, Client()))
        self.assertEqual(calls, ids[:8])
        totals = ctx.scope.latest_metric_totals()
        self.assertEqual(totals["items"], 12)
        self.assertIsNone(totals["views"])
        self.assertIsNone(totals["deals"])
        self.assertEqual(totals["paired_known_count"], 8)
        self.assertEqual(totals["paired_views_sum"], 170)
        self.assertEqual(totals["paired_deals_sum"], 9)
