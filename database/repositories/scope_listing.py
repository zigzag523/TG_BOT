"""Данные одного пользователя `UserScope`: черновики создания карточек и дубли.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations


class ScopeListingMixin:
    """Черновики создания карточек и дубли."""

    def listing_draft_create(self, connection_id: int, source_item_id: str, secret_ref: str) -> int:
        now = self._now()
        with self._db.tx() as c:
            cur = c.execute(
                "INSERT INTO listing_drafts(user_id,connection_id,source_item_id,secret_ref,status,created_at,updated_at) "
                "VALUES (?,?,?,?,'draft',?,?)",
                (self.user_id, int(connection_id), str(source_item_id or "")[:128], str(secret_ref), now, now),
            )
            return int(cur.lastrowid)

    def listing_draft_get(self, draft_id: int) -> dict | None:
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT id,connection_id,source_item_id,secret_ref,fingerprint,status,playerok_item_id,safe_error,"
                "publish_state,published_at,created_at,updated_at "
                "FROM listing_drafts WHERE user_id=? AND id=? AND (? IS NULL OR connection_id=?)",
                (self.user_id, int(draft_id), *self._cxp),
            ).fetchone()
            return dict(row) if row else None

    def listing_draft_latest(self, statuses: tuple[str, ...] = ("draft",)) -> dict | None:
        safe = tuple(s for s in statuses if s in {"draft", "creating", "created", "unknown", "cancelled"})
        if not safe:
            return None
        padded = (*safe, *([""] * (5 - len(safe))))
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT id,connection_id,source_item_id,secret_ref,fingerprint,status,playerok_item_id,safe_error,"
                "publish_state,published_at,created_at,updated_at "
                "FROM listing_drafts WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND status IN (?,?,?,?,?) ORDER BY updated_at DESC LIMIT 1",
                (self.user_id, *self._cxp, *padded),
            ).fetchone()
            return dict(row) if row else None

    def listing_draft_update(self, draft_id: int, *, source_item_id: str | None = None,
                             secret_ref: str | None = None, fingerprint: str | None = None,
                             status: str | None = None, playerok_item_id: str | None = None,
                             safe_error: str | None = None, publish_state: str | None = None,
                             published_at: str | None = None, expected_status: str | None = None,
                             expected_secret_ref: str | None = None) -> bool:
        allowed = {"draft", "creating", "created", "unknown", "cancelled"}
        if status is not None and status not in allowed:
            raise ValueError("Некорректный статус черновика.")
        with self._db.tx() as c:
            return c.execute(
                "UPDATE listing_drafts SET source_item_id=COALESCE(?,source_item_id), "
                "secret_ref=COALESCE(?,secret_ref), fingerprint=COALESCE(?,fingerprint), "
                "status=COALESCE(?,status), playerok_item_id=COALESCE(?,playerok_item_id), "
                "safe_error=COALESCE(?,safe_error), publish_state=COALESCE(?,publish_state), "
                "published_at=COALESCE(?,published_at), updated_at=? "
                "WHERE id=? AND user_id=? AND (? IS NULL OR connection_id=?) AND (? IS NULL OR status=?) "
                "AND (? IS NULL OR secret_ref=?)",
                (source_item_id, secret_ref, fingerprint, status, playerok_item_id,
                 str(safe_error)[:500] if safe_error is not None else None, publish_state,
                 published_at, self._now(), int(draft_id), self.user_id, *self._cxp,
                 expected_status, expected_status, expected_secret_ref, expected_secret_ref),
            ).rowcount == 1

    def listing_draft_cancel(self, draft_id: int) -> bool:
        with self._db.tx() as c:
            return c.execute(
                "UPDATE listing_drafts SET status='cancelled',updated_at=? WHERE user_id=? AND id=? "
                "AND (? IS NULL OR connection_id=?) AND status='draft'",
                (self._now(), self.user_id, int(draft_id), *self._cxp),
            ).rowcount == 1

    def listing_recent_duplicate(self, fingerprint: str, since: str, exclude_id: int) -> dict | None:
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT id,status,playerok_item_id,updated_at FROM listing_drafts "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) AND fingerprint=? AND id<>? AND updated_at>=? "
                "AND status IN ('creating','created','unknown') ORDER BY updated_at DESC LIMIT 1",
                (self.user_id, *self._cxp, str(fingerprint), int(exclude_id), str(since)),
            ).fetchone()
            return dict(row) if row else None
