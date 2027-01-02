from __future__ import annotations

from datetime import timedelta

from database.models import Plan
from database.repository import parse_iso
from tests.base import A, Base


class UpgradeTests(Base):
    def test_higher_plan_starts_now_and_remainder_continues(self):
        self.give(A, Plan.START, 30)
        self.now += timedelta(days=10)                       # у START осталось 20 дней
        self.give(A, Plan.ULTRA, 30)
        sub = self.repo.current_subscription(self.repo.find_user_by_telegram_id(A).id)
        self.assertEqual(sub.plan, Plan.ULTRA)
        subs = [s for s in self.repo.list_subscriptions(self.repo.find_user_by_telegram_id(A).id) if s.status == "active"]
        live = [s for s in subs if parse_iso(s.expires_at) > self.now]
        self.assertEqual([s.plan for s in live], [Plan.ULTRA, Plan.START])
        self.assertEqual(live[0].expires_at, live[1].starts_at)
        self.assertEqual(parse_iso(live[1].expires_at) - parse_iso(live[1].starts_at), timedelta(days=20))

    def test_same_or_lower_plan_is_queued(self):
        self.give(A, Plan.PRO, 30)
        self.give(A, Plan.START, 30)
        uid = self.repo.find_user_by_telegram_id(A).id
        self.assertEqual(self.repo.current_subscription(uid).plan, Plan.PRO)
        last = max(self.repo.list_subscriptions(uid), key=lambda s: s.expires_at)
        self.assertEqual(parse_iso(last.expires_at) - self.now, timedelta(days=60))

    def test_upgrade_shifts_queue(self):
        self.give(A, Plan.START, 30)
        self.give(A, Plan.START, 30)                         # очередь: ещё 30 дней
        self.give(A, Plan.PRO, 10)
        uid = self.repo.find_user_by_telegram_id(A).id
        live = sorted((s for s in self.repo.list_subscriptions(uid)
                       if s.status == "active" and parse_iso(s.expires_at) > self.now), key=lambda s: s.starts_at)
        self.assertEqual(parse_iso(live[-1].expires_at) - self.now, timedelta(days=70))   # 60 + 10, ничего не потеряно
        for prev, nxt in zip(live, live[1:]):
            self.assertEqual(prev.expires_at, nxt.starts_at)

    def test_owner_extend_with_higher_plan(self):
        self.give(A, Plan.START, 30)
        uid = self.repo.find_user_by_telegram_id(A).id
        self.repo.grant_subscription(uid, Plan.PRO, 7)
        self.assertEqual(self.repo.current_subscription(uid).plan, Plan.PRO)


class StaleCustomerDeliveryTests(Base):
    def test_stale_sending_becomes_unknown(self):
        uid = self.repo.find_user_by_telegram_id(A).id
        cid = self.connect_test_account(A)
        self.repo.scope(uid, cid).set_customer_delivery_item("item1", "ref")
        did, _ = self.repo.begin_customer_delivery(uid, "deal1", "item1", "chat1", "ref", connection_id=cid)
        self.assertIsNotNone(self.repo.claim_customer_delivery(did, uid, connection_id=cid))
        self.assertEqual(self.repo.recover_stale_customer_sending("2000-01-01T00:00:00Z"), 0)
        self.now += timedelta(minutes=30)
        from database.repository import iso
        self.assertEqual(self.repo.recover_stale_customer_sending(iso(self.now - timedelta(minutes=10))), 1)
        self.assertEqual(self.repo.get_customer_delivery(uid, "deal1")["status"], "unknown")
        self.assertTrue(any(r["status"] == "unknown" for r in
                            self.repo.scope(uid).customer_deliveries_needing_attention()))


import asyncio
import unittest

from playerok.client import ApiGate
from modules.excel import derive_excel_key


