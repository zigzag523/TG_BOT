"""User-scoped period and all-time deal reporting with explicit time provenance."""
from __future__ import annotations


class ScopeDealReportsMixin:
    """Read-only aggregates; missing event timestamps remain unknown."""

    def period_summary(self, column: str, start: str, end: str) -> tuple[int, float, int]:
        with self._db.tx(write=False) as c:
            if column == "success_at":
                r = c.execute("SELECT COUNT(*) n, COALESCE(SUM(price), 0) t, COALESCE(SUM(price IS NULL), 0) z FROM deals "
                              "WHERE user_id = ? AND (? IS NULL OR connection_id = ?) AND success_at >= ? AND success_at < ?", (self.user_id, *self._cxp, start, end)).fetchone()
            elif column == "paid_at":     # только ещё не подтверждённые
                r = c.execute("SELECT COUNT(*) n, COALESCE(SUM(price), 0) t, COALESCE(SUM(price IS NULL), 0) z FROM deals "
                              "WHERE user_id = ? AND (? IS NULL OR connection_id = ?) AND category = 'active' AND paid_at_verified=1 AND paid_at_source='explicit_paid_at' AND paid_at >= ? AND paid_at < ?",
                              (self.user_id, *self._cxp, start, end)).fetchone()
            elif column == "refund_at":
                r = c.execute("SELECT COUNT(*) n, COALESCE(SUM(price), 0) t, COALESCE(SUM(price IS NULL), 0) z FROM deals "
                              "WHERE user_id = ? AND (? IS NULL OR connection_id = ?) AND refund_at >= ? AND refund_at < ?", (self.user_id, *self._cxp, start, end)).fetchone()
            elif column == "cancel_at":
                r = c.execute("SELECT COUNT(*) n, COALESCE(SUM(price), 0) t, COALESCE(SUM(price IS NULL), 0) z FROM deals "
                              "WHERE user_id = ? AND (? IS NULL OR connection_id = ?) AND cancel_at >= ? AND cancel_at < ?", (self.user_id, *self._cxp, start, end)).fetchone()
            else:
                raise ValueError("Недопустимое поле периода.")
            return r["n"], float(r["t"]), int(r["z"])

    def category_summary(self, category: str) -> tuple[int, float, int, int]:
        """All-time category totals, including events whose API timestamp is unknown.

        Returns (count, amount, missing_price_count, missing_event_time_count).
        """
        if category not in {"active", "success", "refund", "cancelled"}:
            raise ValueError("Недопустимая категория сделки.")
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(price),0) AS total, "
                "COALESCE(SUM(price IS NULL),0) AS missing_price, "
                "COALESCE(SUM(CASE WHEN category='refund' THEN refund_at IS NULL "
                "WHEN category='cancelled' THEN cancel_at IS NULL "
                "WHEN category='success' THEN success_at IS NULL WHEN category='active' THEN "
                "(paid_at IS NULL OR paid_at_verified!=1 OR paid_at_source IS NULL) ELSE 0 END),0) AS missing_time "
                "FROM deals WHERE user_id=? AND (? IS NULL OR connection_id=?) AND category=?",
                (self.user_id, *self._cxp, category),
            ).fetchone()
        return (int(row["n"] or 0), float(row["total"] or 0),
                int(row["missing_price"] or 0), int(row["missing_time"] or 0))

    def all_time_sales_summary(self) -> tuple[int, float, int, int]:
        """Gross sales history, including confirmed sales with no known event time."""
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT COUNT(*) AS n, COALESCE(SUM(price),0) AS total, "
                "COUNT(*)-COUNT(price) AS missing_price, COUNT(*)-COUNT(success_at) AS missing_time "
                "FROM deals WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND (category='success' OR (category='refund' AND success_at IS NOT NULL))",
                (self.user_id, *self._cxp),
            ).fetchone()
        return row["n"], float(row["total"]), row["missing_price"], row["missing_time"]

    def all_time_settlement_summary(self) -> dict:
        """Verified amounts only; unknown fees may not be estimated as facts."""
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT COUNT(*)-COUNT(transaction_fee) AS unknown_count, "
                "COUNT(transaction_fee) AS known_count, "
                "SUM(transaction_fee) AS fee, "
                "SUM(CASE WHEN transaction_fee IS NOT NULL THEN price-transaction_fee END) AS net "
                "FROM deals WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND (category='success' OR (category='refund' AND success_at IS NOT NULL))",
                (self.user_id, *self._cxp),
            ).fetchone()
            return {"fee": round(float(row["fee"]), 2) if row["fee"] is not None else None,
                    "net": round(float(row["net"]), 2) if row["net"] is not None else None,
                    "known_count": int(row["known_count"]), "unknown_count": int(row["unknown_count"])}
