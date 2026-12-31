"""Offline review quality observations: exact scope, sparse samples, no PII or writes."""
import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
from bot.miniapp.server import create_app
from database.models import Plan
from modules.review_quality import observed_quality
from tests.base import A, B
from tests.test_bot_service import ServiceBase
from tests.test_miniapp_server import TOKEN, signed_init_data


class ReviewQualityTests(ServiceBase):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.cid = self.connect_test_account(A, "seller")
        self.other = self.connect_test_account(A, "other")
        self.scope_a = self.scope(A).bind(self.cid)
        self.scope_a.set_active_connection(self.cid)
        self.svc._api = AsyncMock(side_effect=AssertionError("no marketplace API"))

    def read(self, actor=A, cid=None):
        return asyncio.run(self.svc.miniapp_review_quality(actor, self.cid if cid is None else cid))

    def add(self, index, date="2026-11-12T12:00:00Z", rating=5, status="APPROVED", *, scope=None, link=True):
        scope = scope or self.scope_a
        deal_id = f"deal-{index}"
        if link:
            scope.record_deal(deal_id, "CONFIRMED", "Synthetic Item", 100, item_id="exact-item",
                              buyer_id="private-buyer")
        scope.upsert_seller_reviews([dict(id=f"review-{index}", status=status, rating=rating,
                                          deal_id=deal_id, created_at=date, text="private-review",
                                          buyer_username="private-buyer")])

    def test_two_equal_periods_and_updated_status_rating(self):
        for i in range(5):
            self.add(i, "2026-10-12T12:00:00Z", 1 if i == 0 else 5)
            self.add(i+5, rating=2 if i == 0 else 4)
        self.add("end", "2026-12-01T00:00:00Z")
        self.add("old", "2026-10-01T23:59:59Z")
        self.add("no-date", None)
        self.add("bad-date", "2026-11-31T00:00:00Z")
        self.add("unlinked", link=False)
        self.add("invalid", rating=99)
        self.add("tombstone")
        self.add("tombstone", status="DELETED", rating=None)
        self.add(6, rating=3)  # same review id: update, not double count
        before = self.scope_a.seller_review_count()
        result = self.read()
        self.assertEqual(self.scope_a.seller_review_count(), before)
        previous, recent = result["periods"]
        self.assertEqual((previous["eligible"], previous["low_count"], previous["low_share"]), (5, 1, 20))
        self.assertEqual((recent["eligible"], recent["low_count"], recent["low_share"]), (5, 1, 20))
        self.assertAlmostEqual(recent["average_rating"], 3.4)
        self.assertEqual((recent["approved_observed"], recent["unlinked"], recent["invalid_rating"]), (7, 1, 1))
        self.assertEqual((result["excluded_status"], result["unknown_date"], result["outside_period"]), (1, 2, 2))
        self.assertEqual(result["coverage"], "partial")
        self.assertNotIn("private-", repr(result))
        self.assertNotIn("deal-", repr(result))
        self.assertNotIn("exact-item", repr(result))
        self.svc._api.assert_not_awaited()

    def test_sparse_unknown_and_cross_store_deal_id(self):
        self.add("cross", link=False)
        self.scope_a.bind(self.other).record_deal("deal-cross", "CONFIRMED", "Other Item", 9,
                                                  item_id="other-item")
        self.add("local", rating=1)
        result = self.read()
        recent = result["periods"][1]
        self.assertEqual((recent["eligible"], recent["unlinked"], recent["low_count"]), (1, 1, 1))
        self.assertIsNone(recent["low_share"])
        self.assertIsNone(recent["average_rating"])
        self.assertIsNone(result["periods"][0]["average_rating"])
        self.svc._api.assert_not_awaited()

    def test_exact_scope_and_operator_denied(self):
        member = self.scope_a.team_member_add(B, "operator")
        self.assertTrue(member)
        self.accept_team_invite(B, self.scope_a.user_id)
        with self.assertRaises(PermissionError):
            self.read(actor=B)
        with self.assertRaises(PermissionError):
            self.read(cid=self.other)
        self.scope_a.set_active_connection(self.other)
        with self.assertRaises(PermissionError):
            self.read()
        self.assertEqual(self.read(cid=self.other)["periods"][1]["eligible"], 0)
        self.svc._api.assert_not_awaited()

    def test_changed_store_ref_or_revoked_visibility_denies(self):
        self.add(1)
        original = type(self.scope_a).seller_review_quality_rows
        def rotate(scope, *args):
            row = original(scope, *args)
            old = scope.get_connection(self.cid).credentials_ref
            self.assertTrue(scope.replace_connection_credentials_ref(
                self.cid, old, "new-synthetic-ref", verified_id="seller"))
            return row
        with patch.object(type(self.scope_a), "seller_review_quality_rows", rotate):
            with self.assertRaises(PermissionError):
                self.read()
        self.scope_a.update_settings({"stats_visible": False})
        with self.assertRaises(PermissionError):
            self.read()
        self.svc._api.assert_not_awaited()

    def test_missing_opaque_ref_denied(self):
        self.scope_a.set_connection_status(self.cid, "active", clear_credentials_ref=True)
        with self.assertRaises(PermissionError):
            self.read()

    def test_signed_route_no_marketplace(self):
        self.add("signed")
        config = replace(self.config, telegram_bot_token=TOKEN)
        async def scenario():
            async with TestClient(TestServer(create_app(config, self.svc))) as http:
                headers = {"Authorization": "tma " + signed_init_data(A)}
                route = "/api/seller/review-quality"
                for suffix in ("", "?connection_id=x", f"?connection_id={self.other}"):
                    self.assertGreaterEqual((await http.get(route+suffix, headers=headers)).status, 400)
                self.assertGreaterEqual((await http.get(route+f"?connection_id={self.cid}")).status, 400)
                response = await http.get(route+f"?connection_id={self.cid}", headers=headers)
                self.assertEqual(response.status, 200)
                self.assertEqual((await response.json())["periods"][1]["eligible"], 1)
        asyncio.run(scenario())
        self.svc._api.assert_not_awaited()

    def test_bounded_source_no_partial_comparison(self):
        row = {"created_at":"2026-11-12T12:00:00Z", "rating":5, "status":"APPROVED", "linked":1}
        result = observed_quality([row] * 5001, "2026-10-02T00:00:00Z", "2026-11-01T00:00:00Z",
                                  "2026-12-01T00:00:00Z")
        self.assertTrue(result["truncated"])
        self.assertEqual(result["periods"], [])
        self.assertIsNone(result["cached_count"])
