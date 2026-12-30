"""Race and failure regressions for real Mini App JavaScript modules."""
from pathlib import Path
import shutil
import subprocess
import unittest


class FrontendStabilityTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js required")
    def test_workspace_races_and_failures(self):
        result = subprocess.run(
            ["node", "--test", str(Path(__file__).parent / "js" / "stability.test.mjs")],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
