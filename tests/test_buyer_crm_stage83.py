from __future__ import annotations

import unittest

from tests.base import A, B, Base


class TestBuyerCRMStage83(Base):
    def test_failed_sdk_order_is_dated_separately_from_refunds(self):
        from PlayerokAPI.types import Deal
        from playerok.client import _deal_dict
        from playerok.listener import ingest_deal

        scope = self.scope(A)
        row = {"id": "failed", "status": "FAILED", "direction": "OUT",
               "user": {"id": "buyer-7"}, "updatedAt": "2026-04-02T02:00:00Z"}
        deal = _deal_dict(Deal.from_dict(row))
        self.assertEqual(ingest_deal(scope, deal, historical=True), "new")
        self.assertEqual(scope.period_summary("cancel_at", "2026-04-01", "2026-04-03")[0], 1)
        self.assertEqual(scope.category_summary("refund")[0], 0)
        self.assertEqual(scope.buyer_crm_list()[0]["buyer_id"], "buyer-7")
        self.assertIsNone(_deal_dict(Deal.from_dict(dict(row, updatedAt=None))).get("cancel_at"))

    def test_buyer_id_is_attached_on_first_ingest_and_later_enrichment(self):
        scope = self.scope(A)
        self.assertEqual(scope.record_deal("deal-1", "PAID", "Товар", 100, item_id="item-1"), "new")
        self.assertEqual(scope.record_deal("deal-1", "CONFIRMED", "Товар", 100,
                                           item_id="item-1", buyer_id="buyer-42"), "updated")
        rows = scope.buyer_crm_list()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["buyer_id"], "buyer-42")
        self.assertEqual(rows[0]["sales_count"], 1)
        self.assertEqual(rows[0]["spent_total"], 100)

    def test_only_confirmed_deals_count_as_buyer_purchases(self):
        scope = self.scope(A)
        scope.record_deal("deal-paid", "PAID", "Товар 1", 100, buyer_id="buyer-repeat")
        scope.record_deal("deal-sent", "SENT", "Товар 2", 200, buyer_id="buyer-repeat")
        scope.record_deal("deal-done", "CONFIRMED", "Товар 3", 300, buyer_id="buyer-repeat")
        scope.record_deal("deal-refund", "ROLLED_BACK", "Возврат", 500, buyer_id="buyer-repeat")
        scope.record_deal("deal-failed", "FAILED", "Неудача", 600, buyer_id="buyer-repeat")
        scope.record_deal("deal-no-buyer", "CONFIRMED", "Товар 4", 400)
        row = scope.buyer_crm_list()[0]
        self.assertEqual(row["deals_count"], 5)
        self.assertEqual(row["active_count"], 2)
        self.assertEqual(row["refunds_count"], 1)
        self.assertEqual(row["purchase_count"], 1)
        self.assertEqual(row["sales_count"], 1)
        self.assertEqual(row["spent_total"], 300)
        self.assertEqual(scope.buyer_crm_coverage(), {"deals_total": 6, "with_buyer": 5, "without_buyer": 1})

    def test_uuid_buyer_id_variants_are_grouped_as_one_buyer(self):
        scope = self.scope(A)
        canonical = "123e4567-e89b-12d3-a456-426614174000"
        scope.record_deal("uuid-deal-1", "CONFIRMED", "Первый", 100, buyer_id=canonical.upper())
        scope.record_deal("uuid-deal-2", "CONFIRMED", "Второй", 200, buyer_id="{" + canonical + "}")
        rows = scope.buyer_crm_list()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["buyer_id"], canonical)
        self.assertEqual(rows[0]["purchase_count"], 2)
        self.assertEqual(rows[0]["spent_total"], 300)
        self.assertEqual(scope.buyer_crm_count(), 1)
        saved = scope.buyer_profile_save("{" + canonical.upper() + "}", "vip", [], "UUID alias")
        self.assertEqual(saved["buyer_id"], canonical)
        self.assertEqual(scope.buyer_crm_get(canonical.upper())["note"], "UUID alias")

    def test_existing_uuid_aliases_are_consolidated_by_migration(self):
        scope = self.scope(A)
        canonical = "123e4567-e89b-12d3-a456-426614174000"
        uid = self.repo.find_user_by_telegram_id(A).id
        scope.record_deal("legacy-uuid-1", "CONFIRMED", "Первый", 100, buyer_id=canonical)
        scope.record_deal("legacy-uuid-2", "CONFIRMED", "Второй", 200, buyer_id=canonical)
        with self.db.tx() as conn:
            conn.execute(
                "UPDATE deals SET buyer_id=? WHERE user_id=? AND playerok_deal_id=?",
                (canonical.upper(), uid, "legacy-uuid-1"),
            )
            conn.execute(
                "UPDATE deals SET buyer_id=? WHERE user_id=? AND playerok_deal_id=?",
                ("{" + canonical + "}", uid, "legacy-uuid-2"),
            )
            conn.executemany(
                "INSERT INTO buyer_profiles(user_id,connection_id,buyer_id,segment,tags_json,note,created_at,updated_at) "
                "VALUES (?,NULL,?,?,?,?,?,?)",
                [
                    (uid, canonical.upper(), "watch", '["old"]', "Старая заметка",
                     "2026-11-01T00:00:00Z", "2026-11-02T00:00:00Z"),
                    (uid, "{" + canonical + "}", "vip", '["new"]', "Актуальная заметка",
                     "2026-11-03T00:00:00Z", "2026-11-04T00:00:00Z"),
                ],
            )
            conn.execute("DELETE FROM schema_migrations WHERE version='045_normalize_buyer_crm_ids'")

        self.assertEqual(self.db.migrate(), ["045_normalize_buyer_crm_ids"])
        rows = scope.buyer_crm_list()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["buyer_id"], canonical)
        self.assertEqual(rows[0]["purchase_count"], 2)
        self.assertEqual(rows[0]["spent_total"], 300)
        self.assertEqual(rows[0]["segment"], "vip")
        self.assertEqual(rows[0]["note"], "Актуальная заметка")
        with self.db.tx(write=False) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM buyer_profiles WHERE user_id=? AND buyer_id=?",
                (uid, canonical),
            ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_profile_tags_notes_and_segments_are_scoped(self):
        scope = self.scope(A)
        scope.record_deal("deal-a", "CONFIRMED", "Товар A", 250, buyer_id="shared-buyer")
        saved = scope.buyer_profile_save("shared-buyer", "vip", ["повторный", "надёжный"], "Покупает часто")
        self.assertEqual(saved["segment"], "vip")
        self.assertEqual(saved["tags"], ["повторный", "надёжный"])
        self.assertEqual(saved["note"], "Покупает часто")
        self.assertEqual(self.scope(B).buyer_crm_list(), [])
        self.assertIsNone(self.scope(B).buyer_crm_get("shared-buyer"))

    def test_public_buyer_profile_is_cached_and_retrievable_in_crm(self):
        scope = self.scope(A)
        scope.record_deal("deal-public", "CONFIRMED", "Товар", 350, buyer_id="buyer-public")
        self.assertTrue(scope.save_buyer_public_profile(
            "buyer-public", username="public_nick", display_name="Публичное Имя"
        ))
        row = scope.buyer_crm_list()[0]
        self.assertEqual(row["buyer_username"], "public_nick")
        self.assertEqual(row["buyer_display_name"], "Публичное Имя")
        self.assertEqual(scope.buyers_missing_public_profiles("2026-12-01T11:59:00Z"), [])
        self.assertEqual(self.scope(B).buyer_crm_list(), [])

    def test_profile_does_not_accept_unknown_buyer(self):
        self.assertIsNone(self.scope(A).buyer_profile_save("unknown", "regular", [], ""))

    def test_buyer_profiles_are_separated_by_playerok_connection(self):
        connection_a = self.connect_test_account(A, "account-buyer-a")
        connection_b = self.connect_test_account(A, "account-buyer-b")
        scope_a = self.repo.scope(self.repo.find_user_by_telegram_id(A).id, connection_a)
        scope_b = self.repo.scope(self.repo.find_user_by_telegram_id(A).id, connection_b)
        scope_a.record_deal("same-deal", "CONFIRMED", "Товар A", 100, buyer_id="buyer-1")
        scope_b.record_deal("same-deal", "CONFIRMED", "Товар B", 200, buyer_id="buyer-1")
        scope_a.buyer_profile_save("buyer-1", "vip", [], "Аккаунт A")
        scope_b.buyer_profile_save("buyer-1", "watch", [], "Аккаунт B")
        self.assertEqual(scope_a.buyer_crm_get("buyer-1")["note"], "Аккаунт A")
        self.assertEqual(scope_b.buyer_crm_get("buyer-1")["note"], "Аккаунт B")

    def test_buyer_crm_paginates_without_crossing_scope(self):
        scope = self.scope(A)
        for index in range(7):
            scope.record_deal(f"deal-page-{index}", "CONFIRMED", f"Товар {index}",
                              100 + index, buyer_id=f"buyer-page-{index}")
        self.assertEqual(scope.buyer_crm_count(), 7)
        first = scope.buyer_crm_list(limit=3, offset=0)
        second = scope.buyer_crm_list(limit=3, offset=3)
        final = scope.buyer_crm_list(limit=3, offset=6)
        self.assertEqual((len(first), len(second), len(final)), (3, 3, 1))
        self.assertEqual(len({row["buyer_id"] for row in first + second + final}), 7)
        self.assertEqual(self.scope(B).buyer_crm_count(), 0)

    def test_buyer_crm_sorting_is_global_and_uses_requested_metric(self):
        scope = self.scope(A)
        for index in range(3):
            scope.record_deal(f"sales-{index}", "CONFIRMED", "Много покупок", 100,
                              buyer_id="buyer-sales", success_at=f"2026-11-{20 + index:02d}T10:00:00Z")
        scope.record_deal("spent-1", "CONFIRMED", "Большая сумма", 250,
                          buyer_id="buyer-spent", success_at="2026-11-28T10:00:00Z")
        scope.record_deal("average-1", "CONFIRMED", "Высокий средний чек", 400,
                          buyer_id="buyer-average", success_at="2026-11-25T10:00:00Z")
        scope.record_deal("recent-1", "CONFIRMED", "Недавняя покупка", 80,
                          buyer_id="buyer-recent", success_at="2026-12-01T11:00:00Z")

        self.assertEqual(scope.buyer_crm_list(sort="spent")[0]["buyer_id"], "buyer-average")
        self.assertEqual(scope.buyer_crm_list(sort="sales")[0]["buyer_id"], "buyer-sales")
        self.assertEqual(scope.buyer_crm_list(sort="recent")[0]["buyer_id"], "buyer-recent")
        self.assertEqual(scope.buyer_crm_list(sort="average")[0]["buyer_id"], "buyer-average")
        with self.assertRaises(ValueError):
            scope.buyer_crm_list(sort="invalid")

    def test_daily_sales_are_grouped_by_utc_day_and_connection(self):
        scope = self.scope(A)
        scope.record_deal("d1", "CONFIRMED", "One", 100, buyer_id="b1", success_at="2026-12-01T09:00:00Z")
        scope.record_deal("d2", "CONFIRMED", "Two", 50, buyer_id="b2", success_at="2026-12-01T23:00:00Z")
        scope.record_deal("d3", "CONFIRMED", "Three", 70, buyer_id="b3", success_at="2026-12-02T00:05:00Z")
        rows = scope.sales_daily_series("2026-12-01T00:00:00Z", "2026-12-03T00:00:00Z")
        self.assertEqual(rows, [
            {"day": "2026-12-01", "sales_count": 2, "revenue": 150.0, "priced_count": 2, "gross_count": 0},
            {"day": "2026-12-02", "sales_count": 1, "revenue": 70.0, "priced_count": 1, "gross_count": 0},
        ])


if __name__ == "__main__":
    unittest.main()
