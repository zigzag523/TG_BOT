from __future__ import annotations

from tests.base import A, B, Base


class CompetitorPriceHistoryTests(Base):
    def test_initial_price_and_only_changes_are_recorded(self):
        scope = self.scope(A)
        watch_id = scope.competitor_watch_add("item-1", "Тестовая карточка", 100, 5)
        self.assertIsNotNone(watch_id)
        self.assertFalse(scope.competitor_price_snapshot(watch_id, 100, "2026-12-01T12:15:00Z"))
        self.assertTrue(scope.competitor_price_snapshot(watch_id, 90, "2026-12-01T12:30:00Z"))
        self.assertFalse(scope.competitor_price_snapshot(watch_id, 90, "2026-12-01T12:45:00Z"))
        history = scope.competitor_watch_history(watch_id)
        self.assertEqual([p["price"] for p in history["points"]], [100.0, 90.0])

    def test_history_is_isolated_between_users(self):
        scope_a = self.scope(A)
        scope_b = self.scope(B)
        watch_id = scope_a.competitor_watch_add("item-1", "Карточка A", 100, 5)
        self.assertIsNone(scope_b.competitor_watch_history(watch_id))

    def test_history_is_isolated_between_connections(self):
        connection_a = self.connect_test_account(A, "account-a")
        connection_b = self.connect_test_account(A, "account-b")
        scope_a = self.repo.scope(self.repo.find_user_by_telegram_id(A).id, connection_a)
        scope_b = self.repo.scope(self.repo.find_user_by_telegram_id(A).id, connection_b)
        watch_id = scope_a.competitor_watch_add("item-1", "Карточка A", 100, 5)
        self.assertIsNone(scope_b.competitor_watch_history(watch_id))

    def test_removing_watch_removes_its_history(self):
        scope = self.scope(A)
        watch_id = scope.competitor_watch_add("item-1", "Карточка", 100, 5)
        self.assertTrue(scope.competitor_watch_remove(watch_id))
        self.assertIsNone(scope.competitor_watch_history(watch_id))
