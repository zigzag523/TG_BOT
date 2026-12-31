import asyncio
from datetime import timedelta
from unittest.mock import patch
from types import SimpleNamespace

from bot.services.item_ops import ItemOpsMixin
from core.permissions import AccessDenied
from database.models import Plan
from database.repository import UserScope, iso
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

    def test_observation_age_counts_exact_store_snapshot_not_just_matches(self):
        self.scope_a.items_cache_upsert([
            dict(id="edge", name="not query", status="SOLD"),
            dict(id="bad", name="not query", status="APPROVED"),
            dict(id="future", name="not query", status="DRAFT"),
        ])
        with self.db.tx() as c:
            for item_id, observed_at in (
                ("abc", iso(self.now - timedelta(minutes=31))),
                ("edge", iso(self.now - timedelta(minutes=30))),
                ("bad", "invalid-timestamp"),
                ("future", iso(self.now + timedelta(seconds=1))),
            ):
                c.execute("UPDATE items_cache SET synced_at=? WHERE user_id=? AND connection_id=? AND item_id=?",
                          (observed_at, self.scope_a.user_id, self.one, item_id))
        self.scope_a.update_settings({"own_items_catalog_synced_at": iso(self.now - timedelta(days=1))})
        result = self.search("abc")
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(result["cached_count"], 5)
        self.assertEqual(result["catalog_observations"], {
            "recent_count": 2, "older_count": 1, "unknown_count": 2,
            "oldest_at": iso(self.now - timedelta(minutes=31)), "newest_at": iso(self.now),
            "as_of": iso(self.now), "age_window_seconds": 1800,
            "current_coverage": "unknown", "last_attempt": "unknown",
        })
        self.assertEqual(result["last_full_sync_at"], iso(self.now - timedelta(days=1)))
        no_matches = self.search("no such item")
        self.assertEqual(no_matches["items"], [])
        self.assertEqual(no_matches["catalog_observations"], result["catalog_observations"])
        self.assertIsNone(self.search("bad")["items"][0]["synced_at"])
        self.assertIsNone(self.search("future")["items"][0]["synced_at"])

    def test_invalid_marker_and_empty_store_do_not_imply_complete(self):
        self.scope_a.update_settings({"own_items_catalog_synced_at": iso(self.now + timedelta(days=1))})
        self.assertIsNone(self.search("abc")["last_full_sync_at"])
        with self.db.tx() as c:
            c.execute("DELETE FROM items_cache WHERE user_id=? AND connection_id=?", (self.scope_a.user_id, self.one))
        data = self.search("abc")
        self.assertEqual(data["cached_count"], 0)
        self.assertEqual(data["coverage"], "unknown")
        self.assertEqual(data["catalog_observations"], {
            "recent_count": 0, "older_count": 0, "unknown_count": 0,
            "oldest_at": None, "newest_at": None, "as_of": iso(self.now), "age_window_seconds": 1800,
            "current_coverage": "unknown", "last_attempt": "unknown",
        })

    def test_snapshot_rechecks_active_store_and_same_account_identity(self):
        original = UserScope.items_cache_search_snapshot
        def switch(scope, query, **kwargs):
            data = original(scope, query, **kwargs)
            self.scope(A).set_active_connection(self.two)
            return data
        with patch.object(UserScope, "items_cache_search_snapshot", switch), self.assertRaises(AccessDenied):
            self.search("abc")
        self.scope(A).set_active_connection(self.one)
        def change_ref(scope, query, **kwargs):
            data = original(scope, query, **kwargs)
            with self.db.tx() as c:
                c.execute("UPDATE playerok_connections SET encrypted_credentials_reference=? WHERE id=?",
                          ("different-ref", self.one))
            return data
        with patch.object(UserScope, "items_cache_search_snapshot", change_ref), self.assertRaises(AccessDenied):
            self.search("abc")

    def test_staff_retains_existing_search_but_no_new_observation_breakdown(self):
        actor = 717171
        self.scope(A).team_member_add(actor, "analyst")
        self.accept_team_invite(actor)
        result = asyncio.run(ItemOpsMixin.miniapp_cached_items(self.service, actor, query="abc", connection_id=self.one))
        self.assertEqual(result["items"][0]["id"], "abc")
        self.assertNotIn("catalog_observations", result)
        self.assertEqual(result["coverage"], "unknown")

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
