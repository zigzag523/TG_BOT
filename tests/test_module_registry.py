"""Каталог модулей обязан совпадать с моделью доступа (P1-04).

Если реестр и `FEATURE_MIN_PLAN` разойдутся, меню покажет функцию, которую сервер
отклонит (или скроет доступную). Тест ловит такой дрейф на уровне каталога.
"""
from __future__ import annotations

import unittest
from dataclasses import dataclass

from core.permissions import FEATURE_MIN_PLAN, Feature
from database.models import Plan
from modules.registry import MODULES, ModuleRegistry, ModuleSpec, registry


@dataclass(frozen=True)
class FakeCtx:
    plan: Plan | None
    enabled_features: frozenset[Feature] = frozenset()


class ModuleRegistryTests(unittest.TestCase):
    def test_every_module_has_unique_feature_and_matching_min_plan(self):
        keys = [spec.key for spec in MODULES]
        self.assertEqual(len(keys), len(set(keys)))
        features = [spec.feature for spec in MODULES]
        self.assertEqual(len(features), len(set(features)))
        for spec in MODULES:
            with self.subTest(module=spec.key):
                self.assertEqual(spec.min_plan, FEATURE_MIN_PLAN[spec.feature])

    def test_duplicate_key_is_rejected(self):
        spec = ModuleSpec("x", "X", Feature.SALES_STATS, Plan.START, "foundation", "")
        with self.assertRaisesRegex(ValueError, "Дублирующийся ключ"):
            ModuleRegistry((spec, spec))

    def test_duplicate_feature_is_rejected(self):
        first = ModuleSpec("a", "A", Feature.SALES_STATS, Plan.START, "foundation", "")
        second = ModuleSpec("b", "B", Feature.SALES_STATS, Plan.START, "foundation", "")
        with self.assertRaisesRegex(ValueError, "уже закреплена"):
            ModuleRegistry((first, second))

    def test_plan_mismatch_is_rejected(self):
        wrong = ModuleSpec("a", "A", Feature.SALES_STATS, Plan.ULTRA, "foundation", "")
        with self.assertRaisesRegex(ValueError, "не совпадает с минимальным тарифом"):
            ModuleRegistry((wrong,))

    def test_available_respects_plan_and_enabled_features(self):
        ctx = FakeCtx(Plan.START, frozenset({Feature.SALES_STATS, Feature.AUTO_DELIVERY}))
        keys = [spec.key for spec in registry.available(ctx)]
        self.assertIn("sales_stats", keys)
        self.assertNotIn("auto_delivery", keys)     # тариф ниже минимального

        pro = FakeCtx(Plan.PRO, frozenset({Feature.AUTOREPLY}))
        pro_keys = [spec.key for spec in registry.available(pro)]
        self.assertIn("auto_replies", pro_keys)
        self.assertNotIn("auto_delivery", pro_keys)   # ULTRA-модуль недоступен на PRO
        self.assertEqual(registry.available(FakeCtx(None)), [])

    def test_available_hides_features_missing_from_subscription(self):
        ctx = FakeCtx(Plan.ULTRA, frozenset())        # тариф есть, функции не включены
        self.assertEqual(registry.available(ctx), [])

    def test_by_feature_roundtrip(self):
        for spec in MODULES:
            with self.subTest(module=spec.key):
                self.assertIs(registry.by_feature(spec.feature), spec)
        self.assertIsNone(registry.get("missing"))

    def test_for_plan_is_nested(self):
        start = {spec.key for spec in registry.for_plan(Plan.START)}
        pro = {spec.key for spec in registry.for_plan(Plan.PRO)}
        ultra = {spec.key for spec in registry.for_plan(Plan.ULTRA)}
        self.assertLessEqual(start, pro)
        self.assertLessEqual(pro, ultra)


if __name__ == "__main__":
    unittest.main()
