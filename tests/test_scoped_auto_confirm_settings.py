"""Independent store opt-in regression plus legacy fail-closed cases."""
import asyncio
import json

from core.permissions import Feature
from database.models import Plan
from modules.auto_confirm import AutoConfirm
from tests.base import A, B, Base


class ScopedAutoConfirmSettingsTests(Base):
    def setUp(self):
        super().setUp()
        self.give(A, Plan.ULTRA, 30)
        self.give(B, Plan.ULTRA, 30)
        self.uid = self.repo.find_user_by_telegram_id(A).id
        self.other_uid = self.repo.find_user_by_telegram_id(B).id
        self.one = self.connect_test_account(A, "settings-one")
        self.two = self.connect_test_account(A, "settings-two")
        self.other = self.connect_test_account(B, "settings-other")
        self.unbound = self.repo.scope(self.uid)
        self.s1 = self.repo.scope(self.uid, self.one)
        self.s2 = self.repo.scope(self.uid, self.two)
        self.s_other = self.repo.scope(self.other_uid, self.other)

    def _raw(self):
        with self.db.tx(write=False) as c:
            row = c.execute("SELECT settings_json FROM user_settings WHERE user_id=?", (self.uid,)).fetchone()
        return json.loads(row["settings_json"]) if row else {}

    def _seed(self, data):
        with self.db.tx() as c:
            c.execute("INSERT INTO user_settings(user_id, settings_json) VALUES (?,?) "
                      "ON CONFLICT(user_id) DO UPDATE SET settings_json=excluded.settings_json",
                      (self.uid, json.dumps(data)))

    def _assert_off(self, scope):
        self.assertIsNot(scope.get_settings().get("auto_confirm_enabled"), True)

    def test_store_toggle_is_independent_and_global_setting_remains_shared(self):
        ctx1 = self.perms.authorize(A, Feature.AUTO_CONFIRM).for_connection(self.one)
        asyncio.run(AutoConfirm().set_enabled(ctx1, True))
        self.assertIs(self.s1.get_settings()["auto_confirm_enabled"], True)
        for scope in (self.s2, self.s_other, self.unbound):
            self._assert_off(scope)
        self.s2.update_settings({"digest_enabled": True})
        self.assertIs(self.s1.get_settings()["digest_enabled"], True)
        self.assertIs(self.unbound.get_settings()["digest_enabled"], True)
        self.assertNotIn("digest_enabled", self.s_other.get_settings())
        self.s2.update_settings({"auto_confirm_enabled": True})
        self.s1.update_settings({"auto_confirm_enabled": False})
        self.assertIs(self.s1.get_settings()["auto_confirm_enabled"], False)
        self.assertIs(self.s2.get_settings()["auto_confirm_enabled"], True)
        self.s2.update_settings({"auto_confirm_enabled": None})
        self._assert_off(self.s2)

    def test_legacy_global_true_retained_but_never_migrated_or_enabled(self):
        self._seed({"auto_confirm_enabled": True, "digest_enabled": True,
                    "active_connection_id": self.two})
        self.repo.migrate_account_settings()
        for scope in (self.s1, self.s2, self.unbound):
            self._assert_off(scope)
            self.assertIs(scope.get_settings()["digest_enabled"], True)
        self.assertTrue(self._raw()["auto_confirm_enabled"])
        self.s1.update_settings({"auto_confirm_enabled": True})
        self.assertTrue(self._raw()["auto_confirm_enabled"])
        self.assertTrue(self._raw()["accounts"][str(self.one)]["auto_confirm_enabled"])
        self.assertIs(self.s1.get_settings()["auto_confirm_enabled"], True)
        self._assert_off(self.s2)
        self._assert_off(self.unbound)
        # Switching the selected shop cannot import the legacy opt-in.
        self.unbound.set_active_connection(self.two)
        self._assert_off(self.perms.authorize(A, Feature.AUTO_CONFIRM).scope)
        # A returned settings object never reveals another shop's protected opt-in.
        for scope in (self.s2, self.unbound):
            for bucket in scope.get_settings().get("accounts", {}).values():
                self.assertNotIn("auto_confirm_enabled", bucket)

    def test_unbound_foreign_pending_and_disabled_settings_rejected_atomically(self):
        pending = self.unbound.add_connection("synthetic-pending", 3).id
        self._seed({"auto_confirm_enabled": True, "digest_enabled": False,
                    "accounts": {str(self.other): {"auto_confirm_enabled": True}}})
        self.s1.update_settings({"auto_confirm_enabled": True})
        self.unbound.set_connection_status(self.one, "disabled")
        before = self._raw()
        for scope in (self.unbound, self.repo.scope(self.uid, self.other),
                      self.repo.scope(self.uid, pending), self.s1):
            with self.subTest(connection=scope.connection_id):
                self._assert_off(scope)
                with self.assertRaisesRegex(ValueError, "Выберите подключённый аккаунт"):
                    scope.update_settings({"auto_confirm_enabled": True, "digest_enabled": True})
                self.assertEqual(self._raw(), before)
        with self.assertRaisesRegex(ValueError, "привязанный аккаунт"):
            self.unbound.update_settings({"accounts": {str(self.two): {"auto_confirm_enabled": True}}})
        with self.assertRaisesRegex(ValueError, "логическим"):
            self.s2.update_settings({"auto_confirm_enabled": "true"})
        self._assert_off(self.s2)
        self.assertEqual(self._raw(), before)

    def test_non_boolean_legacy_bucket_cannot_enable(self):
        self._seed({"accounts": {str(self.one): {"auto_confirm_enabled": "true"}}})
        self._assert_off(self.s1)
        self.assertEqual(self._raw()["accounts"][str(self.one)]["auto_confirm_enabled"], "true")

    def test_no_connection_cannot_enable_or_store_global_opt_in(self):
        self.unbound.set_connection_status(self.one, "disabled")
        self.unbound.set_connection_status(self.two, "disabled")
        ctx = self.perms.authorize(A, Feature.AUTO_CONFIRM)
        self.assertIsNone(ctx.scope.connection_id)
        with self.assertRaisesRegex(ValueError, "Выберите подключённый аккаунт"):
            asyncio.run(AutoConfirm().set_enabled(ctx, True))
        self.assertNotIn("auto_confirm_enabled", self._raw())

    def test_bot_toggle_pins_current_store_and_refuses_changed_selection(self):
        from bot.service import BotService

        service = object.__new__(BotService)
        service.perms = self.perms
        service.auto_confirm = AutoConfirm()
        self.unbound.set_active_connection(self.one)
        reply = asyncio.run(service.auto_confirm_toggle(A, True, expected_connection_id=self.one))
        self.assertTrue(reply.text.startswith("✅"))
        self.assertIs(self.s1.get_settings()["auto_confirm_enabled"], True)
        self.unbound.set_active_connection(self.two)
        reply = asyncio.run(service.auto_confirm_toggle(A, True, expected_connection_id=self.one))
        self.assertTrue(reply.text.startswith("⚠"))
        self._assert_off(self.s2)
        reply = asyncio.run(service.auto_confirm_toggle(A, True))
        self.assertTrue(reply.text.startswith("✅"))
        self.assertIs(self.s2.get_settings()["auto_confirm_enabled"], True)

    def test_inactive_connection_with_stale_account_id_cannot_enable_or_read(self):
        self.s1.update_settings({"auto_confirm_enabled": True})
        self.s2.update_settings({"auto_confirm_enabled": False})
        before = self._raw()
        for status in ("pending", "auth_failed", "error", "disabled"):
            with self.subTest(status=status):
                self.assertTrue(self.unbound.set_connection_status(self.one, status))
                # set_connection_status preserves the previous account ID.
                self.assertEqual(self.unbound.get_connection(self.one).playerok_account_id, "settings-one")
                self._assert_off(self.s1)
                self._assert_off(self.s2)
                self._assert_off(self.s_other)
                for value in (True, False, None):
                    with self.assertRaisesRegex(ValueError, "Выберите подключённый аккаунт"):
                        self.s1.update_settings({"auto_confirm_enabled": value})
                self.assertEqual(self._raw(), before)
                # A verified recovery of the same shop restores only its own
                # previous opt-in; there is no new enable or shop reassignment.
                self.assertTrue(self.unbound.set_connection_status(self.one, "active", "settings-one"))
                self.assertIs(self.s1.get_settings()["auto_confirm_enabled"], True)
                self.assertIs(self.s2.get_settings()["auto_confirm_enabled"], False)
                self._assert_off(self.s_other)
                self.assertEqual(self._raw(), before)

    def test_pending_with_stale_id_cannot_be_newly_opted_in(self):
        self.assertTrue(self.unbound.set_connection_status(self.two, "pending"))
        with self.assertRaisesRegex(ValueError, "Выберите подключённый аккаунт"):
            self.s2.update_settings({"auto_confirm_enabled": True})
        self.assertTrue(self.unbound.set_connection_status(self.two, "active", "settings-two"))
        self._assert_off(self.s2)
        self._assert_off(self.s1)
