"""Данные одного пользователя `UserScope`: пробный период, настройки аккаунта, командный доступ.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

import json
import secrets
import sqlite3

from ..models import Subscription

from .support import (
    ACCOUNT_KEYS,
    MAX_SETTINGS_BYTES,
)

# Old user-wide snapshots have no trustworthy shop ID. Never migrate them
# to the first connected shop via migrate_account_settings.
_SCOPED_KEYS = ACCOUNT_KEYS + ("seller_transactions_cache", "seller_reviews_cache", "relist_limit")


class ScopeSettingsMixin:
    """Пробный период, настройки аккаунта, командный доступ."""

    def trial_eligible(self) -> bool:
        return self._repo.trial_eligible(self.user_id)

    def claim_trial(self, account_id: str, days: int) -> Subscription | None:
        return self._repo.claim_trial(self.user_id, account_id, days)

    def get_settings(self) -> dict:
        with self._db.tx(write=False) as c:
            r = c.execute("SELECT settings_json FROM user_settings WHERE user_id = ?", (self.user_id,)).fetchone()
            data = json.loads(r["settings_json"]) if r else {}
        if self.connection_id is not None:      # баланс и ход загрузки истории — свои у каждого аккаунта
            bucket = (data.get("accounts") or {}).get(str(self.connection_id)) or {}
            for key in _SCOPED_KEYS:
                data.pop(key, None)
                if key in bucket:
                    data[key] = bucket[key]
        return data

    def update_settings(self, patch: dict) -> dict:
        """Сливает patch с текущими настройками; значение None удаляет ключ."""
        if not isinstance(patch, dict) or not all(isinstance(k, str) for k in patch):
            raise ValueError("Настройки должны быть словарём со строковыми ключами.")
        with self._db.tx() as c:
            r = c.execute("SELECT settings_json FROM user_settings WHERE user_id = ?", (self.user_id,)).fetchone()
            current = json.loads(r["settings_json"]) if r else {}
            for key, value in patch.items():
                target = current
                if key in _SCOPED_KEYS and self.connection_id is not None:
                    target = current.setdefault("accounts", {}).setdefault(str(self.connection_id), {})
                if value is None:
                    target.pop(key, None)
                else:
                    target[key] = value
            text = json.dumps(current, ensure_ascii=False)
            if len(text.encode("utf-8")) > MAX_SETTINGS_BYTES:
                raise ValueError("Настройки слишком большие.")
            c.execute(
                "INSERT INTO user_settings(user_id, settings_json) VALUES (?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET settings_json = excluded.settings_json",
                (self.user_id, text))
        return self.get_settings() if self.connection_id is not None else current

    def mutate_excel_pending_refs(self, mutate):
        """Atomically update only the user-wide Excel confirmation map.

        The callback receives metadata (encrypted references, never payloads)
        and returns an arbitrary result after modifying the map in place.
        """
        with self._db.tx() as c:
            row = c.execute("SELECT settings_json FROM user_settings WHERE user_id=?", (self.user_id,)).fetchone()
            current = json.loads(row["settings_json"]) if row else {}
            existing = current.get("excel_pending_confirmations", {})
            refs = dict(existing) if isinstance(existing, dict) else {}
            result = mutate(refs)
            current["excel_pending_confirmations"] = refs
            text = json.dumps(current, ensure_ascii=False)
            if len(text.encode("utf-8")) > MAX_SETTINGS_BYTES:
                raise ValueError("Настройки слишком большие.")
            c.execute("INSERT INTO user_settings(user_id,settings_json) VALUES(?,?) "
                      "ON CONFLICT(user_id) DO UPDATE SET settings_json=excluded.settings_json",
                      (self.user_id, text))
            return result

    def team_members_list(self) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute(
                "SELECT id,member_telegram_id,role,consent_status,invite_version,accepted_at,created_at,updated_at "
                "FROM team_members WHERE owner_user_id=? ORDER BY created_at DESC,id DESC", (self.user_id,)
            )]

    def team_member_add(self, member_telegram_id: int, role: str) -> dict | None:
        """Create or refresh a pending invitation; access starts only after consent.

        Every invite attempt receives a new one-time token (owner/role changes rotate it),
        so an old button cannot accept a later invitation.
        """
        if isinstance(member_telegram_id, bool) or int(member_telegram_id) <= 0:
            raise ValueError("Некорректный Telegram ID сотрудника.")
        if role not in {"operator", "analyst"}:
            raise ValueError("Недопустимая роль сотрудника.")
        now = self._now()
        invite_token = secrets.token_hex(16)
        with self._db.tx() as c:
            owner = c.execute("SELECT telegram_id, id AS user_id FROM users WHERE id=?", (self.user_id,)).fetchone()
            if owner is None or int(owner["telegram_id"]) == int(member_telegram_id):
                raise ValueError("Нельзя добавить владельца как сотрудника.")
            personal = c.execute("SELECT id AS user_id FROM users WHERE telegram_id=?", (int(member_telegram_id),)).fetchone()
            if personal is not None:
                if self._repo.user_has_personal_account(int(personal["user_id"])):
                    raise ValueError("У этого Telegram ID уже есть собственный аккаунт продавца.")
            existing = c.execute(
                "SELECT id,owner_user_id,consent_status FROM team_members WHERE member_telegram_id=?",
                (int(member_telegram_id),),
            ).fetchone()
            if existing is not None:
                if int(existing["owner_user_id"]) != self.user_id and existing["consent_status"] == "accepted":
                    return None
                # Same owner re-invites (or an unaccepted invitation from another shop is
                # replaced): consent is reset and the old invitation token is invalidated.
                changed = c.execute(
                    "UPDATE team_members SET owner_user_id=?,member_telegram_id=?,role=?,"
                    "consent_status='pending',accepted_at=NULL,invite_token=?,"
                    "invite_version=invite_version+1,created_at=?,updated_at=? WHERE id=?",
                    (self.user_id, int(member_telegram_id), role, invite_token, now, now, int(existing["id"])),
                ).rowcount
                if changed != 1:
                    return None
            else:
                try:
                    c.execute(
                        "INSERT INTO team_members(owner_user_id,member_telegram_id,role,"
                        "consent_status,accepted_at,invite_token,invite_version,created_at,updated_at) "
                        "VALUES (?,?,?,'pending',NULL,?,1,?,?)",
                        (self.user_id, int(member_telegram_id), role, invite_token, now, now),
                    )
                except sqlite3.IntegrityError:
                    return None
            row = c.execute(
                "SELECT id,member_telegram_id,role,consent_status,invite_token,invite_version,"
                "accepted_at,created_at,updated_at "
                "FROM team_members WHERE owner_user_id=? AND member_telegram_id=? AND consent_status='pending'",
                (self.user_id, int(member_telegram_id)),
            ).fetchone()
            return dict(row) if row else None

    def team_member_remove(self, member_id: int) -> bool:
        with self._db.tx() as c:
            return c.execute("DELETE FROM team_members WHERE id=? AND owner_user_id=?",
                             (int(member_id), self.user_id)).rowcount == 1
