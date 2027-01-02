"""Offline signed /api/analytics/accounts with the real service and temporary SQLite."""
import asyncio
import sqlite3
import threading
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from bot.miniapp.server import create_app
from bot.service import BotService
from bot.services import analytics_ops
from core.permissions import Feature
from database.models import Plan
from database.repository import UserScope, iso
from modules.profit import net_summary
from tests.base import A, B, Base
from tests.test_miniapp_server import TOKEN, signed_init_data


PATH = "/api/analytics/accounts?days=30"


class AccountAnalyticsTests(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.PRO)
        self.give(B, Plan.START)
        self.first = self.connect_test_account(A, "private-a")
        self.second = self.connect_test_account(A, "private-a2")
        self.other = self.connect_test_account(B, "private-b")
        self.service = object.__new__(BotService)
        self.service.perms, self.service.repo = self.perms, self.repo
        self.service.config, self.service.users = self.config, self.users
        for actor, cid, price in ((A, self.first, 123), (B, self.other, 999)):
            self.scope(actor).bind(cid).record_deal(
                "same", "CONFIRMED", "item", price, item_id="item",
                success_at=iso(self.now - timedelta(days=1)), historical=True,
            )

    def client(self):
        config = replace(self.config, telegram_bot_token=TOKEN, mini_app_auth_max_age_seconds=3600)
        return TestClient(TestServer(create_app(config, self.service)))

    def test_signed_cpu_off_loop_and_isolation(self):
        async def run():
            thread = threading.get_ident()
            seen = []

            def observe(rows, settings):
                seen.append(threading.get_ident())
                return net_summary(rows, settings)

            async with self.client() as client:
                with patch("modules.profit.net_summary", observe):
                    for actor, ids, revenue in ((A, {self.first, self.second}, 123), (B, {self.other}, 999)):
                        response = await client.get(PATH, headers={"Authorization": "tma " + signed_init_data(actor)})
                        self.assertEqual(response.status, 200)
                        data = await response.json()
                        self.assertEqual({row["connection_id"] for row in data["accounts"]}, ids)
                        self.assertEqual(data["aggregate"]["revenue"], revenue)
                        self.assertIsNone(data["aggregate"]["profit"])
                self.assertEqual(len(seen), 2)
                self.assertNotIn(thread, seen)
                self.assertEqual((await client.get(PATH)).status, 401)
        asyncio.run(run())

    def test_signed_changed_access_discards_result(self):
        async def run():
            scope = self.scope(A)
            actor = 743251
            scope.team_member_add(actor, "operator")
            self.accept_team_invite(actor)
            member = scope.team_members_list()[0]
            features = scope.current_subscription().enabled_features
            changes = [
                lambda: scope.update_settings({"active_connection_id": self.second}),
                lambda: scope.replace_connection_credentials_ref(
                    self.first, scope.get_connection(self.first).credentials_ref, "synthetic-new-ref"),
                lambda: scope.bind(self.first).update_settings({"stats_visible": False}),
                lambda: self.repo.set_subscription_features(scope.user_id, [Feature.SALES_STATS.value]),
                lambda: scope.team_member_remove(member["id"]),
            ]
            async with self.client() as client:
                for change in changes:
                    self.assertTrue(self.repo.set_subscription_features(scope.user_id, features))
                    scope.update_settings({"stats_visible": True})
                    changed = threading.Event()

                    def revoke(rows, settings):
                        if not changed.is_set():
                            change()
                            changed.set()
                        return net_summary(rows, settings)

                    with patch("modules.profit.net_summary", revoke):
                        response = await client.get(PATH, headers={"Authorization": "tma " + signed_init_data(actor)})
                    self.assertTrue(changed.is_set(), await response.text())
                    self.assertEqual(response.status, 403)
                    self.assertNotIn("accounts", await response.json())
        asyncio.run(run())

    def test_signed_exclusive_lock_times_out_while_loop_serves_health(self):
        async def run():
            original = UserScope.period_summary
            entered, done = threading.Event(), threading.Event()
            lock = sqlite3.connect(self.db.path, isolation_level=None, check_same_thread=False, timeout=1)

            def busy(scope, *args):
                # Acquire after the signed middleware to isolate this service boundary.
                lock.execute("PRAGMA locking_mode=EXCLUSIVE")
                lock.execute("BEGIN EXCLUSIVE")
                entered.set()
                try:
                    return original(scope, *args)
                finally:
                    done.set()

            async with self.client() as client:
                with patch.object(UserScope, "period_summary", busy), patch.object(
                        analytics_ops, "_ACCOUNT_READ_TIMEOUT", 1.0):
                    try:
                        request = asyncio.create_task(client.get(PATH, headers={"Authorization": "tma " + signed_init_data(A)}))
                        self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                        health = await asyncio.wait_for(client.get("/healthz"), .75)
                        self.assertEqual(health.status, 200)
                        self.assertFalse(done.is_set())
                        response = await asyncio.wait_for(request, 2)
                        self.assertEqual(response.status, 504)
                        self.assertEqual((await response.json())["error"], "request_timeout")
                        self.assertFalse(done.is_set())
                    finally:
                        lock.close()
                        if entered.is_set():
                            self.assertTrue(await asyncio.to_thread(done.wait, 2))
        asyncio.run(run())

    def test_cancellation_does_not_release_running_worker_capacity(self):
        async def run():
            entered, release, done = threading.Event(), threading.Event(), threading.Event()
            original = self.service._read_accounts

            def wait(*args):
                entered.set()
                release.wait(3)
                try:
                    return original(*args)
                finally:
                    done.set()

            slots = threading.BoundedSemaphore(1)
            with patch.object(analytics_ops, "_ACCOUNT_READ_SLOTS", slots), patch.object(
                    self.service, "_read_accounts", wait):
                task = asyncio.create_task(self.service.miniapp_accounts_analytics(A))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    with self.assertRaises(TimeoutError):
                        await self.service.miniapp_accounts_analytics(B)
                finally:
                    release.set()
                    self.assertTrue(await asyncio.to_thread(done.wait, 2))
                    self.assertTrue(await asyncio.to_thread(slots.acquire, True, 1))
                    slots.release()
        asyncio.run(run())
