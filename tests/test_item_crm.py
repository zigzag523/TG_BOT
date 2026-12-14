from __future__ import annotations

import unittest

from tests.base import A, B, Base


class TestItemCRM(Base):
    def test_favorite_resolves_cached_name_and_price(self):
        scope = self.scope(A)
        scope.items_cache_upsert([{
            "id": "item-a", "name": "Товар A", "price": 125, "status": "APPROVED",
            "created_at": "2026-11-01T10:00:00Z", "approval_date": "2026-11-02T10:00:00Z",
        }])
        self.assertTrue(scope.item_organization_toggle_favorite("item-a"))
        rows = scope.item_organization_list(favorites_only=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "Товар A")
        self.assertEqual(rows[0]["price"], 125)
        self.assertEqual(rows[0]["created_at"], "2026-11-01T10:00:00Z")

    def test_folder_tags_note_and_favorite_are_persisted(self):
        scope = self.scope(A)
        scope.items_cache_upsert([{"id": "item-a", "name": "Товар A", "price": 125, "status": "APPROVED"}])
        self.assertTrue(scope.item_organization_toggle_favorite("item-a"))
        saved = scope.item_organization_save("item-a", "Товар A", "Аккаунты", ["gmail", "проверен"], "Для продажи")
        self.assertTrue(saved["favorite"])  # редактирование папки не сбрасывает звезду
        self.assertEqual(saved["folder"], "Аккаунты")
        self.assertEqual(saved["tags"], ["gmail", "проверен"])
        self.assertEqual(saved["note"], "Для продажи")
        self.assertEqual(scope.item_organization_folders()[0]["count"], 1)

    def test_crm_metadata_is_isolated_between_users(self):
        scope_a, scope_b = self.scope(A), self.scope(B)
        scope_a.item_organization_save("same-id", "A", "Личные", [], "", favorite=True)
        scope_b.item_organization_save("same-id", "B", "Другое", [], "", favorite=False)
        self.assertEqual(scope_a.item_organization_get("same-id")["name"], "A")
        self.assertEqual(scope_b.item_organization_get("same-id")["name"], "B")
        self.assertTrue(scope_a.item_organization_get("same-id")["favorite"])
        self.assertFalse(scope_b.item_organization_get("same-id")["favorite"])


if __name__ == "__main__":
    unittest.main()
