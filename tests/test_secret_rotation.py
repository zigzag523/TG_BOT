"""Ротация ключа SecretStore и аудит истории Git (P0-08).

Владелец дал разрешение на устранение утечки секретов из истории. Проверяем то, что можно
проверить автоматически: перешифрование не теряет секреты, при повреждённом файле ничего не
меняется, чужой пользователь по-прежнему не получает доступ, CLI не печатает секреты.
"""
from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cryptography.fernet import Fernet

from core.secret_store import EncryptedFileSecretStore, SecretCorrupted, SecretOwnershipError
from tools import rotate_secret_key, secret_history_audit

OWNER_ID = 42


class SecretRotationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "secrets"
        self.old_key = Fernet.generate_key().decode()
        self.new_key = Fernet.generate_key().decode()
        self.store = EncryptedFileSecretStore(self.dir, self.old_key)
        self.ref = self.store.put(OWNER_ID, "playerok-session-token")

    def _files(self) -> dict[str, bytes]:
        return {p.name: p.read_bytes() for p in sorted(self.dir.glob("*.secret"))}

    def test_dry_run_reports_count_and_changes_nothing(self):
        before = self._files()
        rotating = EncryptedFileSecretStore(self.dir, f"{self.new_key},{self.old_key}")
        self.assertEqual(rotating.reencrypt_all(dry_run=True), 1)
        self.assertEqual(self._files(), before)

    def test_rotation_moves_store_to_new_key(self):
        rotating = EncryptedFileSecretStore(self.dir, f"{self.new_key},{self.old_key}")
        self.assertEqual(rotating.reencrypt_all(), 1)
        self.assertEqual(EncryptedFileSecretStore(self.dir, self.new_key).get(self.ref, OWNER_ID),
                         "playerok-session-token")
        with self.assertRaises(SecretCorrupted):
            EncryptedFileSecretStore(self.dir, self.old_key).get(self.ref, OWNER_ID)

    def test_rotation_preserves_ownership(self):
        EncryptedFileSecretStore(self.dir, f"{self.new_key},{self.old_key}").reencrypt_all()
        with self.assertRaises(SecretOwnershipError):
            EncryptedFileSecretStore(self.dir, self.new_key).get(self.ref, OWNER_ID + 1)

    def test_broken_file_blocks_rotation_without_partial_rewrite(self):
        good = self._files()
        broken_ref = "deadbeefdeadbeefdeadbeefdeadbeef"
        (self.dir / f"{broken_ref}.secret").write_bytes(b"not-a-fernet-token")
        rotating = EncryptedFileSecretStore(self.dir, f"{self.new_key},{self.old_key}")
        with self.assertRaises(SecretCorrupted):
            rotating.reencrypt_all()
        self.assertEqual({k: v for k, v in self._files().items() if k in good}, good)
        self.assertEqual(EncryptedFileSecretStore(self.dir, self.old_key).get(self.ref, OWNER_ID),
                         "playerok-session-token")

    def test_non_secret_files_are_ignored(self):
        (self.dir / "README.txt").write_text("служебный файл", encoding="utf-8")
        rotating = EncryptedFileSecretStore(self.dir, f"{self.new_key},{self.old_key}")
        self.assertEqual(rotating.reencrypt_all(dry_run=True), 1)
        self.assertTrue((self.dir / "README.txt").exists())


class RotateCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name) / "secrets"
        self.old_key = Fernet.generate_key().decode()
        self.new_key = Fernet.generate_key().decode()
        self.ref = EncryptedFileSecretStore(self.dir, self.old_key).put(OWNER_ID, "token")
        self.env = {
            "OWNER_TELEGRAM_ID": "1",
            "LICENSE_PEPPER": "pepper",
            "PA_SECRET_STORE_PATH": str(self.dir),
            "PA_SECRET_ENCRYPTION_KEY": self.old_key,
        }

    def _run(self, *argv, extra_env=None):
        env = {**self.env, **(extra_env or {})}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = rotate_secret_key.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_dry_run_prints_counts_but_not_secrets(self):
        code, out, err = self._run("--dry-run")
        self.assertEqual(code, 0, err)
        self.assertIn("Секретов в хранилище: 1", out)
        self.assertIn("без изменений", out)
        self.assertNotIn("token", out)
        self.assertNotIn(self.old_key, out + err)

    def test_apply_requires_new_key(self):
        code, _, err = self._run("--apply")
        self.assertEqual(code, 2)
        self.assertIn("PA_SECRET_ENCRYPTION_KEY_NEW", err)

    def test_apply_rotates_and_verifies(self):
        code, out, err = self._run("--apply", extra_env={"PA_SECRET_ENCRYPTION_KEY_NEW": self.new_key})
        self.assertEqual(code, 0, err)
        self.assertIn("Перешифровано секретов: 1", out)
        self.assertNotIn(self.new_key, out + err)
        self.assertEqual(EncryptedFileSecretStore(self.dir, self.new_key).get(self.ref, OWNER_ID), "token")

    def test_apply_refuses_key_already_in_use(self):
        code, _, err = self._run("--apply", extra_env={"PA_SECRET_ENCRYPTION_KEY_NEW": self.old_key})
        self.assertEqual(code, 1)
        self.assertIn("уже присутствует", err)

    def test_apply_rejects_world_readable_key_file(self):
        key_file = Path(self.tmp.name) / "new.key"
        key_file.write_text(self.new_key, encoding="utf-8")
        key_file.chmod(0o644)
        code, _, err = self._run("--apply", "--new-key-file", str(key_file))
        self.assertEqual(code, 2)
        self.assertIn("0600", err)


class HistoryAuditTests(unittest.TestCase):
    def test_parser_extracts_commits_without_file_contents(self):
        fake = (
            "c382e95a9f5b7c8fd0b50cfaac3c5af871b2c7b2 2026-12-14T20:58:32+00:00\n"
            "secret_store/01b461b75722401c852b8e8743daba4c.secret\n"
            "secret_store/09d05064a1d34c42a4e5032f08aea7d8.secret\n"
            "\n"
            "0ff0548abcdef 2026-12-14T22:00:00+00:00\n"
            "secret_store/README.txt\n"
        )
        with mock.patch.object(secret_history_audit, "_git", return_value=fake):
            found = secret_history_audit.find_secret_commits()
        self.assertEqual([(sha, path) for sha, _, path in found], [
            ("c382e95a9f5b", "secret_store/01b461b75722401c852b8e8743daba4c.secret"),
            ("c382e95a9f5b", "secret_store/09d05064a1d34c42a4e5032f08aea7d8.secret"),
            ("0ff0548abcde", "secret_store/README.txt"),
        ])

    def test_clean_history_exit_code_is_zero(self):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(secret_history_audit, "_git", return_value=""), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(secret_history_audit.main([]), 0)
        self.assertIn("OK", out.getvalue())

    def test_findings_exit_code_is_one_and_no_contents(self):
        fake = "c382e95a9f5b 2026-12-14T20:58:32+00:00\nsecret_store/x.secret\n"
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(secret_history_audit, "_git", return_value=fake), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(secret_history_audit.main([]), 1)
        text = out.getvalue()
        self.assertIn("secret_store/x.secret", text)
        self.assertIn("SECRET_HISTORY_PURGE", text)


if __name__ == "__main__":
    unittest.main()
