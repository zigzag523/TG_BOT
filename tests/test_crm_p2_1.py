import shutil
import subprocess
import unittest
from pathlib import Path


class CrmProfileUpdateTests(unittest.TestCase):
    def test_node_regression_p2_1(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        script = Path(__file__).with_name("test_crm_p2_1.mjs")
        result = subprocess.run([node, str(script)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)