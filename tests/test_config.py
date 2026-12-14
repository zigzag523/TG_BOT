from __future__ import annotations

import unittest
from pathlib import Path

from config import Config


class TestConfigValidation(unittest.TestCase):
    def config(self, **overrides) -> Config:
        values = dict(db_path=Path("assistant.db"), owner_telegram_id=1, license_pepper="x" * 32)
        values.update(overrides)
        return Config(**values)

    def test_default_config_is_valid(self):
        self.assertEqual(self.config().connection_limit("PRO"), 3)

    def test_invalid_connection_limits_rejected(self):
        with self.assertRaisesRegex(ValueError, "ровно START, PRO и ULTRA"):
            self.config(connection_limits=(("START", 1), ("PRO", 2), ("PRO", 3)))
        with self.assertRaisesRegex(ValueError, "от 1 до 20"):
            self.config(connection_limits=(("START", 1), ("PRO", 0), ("ULTRA", 5)))

    def test_cloudflare_quick_tunnel_requires_loopback_host(self):
        self.assertFalse(self.config().mini_app_cloudflare)
        with self.assertRaisesRegex(ValueError, "PA_MINI_APP_HOST=127.0.0.1"):
            self.config(mini_app_cloudflare=True, mini_app_host="0.0.0.0")
        self.assertTrue(self.config(mini_app_cloudflare=True).mini_app_cloudflare)

    def test_invalid_runtime_limits_rejected(self):
        for name, value in (
            ("rate_limit_requests", 0),
            ("rate_limit_window_seconds", 0),
            ("backup_keep", 0),
            ("connect_timeout_seconds", 0),
            ("connect_retries", 0),
            ("activation_max_failures", 0),
            ("activation_window_seconds", 0),
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.config(**{name: value})


if __name__ == "__main__":
    unittest.main()
