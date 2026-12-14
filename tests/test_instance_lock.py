from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.instance_lock import _lock_path, acquire_instance_lock


class TestInstanceLock(unittest.TestCase):
    def test_lock_is_placed_in_private_home_not_project_shared_storage(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}):
            path = _lock_path()
            self.assertEqual(path, Path(home) / ".cache" / "playerok-assistant" / "instance.lock")
            self.assertNotIn("storage/emulated", str(path))

    def test_active_instance_is_detected_and_released_lock_is_reusable(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"HOME": home}):
            project = Path(home) / "Download" / "pa"
            project.mkdir(parents=True)
            handle = acquire_instance_lock(project)
            try:
                code = (
                    "from pathlib import Path; "
                    "from core.instance_lock import acquire_instance_lock; "
                    f"acquire_instance_lock(Path({str(project)!r}))"
                )
                result = subprocess.run(
                    [sys.executable, "-c", code],
                    cwd=Path(__file__).resolve().parents[1],
                    env={**os.environ, "HOME": home},
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("уже запущен", result.stderr)
            finally:
                handle.close()

            # Даже если в lock-файле осталась старая запись PID, без активного
            # flock следующий процесс должен получить блокировку.
            second = acquire_instance_lock(project)
            second.close()


if __name__ == "__main__":
    unittest.main()
