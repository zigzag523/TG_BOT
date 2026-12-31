"""Focused, deterministic Studio UI regressions. No browser credentials or network."""
from pathlib import Path
import shutil
import subprocess
import unittest


class TestStudioUI(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Mini App behavior tests")
    def test_theme_period_and_actual_chart(self):
        path = Path(__file__).parent / "js" / "studio.test.mjs"
        result = subprocess.run(["node", "--test", str(path)], capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
