"""Dedicated, owner-only synthetic Mini App smoke boundary.

Unlike the ordinary /demo helper, this factory cannot create a live client.
The launcher uses isolated paths and never accepts a real Playerok key.
"""
from __future__ import annotations

import asyncio
import os
import re
import stat
from datetime import timedelta
from pathlib import Path
from typing import Mapping

from core.connections import ClientValidationError, ConnectionManager
from core.permissions import AccessDenied
from database.shared_catalog import SQLiteSharedCatalog
from playerok.mock import MockPlayerokClient
from playerok.mock_session import RESUME, SmokeSession, verify_session


MARKER = "TG_BOT_ISOLATED_MOCK_UI_v1"
ROOT_PREFIX = "tg-bot-ui-smoke-"


def read_private_test_file(path: Path, *, limit: int = 65536) -> str:
    """Read a bounded, private regular file without following a final symlink."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077 or info.st_size > limit):
                raise ValueError("Invalid private isolated test file.")
            data = stream.read(limit + 1)
            if len(data) > limit:
                raise ValueError("Invalid private isolated test file.")
            return data.decode("utf-8")
    except (OSError, UnicodeError):
        raise ValueError("Invalid private isolated test file.") from None


def validate_test_root(root: Path, *, home: Path | None = None) -> Path:
    home = (home or Path.home()).resolve()
    if (not root.is_absolute() or root.is_symlink() or root.resolve() != root
            or root.parent != home or not root.name.startswith(ROOT_PREFIX) or not root.is_dir()
            or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077):
        raise ValueError("Invalid isolated test directory.")
    if read_private_test_file(root / ".tg-mock-ui", limit=128).strip() != MARKER:
        raise ValueError("Missing isolated test marker.")
    return root


def reusable_test_settings(root: Path, *, home: Path | None = None) -> dict[str, str]:
    """Reuse only the previously entered test Telegram identity, never old DB or secrets."""
    from bootstrap_env import parse_env

    validate_test_root(root, home=home)
    values = parse_env(read_private_test_file(root / "smoke.env"))
    token, owner = values.get("TG_BOT_TOKEN", ""), values.get("OWNER_TELEGRAM_ID", "")
    if (not re.fullmatch(r"[0-9]{1,20}:[A-Za-z0-9_-]{20,128}", token)
            or not re.fullmatch(r"[1-9][0-9]{0,18}", owner)):
        raise ValueError("Invalid saved test Telegram settings.")
    return {"TG_BOT_TOKEN": token, "OWNER_TELEGRAM_ID": owner}


def validate_smoke_launch(env: Mapping[str, str], env_path: Path, *, home: Path | None = None) -> Path:
    """Check isolation before bootstrap, opening SQLite or creating any client."""
    root = Path(env.get("PA_ISOLATED_MOCK_UI_ROOT", ""))
    if env.get("PA_ISOLATED_MOCK_UI") != "1" or env.get("PA_MOCK_MODE") != "1":
        raise ValueError("Use tools/run_mock_ui.py for isolated mock UI.")
    validate_test_root(root, home=home)
    expected = {"PA_ENV_FILE": root / "smoke.env", "PA_DB_PATH": root / "smoke.sqlite3",
                "PA_SECRET_STORE_PATH": root / "secrets", "PA_BACKUP_DIR": root / "backups"}
    reuse = env.get("PA_ISOLATED_MOCK_UI_REUSE_SETTINGS")
    resume = env.get(RESUME)
    if reuse not in (None, "1") or resume not in (None, "1") or (resume and reuse):
        raise ValueError("Invalid isolated test settings flag.")
    for key, path in expected.items():
        if Path(env.get(key, "")) != path or path.is_symlink():
            raise ValueError("Isolated UI must start with fresh test paths.")
        if resume:
            continue
        if reuse == "1" and key == "PA_ENV_FILE":
            # The launcher may seed only two settings into this new private file.
            from bootstrap_env import parse_env
            settings = reusable_test_settings(root, home=home)
            if parse_env(read_private_test_file(path)) != settings:
                raise ValueError("Only test Telegram settings may be reused.")
        elif path.exists():
            raise ValueError("Isolated UI must start with fresh test paths.")
    if env_path != expected["PA_ENV_FILE"]:
        raise ValueError("Isolated UI cannot use a different environment file.")
    for key in ("TG_BOT_TOKEN", "OWNER_TELEGRAM_ID", "LICENSE_PEPPER",
                "PA_SECRET_ENCRYPTION_KEY", "PA_SECRET_ENCRYPTION_KEY_FILE",
                "PA_MINI_APP_URL", "PA_MINI_APP_TUNNEL_TOKEN_FILE"):
        if env.get(key):
            raise ValueError("Inherited production settings are not allowed in isolated UI.")
    if resume:
        allowed = set(expected) | {RESUME, "PA_ISOLATED_MOCK_UI", "PA_ISOLATED_MOCK_UI_ROOT",
                                   "PA_MOCK_MODE", "PA_MINI_APP_HOST", "PA_MINI_APP_PORT",
                                   "PA_MINI_APP_CLOUDFLARE", "PA_MINI_APP_NOTIFICATION_LINKS"}
        if (env.get("PA_MINI_APP_HOST") != "127.0.0.1"
                or any(k.startswith(("PA_", "PLAYEROK_", "PLK_")) and k not in allowed for k in env)):
            raise ValueError("Unexpected inherited session settings.")
        verify_session(root, consume=True)
    elif any(p.name not in {".tg-mock-ui", "smoke.env"} for p in root.iterdir()):
        raise ValueError("Unexpected fresh test files.")
    return root


class IsolatedMockClient(MockPlayerokClient):
    async def run_deal_events(self, on_deal, on_message=None):
        # No real websocket and no unsolicited synthetic Telegram notices.
        await asyncio.Event().wait()


class IsolatedMockFactory:
    def __init__(self, store, owner_user_id: int):
        self.store, self.owner_user_id = store, int(owner_user_id)
        self.marker = f"tg-ui-test-only:{self.owner_user_id}"

    async def create(self, credentials: str):
        if credentials != self.marker:
            raise ClientValidationError("Изолированный тест: реальные ключи Playerok запрещены.")
        return IsolatedMockClient(self.store, self.owner_user_id)


class IsolatedMockManager(ConnectionManager):
    def __init__(self, repo, secrets, mock, config, owner_user_id: int):
        self.test_factory = IsolatedMockFactory(mock.store, owner_user_id)
        self.test_owner = int(owner_user_id)
        self.mock = mock
        self._session = None
        super().__init__(repo, secrets, self.test_factory, config)

    def smoke_notice_allowed(self, telegram_id: int) -> bool:
        return telegram_id == self.config.owner_telegram_id

    def _require_owner(self, ctx):
        if (not ctx.is_owner or ctx.user_id != self.test_owner or ctx.telegram_id != self.config.owner_telegram_id
                or ctx.team_role is not None or ctx.scope.user_id != self.test_owner):
            raise AccessDenied("mock_ui_owner_only", "Изолированный тест доступен только владельцу.")

    def _own(self, ctx, connection_id):
        self._require_owner(ctx)
        return super()._own(ctx, connection_id)

    async def add_connection_async(self, ctx, credentials):
        raise ClientValidationError("Изолированный тест: подключения Playerok недоступны.")

    async def _add_connection_record(self, ctx, credentials):
        self._require_owner(ctx)
        if credentials != self.test_factory.marker:
            raise ClientValidationError("Изолированный тест: реальные ключи Playerok запрещены.")
        return await super()._add_connection_record(ctx, credentials)

    async def verify_and_save(self, ctx, credentials, target):
        # Public connect/reauth is intentionally unavailable, even with a
        # guessed synthetic marker. Only bootstrap can seed the mock store.
        raise ClientValidationError("Изолированный тест: подключения Playerok недоступны.")

    async def seed(self, ctx):
        self._require_owner(ctx)
        if os.environ.get(RESUME) == "1":
            shop, = ctx.scope.list_connections(include_disabled=True)
            if (shop.id != ctx.scope.connection_id or shop.status != "active"
                    or shop.playerok_account_id != f"mock-account-{ctx.user_id}"):
                raise ValueError("Invalid synthetic shop.")
            self._track_session(shop)
            await self.connect(ctx, shop.id)
            return shop.id
        if ctx.scope.list_connections(include_disabled=True):
            raise ValueError("Isolated UI must start with an empty connection registry.")
        self.mock.seed_demo(ctx)
        if self.config.mock_mode is True:
            SQLiteSharedCatalog(self.repo.db).seed_isolated_demo()
        cid = await super().verify_and_save(ctx, self.test_factory.marker, None)
        scope = ctx.for_connection(cid).scope
        if not scope.set_active_connection(cid):
            raise RuntimeError("Could not select synthetic account.")
        now = self.repo.clock()
        for i in range(6):
            for num, days in ((1, 95), (2, 80-i)):
                paid = now - timedelta(days=days)
                scope.record_deal(f"smoke-local-{i}-{num}", "CONFIRMED", "Synthetic Starter Pack",
                                  100+i, item_id="item-001", paid_at=paid, success_at=paid,
                                  buyer_id=f"smoke-buyer-{i}", amount_basis="net", historical=True)
        self._track_session(scope.get_connection(cid))
        return cid

    def _track_session(self, shop):
        if os.environ.get("PA_ISOLATED_MOCK_UI") == "1":
            root = Path(os.environ["PA_ISOLATED_MOCK_UI_ROOT"])
            if (self.config.mock_mode is not True or Path(self.repo.db.path) != root / "smoke.sqlite3"
                    or self.config.secret_store_path != root / "secrets"
                    or self.secrets.get(shop.credentials_ref, self.test_owner) != self.test_factory.marker):
                raise ValueError("Invalid isolated session.")
            self._session = SmokeSession(root, self.config.owner_telegram_id, shop.credentials_ref)
        elif RESUME in os.environ:
            raise ValueError("Resume requires isolated launch.")

    async def shutdown(self):
        await super().shutdown()
        if self._session is not None:
            await asyncio.to_thread(self._session.finish)
            self._session = None
