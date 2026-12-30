"""Системные операции обслуживания: агрегация метрик и ретенция журналов."""
from __future__ import annotations


class RepositoryMaintenanceMixin:
    """Не привязанные к одному пользователю задачи ретенции (не UserScope)."""

    def rollup_item_metric_batch(self, older_than: str, limit: int = 5000) -> int:
        """Сворачивает старые снимки в суточные агрегаты и удаляет только свёрнутые строки."""
        bounded = max(1, min(int(limit), 20_000))
        with self.db.tx() as c:
            rows = c.execute(
                "SELECT id,user_id,connection_id,item_id,views,deals,price,status,collected_at "
                "FROM item_metric_snapshots WHERE collected_at < ? "
                "ORDER BY collected_at,id LIMIT ?",
                (str(older_than), bounded),
            ).fetchall()
            if not rows:
                return 0
            latest: dict[tuple, object] = {}
            for row in rows:
                day = str(row["collected_at"] or "")[:10]
                key = (int(row["user_id"]), int(row["connection_id"] or 0), str(row["item_id"]), day)
                latest[key] = row
            c.executemany(
                "INSERT INTO item_metric_daily(user_id,connection_key,item_id,day,views,deals,price,status,captured_at) "
                "VALUES (?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(user_id,connection_key,item_id,day) DO UPDATE SET "
                "views=excluded.views,deals=excluded.deals,price=excluded.price,"
                "status=excluded.status,captured_at=excluded.captured_at "
                "WHERE item_metric_daily.captured_at < excluded.captured_at",
                [(key[0], key[1], key[2], key[3], row["views"], row["deals"], row["price"],
                  row["status"], row["collected_at"]) for key, row in latest.items()],
            )
            c.executemany(
                "DELETE FROM item_metric_snapshots WHERE user_id=? AND id=?",
                [(int(row["user_id"]), int(row["id"])) for row in rows],
            )
            return len(rows)

    def prune_operation_logs_batch(self, cutoff: str, limit: int = 5000) -> int:
        bounded = max(1, min(int(limit), 20_000))
        with self.db.tx() as c:
            return c.execute(
                "DELETE FROM operation_logs WHERE id IN ("
                " SELECT id FROM operation_logs WHERE created_at < ? ORDER BY created_at,id LIMIT ?)",
                (str(cutoff), bounded),
            ).rowcount

    def prune_processed_events_batch(self, cutoff: str, limit: int = 5000) -> int:
        bounded = max(1, min(int(limit), 20_000))
        with self.db.tx() as c:
            return c.execute(
                "DELETE FROM processed_events WHERE id IN ("
                " SELECT id FROM processed_events WHERE processed_at < ? ORDER BY processed_at,id LIMIT ?)",
                (str(cutoff), bounded),
            ).rowcount
