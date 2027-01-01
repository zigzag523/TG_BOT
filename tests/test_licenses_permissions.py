import sqlite3
import threading
import unittest
from datetime import timedelta

from config import Config
from core.permissions import AccessDenied, Feature, FEATURE_MIN_PLAN, PermissionService
from core.subscriptions import ActivationLocked, generate_code, hash_code, normalize_code
from database.models import DEFAULT_FEATURES_BY_PLAN, Plan
from database.repository import (LicenseAlreadyUsed, LicenseNotFound, LicenseRevoked, UserBlockedError)

from tests.base import A, B, OWNER, Base


class TestLicenses(Base):
    def test_codes_stored_only_as_hash(self):
        code = self.lic.generate(OWNER, Plan.PRO)[0]
        conn = sqlite3.connect(self.db.path)
        rows = conn.execute("SELECT * FROM licenses").fetchall()
        conn.close()
        flat = " ".join(str(v) for r in rows for v in r)
        self.assertNotIn(code, flat)
        self.assertNotIn(normalize_code(code), flat)
        self.assertEqual(rows[0][2], code[-4:])  # code_hint

    def test_code_format_and_uniqueness(self):
        codes = {generate_code() for _ in range(500)}
        self.assertEqual(len(codes), 500)
        self.assertTrue(all(len(normalize_code(c)) == 16 for c in codes))

    def test_activate_once_second_user_cannot_reuse(self):
        code = self.lic.generate(OWNER, Plan.PRO)[0]
        self.lic.activate(A, code)
        with self.assertRaises(LicenseAlreadyUsed):
            self.lic.activate(B, code)
        self.assertIsNone(self.scope(B).current_subscription())
        self.assertEqual(self.scope(A).current_subscription().plan, Plan.PRO)

    def test_code_input_normalization(self):
        code = self.lic.generate(OWNER, Plan.START)[0]
        sloppy = " " + code.lower().replace("-", " ") + " "
        self.assertEqual(self.lic.activate(A, sloppy).plan, Plan.START)

    def test_wrong_code_and_lockout(self):
        good = self.lic.generate(OWNER, Plan.START)[0]
        for _ in range(self.config.activation_max_failures):
            with self.assertRaises(LicenseNotFound):
                self.lic.activate(A, "PA-AAAA-BBBB-CCCC-DDDD")
        with self.assertRaises(ActivationLocked):
            self.lic.activate(A, good)                      # даже верный код заблокирован
        self.assertEqual(self.lic.activate(B, good).plan, Plan.START)  # B не затронут блокировкой A
        self.now += timedelta(seconds=self.config.activation_window_seconds + 1)
        with self.assertRaises(LicenseAlreadyUsed):         # блокировка снята, код уже занят B
            self.lic.activate(A, good)

    def test_revoked_code(self):
        code = self.lic.generate(OWNER, Plan.PRO)[0]
        lic_id = self.repo.list_licenses("new")[0].id
        self.lic.revoke(OWNER, lic_id)
        with self.assertRaises(LicenseRevoked):
            self.lic.activate(A, code)

    def test_revoke_activated_cancels_subscription(self):
        self.give(A, Plan.PRO)
        self.perms.authorize(A, Feature.EXCEL_EXPORT)
        self.lic.revoke(OWNER, self.repo.list_licenses("activated")[0].id)
        with self.assertRaises(AccessDenied) as ctx:
            self.perms.authorize(A, Feature.ITEMS_LIST)
        self.assertEqual(ctx.exception.code, "no_subscription")

    def test_blocked_user_cannot_activate(self):
        code = self.lic.generate(OWNER, Plan.START)[0]
        self.users.set_blocked(OWNER, self.repo.find_user_by_telegram_id(A).id, True)
        with self.assertRaises(UserBlockedError):
            self.lic.activate(A, code)

    def test_only_owner_generates_and_revokes(self):
        with self.assertRaises(AccessDenied):
            self.lic.generate(A, Plan.ULTRA)
        with self.assertRaises(AccessDenied):
            self.lic.revoke(A, 1)
        with self.assertRaises(ValueError):
            self.lic.generate(OWNER, Plan.START, count=0)

    def test_concurrent_activation_of_same_code(self):
        code = self.lic.generate(OWNER, Plan.PRO)[0]
        results, lock = [], threading.Lock()

        def worker(tid):
            try:
                self.lic.activate(tid, code)
                out = "ok"
            except LicenseAlreadyUsed:
                out = "used"
            except ActivationLocked:   # допустимо: повторные неверные попытки блокируют активацию
                out = "locked"
            with lock:
                results.append((tid, out))

        threads = [threading.Thread(target=worker, args=(A if i % 2 else B,)) for i in range(12)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(results), 12)                      # ни один поток не упал с исключением
        self.assertEqual(len([r for r in results if r[1] == "ok"]), 1)
        total = len(self.repo.list_subscriptions(self.repo.find_user_by_telegram_id(A).id)) + \
            len(self.repo.list_subscriptions(self.repo.find_user_by_telegram_id(B).id))
        self.assertEqual(total, 1)

    def test_renewals_queue_and_plan_switch(self):
        first = self.give(A, Plan.PRO, 30)
        second = self.give(A, Plan.START, 30)
        self.assertEqual(second.starts_at, first.expires_at)          # продление встаёт в очередь
        self.assertEqual(self.scope(A).current_subscription().plan, Plan.PRO)
        self.now += timedelta(days=30, seconds=5)
        self.assertEqual(self.scope(A).current_subscription().plan, Plan.START)
        self.now += timedelta(days=31)
        self.assertIsNone(self.scope(A).current_subscription())

    def test_status_for(self):
        self.give(A, Plan.PRO, 30)
        ctx = self.perms.authorize_basic(A)
        st = self.lic.status_for(ctx)
        self.assertEqual((st["plan"], st["days_left"]), ("PRO", 30))
        self.assertEqual(self.lic.status_for(self.perms.authorize_basic(B))["plan"], None)
        self.assertEqual(self.lic.status_for(self.perms.authorize_basic(OWNER))["plan"], "OWNER")


