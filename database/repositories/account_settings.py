"""Системные операции `Repository`: активные подключения и миграция настроек аккаунтов.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

import json

from .support import ACCOUNT_KEYS

class RepositoryAccountMixin:
    """Активные подключения и миграция настроек аккаунтов."""

    def active_connection_id(self, user_id: int) -> int | None:
        """Выбранный пользователем аккаунт; если выбор устарел (отключён/чужой) — первый рабочий."""
        with self.db.tx(write=False) as c:
            ids = [r["id"] for r in c.execute(
                "SELECT id FROM playerok_connections WHERE user_id = ? AND connection_status <> 'disabled' "
                "ORDER BY id", (user_id,))]
            if not ids:
                return None
            r = c.execute("SELECT settings_json FROM user_settings WHERE user_id = ?", (user_id,)).fetchone()
            chosen = json.loads(r["settings_json"]).get("active_connection_id") if r else None
            return chosen if chosen in ids else ids[0]

    def migrate_account_settings(self) -> int:
        """Переносит legacy-настройки и закрепляет старые автоматизации за одним аккаунтом."""
        moved = 0
        with self.db.tx() as c:
            settings_by_user: dict[int, dict] = {}
            for row in c.execute("SELECT user_id, settings_json FROM user_settings").fetchall():
                user_id = int(row["user_id"])
                data = json.loads(row["settings_json"])
                settings_by_user[user_id] = data
                legacy = {key: data[key] for key in ACCOUNT_KEYS if key in data}
                if legacy:
                    connection_id = data.get("active_connection_id")
                    valid = c.execute(
                        "SELECT id FROM playerok_connections WHERE user_id=? AND id=? AND connection_status<>'disabled'",
                        (user_id, connection_id),
                    ).fetchone() if connection_id is not None else None
                    if valid is None:
                        valid = c.execute(
                            "SELECT id FROM playerok_connections WHERE user_id=? AND connection_status<>'disabled' "
                            "ORDER BY id LIMIT 1", (user_id,),
                        ).fetchone()
                    if valid is not None:
                        bucket = data.setdefault("accounts", {}).setdefault(str(valid["id"]), {})
                        for key, value in legacy.items():
                            bucket.setdefault(key, value)
                            data.pop(key, None)
                        c.execute("UPDATE user_settings SET settings_json=? WHERE user_id=?",
                                  (json.dumps(data, ensure_ascii=False), user_id))
                        settings_by_user[user_id] = data
                        moved += 1

            # До мультиаккаунтности automation_tasks были общими для пользователя.
            # Закрепляем старые задачи за выбранным аккаунтом (или первым активным),
            # иначе scheduler мог выполнить одну задачу на каждом магазине.
            task_types = {"relist_expired", "recreate_auto", "auto_discount"}
            for row in c.execute("SELECT id, user_id, task_type, settings FROM automation_tasks").fetchall():
                if row["task_type"] not in task_types:
                    continue
                settings = json.loads(row["settings"] or "{}")
                if settings.get("connection_id") is not None:
                    continue
                user_id = int(row["user_id"])
                data = settings_by_user.get(user_id)
                if data is None:
                    setting_row = c.execute("SELECT settings_json FROM user_settings WHERE user_id=?", (user_id,)).fetchone()
                    data = json.loads(setting_row["settings_json"]) if setting_row else {}
                    settings_by_user[user_id] = data
                connection_id = data.get("active_connection_id")
                valid = c.execute(
                    "SELECT id FROM playerok_connections WHERE user_id=? AND id=? AND connection_status<>'disabled'",
                    (user_id, connection_id),
                ).fetchone() if connection_id is not None else None
                if valid is None:
                    valid = c.execute(
                        "SELECT id FROM playerok_connections WHERE user_id=? AND connection_status<>'disabled' "
                        "ORDER BY id LIMIT 1", (user_id,),
                    ).fetchone()
                if valid is not None:
                    settings["connection_id"] = int(valid["id"])
                    c.execute("UPDATE automation_tasks SET settings=? WHERE user_id=? AND id=?",
                              (json.dumps(settings, ensure_ascii=False), user_id, int(row["id"])))
                    moved += 1
        return moved
