from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace

from bot.service import BotService
from core.permissions import AccessDenied, Feature
from database.models import Plan
from modules.operations_health import OperationsHealthService
from tests.base import A, B, Base


class TestMiniAppNotificationPreferences(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.connection_id = self.connect_test_account(A, "stage81-primary")
        self.service = object.__new__(BotService)
        self.service.perms = self.perms
        self.service.users = self.users
        self.service._ctx = lambda telegram_id: self.perms.authorize_basic(telegram_id)

    def test_modes_radar_digest_and_timezone_are_saved_to_own_settings(self):
        current = asyncio.run(self.service.miniapp_notification_settings(A))
        self.assertEqual(set(current["modes"]), {"sales", "refunds", "messages", "competitors"})
        self.assertTrue(current["radar_available"])
        self.assertTrue(current["digest_available"])

        updated = asyncio.run(self.service.miniapp_update_notification_settings(A, {
            "sales": "silent", "refunds": "silent", "messages": "off", "competitors": "sound",
            "radar": False, "digest_enabled": True, "digest_hour": 8,
            "digest_minute": 35, "timezone": "Asia/Bishkek",
        }))
        self.assertEqual(updated["modes"], {"sales": "silent", "refunds": "silent", "messages": "off", "competitors": "sound"})
        self.assertFalse(updated["radar_enabled"])
        self.assertTrue(updated["digest_enabled"])
        self.assertEqual((updated["digest_hour"], updated["digest_minute"]), (8, 35))
        settings = self.scope(A).get_settings()
        self.assertTrue(settings["notify_sales"])
        self.assertTrue(settings["notify_sales_silent"])
        self.assertTrue(settings["notify_refunds"])
        self.assertTrue(settings["notify_refunds_silent"])
        self.assertFalse(settings["notify_messages"])
        self.assertFalse(settings["notify_radar"])
        self.assertEqual(settings["stats_timezone"], "Asia/Bishkek")
        self.assertNotIn("notify_sales", self.scope(B).get_settings())

    def test_deadline_and_sales_flags_remain_independent_in_saved_preferences(self):
        # The UI preview explains the existing scheduler's dependency without
        # normalizing or silently changing either setting.
        result = asyncio.run(self.service.miniapp_update_notification_settings(A, {
            "sales": "off", "deadlines": True,
        }))
        self.assertEqual(result["active_connection_id"], self.connection_id)
        self.assertEqual(result["modes"]["sales"], "off")
        self.assertIs(result["deadlines_enabled"], True)
        settings = self.scope(A).get_settings()
        self.assertIs(settings["notify_sales"], False)
        self.assertIs(settings["notify_deadlines"], True)
        result = asyncio.run(self.service.miniapp_update_notification_settings(A, {
            "sales": "silent", "deadlines": True,
        }))
        self.assertEqual(result["modes"]["sales"], "silent")
        self.assertIs(result["deadlines_enabled"], True)
        self.assertIs(self.scope(A).get_settings()["notify_sales_silent"], True)

    def test_invalid_notification_settings_fail_closed(self):
        for payload in (
            {"sales": "LOUD"}, {"radar": "false"}, {"digest_hour": 24},
            {"digest_minute": -1}, {"timezone": "../../etc/passwd"},
            {"sales": "off", "telegram_id": B},
        ):
            with self.subTest(payload=payload), self.assertRaises((ValueError, AccessDenied)):
                asyncio.run(self.service.miniapp_update_notification_settings(A, payload))

    def test_feature_permissions_are_checked_when_updating_modes(self):
        # Disable one feature globally and verify the backend does not trust the visible Mini App control.
        from config import Config
        from core.permissions import PermissionService
        restricted = Config(db_path=self.db.path, owner_telegram_id=1, license_pepper="p" * 32,
                            disabled_features=frozenset({Feature.NEW_SALES.value}))
        self.service.perms = PermissionService(self.repo, restricted)
        with self.assertRaises(AccessDenied):
            asyncio.run(self.service.miniapp_update_notification_settings(A, {"sales": "off"}))

    def test_test_notification_targets_only_signed_user_chat(self):
        sent = []
        async def notify(telegram_id, message):
            sent.append((telegram_id, message))
        self.service.notify_user = notify
        result = asyncio.run(self.service.miniapp_send_test_notification(A))
        self.assertTrue(result["sent"])
        self.assertEqual(sent[0][0], A)
        self.assertNotIn(str(B), sent[0][1])


class TestMiniAppDiagnostics(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA)
        self.connection_id = self.connect_test_account(A, "stage81-diagnostics")
        self.service = object.__new__(BotService)
        self.service.perms = self.perms
        self.service.users = self.users
        self.service._ctx = lambda telegram_id: self.perms.authorize_basic(telegram_id)
        self.service.repo = self.repo
        self.service._active_conn = BotService._active_conn
        self.service.operations_health = OperationsHealthService(self.repo)

    def test_local_diagnostics_expose_safe_checks_only(self):
        result = asyncio.run(self.service.miniapp_diagnostics(A))
        keys = {item["key"] for item in result["checks"]}
        self.assertEqual(keys, {"connection", "pricing", "automation", "delivery", "recovery"})
        self.assertEqual(result["source"], "local_database")
        self.assertNotIn("details", repr(result))

    def test_live_connection_check_uses_connection_manager_and_returns_no_balance(self):
        calls = []
        async def check(ctx, connection_id):
            calls.append((ctx.telegram_id, connection_id))
            return True
        self.service.connections = SimpleNamespace(check=check)
        result = asyncio.run(self.service.miniapp_check_playerok_connection(A))
        self.assertTrue(result["ok"])
        self.assertEqual(calls, [(A, self.connection_id)])
        self.assertNotIn("balance", result)
        self.assertNotIn("credentials", repr(result))

    def test_basic_plan_can_use_safe_local_diagnostics_and_readonly_connection_check(self):
        self.give(B, Plan.START)
        second_connection = self.connect_test_account(B, "stage81-start-account")
        async def check(ctx, connection_id):
            self.assertEqual(ctx.telegram_id, B)
            self.assertEqual(connection_id, second_connection)
            return True
        self.service.connections = SimpleNamespace(check=check)
        diagnostics = asyncio.run(self.service.miniapp_diagnostics(B))
        self.assertEqual(diagnostics["source"], "local_database")
        checked = asyncio.run(self.service.miniapp_check_playerok_connection(B))
        self.assertTrue(checked["ok"])

    def test_live_connection_check_cannot_cross_to_another_user(self):
        calls = []
        async def check(ctx, connection_id):
            calls.append(connection_id)
            return True
        self.service.connections = SimpleNamespace(check=check)
        with self.assertRaises(AccessDenied):
            asyncio.run(self.service.miniapp_check_playerok_connection(B))
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