class ApiGateTests(unittest.IsolatedAsyncioTestCase):
    async def test_global_interval_and_priority(self):
        clock = {"t": 0.0}
        slept: list[float] = []

        async def fake_sleep(delay: float) -> None:
            slept.append(delay)
            clock["t"] += delay
            await asyncio.sleep(0)

        gate = ApiGate(0.5, sleep=fake_sleep, monotonic=lambda: clock["t"])
        order: list[str] = []

        async def call(name: str, priority: int) -> None:
            await gate.acquire(priority)
            order.append(name)

        await asyncio.gather(call("start1", 1), call("start2", 1), call("ultra", 3))
        self.assertEqual(order, ["ultra", "start1", "start2"])   # старший тариф впереди, равные — по порядку
        self.assertGreaterEqual(clock["t"], 1.0 - 1e-9)      # 3 запроса не быстрее 1 за 0.5 с: нагрузка не выросла

    async def test_zero_interval_disables_gate(self):
        await asyncio.wait_for(ApiGate(0).acquire(1), 1)

    async def test_cancelled_waiter_does_not_block(self):
        clock = {"t": 0.0}

        async def fake_sleep(delay: float) -> None:
            clock["t"] += delay
            await asyncio.sleep(0)

        gate = ApiGate(0.5, sleep=fake_sleep, monotonic=lambda: clock["t"])
        await gate.acquire(1)
        task = asyncio.create_task(gate.acquire(1))
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.wait_for(gate.acquire(1), 2)


class ExcelKeyTests(unittest.TestCase):
    def test_derived_key_differs_from_secret(self):
        self.assertNotEqual(derive_excel_key("p" * 32), ("p" * 32).encode())
        self.assertEqual(derive_excel_key("p" * 32), derive_excel_key("p" * 32))


from core.permissions import Feature
from modules.recreate import RecreateService
from tests.base import B
from tests.test_bot_service import ServiceBase


class ReconcileUnknownTests(ServiceBase):
    def test_unknown_is_never_adopted_or_retried_even_with_matching_drafts(self):
        from unittest.mock import AsyncMock
        self.give(B, Plan.ULTRA)
        ctx = self.svc.perms.authorize(B, Feature.RECREATE_ITEMS)
        ctx.scope.recreate_begin("old1", '{"mode":"auto","old":{"id":"old1"}}')
        ctx.scope.recreate_update("old1", "unknown", error="TimeoutError")
        before = ctx.scope.recreate_get("old1")
        service = RecreateService()
        expected = {"name": "Товар", "price": 100}
        for count in (0, 1, 2):
            with self.subTest(count=count):
                client = AsyncMock()
                client.list_my_items.return_value = {"items": [dict(expected, id=str(i), status="DRAFT")
                                                             for i in range(count)], "has_next": False}
                self.assertEqual(asyncio.run(service.reconcile_unknown(ctx, client, "old1", expected)),
                                 ("blocked", None))
                for _ in range(2):
                    self.assertEqual(asyncio.run(service._recreate_old_one(ctx, client, "old1"))[0], "blocked")
                self.assertEqual(client.mock_calls, [])
                self.assertEqual(ctx.scope.recreate_get("old1"), before)


def _connect_profile(test, telegram_id, account_id):
    """Подключённый (active) профиль Playerok у пользователя."""
    scope = test.scope(telegram_id)
    connection = scope.add_connection("ref-" + account_id, 1)
    scope.set_connection_status(connection.id, "active", account_id)


