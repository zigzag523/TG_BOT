import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from config import Config
from core.permissions import PermissionService
from core.subscriptions import LicenseService
from core.users import UserService
from database.engine import Database
from database.models import Plan
from database.repository import Repository

OWNER, A, B = 1, 1001, 1002


class Base(unittest.TestCase):
    config_overrides: dict = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(shutil.rmtree, self.tmp.name, True)     # фоновый поток может ещё писать в базу: ошибки очистки не важны
        self.now = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
        self.db = Database(Path(self.tmp.name) / "t.db")
        self.db.migrate()
        self.config = Config(db_path=self.db.path, owner_telegram_id=OWNER, license_pepper="p" * 32,
                             **self.config_overrides)
        self.repo = Repository(self.db, clock=lambda: self.now)
        self.perms = PermissionService(self.repo, self.config)
        self.users = UserService(self.repo, self.perms, self.config)
        self.lic = LicenseService(self.repo, self.perms, self.config)
        for tid in (OWNER, A, B):
            self.users.register(tid)

    def give(self, telegram_id, plan, days=30):
        code = self.lic.generate(OWNER, plan, days)[0]
        return self.lic.activate(telegram_id, code)

    def scope(self, telegram_id):
        uid = self.repo.find_user_by_telegram_id(telegram_id).id
        return self.repo.scope(uid, self.repo.active_connection_id(uid))

    def delivery_manager(self, repo=None):
        from core.connections import ConnectionManager
        # The delivery path can only inspect this cache. There is no factory or secret reader.
        return ConnectionManager(repo or self.repo, None, None, self.config)

    @staticmethod
    def cache_delivery_client(manager, ctx, client):
        connection = ctx.scope.get_connection(ctx.scope.connection_id)
        client.verified_account_id = lambda: connection.playerok_account_id
        manager._install_verified_client(ctx, connection.id, connection.credentials_ref,
                                         connection.playerok_account_id, client)

    def connect_test_account(self, telegram_id, account_id: str = "test-account") -> int:
        """Создаёт активное подключение, как в реальном контексте scheduler/listener."""
        scope = self.perms.authorize_basic(telegram_id).scope
        connection = scope.add_connection(f"test-secret-ref-{telegram_id}", 3)
        if not scope.set_connection_status(connection.id, "active", account_id):
            raise AssertionError("Не удалось создать тестовое подключение Playerok")
        return connection.id

    def accept_team_invite(self, member_telegram_id: int, owner_user_id: int | None = None) -> dict:
        """Подтверждает ожидающее приглашение от имени приглашённого Telegram ID."""
        invites = self.repo.pending_team_invites(int(member_telegram_id))
        if owner_user_id is not None:
            invites = [row for row in invites if int(row["owner_user_id"]) == int(owner_user_id)]
        if not invites:
            raise AssertionError("Ожидающее приглашение не найдено")
        return self.repo.respond_team_invite(int(member_telegram_id), str(invites[0]["invite_token"]), True)
