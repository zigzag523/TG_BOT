"""Данные одного пользователя `UserScope`: здоровье операций, инциденты и журнал пользователя.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

from ..models import Subscription


class ScopeHealthMixin:
    """Здоровье операций, инциденты и журнал пользователя."""

    def current_subscription(self) -> Subscription | None:
        return self._repo.current_subscription(self.user_id)

    def list_subscriptions(self) -> list[Subscription]:
        return self._repo.list_subscriptions(self.user_id)

    def subscription_schedule(self, as_of: str) -> dict:
        """Bounded current/future periods in one local snapshot; no license identifiers."""
        with self._db.tx(write=False) as c:
            current = c.execute(
                "SELECT plan,starts_at,expires_at FROM subscriptions "
                "WHERE user_id=? AND status='active' AND starts_at<=? AND expires_at>? "
                "ORDER BY expires_at DESC,id LIMIT 2", (self.user_id, as_of, as_of),
            ).fetchall()
            queued = c.execute(
                "SELECT plan,starts_at,expires_at FROM subscriptions "
                "WHERE user_id=? AND status='active' AND starts_at>? "
                "ORDER BY starts_at,id LIMIT 21", (self.user_id, as_of),
            ).fetchall()
        return {"current": [dict(row) for row in current],
                "queued": [dict(row) for row in queued[:20]], "has_more": len(queued) > 20}

    def log(self, operation: str, result: str, details: str = "") -> None:
        self._repo.log(self.user_id, operation, result, details)

    def submit_feedback(self, kind: str, message: str) -> int:
        """Сохраняет обращение строго в рамках UserScope текущего пользователя."""
        kind = str(kind or "").strip().lower()
        message = str(message or "").strip()
        if kind not in {"complaint", "suggestion", "other"}:
            raise ValueError("Некорректный тип обращения.")
        if not message or len(message) > 2000:
            raise ValueError("Текст обращения должен содержать от 1 до 2000 символов.")
        with self._db.tx() as c:
            cur = c.execute(
                "INSERT INTO feedback_messages(user_id, kind, message, created_at) VALUES (?,?,?,?)",
                (self.user_id, kind, message, self._now()),
            )
            return int(cur.lastrowid)

    def operations_health_counts(self, since: str) -> dict[str, int]:
        """Агрегаты для панели состояния; секреты, ID сделок и тексты ошибок не возвращаются."""
        params = (self.user_id, *self._cxp)
        with self._db.tx(write=False) as c:
            return {
                "relist_attention": int(c.execute(
                    "SELECT COUNT(*) AS n FROM relist_operations WHERE user_id=? "
                    "AND (? IS NULL OR connection_id=?) AND status IN ('started','unknown')", params
                ).fetchone()["n"]),
                "recreate_attention": int(c.execute(
                    "SELECT COUNT(*) AS n FROM recreate_operations WHERE user_id=? "
                    "AND (? IS NULL OR connection_id=?) "
                    "AND status IN ('started','unknown','created','published','approved')", params
                ).fetchone()["n"]),
                "price_pending": int(c.execute(
                    "SELECT COUNT(*) AS n FROM price_changes WHERE user_id=? "
                    "AND (? IS NULL OR connection_id=?) AND status IN ('queued','applying')", params
                ).fetchone()["n"]),
                "price_failed": int(c.execute(
                    "SELECT COUNT(*) AS n FROM price_changes WHERE user_id=? "
                    "AND (? IS NULL OR connection_id=?) AND status='failed' AND updated_at>=?",
                    (*params, since),
                ).fetchone()["n"]),
                "delivery_attention": int(c.execute(
                    "SELECT COUNT(*) AS n FROM customer_deliveries WHERE user_id=? "
                    "AND (? IS NULL OR connection_id=?) AND status IN ('failed','unknown','abandoned')", params
                ).fetchone()["n"]),
                "listing_attention": int(c.execute(
                    "SELECT COUNT(*) AS n FROM listing_drafts WHERE user_id=? "
                    "AND (? IS NULL OR connection_id=?) AND (status='unknown' OR publish_state='unknown')", params
                ).fetchone()["n"]),
                "competitor_watches": int(c.execute(
                    "SELECT COUNT(*) AS n FROM competitor_price_watches WHERE user_id=? "
                    "AND (? IS NULL OR connection_id=?) AND enabled=1", params
                ).fetchone()["n"]),
                # Журнал не разбит по аккаунтам; считаем только количество и не выдаём details.
                "failures_24h": int(c.execute(
                    "SELECT COUNT(*) AS n FROM operation_logs WHERE user_id=? AND result='fail' AND created_at>=?",
                    (self.user_id, since),
                ).fetchone()["n"]),
            }

    def sync_seller_radar_incidents(self, candidates: list[dict]) -> list[dict]:
        """Обновляет активные инциденты текущего UserScope; повторный скан не создаёт дубли."""
        now = self._now()
        connection_key = self.connection_id or 0
        clean: dict[str, dict] = {}
        allowed_severity = {"critical", "high", "medium", "info"}
        for item in candidates:
            key = str(item.get("incident_key") or "").strip()[:80]
            if not key:
                continue
            severity = str(item.get("severity") or "info")
            if severity not in allowed_severity:
                severity = "info"
            clean[key] = {
                "severity": severity,
                "title": str(item.get("title") or "Проблема")[:120],
                "description": str(item.get("description") or "")[:300],
                "item_count": max(0, int(item.get("item_count") or 0)),
            }
        with self._db.tx() as c:
            # Leave continuing incidents active so the upsert retains notified_at.
            active = c.execute(
                "SELECT incident_key FROM seller_radar_incidents "
                "WHERE user_id=? AND connection_key=? AND status='active'",
                (self.user_id, connection_key),
            ).fetchall()
            for row in active:
                if row["incident_key"] not in clean:
                    c.execute(
                        "UPDATE seller_radar_incidents SET status='resolved', resolved_at=? "
                        "WHERE user_id=? AND connection_key=? AND incident_key=?",
                        (now, self.user_id, connection_key, row["incident_key"]),
                    )
            for key, item in clean.items():
                c.execute(
                    "INSERT INTO seller_radar_incidents "
                    "(user_id,connection_key,incident_key,severity,title,description,item_count,status,first_seen_at,last_seen_at) "
                    "VALUES (?,?,?,?,?,?,?,'active',?,?) "
                    "ON CONFLICT(user_id,connection_key,incident_key) DO UPDATE SET "
                    "severity=excluded.severity,title=excluded.title,description=excluded.description, "
                    "item_count=excluded.item_count,notified_at=CASE WHEN seller_radar_incidents.status='resolved' "
                    "THEN NULL ELSE seller_radar_incidents.notified_at END,"
                "status='active',last_seen_at=excluded.last_seen_at,resolved_at=NULL",
                    (self.user_id, connection_key, key, item["severity"], item["title"],
                     item["description"], item["item_count"], now, now),
                )
            rows = c.execute(
                "SELECT incident_key,severity,title,description,item_count,status,first_seen_at,last_seen_at,resolved_at "
                "FROM seller_radar_incidents WHERE user_id=? AND connection_key=? "
                "ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
                "WHEN 'medium' THEN 2 ELSE 3 END, last_seen_at DESC LIMIT 30",
                (self.user_id, connection_key),
            ).fetchall()
        return [dict(row) for row in rows]

    def pending_seller_radar_notifications(self, limit: int = 20) -> list[dict]:
        """Активные инциденты, о которых ещё не удалось уведомить пользователя."""
        bounded = min(50, max(1, int(limit)))
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute(
                "SELECT incident_key,severity,title,item_count FROM seller_radar_incidents "
                "WHERE user_id=? AND connection_key=? AND status='active' AND notified_at IS NULL "
                "ORDER BY CASE severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 "
                "WHEN 'medium' THEN 2 ELSE 3 END, first_seen_at LIMIT ?",
                (self.user_id, self.connection_id or 0, bounded),
            )]

    def mark_seller_radar_notified(self, incident_keys: list[str]) -> int:
        """Отмечает доставленные уведомления; вызывается только после успешной отправки Telegram."""
        keys = list(dict.fromkeys(str(key)[:80] for key in incident_keys if key))[:50]
        if not keys:
            return 0
        with self._db.tx() as c:
            changed = 0
            for key in keys:
                cur = c.execute(
                    "UPDATE seller_radar_incidents SET notified_at=? WHERE user_id=? AND connection_key=? "
                    "AND status='active' AND notified_at IS NULL AND incident_key=?",
                    (self._now(), self.user_id, self.connection_id or 0, key),
                )
                changed += int(cur.rowcount)
            return changed

    def failed_price_changes_since(self, since: str) -> int:
        with self._db.tx(write=False) as c:
            return c.execute("SELECT COUNT(*) AS n FROM price_changes WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                             "AND status='failed' AND updated_at>=?",
                             (self.user_id, *self._cxp, since)).fetchone()["n"]

    def customer_deliveries_needing_attention(self) -> list[dict]:
        """Выдачи клиентам, застрявшие в failed/unknown/abandoned (содержимое не возвращается)."""
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT playerok_deal_id, item_id, status, updated_at FROM customer_deliveries WHERE user_id = ? "
                "AND (? IS NULL OR connection_id = ?) AND status IN ('failed','unknown','abandoned') "
                "ORDER BY updated_at DESC LIMIT 20", (self.user_id, *self._cxp))]

    def operation_failure_breakdown(self, since: str, limit: int = 8) -> list[dict]:
        """Безопасная группировка неуспешных записей по типу операции, без details."""
        bounded = max(1, min(int(limit), 20))
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT operation,COUNT(*) AS count FROM operation_logs "
                "WHERE user_id=? AND result='fail' AND created_at>=? "
                "GROUP BY operation ORDER BY count DESC,operation ASC LIMIT ?",
                (self.user_id, since, bounded),
            ).fetchall()
        return [{"operation": str(row["operation"] or "operation")[:64],
                 "count": int(row["count"] or 0)} for row in rows]

    def recent_operation_summaries(self, limit: int = 15) -> list[dict]:
        """Последние события без чтения details: в них могут находиться ID и внутренние данные."""
        bounded = min(30, max(1, int(limit)))
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT operation, result, created_at FROM operation_logs "
                "WHERE user_id = ? ORDER BY id DESC LIMIT ?", (self.user_id, bounded))]

    def list_logs(self, limit: int = 100) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT operation, result, details, created_at FROM operation_logs "
                "WHERE user_id = ? ORDER BY id DESC LIMIT ?", (self.user_id, limit))]
