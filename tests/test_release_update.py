"""Disposable systemd/update.sh integration. No service manager or package network."""
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import venv
import zipfile


@unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("unzip"), "Linux deploy script")
class ReleaseUpdate(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = root = Path(temp.name)
        self.shared = shared = root / "shared"
        (shared / "secret_store").mkdir(parents=True)
        (shared / "secret_store/item").write_text("fixture")
        (shared / ".env").write_text("# fixture\n")
        self.bin = root / "bin"
        self.bin.mkdir()
        source = (Path(__file__).parents[1] / "deploy/update.sh").read_text()
        self.assertIn("ROOT=/opt/playerok-assistant\n", source)
        source = source.replace("ROOT=/opt/playerok-assistant", 'ROOT="$FIXTURE"')
        self.assertNotIn("/opt/", source)
        # Pin all service calls to a local executable even if PATH changes.
        (root / "update.sh").write_text(source.replace("systemctl ", '"$FIXTURE/bin/systemctl" '))
        self.stub("sleep", ":")
        self.stub("runuser", 'shift 3; exec "$@"')
        self.stub("systemctl", """
cd "$FIXTURE"
echo "$1" >> calls
case "$1" in
  stop)
    if [[ -f active ]]; then
      echo stopped > shared/last-write
      unlink active
    fi ;;
  start)
    cd current
    "$FIXTURE/venv/bin/python" main.py
    touch "$FIXTURE/active" ;;
  is-active) test -f active ;;
  *) exit 9 ;;
esac
""")
        with zipfile.ZipFile(root / "playerokapi-0.6.1-py3-none-any.whl", "w") as wheel:
            dist = "playerokapi-0.6.1.dist-info/"
            wheel.writestr(dist + "METADATA", "Metadata-Version: 2.1\nName: PlayerokAPI\nVersion: 0.6.1\n")
            wheel.writestr(dist + "WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
            wheel.writestr(dist + "RECORD", "")
            wheel.writestr("PlayerokAPI.py", 'VERSION = "0.6.1"')
        with zipfile.ZipFile(root / "release.zip", "w") as archive:
            archive.writestr("requirements.txt", "PlayerokAPI==0.6.1\n")
            archive.writestr("bootstrap_env.py", "def parse_env(text): return {}\ndef load_env_file(path): pass")
            archive.writestr("config.py", """
import os
class Config:
    @classmethod
    def from_env(cls):
        cls.db_path = os.environ["PA_DB_PATH"]
        return cls
""")
            archive.writestr("database/engine.py", """
import os, sqlite3
from pathlib import Path
from PlayerokAPI import VERSION
class Database:
    def __init__(self, path):
        self.path = path
    def migrate(self):
        assert VERSION == "0.6.1"
        with sqlite3.connect(self.path) as db:
            db.execute("create table migrated(id)")
        Path("secret_store/item").write_text("changed")
        Path(".env").write_text("# changed")
        Path(os.environ["FIXTURE"], "migration").write_text(VERSION)
        if os.environ["FAIL"] == "migration":
            raise RuntimeError("forced migration failure")
""")
            archive.writestr("main.py", """
import os
from pathlib import Path
from PlayerokAPI import VERSION
assert VERSION == "0.6.1"
Path(os.environ["FIXTURE"], "started-new").touch()
""")
            archive.writestr("tools/healthcheck.py", """
import os
from pathlib import Path
assert Path(os.environ["PA_DB_PATH"]).samefile("assistant.db")
raise SystemExit(int(os.environ["FAIL"] == "health"))
""")

    def stub(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/bash\nset -eu\n" + body)
        path.chmod(0o755)

    def previous(self):
        root = self.root
        (root / "old").mkdir()
        (root / "current").symlink_to("old")
        (root / "active").touch()
        with sqlite3.connect(self.shared / "assistant.db") as db:
            db.execute("create table sales(id)")
            db.execute("insert into sales values (42)")
        env = root / "venv"
        venv.EnvBuilder().create(env)
        site = next(env.glob("lib/python*/site-packages"))
        (site / "PlayerokAPI.py").write_text('VERSION = "0.3.0"')
        probe = env / "bin/probe"
        probe.write_text(f"#!{env}/bin/python\nfrom PlayerokAPI import VERSION\nprint(VERSION)")
        probe.chmod(0o755)
        (root / "old/main.py").write_text("""
from pathlib import Path
import sqlite3
from PlayerokAPI import VERSION
assert VERSION == "0.3.0"
with sqlite3.connect("../shared/assistant.db") as db:
    assert db.execute("select * from sales").fetchall() == [(42,)]
    assert not db.execute("select name from sqlite_master where name='migrated'").fetchall()
assert Path("../shared/secret_store/item").read_text() == "fixture"
assert Path("../shared/last-write").is_file()
Path("../restored").write_text(VERSION)
""")

    def update(self, failure):
        root = self.root
        result = subprocess.run(["bash", "update.sh", "release.zip"], cwd=root, timeout=90,
                                capture_output=True, text=True, env={
            "PATH": str(self.bin) + os.pathsep + os.environ["PATH"], "HOME": str(root),
            "PIP_NO_INDEX": "1", "PIP_FIND_LINKS": str(root), "PIP_CONFIG_FILE": os.devnull,
            "FIXTURE": str(root), "FAIL": failure,
        })
        self.assertEqual(result.returncode == 0, not failure, result.stderr)
        return (root / "calls").read_text().splitlines() if (root / "calls").exists() else []

    def check_rollback(self, failure):
        self.previous()
        calls = self.update(failure)
        root = self.root
        self.assertEqual(calls[-2:], ["start", "is-active"])
        self.assertEqual((root / "current").readlink(), Path("old"))
        self.assertEqual((root / "restored").read_text(), "0.3.0")
        self.assertEqual(subprocess.check_output([root / "venv/bin/probe"], text=True).strip(), "0.3.0")
        self.assertEqual((self.shared / ".env").read_text(), "# fixture\n")
        if failure != "backup":
            self.assertEqual((root / "migration").read_text(), "0.6.1")
            self.assertEqual((root / "started-new").exists(), failure == "health")
            self.assertTrue(next(root.glob("backups/*/failed-shared/assistant.db")).is_file())

    def test_failed_health_after_new_service_start(self):
        self.check_rollback("health")

    def test_partial_migration(self):
        self.check_rollback("migration")

    def test_install_error_leaves_live_service_untouched(self):
        self.previous()
        (self.root / "playerokapi-0.6.1-py3-none-any.whl").unlink()
        self.assertEqual(self.update("install"), [])
        self.assertTrue((self.root / "active").exists())
        self.assertEqual((self.root / "current").readlink(), Path("old"))
        self.assertEqual(subprocess.check_output([self.root / "venv/bin/probe"], text=True).strip(), "0.3.0")

    def test_local_database_is_not_silently_replaced(self):
        self.previous()
        local = self.root / "current/assistant.db"
        local.write_text("local")
        self.assertEqual(self.update("local"), [])
        self.assertEqual(local.read_text(), "local")
        self.assertTrue((self.root / "active").exists())

    def test_failed_backup(self):
        self.stub("cp", "exit 1")
        self.check_rollback("backup")
        self.assertFalse((self.root / "migration").exists())

    def test_first_install_failure(self):
        self.assertEqual(self.update("migration"), ["stop"])
        self.assertTrue((self.root / "migration").exists())
        for name in ("current", "venv", "shared/assistant.db", "active"):
            self.assertFalse(os.path.lexists(self.root / name))

    def test_success(self):
        self.previous()
        self.assertEqual(self.update(""), ["stop", "start", "is-active"])
        self.assertTrue((self.root / "started-new").exists())
        self.assertTrue((self.root / "venv").is_symlink())
        subprocess.run([self.root / "venv/bin/pip", "--version"], check=True, capture_output=True)
