"""Print shareable revenue aggregates from one connection in a local SQLite copy."""

from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path


def summarize(snapshot: Path, connection_id: int) -> dict:
    with closing(sqlite3.connect(snapshot.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        if db.execute("SELECT 1 FROM playerok_connections WHERE id = ?", (connection_id,)).fetchone() is None:
            raise ValueError("The selected connection is absent from the snapshot.")
        rows = db.execute(
            """
            WITH scoped AS (
                SELECT CASE WHEN d.status IN ('PAID','SENT','CONFIRMED','ROLLED_BACK','FAILED')
                            THEN d.status ELSE 'OTHER' END AS status,
                       d.price,
                       d.category='success' OR (d.category='refund' AND d.success_at IS NOT NULL) AS sale,
                       date(CASE d.category
                            WHEN 'success' THEN d.success_at
                            WHEN 'refund' THEN d.refund_at
                            WHEN 'cancelled' THEN d.cancel_at
                            WHEN 'active' THEN CASE WHEN d.paid_at_verified=1 AND d.paid_at_source='explicit_paid_at' THEN d.paid_at END
                       END) AS event_day
                FROM deals d
                JOIN playerok_connections c ON c.user_id=d.user_id AND c.id=d.connection_id
                WHERE c.id=?
            )
            SELECT status, COUNT(*) AS records, COUNT(*)-COUNT(price) AS missing_amount,
                   ROUND(COALESCE(SUM(price),0),2) AS amount,
                   SUM(sale) AS revenue_records,
                   ROUND(COALESCE(SUM(CASE WHEN sale THEN price END),0),2) AS revenue,
                   MIN(event_day) AS first_event_day_utc, MAX(event_day) AS last_event_day_utc,
                   COUNT(*)-COUNT(event_day) AS unknown_event_day
            FROM scoped GROUP BY status ORDER BY status
            """,
            (connection_id,),
        ).fetchall()
    return {"currency": "RUB", "statuses": [dict(row) for row in rows]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="Local SQLite copy")
    parser.add_argument("connection", type=int, help="Local numeric connection ID")
    args = parser.parse_args()
    try:
        summary = summarize(args.snapshot, args.connection)
    except ValueError as error:
        parser.exit(1, f"{error}\n")
    except sqlite3.Error:
        parser.exit(1, "Could not read revenue from the SQLite snapshot.\n")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
