"""Лицензии и подписки. Коды хранятся только в виде HMAC-хеша."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import timedelta

from config import Config
from database.models import License, Plan, Subscription
from database.repository import (parse_iso, LicenseAlreadyUsed, LicenseNotFound, LicenseRevoked, Repository,
                                 UserBlockedError, parse_iso)

from .permissions import PermissionService, UserContext

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # без похожих символов I, O, 0, 1
CODE_LEN = 16                                   # 16 * 5 бит = 80 бит случайности
MAX_BATCH = 100


class ActivationLocked(Exception):
    """Слишком много неудачных попыток активации."""


def normalize_code(code: str) -> str:
    body = re.sub(r"[^A-Za-z0-9]", "", str(code or "")).upper()
    return body[2:] if len(body) == CODE_LEN + 2 and body.startswith("PA") else body


def hash_code(pepper: str, code: str) -> str:
    return hmac.new(pepper.encode("utf-8"), normalize_code(code).encode("utf-8"), hashlib.sha256).hexdigest()


def generate_code() -> str:
    body = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))
    return "PA-" + "-".join(body[i:i + 4] for i in range(0, CODE_LEN, 4))


class LicenseService:
    def __init__(self, repo: Repository, perms: PermissionService, config: Config):
        self.repo, self.perms, self.config = repo, perms, config

    def generate(self, actor_telegram_id: int, plan: Plan, duration_days: int = 30, count: int = 1) -> list[str]:
        """Только владелец. Открытые коды возвращаются один раз и нигде не сохраняются."""
        owner = self.perms.require_owner(actor_telegram_id)
        if not 1 <= count <= MAX_BATCH or not 1 <= duration_days <= 3660:
            raise ValueError("Недопустимое количество кодов или срок.")
        codes = []
        for _ in range(count):
            code = generate_code()
            self.repo.create_license(hash_code(self.config.license_pepper, code), code[-4:], plan, duration_days)
            codes.append(code)
        self.repo.log(owner.id, "license_generate", "ok", f"{plan.value} x{count}, {duration_days} дн.")
        return codes

    def activate(self, telegram_id: int, code: str) -> Subscription:
        return self.activate_with_bonus(telegram_id, code)[0]

    def activate_with_bonus(self, telegram_id: int, code: str) -> tuple[Subscription, int]:
        """Активирует код; возвращает подписку и число бонусных дней (бонус — только к первой покупке PRO/ULTRA)."""
        user = self.repo.get_or_create_user(telegram_id)
        if user.status != "active":
            raise UserBlockedError("Пользователь заблокирован.")
        since = self.repo.clock() - timedelta(seconds=self.config.activation_window_seconds)
        if self.repo.count_recent(user.id, "license_activate", "fail", since) >= self.config.activation_max_failures:
            raise ActivationLocked("Слишком много неудачных попыток. Повторите позже.")
        try:
            lic, sub = self.repo.activate_license(
                hash_code(self.config.license_pepper, code), user.id,
                {"PRO": self.config.first_purchase_bonus_pro_days, "ULTRA": self.config.first_purchase_bonus_ultra_days})
        except (LicenseNotFound, LicenseAlreadyUsed, LicenseRevoked) as error:
            self.repo.log(user.id, "license_activate", "fail", type(error).__name__)
            raise
        bonus = max(0, round((parse_iso(sub.expires_at) - parse_iso(sub.starts_at)).total_seconds() / 86400) - lic.duration_days)
        self.repo.log(user.id, "license_activate", "ok", f"{lic.plan.value} до {sub.expires_at}" + (f"; бонус {bonus} дн." if bonus else ""))
        return sub, bonus

    def revoke(self, actor_telegram_id: int, license_id: int) -> License | None:
        owner = self.perms.require_owner(actor_telegram_id)
        lic = self.repo.revoke_license(license_id)
        self.repo.log(owner.id, "license_revoke", "ok" if lic else "fail", f"license_id={license_id}")
        return lic

    def status_for(self, ctx: UserContext) -> dict:
        sub = ctx.scope.current_subscription()
        if ctx.is_owner:
            return {"plan": "OWNER", "expires_at": None, "days_left": None}
        if sub is None:
            return {"plan": None, "expires_at": None, "days_left": 0}
        left = parse_iso(sub.expires_at) - self.repo.clock()
        return {"plan": sub.plan.value, "expires_at": sub.expires_at, "days_left": max(0, left.days)}
