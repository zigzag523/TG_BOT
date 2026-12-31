"""Dedicated, owner-only synthetic Mini App smoke boundary.

Unlike the ordinary /demo helper, this factory cannot create a live client.
The launcher uses new, isolated paths and never accepts a real Playerok key.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
from typing import Mapping

from core.connections import ClientValidationError, ConnectionManager
from core.permissions import AccessDenied
from database.shared_catalog import SQLiteSharedCatalog
from playerok.mock import MockPlayerokClient


MARKER = "TG_BOT_ISOLATED_MOCK_UI_v1"
ROOT_PREFIX = "tg-bot-ui-smoke-"


def validate_smoke_launch(env: Mapping[str, str], env_path: Path, *, home: Path | None = None) -> Path:
    """Check isolation before bootstrap, opening SQLite or creating any client."""
    root = Path(env.get("PA_ISOLATED_MOCK_UI_ROOT", ""))
    if env.get("PA_ISOLATED_MOCK_UI") != "1" or env.get("PA_MOCK_MODE") != "1":
        raise ValueError("Use tools/run_mock_ui.py for isolated mock UI.")
    home = (home or Path.home()).resolve()
    if (not root.is_absolute() or root.is_symlink() or root.resolve().parent != home
            or not root.name.startswith(ROOT_PREFIX) or not root.is_dir() or root.stat().st_mode & 0o077):
        raise ValueError("Invalid isolated test directory.")
    marker = root / ".tg-mock-ui"
    if (not marker.is_file() or marker.is_symlink() or marker.read_text(encoding="ascii").strip() != MARKER):
        raise ValueError("Missing isolated test marker.")
    expected = {"PA_ENV_FILE": root / "smoke.env", "PA_DB_PATH": root / "smoke.sqlite3",
                "PA_SECRET_STORE_PATH": root / "secrets", "PA_BACKUP_DIR": root / "backups"}
    for key, path in expected.items():
        if Path(env.get(key, "")) != path or path.exists() or path.is_symlink():
            raise ValueError("Isolated UI must start with fresh test paths.")
    if env_path != expected["PA_ENV_FILE"]:
        raise ValueError("Isolated UI cannot use a different environment file.")
    for key in ("TG_BOT_TOKEN", "OWNER_TELEGRAM_ID", "LICENSE_PEPPER",
                "PA_SECRET_ENCRYPTION_KEY", "PA_SECRET_ENCRYPTION_KEY_FILE",
                "PA_MINI_APP_URL", "PA_MINI_APP_TUNNEL_TOKEN_FILE"):
        if env.get(key):
            raise ValueError("Inherited production settings are not allowed in isolated UI.")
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
        return cid
