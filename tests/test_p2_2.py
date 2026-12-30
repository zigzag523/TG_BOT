import inspect
import shutil
import subprocess
import unittest
from pathlib import Path

from bot.handlers.menu import HELP_TOPICS
from bot import service as service_module


class P22DiagnosticsTests(unittest.TestCase):
    def test_help_mentions_key_revocation_and_partial_history(self):
        text = HELP_TOPICS["fix"][1]
        self.assertIn("удалите его в Playerok", text)
        self.assertIn("старый API-ключ", text)
        self.assertIn("загружена частично", text)

    def test_relist_guide_describes_running_or_unknown_and_new_version(self):
        source = inspect.getsource(service_module.BotService.operations_diagnose)
        self.assertIn("не завершилось", source)
        self.assertIn("новая версия той же карточки", source)
        self.assertIn("unknown", source)

    def test_home_partial_history_note(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        script = Path(__file__).with_name("test_p2_2_frontend.mjs")
        result = subprocess.run([node, str(script)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()