"""Регрессия для собственных CI-проверок.

Если код нарушит архитектурные ограничения, попадёт секрет или в репозиторий
вернётся отслеживаемый `.secret`, локальный тест падает раньше, чем это заметит
человек в ревью.
"""
from __future__ import annotations

import unittest

from tools.ci_checks import check_architecture, check_secrets, check_syntax


class CiChecksTests(unittest.TestCase):
    def test_python_syntax_is_valid(self):
        check_syntax()

    def test_architecture_constraints_hold(self):
        check_architecture()

    def test_no_secrets_are_tracked(self):
        check_secrets()

    def test_ports_are_implemented_by_mock(self):
        """Playerok mock обязан реализовывать все методы портов (кроме close)."""
        import re
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        ports = (root / "playerok" / "ports.py").read_text(encoding="utf-8")
        mock = (root / "playerok" / "mock.py").read_text(encoding="utf-8")
        methods = set(re.findall(r"^\s{4}(?:async )?def ([a-z_][a-z0-9_]*)", ports, re.M))
        missing = sorted(name for name in methods if name != "close" and f"def {name}" not in mock)
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
