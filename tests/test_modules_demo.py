import ast
import unittest
from pathlib import Path

from bot.service import BotService
from config import Config
from core.connections import ConnectionManager
from core.permissions import FEATURE_MIN_PLAN, Feature, PermissionService
from database.models import Plan
from modules.registry import MODULES, registry
from playerok.mock import MockModeDisabled, MockPlayerokService

from tests.base import A, B, OWNER, Base
from tests.test_bot_service import ServiceBase


class TestRegistry(unittest.TestCase):
    def test_registry_matches_permissions(self):
        for spec in MODULES:      # тарифы в реестре не должны расходиться с реальной проверкой прав
            self.assertEqual(spec.min_plan, FEATURE_MIN_PLAN[spec.feature], spec.key)

    def test_unique_keys_and_features(self):
        self.assertEqual(len({m.key for m in MODULES}), len(MODULES))
        self.assertEqual(len({m.feature for m in MODULES}), len(MODULES))
        self.assertTrue({m.feature for m in MODULES} <= set(Feature))

    def test_statuses_match_implemented_modules(self):
        statuses = {spec.key: spec.status for spec in MODULES}
        for key in ("items", "relist_expired", "auto_delivery"):
            self.assertEqual(statuses[key], "foundation", key)
        for key in ("auto_replies", "automation", "excel_import_listing", "recreate_items", "auto_confirm"):
            self.assertEqual(statuses[key], "foundation", key)

    def test_plans_are_nested(self):
        s, p, u = (len(registry.for_plan(x)) for x in (Plan.START, Plan.PRO, Plan.ULTRA))
        self.assertTrue(0 < s < p < u)
        self.assertEqual(registry.for_plan(None), [])


class TestMockIsolation(ServiceBase):
    def setUp(self):
        super().setUp()
        self.mock = MockPlayerokService(self.db, True, self.repo.now_iso)
        self.cfg = Config(db_path=self.db.path, owner_telegram_id=OWNER, license_pepper="p" * 32, mock_mode=True)
        self.svc = BotService(self.repo, PermissionService(self.repo, self.cfg), self.users, self.lic, self.mgr,
                              self.cfg, mock=self.mock)
        self.give(A, Plan.START)
        self.give(B, Plan.START)

    def test_users_have_separate_demo_data(self):
        ca, cb = self.perms.authorize_basic(A), self.perms.authorize_basic(B)
        self.assertTrue(self.mock.seed_demo(ca))
        self.assertFalse(self.mock.seed_demo(ca))               # повторный seed ничего не дублирует
        self.assertEqual(self.mock.store.list_items(cb.user_id), [])
        self.mock.seed_demo(cb)
        self.mock.reset(ca)
        self.assertEqual(self.mock.store.list_items(ca.user_id), [])
        self.assertEqual(len(self.mock.store.list_items(cb.user_id)), 3)   # reset A не трогает B
        self.assertFalse(self.mock.store.mark_message_read(ca.user_id, "message-001"))

    def test_foreign_message_cannot_be_marked(self):
        ca, cb = self.perms.authorize_basic(A), self.perms.authorize_basic(B)
        self.mock.seed_demo(ca)
        self.mock.seed_demo(cb)
        self.assertTrue(self.mock.store.mark_message_read(ca.user_id, "message-001"))
        self.assertEqual(self.mock.store.dashboard(cb.user_id).messages_unread, 2)   # у B не изменилось

    def test_disabled_mode(self):
        off = MockPlayerokService(self.db, False, self.repo.now_iso)
        with self.assertRaises(MockModeDisabled):
            off.seed_demo(self.perms.authorize_basic(A))
        cfg_off = Config(db_path=self.db.path, owner_telegram_id=OWNER, license_pepper="p" * 32)
        svc = BotService(self.repo, PermissionService(self.repo, cfg_off), self.users, self.lic, self.mgr, cfg_off, mock=off)
        self.assertIn("отключён", svc.demo(A).text)

    def test_every_mock_query_filters_by_user_id(self):
        tree = ast.parse(Path("playerok/mock.py").read_text(encoding="utf-8"))
        n = 0
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("execute", "executemany"):
                arg = node.args[0]
                self.assertIsInstance(arg, ast.Constant)
                self.assertTrue("user_id" in arg.value or "user_id" in arg.value.replace(" ", ""), arg.value[:60])
                n += 1
        self.assertGreater(n, 8)

    def test_demo_via_service(self):
        text = self.svc.demo(A).text
        self.assertIn("ДЕМО", text)
        self.assertIn("Выручка: 199 ₽", text)                  # только подтверждённая сделка
        self.assertIn("Товаров: 3", self.svc.callback(B, "demo").text)
        self.assertIn("🚫", self.svc.demo(5555).text)           # без подписки демо недоступно
        self.svc.demo(A, reset=True)
        self.assertIn("Товаров: 3", self.svc.demo(A).text)


if __name__ == "__main__":
    unittest.main()
