from __future__ import annotations

import ast
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _dict_keys(tree: ast.AST, name: str) -> set[str]:
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id == name for target in targets):
                if isinstance(node.value, ast.Dict):
                    return {ast.literal_eval(key) for key in node.value.keys}
    return set()


def _buttons(tree: ast.AST) -> list[tuple[str, str, str]]:
    result = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        if node.func.id not in {"_b", "_b_all"} or len(node.args) < 2:
            continue
        try:
            section = ast.literal_eval(node.args[1])
            action = ast.literal_eval(node.args[2]) if len(node.args) > 2 else "open"
            arg = ast.literal_eval(node.args[3]) if len(node.args) > 3 else ""
        except (ValueError, TypeError):
            continue  # dynamic labels/arguments are checked by their fixed section/action route
        result.append((section, action or "open", arg or ""))
    return result


class TestMenuRoutes(unittest.TestCase):
    def test_every_static_button_has_a_callback_or_known_screen(self):
        keyboard_tree = ast.parse((ROOT / "bot/keyboards/menus.py").read_text(encoding="utf-8"))
        handler_tree = ast.parse((ROOT / "bot/handlers/menu.py").read_text(encoding="utf-8"))
        hubs = _dict_keys(keyboard_tree, "HUBS")
        hints = _dict_keys(keyboard_tree, "HINTS")
        routes = set()
        for node in ast.walk(handler_tree):
            if (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
                    and node.target.id == "RUN" and isinstance(node.value, ast.Dict)):
                routes = {tuple(ast.literal_eval(key)) for key in node.value.keys}
                break

        missing = []
        for section, action, arg in _buttons(keyboard_tree):
            if action == "open" and section in hubs | {"main", "help"}:
                continue
            if action == "hint" and arg in hints:
                continue
            if (section, action) not in routes:
                missing.append((section, action, arg))
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