class FirstPurchaseBonusTests(Base):
    config_overrides = {"first_purchase_bonus_pro_days": 7, "first_purchase_bonus_ultra_days": 14}

    def _days(self, telegram_id):
        sub = self.repo.current_subscription(self.repo.find_user_by_telegram_id(telegram_id).id)
        return round((parse_iso(sub.expires_at) - self.now).total_seconds() / 86400)

    def test_bonus_only_on_first_purchase(self):
        _connect_profile(self, A, "acc-1")
        self.give(A, Plan.PRO, 30)
        self.assertEqual(self._days(A), 37)
        code = self.lic.generate(1, Plan.PRO, 30)[0]
        self.assertEqual(self.lic.activate_with_bonus(A, code)[1], 0)          # вторая покупка без бонуса

    def test_ultra_bonus_and_start_has_none(self):
        _connect_profile(self, A, "acc-1")
        _connect_profile(self, B, "acc-2")
        self.give(A, Plan.ULTRA, 30)
        self.assertEqual(self._days(A), 44)
        self.give(B, Plan.START, 30)
        self.assertEqual(self._days(B), 30)

    def test_no_bonus_without_connected_profile(self):
        self.give(A, Plan.PRO, 30)
        self.assertEqual(self._days(A), 30)

    def test_same_playerok_profile_cannot_get_bonus_twice_via_new_telegram_account(self):
        _connect_profile(self, A, "acc-1")
        self.give(A, Plan.PRO, 30)
        self.assertEqual(self._days(A), 37)
        # тот же профиль Playerok у другого Telegram-аккаунта (после /disconnect у первого)
        self.scope(A).set_connection_status(self.scope(A).list_connections()[0].id, "disabled")
        _connect_profile(self, B, "acc-1")
        self.give(B, Plan.PRO, 30)
        self.assertEqual(self._days(B), 30)


import tempfile
from pathlib import Path

from cryptography.fernet import Fernet

from core.connections import ConnectionManager
from core.permissions import AccessDenied
from core.secret_store import EncryptedFileSecretStore
from tests.test_connections import FakeFactory


class TrialTests(Base, unittest.IsolatedAsyncioTestCase):
    config_overrides = {"trial_days": 3}

    def setUp(self):
        Base.setUp(self)
        self.secrets = EncryptedFileSecretStore(Path(self.tmp.name) / "secrets", Fernet.generate_key().decode())

        async def fake_sleep(_seconds):
            return None

        self.mgr = ConnectionManager(self.repo, self.secrets, FakeFactory(), self.config, sleep=fake_sleep)

    async def _connect(self, telegram_id, token):
        ctx = self.perms.authorize_basic(telegram_id)
        connection_id = await self.mgr.add_connection_async(ctx, token)
        await self.mgr.connect(ctx, connection_id)
        return ctx

    async def test_register_alone_gives_no_trial(self):
        self.assertIsNone(self.repo.current_subscription(self.repo.find_user_by_telegram_id(A).id))

    async def test_trial_granted_on_connect_once_per_playerok_profile(self):
        ctx = await self._connect(A, "same")
        sub = self.repo.current_subscription(ctx.user_id)
        self.assertEqual((sub.plan, parse_iso(sub.expires_at) - self.now), (Plan.START, timedelta(days=3)))
        # другой Telegram-аккаунт, тот же профиль Playerok: после /disconnect первого — пробного периода нет
        await self.mgr.disconnect(ctx, ctx.scope.list_connections()[0].id)
        with self.assertRaises(AccessDenied):
            await self._connect(B, "same")
        self.assertIsNone(self.repo.current_subscription(self.repo.find_user_by_telegram_id(B).id))

    async def test_different_profiles_each_get_trial_and_paid_users_do_not(self):
        await self._connect(A, "p1")
        await self._connect(B, "p2")
        self.assertIsNotNone(self.repo.current_subscription(self.repo.find_user_by_telegram_id(B).id))
        self.assertIsNone(self.repo.current_subscription(self.repo.find_user_by_telegram_id(1).id))   # владелец без пробного

    async def test_user_with_past_subscription_gets_no_trial(self):
        self.give(A, Plan.START, 1)
        self.now += timedelta(days=2)                          # подписка истекла
        ctx = self.perms.authorize_basic(A)
        connection_id = await self.mgr.add_connection_async(ctx, "p9")
        with self.assertRaises(AccessDenied):
            await self.mgr.connect(ctx, connection_id)
