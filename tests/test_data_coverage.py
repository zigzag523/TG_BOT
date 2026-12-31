"""#61: offline read-only dashboard coverage, with explicit shop scope."""
from datetime import timedelta

from bot.service import BotService
from database.models import Plan
from modules.data_coverage import build_data_coverage
from tests.base import A, B, Base


class TestDataCoverage(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.START)
        self.give(B, Plan.START)
        self.a1 = self.connect_test_account(A, "a-one")
        self.a2 = self.connect_test_account(A, "a-two")
        self.b1 = self.connect_test_account(B, "b-one")
        self.service = object.__new__(BotService)
        self.service.users = self.users
        self.service.perms = self.perms
        self.service.repo = self.repo
        self.service.config = self.config

    def read(self, actor=A, cid=None):
        if cid is not None:
            self.scope(actor).set_active_connection(cid)
        return {row["domain"]: row for row in self.service.miniapp_dashboard(actor)["data_coverage"]}

    def test_exact_store_no_api_no_mutations(self):
        # No Playerok manager on this service. If upstream is called the test fails.
        now = self.repo.now_iso()
        self.scope(A).bind(self.a1).update_settings({"sales_sync": {"state": "done", "at": now}})
        self.scope(A).bind(self.a2).update_settings({"sales_sync": {"state": "partial", "at": now},
                                                    "sales_sync_cursor": "private-cursor"})
        self.scope(B).bind(self.b1).update_settings({"seller_review_sync_error": "ClientRateLimited"})
        snapshot = self.scope(A).bind(self.a1).get_settings()
        first = self.read(A, self.a1)
        second = self.read(A, self.a2)
        other = self.read(B, self.b1)
        self.assertEqual(first["sales"]["status"], "fresh")
        self.assertEqual(second["sales"]["status"], "partial")
        self.assertNotIn("private-cursor", str(second))
        self.assertEqual(other["sales"]["status"], "never")
        self.assertEqual(other["reviews"]["error"], "rate_limited")
        self.assertEqual(snapshot["accounts"], self.scope(A).bind(self.a1).get_settings()["accounts"])
        before = self.scope(A).get_settings()
        self.read(A)
        self.assertEqual(before, self.scope(A).get_settings())

    def test_marker_does_not_mean_current_complete(self):
        now = self.repo.now_iso()
        self.scope(A).bind(self.a1).update_settings({
            "own_items_catalog_synced_at": now,
            "seller_transactions_cache": {"cached_at": now, "has_next": False,
                                          "items": [{"secret": "never-return-me"}]},
            "buyer_crm_sync_at": now,
        })
        rows = self.read(A, self.a1)
        self.assertEqual(rows["catalog"]["status"], "unknown")
        self.assertEqual(rows["catalog"]["last_success"], now)
        self.assertEqual(rows["wallet"]["status"], "unknown")
        self.assertEqual(rows["wallet"]["basis"], "first_wallet_page")
        self.assertNotIn("never-return-me", str(rows))
        self.assertEqual(rows["buyers"]["status"], "unknown")
        self.assertIsNone(rows["buyers"]["last_success"])
        self.assertEqual(rows["buyers"]["last_attempt"], now)

    def test_analyst_cannot_see_wallet_or_buyer_metadata(self):
        actor = 900661
        self.scope(A).team_member_add(actor, "analyst")
        self.accept_team_invite(actor)
        self.scope(A).set_active_connection(self.a1)
        rows = self.read(actor)
        self.assertEqual(set(rows), {"catalog", "reviews", "sales"})
        self.scope(A).update_settings({"stats_visible": False})
        self.assertEqual(set(self.read(actor)), {"catalog", "reviews"})

    def test_unconnected_and_expired_entitlement_hidden(self):
        self.assertEqual(self.service.miniapp_dashboard(987654)["data_coverage"], [])
        self.now += timedelta(days=31)
        self.assertEqual(self.read(A, self.a1), {})

    def test_status_does_not_follow_successful_connection_ping(self):
        old = (self.now-timedelta(days=2)).isoformat()
        future = (self.now+timedelta(days=2)).isoformat()
        settings = {
            "sales_sync": {"state": "done", "at": old},
            "own_items_catalog_synced_at": future,
            "seller_review_sync_error": "ClientForbidden",
            "seller_review_sync_at": self.repo.now_iso(),
            "seller_transactions_cache": {"cached_at": "invalid"},
        }
        domains = {"sales", "catalog", "reviews", "wallet"}
        rows = {row["domain"]: row for row in build_data_coverage(settings, self.now, domains, "active")}
        self.assertEqual(rows["sales"]["status"], "stale")
        self.assertEqual(rows["catalog"]["status"], "unknown")
        self.assertIsNone(rows["catalog"]["last_success"])
        self.assertEqual(rows["reviews"]["status"], "blocked")
        self.assertEqual(rows["reviews"]["error"], "forbidden")
        self.assertEqual(rows["wallet"]["status"], "unknown")
        blocked = build_data_coverage(settings, self.now, domains, "auth_failed")
        self.assertTrue(all(row["status"] == "blocked" and row["error"] == "auth" for row in blocked))

    def test_scope_change_during_authorization_rejects_projection(self):
        self.scope(A).set_active_connection(self.a1)
        ctx = self.perms.authorize_basic(A)
        active = self.service._active_conn(ctx)
        settings = ctx.scope.get_settings()
        self.scope(A).set_active_connection(self.a2)
        rows = self.service._dashboard_data_coverage(A, ctx, active, settings, self.now)
        self.assertEqual(rows, [])
