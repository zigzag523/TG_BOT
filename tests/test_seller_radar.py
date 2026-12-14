from __future__ import annotations

from tests.base import A, B, Base


class SellerRadarRepositoryTests(Base):
    def test_incidents_are_deduplicated_and_isolated_by_user(self):
        scope_a = self.scope(A)
        scope_b = self.scope(B)
        candidate = [{
            "incident_key": "delivery_attention",
            "severity": "critical",
            "title": "Проблема автовыдачи",
            "description": "Нужна ручная сверка.",
            "item_count": 2,
        }]

        first = scope_a.sync_seller_radar_incidents(candidate)
        second = scope_a.sync_seller_radar_incidents(candidate)
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0]["item_count"], 2)
        self.assertEqual(scope_b.sync_seller_radar_incidents([]), [])

    def test_incident_is_resolved_when_condition_disappears(self):
        scope = self.scope(A)
        candidate = [{
            "incident_key": "price_failed", "severity": "medium",
            "title": "Ошибка цены", "description": "Проверить очередь.", "item_count": 1,
        }]
        scope.sync_seller_radar_incidents(candidate)
        resolved = scope.sync_seller_radar_incidents([])
        self.assertEqual(len(resolved), 1)
        self.assertEqual(resolved[0]["status"], "resolved")
        self.assertIsNotNone(resolved[0]["resolved_at"])

    def test_resolved_incident_reactivates_without_duplicate(self):
        scope = self.scope(A)
        candidate = [{
            "incident_key": "listing_unknown", "severity": "high",
            "title": "Неизвестная публикация", "description": "Проверить карточку.", "item_count": 1,
        }]
        scope.sync_seller_radar_incidents(candidate)
        scope.sync_seller_radar_incidents([])
        active = scope.sync_seller_radar_incidents(candidate)
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["status"], "active")
        self.assertIsNone(active[0]["resolved_at"])

    def test_notification_is_pending_until_successfully_marked(self):
        scope = self.scope(A)
        candidate = [{
            "incident_key": "delivery_attention", "severity": "critical",
            "title": "Проблема автовыдачи", "description": "Нужна ручная сверка.",
            "item_count": 1,
        }]
        scope.sync_seller_radar_incidents(candidate)
        pending = scope.pending_seller_radar_notifications()
        self.assertEqual([x["incident_key"] for x in pending], ["delivery_attention"])
        self.assertEqual(scope.mark_seller_radar_notified(["delivery_attention"]), 1)
        self.assertEqual(scope.pending_seller_radar_notifications(), [])

    def test_reactivated_incident_generates_a_new_notification(self):
        scope = self.scope(A)
        candidate = [{
            "incident_key": "price_failed", "severity": "medium",
            "title": "Ошибка цены", "description": "Проверить очередь.", "item_count": 1,
        }]
        scope.sync_seller_radar_incidents(candidate)
        scope.mark_seller_radar_notified(["price_failed"])
        scope.sync_seller_radar_incidents([])
        scope.sync_seller_radar_incidents(candidate)
        self.assertEqual(len(scope.pending_seller_radar_notifications()), 1)