class TestPermissions(Base):
    def test_owner_bootstrap_registers_missing_owner_for_scheduler(self):
        with self.db.tx() as conn:
            conn.execute("DELETE FROM users WHERE telegram_id = ?", (OWNER,))

        with self.assertRaises(AccessDenied) as missing:
            self.perms.authorize_basic(OWNER)
        self.assertEqual(missing.exception.code, "unknown_user")

        self.users.register(OWNER)  # startup bootstrap used by owner background jobs
        ctx = self.perms.authorize_basic(OWNER)
        self.assertTrue(ctx.is_owner)
        self.assertEqual(ctx.telegram_id, OWNER)

    def test_owner_bootstrap_does_not_unblock_previously_blocked_owner(self):
        with self.db.tx() as conn:
            conn.execute("UPDATE users SET status = 'blocked' WHERE telegram_id = ?", (OWNER,))

        self.users.register(OWNER)  # INSERT OR IGNORE must not override status
        with self.assertRaises(AccessDenied) as denied:
            self.perms.authorize_basic(OWNER)
        self.assertEqual(denied.exception.code, "blocked")

    def denied(self, tid, feature):
        with self.assertRaises(AccessDenied) as c:
            self.perms.authorize(tid, feature)
        return c.exception.code

    def test_unknown_user(self):
        self.assertEqual(self.denied(9999, Feature.ITEMS_LIST), "unknown_user")

    def test_no_subscription(self):
        self.assertEqual(self.denied(A, Feature.ITEMS_LIST), "no_subscription")

    def test_plan_levels(self):
        self.give(A, Plan.START)
        self.give(B, Plan.PRO)
        self.assertEqual(self.perms.authorize(A, Feature.SALES_STATS).plan, Plan.START)
        self.assertEqual(self.denied(A, Feature.EXCEL_EXPORT), "plan_too_low")
        self.assertEqual(self.denied(A, Feature.PROFIT), "plan_too_low")
        self.perms.authorize(B, Feature.EXCEL_EXPORT)
        self.perms.authorize(B, Feature.ITEMS_LIST)
        self.assertEqual(self.denied(B, Feature.AUTOMATION_REPEAT), "plan_too_low")

    def test_nothing_disabled_by_default(self):
        self.give(A, Plan.ULTRA)
        for f in Feature:
            self.perms.authorize(A, f)

    def test_kill_switch_blocks_even_ultra_but_not_owner(self):
        cfg = Config(db_path=self.db.path, owner_telegram_id=OWNER, license_pepper="p" * 32,
                     disabled_features=frozenset({"recreate_items", "bulk_manage"}))
        perms = PermissionService(self.repo, cfg)
        self.give(A, Plan.ULTRA)
        for f in (Feature.RECREATE_ITEMS, Feature.BULK_MANAGE):
            with self.assertRaises(AccessDenied) as c:
                perms.authorize(A, f)
            self.assertEqual(c.exception.code, "feature_disabled")
            self.assertTrue(perms.authorize(OWNER, f).is_owner)
        context = perms.authorize(A, Feature.AUTOMATION_REPEAT)
        self.assertNotIn(Feature.RECREATE_ITEMS, context.enabled_features)
        self.assertNotIn(Feature.BULK_MANAGE, context.enabled_features)
        self.assertIn(Feature.RECREATE_ITEMS, perms.authorize_basic(OWNER).enabled_features)
        self.assertNotIn(Feature.RECREATE_ITEMS, perms.authorize_basic(A).enabled_features)
        self.assertFalse(perms.allows(perms.authorize_basic(A), Feature.RECREATE_ITEMS))
        self.assertTrue(perms.allows(perms.authorize_basic(A), Feature.AUTOMATION_REPEAT))

    def test_expiry(self):
        self.give(A, Plan.PRO, 30)
        self.perms.authorize(A, Feature.PROFIT)
        self.now += timedelta(days=30, seconds=1)
        self.assertEqual(self.denied(A, Feature.PROFIT), "no_subscription")

    def test_blocked_and_unblocked(self):
        self.give(A, Plan.PRO)
        uid = self.repo.find_user_by_telegram_id(A).id
        self.users.set_blocked(OWNER, uid, True)
        self.assertEqual(self.denied(A, Feature.ITEMS_LIST), "blocked")
        self.users.set_blocked(OWNER, uid, False)
        self.perms.authorize(A, Feature.ITEMS_LIST)

    def test_block_rules(self):
        with self.assertRaises(AccessDenied):
            self.users.set_blocked(A, self.repo.find_user_by_telegram_id(B).id, True)
        with self.assertRaises(AccessDenied):
            self.users.set_blocked(OWNER, self.repo.find_user_by_telegram_id(OWNER).id, True)

    def test_context_scope_bound_to_user(self):
        self.give(A, Plan.START)
        self.give(B, Plan.START)
        ca, cb = self.perms.authorize(A, Feature.ITEMS_LIST), self.perms.authorize(B, Feature.ITEMS_LIST)
        self.assertNotEqual(ca.user_id, cb.user_id)
        self.assertEqual(ca.scope.user_id, ca.user_id)
        self.assertEqual(cb.scope.user_id, cb.user_id)

    def test_denial_log_is_rate_limited(self):
        for _ in range(5):
            self.denied(A, Feature.ITEMS_LIST)
        logs = [l for l in self.scope(A).list_logs() if l["result"] == "denied"]
        self.assertEqual(len(logs), 1)
        self.now += timedelta(seconds=61)
        self.denied(A, Feature.ITEMS_LIST)
        self.assertEqual(len([l for l in self.scope(A).list_logs() if l["result"] == "denied"]), 2)

    def test_has_access(self):
        uid_a = self.repo.find_user_by_telegram_id(A).id
        self.assertFalse(self.perms.has_access(uid_a))
        self.give(A, Plan.START)
        self.assertTrue(self.perms.has_access(uid_a))
        self.assertTrue(self.perms.has_access(self.repo.find_user_by_telegram_id(OWNER).id))

    def test_every_feature_has_min_plan(self):
        self.assertEqual(set(FEATURE_MIN_PLAN), set(Feature))
        for feature in Feature:
            expected = next(plan for plan in Plan if feature.value in DEFAULT_FEATURES_BY_PLAN[plan])
            self.assertEqual(FEATURE_MIN_PLAN[feature], expected, feature.value)
        self.assertEqual(len(DEFAULT_FEATURES_BY_PLAN[Plan.START]), 6)
        self.assertEqual(len(DEFAULT_FEATURES_BY_PLAN[Plan.PRO]), 13)
        self.assertEqual(len(DEFAULT_FEATURES_BY_PLAN[Plan.ULTRA]), 19)


if __name__ == "__main__":
    unittest.main()
