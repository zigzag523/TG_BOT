from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.diagnose_playerok_live import _load_connected_credentials, _load_project_env


class DiagnosePlayerokConfigTests(unittest.TestCase):
    def test_loader_reads_same_env_file_selected_for_application(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env.test"
            env_file.write_text(
                "OWNER_TELEGRAM_ID=12345\nLICENSE_PEPPER=" + ("p" * 32) + "\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"PA_ENV_FILE": str(env_file)}, clear=True):
                loaded_path = _load_project_env()
                self.assertEqual(loaded_path, env_file)
                self.assertEqual(os.environ.get("OWNER_TELEGRAM_ID"), "12345")
                self.assertEqual(os.environ.get("LICENSE_PEPPER"), "p" * 32)


    def test_missing_required_variable_reports_config_problem_not_keyerror(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env.empty"
            env_file.write_text("", encoding="utf-8")
            with patch.dict(os.environ, {"PA_ENV_FILE": str(env_file)}, clear=True):
                with self.assertRaisesRegex(RuntimeError, "OWNER_TELEGRAM_ID"):
                    _load_connected_credentials()

    def test_existing_environment_values_take_precedence_over_env_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / ".env.test"
            env_file.write_text("OWNER_TELEGRAM_ID=111\n", encoding="utf-8")
            with patch.dict(os.environ, {"PA_ENV_FILE": str(env_file), "OWNER_TELEGRAM_ID": "222"}, clear=True):
                _load_project_env()
                self.assertEqual(os.environ.get("OWNER_TELEGRAM_ID"), "222")


if __name__ == "__main__":
    unittest.main()
