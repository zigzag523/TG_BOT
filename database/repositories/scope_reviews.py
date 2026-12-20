"""Данные одного пользователя `UserScope`: persistent sync отзывов продавца.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations


class ScopeReviewsMixin:
    """Persistent sync отзывов продавца."""

    def upsert_seller_reviews(self, rows: list[dict]) -> int:
        now, inserted = self._now(), 0
        with self._db.tx() as c:
            for row in rows:
                if not isinstance(row, dict):
                    continue
                review_id = str(row.get("id") or "").strip()[:128]
                if not review_id or self.connection_id is None:
                    continue
                rating = row.get("rating")
                try:
                    rating_value = float(rating) if rating is not None and not isinstance(rating, bool) else None
                    if rating_value is not None and not 1 <= rating_value <= 5:
                        rating_value = None
                except (TypeError, ValueError, OverflowError):
                    rating_value = None
                values = (
                    self.user_id, self.connection_id, review_id,
                    str(row.get("deal_id") or "")[:128] or None,
                    str(row.get("item_name") or "")[:180] or None, rating_value,
                    str(row.get("text") or "")[:1200], str(row.get("status") or "")[:40],
                    str(row.get("buyer_username") or "")[:80] or None,
                    str(row.get("created_at") or "")[:40] or None,
                    str(row.get("updated_at") or "")[:40] or None, now,
                )
                cursor = c.execute(
                    "INSERT OR IGNORE INTO seller_reviews(user_id,connection_id,review_id,deal_id,item_name,rating,"
                    "review_text,status,buyer_username,created_at,updated_at,synced_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    values,
                )
                inserted += int(cursor.rowcount == 1)
                if cursor.rowcount == 0:
                    c.execute(
                        "UPDATE seller_reviews SET deal_id=COALESCE(?,deal_id),item_name=COALESCE(?,item_name),"
                        "rating=COALESCE(?,rating),review_text=?,status=?,buyer_username=COALESCE(?,buyer_username),"
                        "created_at=COALESCE(?,created_at),updated_at=COALESCE(?,updated_at),synced_at=? "
                        "WHERE user_id=? AND connection_id=? AND review_id=?",
                        (*values[3:11], now, self.user_id, self.connection_id, review_id),
                    )
        return inserted

    def list_seller_reviews(self, limit: int = 20, offset: int = 0) -> list[dict]:
        bounded = max(1, min(int(limit), 100))
        start = max(0, min(int(offset), 1_000_000))
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute(
                "SELECT review_id AS id,deal_id,item_name,rating,review_text AS text,status,buyer_username,"
                "created_at,updated_at,synced_at FROM seller_reviews "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "ORDER BY COALESCE(created_at,'') DESC,review_id DESC LIMIT ? OFFSET ?",
                (self.user_id, *self._cxp, bounded, start),
            )]

    def seller_review_count(self) -> int:
        with self._db.tx(write=False) as c:
            row = c.execute("SELECT COUNT(*) AS n FROM seller_reviews WHERE user_id=? AND (? IS NULL OR connection_id=?)",
                            (self.user_id, *self._cxp)).fetchone()
            return int(row["n"] or 0)

    def seller_review_sync_status(self) -> dict:
        settings = self.get_settings()
        return {"synced_at": settings.get("seller_review_sync_at"),
                "error": settings.get("seller_review_sync_error"),
                "partial": settings.get("seller_review_sync_partial") is True}
