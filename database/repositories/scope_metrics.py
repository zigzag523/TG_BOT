"""Данные одного пользователя `UserScope`: контрольные точки аналитики карточек.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

from .support import _safe_metric_counter

class ScopeMetricsMixin:
    """Контрольные точки аналитики карточек."""

    def save_item_metric_snapshots(self, items: list[dict]) -> int:
        now = self._now()
        values = []
        for item in items:
            item_id = str(item.get("id") or "")[:128]
            if not item_id:
                continue
            raw_price = item.get("price")
            try:
                price = float(raw_price) if raw_price is not None and not isinstance(raw_price, bool) else None
                if price is not None and (price != price or price in (float("inf"), float("-inf"))):
                    price = None
            except (TypeError, ValueError, OverflowError):
                price = None
            values.append((self.user_id, self.connection_id, item_id, str(item.get("name") or "")[:140],
                           price, str(item.get("status") or "")[:40],
                           _safe_metric_counter(item.get("views_counter")),
                           _safe_metric_counter(item.get("deals_counter")), now))
        if not values:
            return 0
        with self._db.tx() as c:
            c.executemany(
                "INSERT INTO item_metric_snapshots(user_id,connection_id,item_id,name,price,status,views,deals,collected_at) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                values,
            )
        return len(values)

    def item_metric_history(self, limit: int = 500) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT item_id,views,deals,collected_at FROM ("
                " SELECT item_id,views,deals,collected_at FROM item_metric_snapshots"
                " WHERE user_id=? AND (? IS NULL OR connection_id=?)"
                " UNION ALL"
                " SELECT item_id,views,deals,captured_at AS collected_at FROM item_metric_daily"
                " WHERE user_id=? AND (? IS NULL OR connection_key=?)"
                ") ORDER BY collected_at DESC LIMIT ?",
                (self.user_id, *self._cxp, self.user_id, self.connection_id, self.connection_id or 0,
                 int(limit)))]

    def latest_metric_totals(self) -> dict | None:
        """Small local preview of a single batch, never a sum across batches."""
        if self.connection_id is None:
            return None
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT MAX(collected_at) AS collected_at, COUNT(*) AS items,"
                " CASE WHEN COUNT(views)=COUNT(*) THEN SUM(views) END AS views,"
                " CASE WHEN COUNT(deals)=COUNT(*) THEN SUM(deals) END AS deals,"
                " COUNT(views) AS views_known_count, COUNT(deals) AS deals_known_count,"
                " SUM(views) AS views_observed_sum, SUM(deals) AS deals_observed_sum,"
                " COUNT(CASE WHEN views IS NOT NULL AND deals IS NOT NULL THEN 1 END) AS paired_known_count,"
                " SUM(CASE WHEN views IS NOT NULL AND deals IS NOT NULL THEN views END) AS paired_views_sum,"
                " SUM(CASE WHEN views IS NOT NULL AND deals IS NOT NULL THEN deals END) AS paired_deals_sum"
                " FROM item_metric_snapshots WHERE user_id=? AND connection_id=?"
                " AND collected_at=(SELECT MAX(collected_at) FROM item_metric_snapshots"
                " WHERE user_id=? AND connection_id=?)",
                (self.user_id, self.connection_id) * 2,
            ).fetchone()
        return dict(row) if row["items"] else None

    def latest_item_metric_snapshot(self) -> dict:
        """Возвращает только последнюю полную партию снимков с общей меткой времени."""
        with self._db.tx(write=False) as c:
            latest = c.execute(
                "SELECT MAX(collected_at) AS collected_at FROM item_metric_snapshots "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?)",
                (self.user_id, *self._cxp),
            ).fetchone()
            collected_at = str(latest["collected_at"] or "") if latest else ""
            if not collected_at:
                return {"collected_at": None, "items": []}
            rows = c.execute(
                "SELECT item_id AS id,views AS views_counter,deals AS deals_counter "
                "FROM item_metric_snapshots WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND collected_at=? ORDER BY item_id",
                (self.user_id, *self._cxp, collected_at),
            ).fetchall()
        return {"collected_at": collected_at, "items": [dict(row) for row in rows]}

    def item_success_counts(self) -> dict[str, int]:
        """Количество локально синхронизированных подтверждённых продаж по карточкам."""
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT item_id,COUNT(*) AS sales_count FROM deals "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND category='success' AND item_id IS NOT NULL AND item_id<>'' "
                "GROUP BY item_id",
                (self.user_id, *self._cxp),
            ).fetchall()
        return {str(row["item_id"]): int(row["sales_count"] or 0) for row in rows}

    def item_metric_summary(self) -> dict[str, int | str | None]:
        """Последние известные метрики каждой карточки текущего аккаунта."""
        with self._db.tx(write=False) as c:
            row = c.execute(
                "WITH ranked AS ("
                " SELECT item_id,views,deals,status,collected_at,"
                " ROW_NUMBER() OVER (PARTITION BY item_id ORDER BY collected_at DESC,id DESC) AS rn"
                " FROM item_metric_snapshots WHERE user_id=? AND (? IS NULL OR connection_id=?)"
                ") SELECT COUNT(*) AS items_count,"
                " SUM(views IS NOT NULL) AS views_known_count,"
                " SUM(deals IS NOT NULL) AS deals_known_count,"
                " SUM(views) AS views_sum,SUM(deals) AS deals_sum,"
                " SUM(CASE WHEN views>=30 AND deals=0 THEN 1 ELSE 0 END) AS high_views_no_deals_count,"
                " SUM(CASE WHEN UPPER(status)='EXPIRED' THEN 1 ELSE 0 END) AS expired_count,"
                " MAX(collected_at) AS collected_at"
                " FROM ranked WHERE rn=1",
                (self.user_id, *self._cxp),
            ).fetchone()
        return {
            "items_count": int(row["items_count"] or 0),
            "views_known_count": int(row["views_known_count"] or 0),
            "deals_known_count": int(row["deals_known_count"] or 0),
            "views_sum": int(row["views_sum"]) if row["views_sum"] is not None else None,
            "deals_sum": int(row["deals_sum"]) if row["deals_sum"] is not None else None,
            "high_views_no_deals_count": int(row["high_views_no_deals_count"] or 0),
            "expired_count": int(row["expired_count"] or 0),
            "collected_at": row["collected_at"],
        }
