"""Структурные гарантии разделения `database/repository.py` (P1-03).

Слой данных разбит на миксины `database/repositories/*`: `Repository` — системные операции,
`UserScope` — данные одного пользователя. Тесты фиксируют границу (единый `UserScope`,
один SQL на операцию, никаких дублей методов между миксинами) и то, что публичный API
`database.repository` не изменился.
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

from database.repository import Repository, UserScope
from database.repositories import support

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "database" / "repositories"
SCOPE_FILES = sorted(PKG.glob("scope_*.py"))
REPO_FILES = sorted(p for p in PKG.glob("*.py")
                    if p.name not in {f.name for f in SCOPE_FILES} and p.name != "support.py")

def classes_of(path: Path) -> dict[str, ast.ClassDef]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}


def methods_of(node: ast.ClassDef) -> list[str]:
    return [m.name for m in node.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]


def sql_calls(node: ast.ClassDef) -> int:
    return sum(1 for n in ast.walk(node)
               if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "execute")


class LayoutTests(unittest.TestCase):
    def test_repository_module_is_a_thin_composition(self):
        text = (ROOT / "database" / "repository.py").read_text(encoding="utf-8")
        self.assertLess(len(text.splitlines()), 200, "database/repository.py должен содержать только сборку миксинов")
        tree = ast.parse(text)
        self.assertEqual({n.name for n in tree.body if isinstance(n, ast.ClassDef)}, {"Repository", "UserScope"})

    def test_user_scope_keeps_identity_and_account_binding(self):
        for name in ("bind", "_cxp", "account_tag", "set_active_connection", "now_iso"):
            self.assertIn(name, UserScope.__dict__, f"{name} — часть идентичности UserScope, не миксина")

    def test_every_mixin_is_used_by_exactly_one_class(self):
        repo_mixins = {base.__name__ for base in Repository.__mro__[1:-1]}
        scope_mixins = {base.__name__ for base in UserScope.__mro__[1:-1]}
        self.assertFalse(repo_mixins & scope_mixins, "миксин не может принадлежать обоим уровням")
        declared = set()
        for path in sorted(PKG.glob("*.py")):
            if path.name == "support.py":
                continue
            declared |= set(classes_of(path))
        self.assertEqual(declared, repo_mixins | scope_mixins,
                         "каждый миксин объявлен в отдельном модуле и подключён к Repository/UserScope")

    def test_mixins_are_small_and_named_after_layer(self):
        for path in sorted(PKG.glob("*.py")):
            if path.name == "support.py":
                continue
            lines = len(path.read_text(encoding="utf-8").splitlines())
            self.assertLess(lines, 700, f"{path.name}: {lines} строк — модуль пора делить")
            for name in classes_of(path):
                expected = "Scope" if path.name.startswith("scope_") else "Repository"
                self.assertTrue(name.startswith(expected) and name.endswith("Mixin"), name)

    def test_no_duplicate_method_names_inside_a_layer(self):
        for files, layer in ((SCOPE_FILES, "UserScope"), (REPO_FILES, "Repository")):
            seen: dict[str, str] = {}
            for path in files:
                for cls, node in classes_of(path).items():
                    for method in methods_of(node):
                        if method.startswith("__"):
                            continue
                        self.assertNotIn(method, seen, f"{method}: и в {seen.get(method)}, и в {cls} ({layer})")
                        seen[method] = cls

    def test_sql_is_spread_over_mixins_but_none_left_in_repository_py(self):
        self.assertGreater(sum(sql_calls(node) for path in SCOPE_FILES
                               for node in classes_of(path).values()), 150)
        tree = ast.parse((ROOT / "database" / "repository.py").read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                self.assertEqual(sql_calls(node), 0, f"{node.name}: в repository.py не должно остаться SQL")

    def test_public_api_is_reexported(self):
        for name in ("iso", "parse_iso", "utcnow", "redact", "account_label", "MAX_SETTINGS_BYTES",
                     "ACCOUNT_KEYS", "LicenseNotFound", "LicenseAlreadyUsed", "LicenseRevoked",
                     "UserBlockedError", "ConnectionLimitError", "ConnectionConflictError",
                     "DealNotFound", "DeliveryStockEmpty", "utcnow"):
            self.assertTrue(hasattr(support, name), name)
        import database.repository as legacy

        for name in ("Repository", "UserScope", "iso", "parse_iso", "utcnow", "redact", "account_label",
                     "LicenseError", "LicenseNotFound", "DeliveryStockEmpty", "ConnectionConflictError"):
            self.assertTrue(hasattr(legacy, name), f"database.repository.{name} пропал из публичного API")

    def test_deals_mixin_is_the_only_place_that_writes_deals(self):
        writers = [path.name for path in sorted(PKG.glob("*.py"))
                   if "INSERT INTO deals" in path.read_text(encoding="utf-8")]
        self.assertEqual(writers, ["scope_deals.py"])


if __name__ == "__main__":
    unittest.main()
