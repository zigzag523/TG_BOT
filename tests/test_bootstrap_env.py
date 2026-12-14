import os
import stat
import tempfile
import unittest
from pathlib import Path

from cryptography.fernet import Fernet

from bootstrap_env import ensure_env, load_env_file, parse_env

TOKEN = "123456789:" + "A" * 30


def scripted(*values):
    it = iter(values)
    return lambda prompt: next(it)


class TestBootstrap(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / ".env"

    def run_env(self, **kw):
        kw.setdefault("environ", {})
        kw.setdefault("ask", scripted("777"))
        kw.setdefault("ask_secret", scripted(TOKEN))
        return ensure_env(self.path, **kw)

    def test_fresh_creates_all_with_private_permissions(self):
        added = self.run_env()
        self.assertEqual(set(added), {"TG_BOT_TOKEN", "OWNER_TELEGRAM_ID", "LICENSE_PEPPER", "PA_SECRET_ENCRYPTION_KEY"})
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        v = parse_env(self.path.read_text(encoding="utf-8"))
        self.assertEqual((v["TG_BOT_TOKEN"], v["OWNER_TELEGRAM_ID"]), (TOKEN, "777"))
        self.assertGreaterEqual(len(v["LICENSE_PEPPER"]), 16)
        Fernet(v["PA_SECRET_ENCRYPTION_KEY"].encode())              # ключ действительно рабочий

    def test_returns_names_only_never_values(self):
        added = self.run_env()
        text = self.path.read_text(encoding="utf-8")
        for name in added:
            self.assertNotIn(name + "=", "".join(added))
        self.assertTrue(all(TOKEN not in a for a in added))
        self.assertIn(TOKEN, text)

    def test_existing_values_never_overwritten_and_other_lines_kept(self):
        self.path.write_text("# моя заметка\nPA_DB_PATH=my.db\nLICENSE_PEPPER=KEEP-THIS-PEPPER-0123456789\n", encoding="utf-8")
        added = self.run_env()
        self.assertNotIn("LICENSE_PEPPER", added)
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("# моя заметка", text)
        self.assertIn("PA_DB_PATH=my.db", text)
        self.assertEqual(parse_env(text)["LICENSE_PEPPER"], "KEEP-THIS-PEPPER-0123456789")

    def test_idempotent(self):
        self.run_env()
        before = self.path.read_text(encoding="utf-8")
        self.assertEqual(self.run_env(ask=scripted(), ask_secret=scripted()), [])
        self.assertEqual(self.path.read_text(encoding="utf-8"), before)

    def test_environment_counts_as_present(self):
        env = {"TG_BOT_TOKEN": TOKEN, "OWNER_TELEGRAM_ID": "5", "LICENSE_PEPPER": "p" * 20,
               "PA_SECRET_ENCRYPTION_KEY": Fernet.generate_key().decode()}
        self.assertEqual(self.run_env(environ=env, ask=scripted(), ask_secret=scripted()), [])
        self.assertFalse(self.path.exists())

    def test_invalid_input_is_reasked_then_fails(self):
        self.assertEqual(parse_env(self.path.read_text(encoding="utf-8")) if self.run_env(ask=scripted("abc", "-5", "42"),
                         ask_secret=scripted("bad", TOKEN)) else {}, parse_env(self.path.read_text(encoding="utf-8")))
        self.assertEqual(parse_env(self.path.read_text(encoding="utf-8"))["OWNER_TELEGRAM_ID"], "42")
        self.path.unlink()
        with self.assertRaises(ValueError):
            self.run_env(ask_secret=scripted("", "x", "y"))
        self.assertFalse(self.path.exists())                         # при ошибке ничего не записано

    def test_non_interactive_generates_only_keys(self):
        added = self.run_env(interactive=False, ask=scripted(), ask_secret=scripted())
        self.assertEqual(set(added), {"LICENSE_PEPPER", "PA_SECRET_ENCRYPTION_KEY"})

    def test_load_env_file_does_not_override_environment(self):
        self.path.write_text("A=from_file\nB=from_file\n", encoding="utf-8")
        env = {"A": "from_env"}
        load_env_file(self.path, env)
        self.assertEqual(env, {"A": "from_env", "B": "from_file"})
        load_env_file(Path(self.tmp.name) / "missing.env", env)       # отсутствие файла — не ошибка


if __name__ == "__main__":
    unittest.main()
