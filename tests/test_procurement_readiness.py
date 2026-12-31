import unittest

from plugins.procurement_readiness import public_procurement_readiness
from plugins.registry import registry
from modules.plugin_manager import PluginManager
from core.permissions import Feature
from database.models import Plan
from tests.base import A, Base


class TestReadiness(unittest.TestCase):
    def test_each_provider_has_informational_state_no_shared_activation(self):
        for spec in registry.all():
            with self.subTest(provider=spec.key):
                row = public_procurement_readiness(spec.key)
                self.assertFalse(row["shared_live_order_enabled"])
                self.assertTrue(row["next_step"])
                self.assertIn(row["contract_state"], {
                    "documented", "conditional", "unverified", "deferred", "specialized_personal"
                })
        self.assertEqual(public_procurement_readiness("digiflazz")["contract_state"], "deferred")
        self.assertEqual(public_procurement_readiness("kosell_rentals")["contract_state"], "specialized_personal")
        self.assertEqual(public_procurement_readiness("not-known")["contract_state"], "unverified")


class TestReadinessList(Base):
    def test_personal_connection_unchanged_and_not_live_enabled(self):
        self.give(A, Plan.ULTRA)
        ctx = self.perms.authorize(A, Feature.PLUGINS)
        ctx.scope.save_plugin_connection("yupay_reseller", "a" * 32)
        rows = PluginManager(self.repo, None).list_for_user(ctx)
        yupay = next(row for row in rows if row["key"] == "yupay_reseller")
        self.assertTrue(yupay["connected"])
        self.assertFalse(yupay["procurement_readiness"]["shared_live_order_enabled"])
        self.assertNotIn("a" * 32, str(rows))
