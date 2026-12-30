"""Системные операции `Repository`: пользователи, лицензии, подписки, журнал, ретраи подключений.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

from datetime import datetime
from datetime import timedelta
import json
import sqlite3

from ..models import DEFAULT_FEATURES_BY_PLAN
from ..models import License
from ..models import Plan
from ..models import Subscription
from ..models import User

from .support import (
    LicenseAlreadyUsed,
    LicenseNotFound,
    LicenseRevoked,
    UserBlockedError,
    _license,
    _sub,
    _user,
    iso,
    parse_iso,
    redact,
)

class RepositoryUsersMixin:
    """Пользователи, лицензии, подписки, журнал, ретраи подключений."""

    def get_or_create_user(self, telegram_id: int) -> User:
        with self.db.tx() as c:
            c.execute("INSERT OR IGNORE INTO users(telegram_id, created_at) VALUES (?, ?)",
                      (int(telegram_id), self.now_iso()))
            return _user(c.execute("SELECT * FROM users WHERE telegram_id = ?", (int(telegram_id),)).fetchone())

    def trial_eligible(self, user_id: int) -> bool:
        """Пробный период возможен: пользователь активен и подписок у него не было вообще."""
        with self.db.tx(write=False) as c:
            u = c.execute("SELECT status FROM users WHERE id = ?", (user_id,)).fetchone()
            return (u is not None and u["status"] == "active"
                    and c.execute("SELECT 1 FROM subscriptions WHERE user_id = ? LIMIT 1", (user_id,)).fetchone() is None)

    def claim_trial(self, user_id: int, account_id: str, days: int) -> Subscription | None:
        """Пробный START: один раз на Playerok-профиль и только пользователю без подписок (атомарно)."""
        account_id = str(account_id or "").strip()
        if days <= 0 or not account_id:
            return None
        with self.db.tx() as c:
            u = c.execute("SELECT status FROM users WHERE id = ?", (user_id,)).fetchone()
            if u is None or u["status"] != "active":
                return None
            if c.execute("SELECT 1 FROM subscriptions WHERE user_id = ? LIMIT 1", (user_id,)).fetchone():
                return None
            c.execute("INSERT OR IGNORE INTO playerok_account_perks(account_id) VALUES (?)", (account_id,))
            if c.execute("UPDATE playerok_account_perks SET trial_user_id = ?, trial_at = ? "
                         "WHERE account_id = ? AND trial_user_id IS NULL",
                         (user_id, self.now_iso(), account_id)).rowcount != 1:
                return None                                    # этот профиль Playerok уже получал пробный период
            sub_id = self._add_subscription(c, user_id, Plan.START, int(days), None)
            c.execute("INSERT INTO operation_logs(user_id, operation, result, details, created_at) VALUES (?,?,?,?,?)",
                      (user_id, "trial_grant", "ok", f"START {int(days)} дн.", self.now_iso()))
            return _sub(c.execute("SELECT * FROM subscriptions WHERE id = ?", (sub_id,)).fetchone())

    def find_user_by_telegram_id(self, telegram_id: int) -> User | None:
        with self.db.tx(write=False) as c:
            r = c.execute("SELECT * FROM users WHERE telegram_id = ?", (int(telegram_id),)).fetchone()
            return _user(r) if r else None

    def find_team_member_by_telegram_id(self, telegram_id: int) -> dict | None:
        """Resolve an accepted staff identity to its owner; no client-supplied owner ID.

        Pending/declined invitations never grant access, and legacy rows migrated by
        migration 048 start as pending until the invited account explicitly accepts.
        """
        with self.db.tx(write=False) as c:
            row = c.execute(
                "SELECT tm.owner_user_id,tm.role,u.status AS owner_status "
                "FROM team_members tm JOIN users u ON u.id=tm.owner_user_id "
                "WHERE tm.member_telegram_id=? AND tm.consent_status='accepted'",
                (int(telegram_id),),
            ).fetchone()
            return dict(row) if row else None

    def pending_team_invites(self, telegram_id: int) -> list[dict]:
        """Pending invitations addressed to this Telegram account, with one-time tokens."""
        with self.db.tx(write=False) as c:
            rows = c.execute(
                "SELECT tm.id,tm.owner_user_id,tm.member_telegram_id,tm.role,tm.consent_status,"
                "tm.invite_token,tm.invite_version,"
                "tm.created_at,u.telegram_id AS owner_telegram_id,u.status AS owner_status "
                "FROM team_members tm JOIN users u ON u.id=tm.owner_user_id "
                "WHERE tm.member_telegram_id=? AND tm.consent_status='pending' "
                "ORDER BY tm.created_at DESC,tm.id DESC",
                (int(telegram_id),),
            ).fetchall()
            return [dict(row) for row in rows]

    def respond_team_invite(self, telegram_id: int, invite_token: str, accept: bool) -> dict | None:
        """Accept or decline an invitation only from the invited Telegram account.

        ``invite_token`` is an immutable one-time capability for one invitation attempt.
        Re-inviting rotates the token (and version), and the UPDATE is additionally bound
        to the current owner and role read from the same pending row, so an old button
        cannot accept a changed owner/role even under a race.
        """
        token = str(invite_token or "").strip()
        if len(token) != 32 or any(ch not in "0123456789abcdef" for ch in token):
            return None
        now = self.now_iso()
        with self.db.tx() as c:
            row = c.execute(
                "SELECT id,owner_user_id,member_telegram_id,role,consent_status,invite_version "
                "FROM team_members WHERE invite_token=? AND member_telegram_id=? AND consent_status='pending'",
                (token, int(telegram_id)),
            ).fetchone()
            if row is None:
                return None
            if accept:
                personal = c.execute("SELECT id FROM users WHERE telegram_id=?", (int(telegram_id),)).fetchone()
                if personal is not None and self._user_has_personal_account(c, int(personal["id"])):
                    raise ValueError("У этого Telegram ID уже есть собственный аккаунт продавца.")
            status = "accepted" if accept else "declined"
            changed = c.execute(
                "UPDATE team_members SET consent_status=?, accepted_at=?, updated_at=?, invite_token=NULL "
                "WHERE id=? AND member_telegram_id=? AND invite_token=? AND consent_status='pending' "
                "AND owner_user_id=? AND role=?",
                (status, now if accept else None, now, int(row["id"]), int(telegram_id), token,
                 int(row["owner_user_id"]), str(row["role"])),
            ).rowcount
            if changed != 1:
                return None
            updated = c.execute(
                "SELECT id,owner_user_id,member_telegram_id,role,consent_status,invite_version,"
                "accepted_at,updated_at FROM team_members WHERE id=?",
                (int(row["id"]),),
            ).fetchone()
            return dict(updated) if updated else None

    def user_has_personal_account(self, user_id: int) -> bool:
        with self.db.tx(write=False) as c:
            return self._user_has_personal_account(c, int(user_id))

    @staticmethod
    def _user_has_personal_account(conn: sqlite3.Connection, user_id: int) -> bool:
        """True when this user already has their own subscription or Playerok connection."""
        if conn.execute("SELECT 1 FROM subscriptions WHERE user_id=? LIMIT 1", (user_id,)).fetchone():
            return True
        return conn.execute(
            "SELECT 1 FROM playerok_connections WHERE user_id=? LIMIT 1", (user_id,)
        ).fetchone() is not None

    def get_user(self, user_id: int) -> User | None:
        with self.db.tx(write=False) as c:
            r = c.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
            return _user(r) if r else None

    def set_user_status(self, user_id: int, status: str) -> bool:
        with self.db.tx() as c:
            return c.execute("UPDATE users SET status = ? WHERE id = ?", (status, user_id)).rowcount == 1

    def create_license(self, code_hash: str, hint: str, plan: Plan, duration_days: int) -> License:
        with self.db.tx() as c:
            cur = c.execute(
                "INSERT INTO licenses(code_hash, code_hint, plan, duration_days, created_at) VALUES (?,?,?,?,?)",
                (code_hash, hint, plan.value, int(duration_days), self.now_iso()))
            return _license(c.execute("SELECT * FROM licenses WHERE id = ?", (cur.lastrowid,)).fetchone())

    def _add_subscription(self, c: sqlite3.Connection, user_id: int, plan: Plan, days: int,
                          license_id: int | None) -> int:
        """Добавляет период подписки (внутри открытой транзакции).

        Тот же или более низкий тариф — в очередь после текущего срока. Более высокий тариф включается сразу:
        остаток действующего (более низкого) периода не сгорает, а продолжается после него, очередь сдвигается.
        """
        now = self.now_iso()
        feats = json.dumps(DEFAULT_FEATURES_BY_PLAN[plan], ensure_ascii=False)
        active = c.execute("SELECT * FROM subscriptions WHERE user_id = ? AND status = 'active' "
                           "AND starts_at <= ? AND expires_at > ? ORDER BY expires_at DESC LIMIT 1",
                           (user_id, now, now)).fetchone()
        if active is not None and plan.rank > Plan(active["plan"]).rank:
            shift = timedelta(days=days)
            new_end = iso(parse_iso(now) + shift)
            remaining = parse_iso(active["expires_at"]) - parse_iso(now)
            for row in c.execute("SELECT id, starts_at, expires_at FROM subscriptions WHERE user_id = ? "
                                 "AND status = 'active' AND starts_at > ? ORDER BY starts_at DESC",
                                 (user_id, now)).fetchall():
                c.execute("UPDATE subscriptions SET starts_at = ?, expires_at = ? WHERE id = ?",
                          (iso(parse_iso(row["starts_at"]) + shift),
                           iso(parse_iso(row["expires_at"]) + shift), row["id"]))
            if active["starts_at"] < now:
                c.execute("UPDATE subscriptions SET expires_at = ? WHERE id = ?", (now, active["id"]))
            else:
                c.execute("UPDATE subscriptions SET status = 'cancelled' WHERE id = ?", (active["id"],))
            cur = c.execute("INSERT INTO subscriptions(user_id, license_id, plan, starts_at, expires_at, enabled_features) "
                            "VALUES (?,?,?,?,?,?)", (user_id, license_id, plan.value, now, new_end, feats))
            new_id = int(cur.lastrowid)
            if remaining.total_seconds() >= 1:
                c.execute("INSERT INTO subscriptions(user_id, license_id, plan, starts_at, expires_at, enabled_features) "
                          "VALUES (?,NULL,?,?,?,?)",
                          (user_id, active["plan"], new_end, iso(parse_iso(new_end) + remaining), active["enabled_features"]))
            return new_id
        latest = c.execute("SELECT MAX(expires_at) AS m FROM subscriptions WHERE user_id = ? AND status = 'active' "
                           "AND expires_at > ?", (user_id, now)).fetchone()["m"]
        start = max(now, latest) if latest else now
        cur = c.execute("INSERT INTO subscriptions(user_id, license_id, plan, starts_at, expires_at, enabled_features) "
                        "VALUES (?,?,?,?,?,?)",
                        (user_id, license_id, plan.value, start, iso(parse_iso(start) + timedelta(days=days)), feats))
        return int(cur.lastrowid)

    def activate_license(self, code_hash: str, user_id: int,
                         first_purchase_bonus: dict[str, int] | None = None) -> tuple[License, Subscription]:
        """Атомарно: лицензия становится 'activated', пользователю добавляется подписка.

        Новая подписка начинается сразу или (если уже есть действующая/запланированная)
        сразу после её окончания — продления складываются в очередь, ничего не теряется.
        """
        with self.db.tx() as c:
            u = c.execute("SELECT status FROM users WHERE id = ?", (user_id,)).fetchone()
            if u is None or u["status"] != "active":
                raise UserBlockedError("Пользователь не найден или заблокирован.")
            lic = c.execute("SELECT * FROM licenses WHERE code_hash = ?", (code_hash,)).fetchone()
            if lic is None:
                raise LicenseNotFound("Код не найден.")
            if lic["status"] == "revoked":
                raise LicenseRevoked("Код отозван.")
            if lic["status"] != "new":
                raise LicenseAlreadyUsed("Код уже использован.")
            now = self.now_iso()
            changed = c.execute(
                "UPDATE licenses SET status = 'activated', activated_by = ?, activated_at = ? "
                "WHERE id = ? AND status = 'new'", (user_id, now, lic["id"])).rowcount
            if changed != 1:
                raise LicenseAlreadyUsed("Код уже использован.")
            bonus = 0
            if first_purchase_bonus:
                # Бонус: первая покупка пользователя И Playerok-профиль, ещё не получавший бонус. Нужен подключённый профиль.
                earlier = c.execute("SELECT COUNT(*) AS n FROM licenses WHERE activated_by = ? AND id != ?",
                                    (user_id, lic["id"])).fetchone()["n"]
                accounts = [r["playerok_account_id"] for r in c.execute(
                    "SELECT playerok_account_id FROM playerok_connections WHERE user_id = ? "
                    "AND connection_status = 'active' AND playerok_account_id IS NOT NULL", (user_id,))]
                if earlier == 0 and accounts:
                    marks = ",".join("?" * len(accounts))
                    used = c.execute(f"SELECT 1 FROM playerok_account_perks WHERE bonus_user_id IS NOT NULL "
                                     f"AND account_id IN ({marks}) LIMIT 1", accounts).fetchone()
                    candidate = max(0, int(first_purchase_bonus.get(lic["plan"], 0)))
                    if not used and candidate > 0:
                        bonus = candidate
                        for account in accounts:
                            c.execute("INSERT OR IGNORE INTO playerok_account_perks(account_id) VALUES (?)", (account,))
                            c.execute("UPDATE playerok_account_perks SET bonus_user_id = ?, bonus_at = ? "
                                      "WHERE account_id = ? AND bonus_user_id IS NULL", (user_id, now, account))
            sub_id = self._add_subscription(c, user_id, Plan(lic["plan"]), int(lic["duration_days"]) + bonus, lic["id"])
            return (_license(c.execute("SELECT * FROM licenses WHERE id = ?", (lic["id"],)).fetchone()),
                    _sub(c.execute("SELECT * FROM subscriptions WHERE id = ?", (sub_id,)).fetchone()))

    def revoke_license(self, license_id: int) -> License | None:
        """Отзывает код; если он был активирован — отменяет связанную подписку."""
        with self.db.tx() as c:
            if c.execute("UPDATE licenses SET status = 'revoked' WHERE id = ?", (license_id,)).rowcount != 1:
                return None
            c.execute("UPDATE subscriptions SET status = 'cancelled' WHERE license_id = ?", (license_id,))
            return _license(c.execute("SELECT * FROM licenses WHERE id = ?", (license_id,)).fetchone())

    def list_licenses(self, status: str | None = None) -> list[License]:
        with self.db.tx(write=False) as c:
            rows = (c.execute("SELECT * FROM licenses WHERE status = ? ORDER BY id", (status,))
                    if status else c.execute("SELECT * FROM licenses ORDER BY id")).fetchall()
            return [_license(r) for r in rows]

    def current_subscription(self, user_id: int) -> Subscription | None:
        now = self.now_iso()
        with self.db.tx(write=False) as c:
            r = c.execute(
                "SELECT * FROM subscriptions WHERE user_id = ? AND status = 'active' "
                "AND starts_at <= ? AND expires_at > ? ORDER BY expires_at DESC LIMIT 1",
                (user_id, now, now)).fetchone()
            return _sub(r) if r else None

    def list_subscriptions(self, user_id: int) -> list[Subscription]:
        with self.db.tx(write=False) as c:
            return [_sub(r) for r in c.execute(
                "SELECT * FROM subscriptions WHERE user_id = ? ORDER BY starts_at", (user_id,))]

    def log(self, user_id: int, operation: str, result: str, details: str = "") -> None:
        if result not in ("ok", "denied", "fail"):          # CHECK в БД: иначе IntegrityError после уже выполненной операции
            details, result = f"{result};{details}", "fail"
        with self.db.tx() as c:
            c.execute("INSERT INTO operation_logs(user_id, operation, result, details, created_at) VALUES (?,?,?,?,?)",
                      (user_id, operation, result, redact(details), self.now_iso()))

    def count_recent(self, user_id: int, operation: str, result: str, since: datetime) -> int:
        with self.db.tx(write=False) as c:
            return c.execute(
                "SELECT COUNT(*) AS n FROM operation_logs WHERE user_id = ? AND operation = ? "
                "AND result = ? AND created_at >= ?", (user_id, operation, result, iso(since))).fetchone()["n"]

    def list_retryable_connections(self) -> list[tuple[int, int, int]]:
        """(connection_id, user_id, telegram_id) подключений, для которых слушатель нужно запускать при старте."""
        with self.db.tx(write=False) as c:
            return [(r["id"], r["user_id"], r["telegram_id"]) for r in c.execute(
                "SELECT c.id, c.user_id, u.telegram_id FROM playerok_connections c JOIN users u ON u.id = c.user_id "
                "WHERE c.connection_status IN ('active', 'error') AND u.status = 'active' ORDER BY c.id")]

    def grant_subscription(self, user_id: int, plan: Plan, days: int) -> Subscription:
        """Продление: +days к текущему сроку, если подписка активна, иначе новый период с текущего момента."""
        with self.db.tx() as c:
            sub_id = self._add_subscription(c, user_id, plan, days, None)
            return _sub(c.execute("SELECT * FROM subscriptions WHERE id = ?", (sub_id,)).fetchone())

    def set_subscription_features(self, user_id: int, features: tuple[str, ...] | list[str]) -> bool:
        """Заменяет список функций текущей подписки, не позволяя выдать функцию выше тарифа."""
        safe = tuple(dict.fromkeys(str(value) for value in features))
        with self.db.tx() as c:
            now = self.now_iso()
            row = c.execute("SELECT id, plan FROM subscriptions WHERE user_id = ? AND status = 'active' "
                            "AND starts_at <= ? AND expires_at > ? ORDER BY expires_at DESC LIMIT 1",
                            (user_id, now, now)).fetchone()
            if row is None:
                return False
            allowed = set(DEFAULT_FEATURES_BY_PLAN[Plan(row["plan"])])
            if not set(safe) <= allowed:
                return False
            c.execute("UPDATE subscriptions SET enabled_features = ? WHERE id = ?",
                      (json.dumps(safe, ensure_ascii=False), row["id"]))
            return True

    def set_current_plan(self, user_id: int, plan: Plan) -> bool:
        """Меняет текущий тариф и синхронно сбрасывает функции к стандартному набору этого тарифа."""
        now = self.now_iso()
        features = json.dumps(DEFAULT_FEATURES_BY_PLAN[plan], ensure_ascii=False)
        with self.db.tx() as c:
            row = c.execute(
                "SELECT id FROM subscriptions WHERE user_id = ? AND status = 'active' "
                "AND starts_at <= ? AND expires_at > ? ORDER BY expires_at DESC LIMIT 1",
                (user_id, now, now),
            ).fetchone()
            if row is None:
                return False
            c.execute("UPDATE subscriptions SET plan = ?, enabled_features = ? WHERE id = ?",
                      (plan.value, features, row["id"]))
            return True
