from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.fernet import Fernet

from config import Config
from core.secret_store import EncryptedFileSecretStore, create_secret_store, storage_hardening_warnings


class TestSecretStorageHardening(unittest.TestCase):
    """P2-3: private key-file support and non-destructive colocation warnings."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.key = Fernet.generate_key().decode("ascii")

    def _env(self, **extra):
        env = {
            "OWNER_TELEGRAM_ID": "1",
            "LICENSE_PEPPER": "p" * 32,
            "PA_DB_PATH": str(self.root / "data" / "assistant.db"),
            "PA_SECRET_STORE_PATH": str(self.root / "data" / "secret_store"),
            "TG_BOT_TOKEN": "123456789:unit-test-token-not-real",
        }
        env.update(extra)
        return env

    def test_key_file_is_loaded_and_existing_store_still_decrypts(self):
        legacy = Config(
            db_path=self.root / "data" / "assistant.db",
            owner_telegram_id=1, license_pepper="p" * 32,
            secret_store_path=self.root / "data" / "secret_store",
            secret_encryption_key=self.key,
        )
        store = create_secret_store(legacy)
        ref = store.put(7, "existing-secret-value")

        key_file = self.root / "keys" / "encryption.key"
        key_file.parent.mkdir()
        key_file.write_text(self.key + "\n", encoding="utf-8")
        os.chmod(key_file, 0o600)
        config = Config.from_env(self._env(PA_SECRET_ENCRYPTION_KEY_FILE=str(key_file)))
        self.assertEqual(config.secret_encryption_key, self.key)
        self.assertEqual(config.secret_encryption_key_file, key_file)
        self.assertNotIn(self.key, repr(config))

        # Same key, no re-encryption: existing secrets remain readable.
        migrated = create_secret_store(config)
        self.assertEqual(migrated.get(ref, 7), "existing-secret-value")

    def test_legacy_env_key_keeps_working_and_warns_about_colocation(self):
        config = Config.from_env(self._env(PA_SECRET_ENCRYPTION_KEY=self.key))
        self.assertEqual(config.secret_encryption_key, self.key)
        warnings = storage_hardening_warnings(config)
        self.assertTrue(any("PA_SECRET_ENCRYPTION_KEY_FILE" in item for item in warnings))
        self.assertTrue(any("secret_store" in item for item in warnings))

    def test_key_file_permissions_and_type_are_validated(self):
        key_file = self.root / "encryption.key"
        key_file.write_text(self.key, encoding="utf-8")
        os.chmod(key_file, 0o644)
        with self.assertRaisesRegex(ValueError, "права 0600"):
            Config.from_env(self._env(PA_SECRET_ENCRYPTION_KEY_FILE=str(key_file)))
        os.chmod(key_file, 0o600)
        folder = self.root / "keydir"
        folder.mkdir()
        with self.assertRaisesRegex(ValueError, "обычным файлом"):
            Config.from_env(self._env(PA_SECRET_ENCRYPTION_KEY_FILE=str(folder)))
        with self.assertRaisesRegex(ValueError, "не найден"):
            Config.from_env(self._env(PA_SECRET_ENCRYPTION_KEY_FILE=str(self.root / "missing.key")))

    def test_separate_key_file_and_store_have_no_colocation_warning(self):
        key_file = self.root / "keys" / "encryption.key"
        key_file.parent.mkdir()
        key_file.write_text(self.key, encoding="utf-8")
        os.chmod(key_file, 0o600)
        config = Config.from_env(self._env(
            PA_SECRET_ENCRYPTION_KEY_FILE=str(key_file),
            PA_DB_PATH=str(self.root / "data" / "assistant.db"),
            PA_SECRET_STORE_PATH=str(self.root / "secrets" / "store"),
        ))
        self.assertEqual(storage_hardening_warnings(config), [])

    def test_key_file_does_not_truncate_or_rewrite_store(self):
        key_file = self.root / "keys" / "encryption.key"
        key_file.parent.mkdir()
        key_file.write_text(self.key, encoding="utf-8")
        os.chmod(key_file, 0o600)
        config = Config.from_env(self._env(PA_SECRET_ENCRYPTION_KEY_FILE=str(key_file)))
        store = create_secret_store(config)
        ref = store.put(1, "data")
        before = sorted(p.name for p in store.directory.glob("*.secret"))
        # Constructor/warnings must not rewrite existing secret files.
        with patch("core.secret_store.EncryptedFileSecretStore.reencrypt_all") as reencrypt:
            create_secret_store(config)
            reencrypt.assert_not_called()
        self.assertEqual(sorted(p.name for p in store.directory.glob("*.secret")), before)
        self.assertEqual(store.get(ref, 1), "data")


if __name__ == "__main__":
    unittest.main()
