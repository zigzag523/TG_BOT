from __future__ import annotations

from config import Config
from database.models import User
from database.repository import Repository

from .permissions import AccessDenied, PermissionService


class UserService:
    def __init__(self, repo: Repository, perms: PermissionService, config: Config):
        self.repo, self.perms, self.config = repo, perms, config

    def register(self, telegram_id: int) -> User:
        """Идемпотентно: повторный вызов возвращает того же пользователя."""
        return self.repo.get_or_create_user(telegram_id)

    def set_blocked(self, actor_telegram_id: int, target_user_id: int, blocked: bool) -> User:
        owner = self.perms.require_owner(actor_telegram_id)
        target = self.repo.get_user(target_user_id)
        if target is None:
            raise AccessDenied("no_such_user", "Пользователь не найден.")
        if target.telegram_id == self.config.owner_telegram_id:
            raise AccessDenied("cannot_block_owner", "Владельца заблокировать нельзя.")
        self.repo.set_user_status(target.id, "blocked" if blocked else "active")
        self.repo.log(owner.id, "user_block" if blocked else "user_unblock", "ok", f"user_id={target.id}")
        return self.repo.get_user(target.id)  # type: ignore[return-value]
