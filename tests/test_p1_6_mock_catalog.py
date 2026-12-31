import tempfile
import unittest
from pathlib import Path

from database.engine import Database
from database.repository import Repository
from playerok.mock import MockPlayerokService
from tests.base import A


class MockCatalogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.db.migrate()
        self.repo = Repository(self.db)
        self.service = MockPlayerokService(self.db, True, self.repo.now_iso)
        self.assertTrue(self.service.seed_demo(self.a))

    def tearDown(self):
        self.tmp.cleanup()

    @property
    def a(self):
        if not hasattr(self, "_a"):
            from core.permissions import PermissionService
            from config import Config
            self.perms = PermissionService(self.repo, Config(
                db_path=Path(self.tmp.name) / "test.db", owner_telegram_id=999, license_pepper="p" * 20))
            self.repo.get_or_create_user(A)
            self._a = self.perms.authorize_basic(A)
        return self._a

    def test_store_items_use_name_and_approved(self):
        items = self.service.store.list_items(self.a.user_id)
        self.assertEqual(len(items), 3)
        self.assertTrue(all("name" in item for item in items))
        self.assertFalse(any("title" in item for item in items))
        statuses = {item["status"] for item in items}
        self.assertIn("APPROVED", statuses)
        self.assertNotIn("ACTIVE", statuses)
        self.assertEqual(self.service.dashboard(self.a).items_active, 2)

    def test_mock_client_list_my_items_returns_approved(self):
        client = self.service.client_for(self.a)
        page = asyncio_run(client.list_my_items("APPROVED", None, 24))
        self.assertEqual(page["total"], 2)
        self.assertTrue(all("name" in item and item["status"] == "APPROVED" for item in page["items"]))
        # Старый вызов с ACTIVE тоже должен находить опубликованные карточки.
        legacy = asyncio_run(client.list_my_items("ACTIVE", None, 24))
        self.assertEqual(legacy["total"], 2)
        self.assertTrue(all(item["status"] == "APPROVED" for item in legacy["items"]))

    def test_mock_client_get_item_has_name(self):
        client = self.service.client_for(self.a)
        item = asyncio_run(client.get_item("item-001"))
        self.assertEqual(item["name"], "Демо-товар: Starter Pack")
        self.assertEqual(item["status"], "APPROVED")


def asyncio_run(coro):
    import asyncio
    return asyncio.run(coro)


if __name__ == "__main__":
    unittest.main()