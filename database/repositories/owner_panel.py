"""Системные операции `Repository`: панель владельца и обратная связь.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations


class RepositoryOwnerMixin:
    """Панель владельца и обратная связь."""

    def owner_counts(self) -> dict:
        now = self.now_iso()
        with self.db.tx(write=False) as c:
            q = lambda sql, *a: {r[0]: r[1] for r in c.execute(sql, a)}
            return {"users": q("SELECT status, COUNT(*) FROM users GROUP BY status"),
                    "plans": q("SELECT plan, COUNT(DISTINCT user_id) FROM subscriptions WHERE status = 'active' "
                               "AND starts_at <= ? AND expires_at > ? GROUP BY plan", now, now),
                    "licenses": q("SELECT status, COUNT(*) FROM licenses GROUP BY status"),
                    "deliveries": q("SELECT status, COUNT(*) FROM license_deliveries GROUP BY status")}

    def owner_activation_funnel(self, owner_telegram_id: int, limit: int = 20) -> dict:
        """Воронка первого входа и активации; вызывается только после проверки владельца."""
        now = self.now_iso()
        limit = max(1, min(int(limit), 50))
        with self.db.tx(write=False) as c:
            summary = dict(c.execute(
                "SELECT COUNT(*) AS total_users, "
                "SUM(CASE WHEN NOT EXISTS (SELECT 1 FROM subscriptions s WHERE s.user_id=u.id "
                "AND s.status='active' AND s.starts_at <= ? AND s.expires_at > ?) THEN 1 ELSE 0 END) AS without_plan, "
                "SUM(CASE WHEN EXISTS (SELECT 1 FROM operation_logs l WHERE l.user_id=u.id "
                "AND l.operation='activation_prompt') THEN 1 ELSE 0 END) AS opened_activation, "
                "SUM(CASE WHEN EXISTS (SELECT 1 FROM operation_logs l WHERE l.user_id=u.id "
                "AND l.operation='license_activate') THEN 1 ELSE 0 END) AS tried_activation, "
                "SUM(CASE WHEN EXISTS (SELECT 1 FROM operation_logs l WHERE l.user_id=u.id "
                "AND l.operation='license_activate' AND l.result='ok') THEN 1 ELSE 0 END) AS activated "
                "FROM users u WHERE u.telegram_id <> ?", (now, now, int(owner_telegram_id))).fetchone())
            rows = [dict(row) for row in c.execute(
                "SELECT u.telegram_id, u.created_at, u.status, "
                "EXISTS (SELECT 1 FROM subscriptions s WHERE s.user_id=u.id AND s.status='active' "
                "AND s.starts_at <= ? AND s.expires_at > ?) AS has_plan, "
                "(SELECT MAX(l.created_at) FROM operation_logs l WHERE l.user_id=u.id "
                "AND l.operation='activation_prompt') AS prompt_at, "
                "(SELECT l.created_at FROM operation_logs l WHERE l.user_id=u.id "
                "AND l.operation='license_activate' ORDER BY l.id DESC LIMIT 1) AS attempt_at, "
                "(SELECT l.result FROM operation_logs l WHERE l.user_id=u.id "
                "AND l.operation='license_activate' ORDER BY l.id DESC LIMIT 1) AS attempt_result "
                "FROM users u WHERE u.telegram_id <> ? ORDER BY u.id DESC LIMIT ?",
                (now, now, int(owner_telegram_id), limit))]
        return {key: int(value or 0) for key, value in summary.items()}, rows

    def list_feedback(self, limit: int = 10) -> list[dict]:
        """Системная выборка обращений для панели владельца; вызывать только после require_owner()."""
        limit = max(1, min(int(limit), 50))
        with self.db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT f.id, f.user_id, u.telegram_id, f.kind, f.message, f.status, f.created_at "
                "FROM feedback_messages f JOIN users u ON u.id = f.user_id "
                "ORDER BY f.id DESC LIMIT ?", (limit,))]

    def mark_feedback_read(self, feedback_ids: list[int]) -> int:
        ids = sorted({int(value) for value in feedback_ids if int(value) > 0})
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self.db.tx() as c:
            return c.execute(
                f"UPDATE feedback_messages SET status = 'read' WHERE id IN ({placeholders}) AND status = 'new'",
                ids,
            ).rowcount
