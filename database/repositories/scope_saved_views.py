"""Local catalog filter preferences, never cached catalog rows or action data."""
from __future__ import annotations


class ScopeSavedViewsMixin:
    def _saved_view_identity(self, c, actor_id: int) -> None:
        # Explicit ownership and verified active status in the same DB snapshot
        # as the preference operation, including after a concurrent disconnect.
        if self.connection_id is None or self.connection_id <= 0:
            raise PermissionError("Требуется проверенный магазин.")
        row = c.execute(
            "SELECT 1 FROM playerok_connections pc JOIN users u ON u.id=pc.user_id "
            "WHERE pc.user_id=? AND pc.id=? AND pc.connection_status='active' "
            "AND TRIM(COALESCE(pc.playerok_account_id,''))<>'' "
            "AND u.telegram_id=? AND u.status='active'",
            (self.user_id, self.connection_id, actor_id),
        ).fetchone()
        if row is None:
            raise PermissionError("Требуется проверенный магазин.")

    def catalog_saved_views(self, actor_id: int) -> list[dict]:
        with self._db.tx(write=False) as c:
            self._saved_view_identity(c, actor_id)
            rows = c.execute(
                "SELECT slot,revision,status,favorites_only FROM catalog_saved_views "
                "WHERE user_id=? AND connection_id=? AND actor_telegram_id=? ORDER BY slot",
                (self.user_id, self.connection_id, actor_id),
            ).fetchall()
        by_slot = {row["slot"]: row for row in rows}
        return [
            {"slot": slot, "revision": row["revision"], "status": row["status"],
             "favorites_only": None if row["status"] is None else bool(row["favorites_only"])}
            if (row := by_slot.get(slot)) is not None else
            {"slot": slot, "revision": 0, "status": None, "favorites_only": None}
            for slot in range(1, 6)
        ]

    def catalog_saved_view_set(self, actor_id: int, slot: int, revision: int,
                               status: str | None, favorites_only: bool | None) -> dict:
        with self._db.tx() as c:
            self._saved_view_identity(c, actor_id)
            row = c.execute(
                "SELECT revision,status,favorites_only FROM catalog_saved_views "
                "WHERE user_id=? AND connection_id=? AND actor_telegram_id=? AND slot=?",
                (self.user_id, self.connection_id, actor_id, slot),
            ).fetchone()
            current = row["revision"] if row else 0
            if current != revision:
                raise ValueError("stale_saved_view")
            # A repeated no-op against a current revision does not advance it.
            if (row is None and status is None) or (row is not None and
                    row["status"] == status and row["favorites_only"] == favorites_only):
                return {"slot": slot, "revision": current, "status": status, "favorites_only": favorites_only}
            if status is not None and c.execute(
                "SELECT 1 FROM catalog_saved_views WHERE user_id=? AND connection_id=? "
                "AND actor_telegram_id=? AND slot<>? AND status=? AND favorites_only=?",
                (self.user_id, self.connection_id, actor_id, slot, status, int(favorites_only)),
            ).fetchone():
                raise ValueError("duplicate_saved_view")
            next_revision = current + 1
            c.execute(
                "INSERT INTO catalog_saved_views(user_id,connection_id,actor_telegram_id,slot,revision,status,favorites_only) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(user_id,connection_id,actor_telegram_id,slot) DO UPDATE SET "
                "revision=excluded.revision,status=excluded.status,favorites_only=excluded.favorites_only",
                (self.user_id, self.connection_id, actor_id, slot, next_revision, status, favorites_only),
            )
        return {"slot": slot, "revision": next_revision, "status": status, "favorites_only": favorites_only}
