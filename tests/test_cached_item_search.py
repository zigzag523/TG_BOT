import asyncio
from types import SimpleNamespace

from bot.services.item_ops import ItemOpsMixin
from core.permissions import AccessDenied
from database.models import Plan
from tests.base import A, B, Base


class CachedItemSearchTests(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.PRO)
        self.give(B, Plan.PRO)
        self.one = self.connect_test_account(A, "cache-one")
        self.two = self.connect_test_account(A, "cache-two")
        self.other = self.connect_test_account(B, "cache-other")
        self.scope_a = self.scope(A).bind(self.one)
        self.scope_b = self.scope(A).bind(self.two)
        self.scope_a.items_cache_upsert([
            dict(id="abc", name="ПРИВЕТ", status="APPROVED", price=12),
            dict(id="def", name="привет %_", status="DRAFT", price=13),
            dict(id="hidden", name="привет", status="BLOCKED", price=1),
        ])
        self.scope_b.items_cache_upsert([dict(id="abc", name="чужой магазин", status="APPROVED", price=44)])
        self.scope(B).bind(self.other).items_cache_upsert(
            [dict(id="abc", name="другой продавец", status="APPROVED", price=99)])
        self.service = SimpleNamespace(perms=self.perms)

    def search(self, q, connection=None):
        return asyncio.run(ItemOpsMixin.miniapp_cached_items(
            self.service, A, query=q, connection_id=self.one if connection is None else connection))

    def test_unicode_exact_id_and_literal_search(self):
        self.assertEqual([r["id"] for r in self.search("ПрИвЕт")["items"]], ["abc", "def"])
        self.assertEqual([r["id"] for r in self.search("ABC")["items"]], ["abc"])
        self.assertEqual([r["id"] for r in self.search("%_")["items"]], ["def"])

    def test_scope_and_coverage(self):
        self.scope_a.update_settings({"own_items_catalog_synced_at": "2026-11-01T00:00:00Z"})
        result = self.search("abc")
        self.assertEqual(result["coverage"], "unknown")
        self.assertEqual(result["cached_count"], 2)
        self.assertEqual(result["last_full_sync_at"], "2026-11-01T00:00:00Z")
        self.assertEqual(result["items"][0]["price"], 12)
        self.assertEqual(self.search("not_found")["items"], [])
        for cid in (self.two, self.other):
            with self.assertRaises(AccessDenied):
                self.search("abc", cid)
        self.scope(A).set_active_connection(self.two)
        self.assertEqual(self.search("abc", self.two)["items"][0]["price"], 44)

    def test_bounded_and_unverified(self):
        self.scope_a.items_cache_upsert([dict(id=f"item-{i:03}", name="match", status="SOLD") for i in range(90)])
        data = self.search("match")
        self.assertTrue(data["truncated"])
        self.assertEqual(len(data["items"]), 50)
        self.assertEqual(data["items"][0]["id"], "item-000")
        for q in (" ", "a", "x"*129, "abc\n"):
            with self.assertRaises(ValueError):
                self.search(q)
        self.scope(A).set_connection_status(self.one, "pending", "cache-one")
        with self.assertRaises(AccessDenied):
            self.search("abc")
