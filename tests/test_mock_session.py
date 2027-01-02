"""Exercise the launcher boundary and real mock components in separate offline processes."""
import asyncio
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from bootstrap_env import ensure_env, load_env_file
from config import Config
from core.backup import make_backup
from core.permissions import PermissionService
from core.secret_store import create_secret_store
from core.users import UserService
from database.engine import Database
from database.repository import Repository
from modules.procurement_sandbox.contracts import MockSupplier
from playerok.listener import ListenerManager
from playerok.mock import MockPlayerokService
from playerok.mock_auto import AutoDemo, make_rule
from playerok.mock_ui import IsolatedMockManager, validate_smoke_launch
from tools.run_mock_ui import prepare_env

EVENT = "8513d6a3-ece2-4724-9bcb-d7f540c7a8b3"


async def run_phase(phase):
    path = Path(os.environ["PA_ENV_FILE"])
    validate_smoke_launch(os.environ, path)
    ensure_env(path, ask=lambda _: "1", ask_secret=lambda _: "1234:" + "T" * 24)
    load_env_file(path)
    config = Config.from_env()
    db = Database(config.db_path)
    db.migrate()
    repo = Repository(db)
    perms = PermissionService(repo, config)
    owner = UserService(repo, perms, config).register(1)
    mock = MockPlayerokService(db, True, repo.now_iso)
    manager = IsolatedMockManager(repo, create_secret_store(config), mock, config, owner.id)
    cid = await manager.seed(perms.authorize_basic(1))
    demo = AutoDemo(perms, manager)
    listener = ListenerManager(repo, manager, perms, procurement_sandbox=demo)
    ctx, client = await demo.session(1, cid)

    async def paid():
        return (await demo.paid(listener, ctx, client, "item-001", EVENT))["status"]

    if phase == "start":
        make_backup(db, config.backup_dir)
        await demo.setup(ctx, client)
        rule = make_rule(dict(item_id="item-001", product="demo-60", routes=[["Demo-B", "b60"]],
                              max_minor=120, daily_minor=500, daily_count=2), demo.offers())
        await demo.configure(ctx, client, "item-001", rule, consent=True)
        assert await paid() == "UNKNOWN"
        assert len(demo._accounts["Demo-B"].orders) == 1
    else:
        with patch.object(MockSupplier, "submit", side_effect=AssertionError("duplicate purchase")) as submit:
            order, = await demo.history(ctx, client)
            assert order["result"] == ("UNKNOWN" if phase == "resume" else "SUCCESS")
            assert await paid() == "duplicate"
            if phase == "resume":
                balance = await demo.balance(ctx, client)
                assert (balance.available, balance.held, balance.spent) == (900, 100, 0)
                assert await demo.reconcile(ctx, client, "auto-demo-" + EVENT) == "delivered"
            assert await demo.reconcile(ctx, client, "auto-demo-" + EVENT) == "ignored"
            assert await paid() == "duplicate"
            submit.assert_not_called()
            balance = await demo.balance(ctx, client)
            assert (balance.available, balance.held, balance.spent) == (900, 0, 100)
            assert sum(m["text"].startswith("Демо •") for m in mock.store.list_messages(owner.id)) == 1
    await manager.shutdown()


class SessionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.root = self.home / "tg-bot-ui-smoke-session"
        self.root.mkdir(mode=0o700)

    def launch(self, phase):
        env = prepare_env(self.root, dict(os.environ, HOME=str(self.home), PA_DB_PATH="prod",
                                         PA_SECRET_ENCRYPTION_KEY_FILE="prod", TG_BOT_TOKEN="prod"),
                          8091, home=self.home, resume=phase != "start")
        self.assertFalse({"TG_BOT_TOKEN", "PA_SECRET_ENCRYPTION_KEY_FILE"} & env.keys())
        subprocess.run([sys.executable, "-m", __name__, phase], env=env, check=True, timeout=40)

    def test_unknown_and_delivery_across_processes(self):
        for phase in ("start", "resume", "again"):
            self.launch(phase)

    def test_untrusted_session_never_reaches_bootstrap(self):
        def reject():
            with self.assertRaises((ValueError, OSError)):
                prepare_env(self.root, {}, 8091, home=self.home, resume=True)

        reject()
        self.launch("start")
        env = prepare_env(self.root, {}, 8091, home=self.home, resume=True)
        path = self.root / "smoke.env"
        for change in ({"PA_DB_PATH": "prod"}, {"PA_SECRET_STORE_PATH": "prod"},
                       {"PA_ISOLATED_MOCK_UI_REUSE_SETTINGS": "1"}, {"PA_SECRET_ENCRYPTION_KEY_FILE": "prod"}):
            with self.assertRaises(ValueError):
                validate_smoke_launch({**env, **change}, path, home=self.home)
        receipt = next(self.home.glob(".*.resume-v1"))
        saved = receipt.read_bytes()
        receipt.write_bytes(b"0" * 64 + saved[64:])
        reject()
        receipt.write_bytes(saved)
        for name in ("smoke.sqlite3-wal", "smoke.sqlite3-shm", "smoke.sqlite3-journal", "backups/alias"):
            alias = self.root / name
            alias.symlink_to(self.home)
            reject()
            alias.unlink()
        prepare_env(self.root, {}, 8091, home=self.home, resume=True)
        with self.assertRaises(ValueError):
            prepare_env(self.root, {}, 8091, home=self.home, resume=True, reuse=self.root)
        db = self.root / "smoke.sqlite3"
        db.rename(self.home / "original")
        db.write_bytes(b"foreign")
        db.chmod(0o600)
        with patch("playerok.mock_session._digest", side_effect=AssertionError("read foreign file")):
            reject()
            with self.assertRaises(ValueError):
                validate_smoke_launch(env, path, home=self.home)

    def test_private_files_and_tampering(self):
        for name in ("smoke.env", "secrets", "smoke.sqlite3"):
            with self.subTest(name=name):
                self.root = self.home / ("tg-bot-ui-smoke-" + name)
                self.root.mkdir(mode=0o700)
                self.launch("start")
                target = self.root / name
                if name == "secrets":
                    target = next(target.iterdir())
                target.chmod(0o644)
                with self.assertRaises(ValueError):
                    prepare_env(self.root, {}, 8091, home=self.home, resume=True)
                target.chmod(0o600)
                target.write_bytes(b"foreign")
                with self.assertRaises(ValueError):
                    prepare_env(self.root, {}, 8091, home=self.home, resume=True)

    def test_second_child_cannot_replay_receipt(self):
        self.launch("start")
        env = prepare_env(self.root, {}, 8091, home=self.home, resume=True)
        path = self.root / "smoke.env"
        validate_smoke_launch(env, path, home=self.home)
        with self.assertRaises(ValueError):
            validate_smoke_launch(env, path, home=self.home)


if __name__ == "__main__":
    with patch.object(socket.socket, "connect", side_effect=AssertionError("network")):
        asyncio.run(run_phase(sys.argv[1]))
