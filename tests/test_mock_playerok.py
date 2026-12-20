import asyncio
import tempfile
import unittest
from pathlib import Path

from database.engine import Database
from database.repository import Repository
from config import Config
from core.permissions import PermissionService
from playerok.mock import MockPlayerokService, MockModeDisabled
from modules.registry import ModuleRegistry
from database.models import Plan


class MockPlayerokIsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")
        self.db.migrate()
        self.repo = Repository(self.db)
        self.config = Config(
            db_path=Path(self.tmp.name) / "test.db",
            owner_telegram_id=999,
            license_pepper="p" * 20,
        )
        self.perms = PermissionService(self.repo, self.config)
        self.repo.get_or_create_user(101)
        self.repo.get_or_create_user(202)
        self.a = self.perms.authorize_basic(101)
        self.b = self.perms.authorize_basic(202)
        self.service = MockPlayerokService(self.db, True, self.repo.now_iso)

    def tearDown(self):
        self.tmp.cleanup()

    def test_seeded_accounts_are_independent(self):
        self.assertTrue(self.service.seed_demo(self.a))
        self.assertTrue(self.service.seed_demo(self.b))
        client_a = self.service.client_for(self.a)
        client_b = self.service.client_for(self.b)
        self.assertNotEqual(awaitable_result(client_a.whoami()), awaitable_result(client_b.whoami()))
        items_a = awaitable_result(client_a.list_items())
        items_b = awaitable_result(client_b.list_items())
        self.assertEqual(len(items_a), 3)
        self.assertEqual(len(items_b), 3)
        self.assertEqual(items_a[0]["id"], items_b[0]["id"])
        self.assertNotEqual(self.service.dashboard(self.a).account_name, self.service.dashboard(self.b).account_name)

    def test_reset_only_removes_callers_demo_data(self):
        self.service.seed_demo(self.a)
        self.service.seed_demo(self.b)
        self.service.reset(self.a)
        self.assertEqual(self.service.dashboard(self.a).items_total, 0)
        self.assertEqual(self.service.dashboard(self.b).items_total, 3)
        self.assertEqual(len(self.service.store.list_messages(self.b.user_id)), 3)

    def test_parallel_clients_do_not_cross_data(self):
        import asyncio
        self.service.seed_demo(self.a)
        self.service.seed_demo(self.b)
        client_a = self.service.client_for(self.a)
        client_b = self.service.client_for(self.b)

        async def read_both():
            return await asyncio.gather(
                client_a.whoami(), client_b.whoami(),
                client_a.list_messages(), client_b.list_messages(),
            )

        a_identity, b_identity, a_messages, b_messages = asyncio.run(read_both())
        self.assertNotEqual(a_identity, b_identity)
        self.assertEqual(len(a_messages), 3)
        self.assertEqual(len(b_messages), 3)
        self.assertNotEqual(a_identity, "fake-account-id")
        # Демонстрационные сделки не загрязняют рабочую историю продаж.
        self.assertEqual(self.a.scope.list_deals(), [])
        self.assertEqual(self.b.scope.list_deals(), [])

    def test_seed_is_idempotent(self):
        self.assertTrue(self.service.seed_demo(self.a))
        self.assertFalse(self.service.seed_demo(self.a))
        self.assertEqual(self.service.dashboard(self.a).deals_total, 4)

    def test_mock_message_updates_are_user_scoped_and_migrations_idempotent(self):
        self.service.seed_demo(self.a)
        self.service.seed_demo(self.b)
        self.assertTrue(self.service.store.mark_message_read(self.a.user_id, "message-001"))
        messages_a = self.service.store.list_messages(self.a.user_id)
        messages_b = self.service.store.list_messages(self.b.user_id)
        self.assertEqual(messages_a[0]["is_read"], 1)
        self.assertEqual(messages_b[0]["is_read"], 0)
        self.assertEqual(self.db.migrate(), [])

    def test_demo_card_description_edit_is_user_scoped_and_verified(self):
        import asyncio
        self.service.seed_demo(self.a)
        self.service.seed_demo(self.b)
        client_a = self.service.client_for(self.a)
        client_b = self.service.client_for(self.b)

        async def update():
            updated = await client_a.edit_item("item-001", {"description": "Только подтверждённые сведения продавца."})
            self.assertEqual(updated["description"], "Только подтверждённые сведения продавца.")
            # Такой же demo-ID существует у B, но это отдельная запись другого пользователя.
            self.assertEqual((await client_b.get_item("item-001"))["description"], "")
            await client_b.edit_item("item-001", {"description": "Свой текст B"})
            self.assertEqual((await client_a.get_item("item-001"))["description"], "Только подтверждённые сведения продавца.")
            self.assertEqual((await client_b.get_item("item-001"))["description"], "Свой текст B")
        asyncio.run(update())
        self.assertEqual(self.db.migrate(), [])

    def test_mock_client_exposes_balance_and_paginated_deals_from_ports(self):
        """Порты PlayerokReadPort должны быть реализованы и в mock: иначе демо-режим падает."""
        from playerok.ports import PlayerokReadPort

        self.assertTrue(self.service.seed_demo(self.a))
        client = self.service.client_for(self.a)
        for method in ("get_balance", "list_my_deals", "list_my_items"):
            self.assertTrue(callable(getattr(client, method, None)), method)
            self.assertTrue(hasattr(PlayerokReadPort, method), method)

        balance = asyncio.run(client.get_balance())
        self.assertEqual(balance["available"], "199.00")     # только CONFIRMED-сделка
        self.assertEqual(balance["frozen"], "0.00")
        for value in balance.values():
            self.assertIsInstance(value, str)

        first = asyncio.run(client.list_my_deals(first=2))
        self.assertEqual(first["total"], 4)
        self.assertEqual(len(first["items"]), 2)
        self.assertTrue(first["has_next"])
        self.assertTrue(all(item["direction"] == "OUT" for item in first["items"]))
        second = asyncio.run(client.list_my_deals(cursor=first["end_cursor"], first=2))
        self.assertEqual(len(second["items"]), 2)
        self.assertFalse(second["has_next"])
        self.assertIsNone(second["end_cursor"])
        ids = {item["id"] for item in first["items"] + second["items"]}
        self.assertEqual(ids, {"deal-001", "deal-002", "deal-003", "deal-004"})
        confirmed = next(item for item in first["items"] if item["id"] == "deal-001")
        self.assertEqual(confirmed["status"], "CONFIRMED")
        self.assertEqual(confirmed["completed_at"], confirmed["created_at"])

    def test_mock_mode_can_be_disabled(self):
        disabled = MockPlayerokService(self.db, False, self.repo.now_iso)
        with self.assertRaises(MockModeDisabled):
            disabled.seed_demo(self.a)


# Run coroutine methods without adding an event-loop dependency to these small DB tests.
def awaitable_result(coro):
    import asyncio
    return asyncio.run(coro)


class ModuleRegistryTests(unittest.TestCase):
    def test_plan_catalog_is_cumulative(self):
        registry = ModuleRegistry()
        start = registry.for_plan(Plan.START)
        pro = registry.for_plan(Plan.PRO)
        ultra = registry.for_plan(Plan.ULTRA)
        self.assertLess(len(start), len(pro))
        self.assertLess(len(pro), len(ultra))
        self.assertTrue(all(x.min_plan.rank <= Plan.PRO.rank for x in pro))


if __name__ == "__main__":
    unittest.main()
