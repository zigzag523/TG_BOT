"""Данные одного пользователя `UserScope`: задачи автоматизации.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

import json

from ..models import Task

from .support import (
    MAX_SETTINGS_BYTES,
    _task,
)

class ScopeTasksMixin:
    """Задачи автоматизации."""

    def create_task(self, task_type: str, settings: dict | None = None, enabled: bool = True) -> Task:
        if not task_type or not isinstance(task_type, str):
            raise ValueError("Не указан тип задачи.")
        with self._db.tx() as c:
            cur = c.execute("INSERT INTO automation_tasks(user_id, task_type, settings, enabled) VALUES (?,?,?,?)",
                            (self.user_id, task_type, json.dumps(settings or {}, ensure_ascii=False), int(bool(enabled))))
            return _task(c.execute("SELECT * FROM automation_tasks WHERE user_id = ? AND id = ?",
                                   (self.user_id, cur.lastrowid)).fetchone())

    def get_task(self, task_id: int) -> Task | None:
        with self._db.tx(write=False) as c:
            r = c.execute("SELECT * FROM automation_tasks WHERE user_id = ? AND id = ?",
                          (self.user_id, task_id)).fetchone()
            return _task(r) if r else None

    def list_tasks(self) -> list[Task]:
        with self._db.tx(write=False) as c:
            return [_task(r) for r in c.execute(
                "SELECT * FROM automation_tasks WHERE user_id = ? ORDER BY id", (self.user_id,))]

    def bind_legacy_task_to_active_connection(self, task_id: int) -> bool:
        """Закрепляет старую задачу без connection_id только за выбранным аккаунтом.

        Если на момент миграции у пользователя не было подключений, задача могла остаться
        без привязки. При первом запуске после подключения она должна быть назначена лишь
        активному аккаунту, а не выполняться всеми listener/scheduler экземплярами.
        """
        if self.connection_id is None:
            return False
        with self._db.tx() as c:
            selected = c.execute("SELECT settings_json FROM user_settings WHERE user_id=?",
                                 (self.user_id,)).fetchone()
            selected_id = json.loads(selected["settings_json"]).get("active_connection_id") if selected else None
            ids = [int(row["id"]) for row in c.execute(
                "SELECT id FROM playerok_connections WHERE user_id=? AND connection_status<>'disabled' ORDER BY id",
                (self.user_id,)).fetchall()]
            active_id = int(selected_id) if selected_id in ids else (ids[0] if ids else None)
            if active_id != self.connection_id:
                return False
            row = c.execute("SELECT settings FROM automation_tasks WHERE user_id=? AND id=?",
                            (self.user_id, int(task_id))).fetchone()
            if row is None:
                return False
            settings = json.loads(row["settings"] or "{}")
            saved_id = settings.get("connection_id")
            if saved_id is not None:
                try:
                    return int(saved_id) == self.connection_id
                except (TypeError, ValueError):
                    return False
            settings["connection_id"] = self.connection_id
            encoded = json.dumps(settings, ensure_ascii=False)
            if len(encoded.encode("utf-8")) > MAX_SETTINGS_BYTES:
                return False
            return c.execute("UPDATE automation_tasks SET settings=? WHERE user_id=? AND id=?",
                             (encoded, self.user_id, int(task_id))).rowcount == 1

    def update_task_settings(self, task_id: int, settings: dict) -> bool:
        if not isinstance(settings, dict):
            raise TypeError("Настройки задачи должны быть объектом.")
        encoded = json.dumps(settings, ensure_ascii=False)
        if len(encoded.encode("utf-8")) > MAX_SETTINGS_BYTES:
            raise ValueError("Настройки задачи слишком большие.")
        with self._db.tx() as c:
            return c.execute("UPDATE automation_tasks SET settings = ? WHERE user_id = ? AND id = ?",
                             (encoded, self.user_id, task_id)).rowcount == 1

    def set_task_enabled(self, task_id: int, enabled: bool) -> bool:
        with self._db.tx() as c:
            return c.execute("UPDATE automation_tasks SET enabled = ? WHERE user_id = ? AND id = ?",
                             (int(bool(enabled)), self.user_id, task_id)).rowcount == 1

    def delete_task(self, task_id: int) -> bool:
        with self._db.tx() as c:
            return c.execute("DELETE FROM automation_tasks WHERE user_id = ? AND id = ?",
                             (self.user_id, task_id)).rowcount == 1
