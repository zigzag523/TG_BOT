"""Данные одного пользователя `UserScope`: кеш публичного каталога, items_cache и разметка карточек.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

from datetime import datetime
from datetime import timedelta
import json
import math

from .support import (
    iso,
    parse_iso,
    utcnow,
)

# Existing analytics catalog snapshot reuse window. Here this is solely an
# observation-age comparison, never proof of current catalog completeness.
CATALOG_OBSERVATION_WINDOW_SECONDS = 1800


def _valid_catalog_observation(value: object, as_of: datetime) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = parse_iso(value)
        return parsed if iso(parsed) == value and parsed <= as_of else None
    except (TypeError, ValueError, OverflowError):
        return None


class ScopeCatalogMixin:
    """Кеш публичного каталога, items_cache и разметка карточек."""

    def catalog_cache_get(self, cache_key: str, ttl_seconds: int = 900) -> dict | None:
        if self.connection_id is None:
            return None
        safe_ttl = max(30, min(int(ttl_seconds), 86400))
        try:
            cutoff = iso(datetime.fromisoformat(self._now().replace("Z", "+00:00")) - timedelta(seconds=safe_ttl))
        except (TypeError, ValueError):
            cutoff = iso(utcnow() - timedelta(seconds=safe_ttl))
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT payload_json FROM playerok_catalog_cache WHERE user_id=? AND connection_id=? "
                "AND cache_key=? AND cached_at>=?",
                (self.user_id, self.connection_id, str(cache_key)[:240], cutoff),
            ).fetchone()
        if row is None:
            return None
        try:
            value = json.loads(row["payload_json"])
            return value if isinstance(value, dict) else None
        except (TypeError, json.JSONDecodeError):
            return None

    def catalog_cache_put(self, cache_key: str, payload: dict) -> None:
        if self.connection_id is None or not isinstance(payload, dict):
            return
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(raw.encode("utf-8")) > 400_000:
            return
        with self._db.tx() as c:
            c.execute(
                "INSERT INTO playerok_catalog_cache(user_id,connection_id,cache_key,payload_json,cached_at) "
                "VALUES (?,?,?,?,?) ON CONFLICT(user_id,connection_id,cache_key) DO UPDATE SET "
                "payload_json=excluded.payload_json,cached_at=excluded.cached_at",
                (self.user_id, self.connection_id, str(cache_key)[:240], raw, self._now()),
            )
            try:
                prune_before = iso(datetime.fromisoformat(self._now().replace("Z", "+00:00")) - timedelta(days=7))
            except (TypeError, ValueError):
                prune_before = iso(utcnow() - timedelta(days=7))
            c.execute(
                "DELETE FROM playerok_catalog_cache WHERE user_id=? AND connection_id=? AND cached_at<?",
                (self.user_id, self.connection_id, prune_before),
            )

    def items_cache_clock(self) -> str:
        return self._now()

    def items_cache_known(self) -> dict[str, str | None]:
        with self._db.tx(write=False) as c:
            return {r["item_id"]: r["approval_date"] for r in c.execute(
                "SELECT item_id, approval_date FROM items_cache WHERE user_id=? AND (? IS NULL OR connection_id = ?)", (self.user_id, *self._cxp))}

    def items_cache_names(self, item_ids: list[str]) -> dict[str, str]:
        """Returns cached own-item names for this connection; no external IDs are accepted as scope."""
        ids = list(dict.fromkeys(str(value).strip()[:128] for value in item_ids if str(value).strip()))[:200]
        if not ids:
            return {}
        requested = set(ids)
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT item_id,name FROM items_cache WHERE user_id=? AND (? IS NULL OR connection_id=?)",
                (self.user_id, *self._cxp),
            ).fetchall()
        return {str(row["item_id"]): str(row["name"] or "")
                for row in rows if str(row["item_id"]) in requested}

    def items_cache_search(self, query: str, limit: int = 20) -> list[dict]:
        """Search own cached listings by Unicode casefolded title, scoped to the active connection."""
        needle = " ".join(str(query or "").split()).casefold()
        if len(needle) < 2:
            return []
        bounded = max(1, min(int(limit), 50))
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT item_id AS id,name,price,status FROM items_cache "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) ORDER BY name COLLATE NOCASE,item_id",
                (self.user_id, *self._cxp),
            ).fetchall()
        matches = []
        for row in rows:
            value = dict(row)
            if needle in str(value.get("name") or "").casefold():
                matches.append(value)
                if len(matches) >= bounded:
                    break
        return matches

    def _catalog_raw_observations(self, c, item_id: str, limit: int = 2):
        """Shared grouped raw evidence; contradictory rows remain unknown."""
        return c.execute(
            "SELECT collected_at,COUNT(*) AS n,COUNT(price) AS price_n,"
            " MIN(price) AS price_min,MAX(price) AS price_max,"
            " MIN(status) AS status_min,MAX(status) AS status_max"
            " FROM item_metric_snapshots WHERE user_id=? AND connection_id=? AND item_id=?"
            " GROUP BY collected_at ORDER BY collected_at DESC LIMIT ?",
            (self.user_id, self.connection_id, item_id, limit),
        ).fetchall()

    @staticmethod
    def _catalog_observation_values(row):
        value = row["price_min"]
        price = (value if row["n"] == row["price_n"] and value == row["price_max"]
                 and type(value) in (int, float) and math.isfinite(value) and value >= 0 else None)
        value = row["status_min"]
        known = {"APPROVED", "EXPIRED", "DRAFT", "SOLD", "PENDING_APPROVAL",
                 "PENDING_MODERATION", "DECLINED", "BLOCKED"}
        status = value if value == row["status_max"] and value in known else None
        return {"price": price, "status": status}

    def _catalog_record_comparison(self, c, item_id: str, as_of: datetime) -> dict:
        """Compare two stored raw observations, never infer a marketplace event."""
        rows = self._catalog_raw_observations(c, item_id)
        result = {"item_id": item_id, "source": "local_raw_snapshots",
                  "state": "insufficient", "previous_at": None, "latest_at": None,
                  "price": {"state": "unknown"}, "status": {"state": "unknown"}}
        if len(rows) != 2:
            return result
        latest, previous = rows
        newest = _valid_catalog_observation(latest["collected_at"], as_of)
        oldest = _valid_catalog_observation(previous["collected_at"], as_of)
        if newest is None or oldest is None or oldest >= newest:
            return result
        result.update(state="compared", previous_at=iso(oldest), latest_at=iso(newest))

        old_values, new_values = self._catalog_observation_values(previous), self._catalog_observation_values(latest)
        for field in ("price", "status"):
            old, new = old_values[field], new_values[field]
            if old is not None and new is not None:
                result[field] = {"state": "changed" if old != new else "same",
                                 "previous": old, "latest": new}
        return result

    def items_cache_search_snapshot(self, query: str, *, limit: int = 50,
                                    include_observations: bool = True) -> dict:
        """Bounded, read-only search of the exact store's synchronized cache."""
        if self.connection_id is None:
            raise ValueError("connection_required")
        needle = " ".join(query.split()).casefold()
        if not 2 <= len(needle) <= 128 or type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("invalid_catalog_query")
        statuses = ("APPROVED", "EXPIRED", "DRAFT", "SOLD")
        # One bounded aggregate over the same exact store/status rows already
        # counted by #76; one timestamp validation per row, constant memory.
        as_of = parse_iso(self._now())

        class ObservationSummary:
            def __init__(self):
                self.recent = self.older = self.unknown = 0
                self.oldest = self.newest = None

            def step(self, value):
                observed = _valid_catalog_observation(value, as_of)
                if observed is None:
                    self.unknown += 1
                    return
                if (as_of - observed).total_seconds() <= CATALOG_OBSERVATION_WINDOW_SECONDS:
                    self.recent += 1
                else:
                    self.older += 1
                self.oldest = min(self.oldest, observed) if self.oldest else observed
                self.newest = max(self.newest, observed) if self.newest else observed

            def finalize(self):
                return json.dumps({
                    "recent_count": self.recent, "older_count": self.older, "unknown_count": self.unknown,
                    "oldest_at": iso(self.oldest) if self.oldest else None,
                    "newest_at": iso(self.newest) if self.newest else None,
                })

        with self._db.tx(write=False) as c:
            # SQLite NOCASE does not fold Cyrillic; keep the existing Unicode behavior.
            c.create_function("catalog_casefold", 1, lambda v: str(v or "").casefold(), deterministic=True)
            c.create_aggregate("catalog_observation_summary", 1, ObservationSummary)
            rows = c.execute(
                "SELECT item_id AS id,name,status,price,synced_at FROM items_cache "
                "WHERE user_id=? AND connection_id=? AND status IN (?,?,?,?) "
                "AND (catalog_casefold(item_id)=? OR instr(catalog_casefold(name),?)>0) "
                "ORDER BY (catalog_casefold(item_id)=?) DESC,catalog_casefold(name),item_id LIMIT ?",
                (self.user_id, self.connection_id, *statuses, needle, needle, needle, limit + 1),
            ).fetchall()
            counts = c.execute(
                "SELECT COUNT(*) AS count,catalog_observation_summary(synced_at) AS observation_summary FROM items_cache "
                "WHERE user_id=? AND connection_id=? AND status IN (?,?,?,?)",
                (self.user_id, self.connection_id, *statuses),
            ).fetchone()
            # This recorded marker is historical, not a current completeness
            # certificate. Read only the exact account bucket in this snapshot.
            marker = c.execute(
                "SELECT CASE WHEN json_valid(settings_json) THEN json_extract(settings_json,?) END AS marker "
                "FROM user_settings WHERE user_id=?",
                (f'$.accounts."{self.connection_id}".own_items_catalog_synced_at', self.user_id),
            ).fetchone()
            # Only a single exact ID hit, and only the owner authorization
            # projection. No scan of histories for broad name searches.
            exact = [row["id"] for row in rows if str(row["id"]).casefold() == needle]
            comparison = (self._catalog_record_comparison(c, exact[0], as_of)
                          if include_observations and len(exact) == 1
                          else None)
        observed = json.loads(counts["observation_summary"]) if counts["observation_summary"] else {
            "recent_count": 0, "older_count": 0, "unknown_count": 0, "oldest_at": None, "newest_at": None,
        }
        items = [dict(row) for row in rows[:limit]]
        for item in items:
            if _valid_catalog_observation(item["synced_at"], as_of) is None:
                item["synced_at"] = None
        last_full = _valid_catalog_observation(marker["marker"], as_of) if marker else None
        result = {"items": items, "truncated": len(rows) > limit, "cached_count": counts["count"],
                  "newest_row_at": observed["newest_at"], "statuses": list(statuses), "limit": limit,
                  "last_full_sync_at": iso(last_full) if last_full else None}
        if comparison is not None:
            result["record_comparison"] = comparison
        if include_observations:
            result["catalog_observations"] = {
                **observed, "as_of": iso(as_of), "age_window_seconds": CATALOG_OBSERVATION_WINDOW_SECONDS,
                "current_coverage": "unknown", "last_attempt": "unknown",
            }
        return result

    def items_cache_upsert(self, rows: list[dict]) -> None:
        if not rows:
            return
        now = self._now()
        with self._db.tx() as c:
            c.executemany(
                "INSERT INTO items_cache(user_id,item_id,name,price,status,approval_date,synced_at,connection_id,created_at,photo_url) "
                "VALUES (?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(user_id, COALESCE(connection_id, 0), item_id) DO UPDATE SET name=excluded.name, "
                "price=excluded.price, status=excluded.status, "
                "approval_date=COALESCE(excluded.approval_date, items_cache.approval_date), "
                "created_at=COALESCE(excluded.created_at, items_cache.created_at), "
                "photo_url=excluded.photo_url, synced_at=excluded.synced_at",
                [(self.user_id, str(r["id"]), str(r.get("name") or "Без названия"),
                  r.get("price"), str(r.get("status") or ""), r.get("approval_date"), now, self.connection_id,
                  r.get("created_at"), r.get("photo_url")) for r in rows])

    def items_cache_prune(self, status: str, before_iso: str) -> int:
        with self._db.tx() as c:
            return c.execute("DELETE FROM items_cache WHERE user_id=? AND (? IS NULL OR connection_id = ?) AND status=? AND synced_at<?",
                             (self.user_id, *self._cxp, status, before_iso)).rowcount

    def items_cache_old(self, status: str, cutoff_iso: str, limit: int) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT item_id AS id, name, approval_date FROM items_cache WHERE user_id=? AND (? IS NULL OR connection_id = ?) AND status=? "
                "AND approval_date IS NOT NULL AND approval_date<=? ORDER BY approval_date LIMIT ?",
                (self.user_id, *self._cxp, status, cutoff_iso, limit))]

    def items_cache_count(self, status: str | None = None) -> int:
        with self._db.tx(write=False) as c:
            if status:
                return c.execute("SELECT COUNT(*) FROM items_cache WHERE user_id=? AND (? IS NULL OR connection_id = ?) AND status=?",
                                 (self.user_id, *self._cxp, status)).fetchone()[0]
            return c.execute("SELECT COUNT(*) FROM items_cache WHERE user_id=? AND (? IS NULL OR connection_id = ?)", (self.user_id, *self._cxp)).fetchone()[0]

    def items_cache_list(self) -> list[dict]:
        """Полный локальный каталог текущего аккаунта для быстрой аналитики."""
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT item_id AS id,name,price,status,approval_date,created_at,photo_url "
                "FROM items_cache WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "ORDER BY item_id",
                (self.user_id, *self._cxp),
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _organization_row(row) -> dict | None:
        if row is None:
            return None
        item = dict(row)
        try:
            tags = json.loads(item.pop("tags_json", "[]"))
        except (TypeError, ValueError):
            tags = []
        item["tags"] = [str(tag)[:32] for tag in tags if isinstance(tag, str)][:12] if isinstance(tags, list) else []
        item["favorite"] = bool(item.get("favorite"))
        return item

    def item_organization_map(self, item_ids: list[str]) -> dict[str, dict]:
        ids = list(dict.fromkeys(str(value)[:128] for value in item_ids if value))[:100]
        if not ids:
            return {}
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT item_id,name,folder,tags_json,favorite,note FROM item_organization "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "AND item_id IN (SELECT CAST(value AS TEXT) FROM json_each(?))",
                (self.user_id, *self._cxp, json.dumps(ids, ensure_ascii=False)),
            ).fetchall()
        return {str(row["item_id"]): self._organization_row(row) for row in rows}

    def catalog_page_favorites(self, item_ids: list[str]) -> set[str]:
        """Exact-store projection; do not load notes, names, tags or legacy rows."""
        if self.connection_id is None or self.connection_id <= 0:
            raise PermissionError("Требуется проверенный магазин.")
        ids = list(dict.fromkeys(item_ids))[:24]
        if not ids:
            return set()
        with self._db.tx(write=False) as c:
            return {str(row["item_id"]) for row in c.execute(
                "SELECT item_id FROM item_organization WHERE user_id=? AND connection_id=? "
                "AND favorite=1 AND item_id IN (SELECT CAST(value AS TEXT) FROM json_each(?))",
                (self.user_id, self.connection_id, json.dumps(ids, ensure_ascii=False)),
            )}

    def item_organization_get(self, item_id: str) -> dict | None:
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT item_id,name,folder,tags_json,favorite,note,created_at,updated_at FROM item_organization "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) AND item_id=? LIMIT 1",
                (self.user_id, *self._cxp, str(item_id)[:128]),
            ).fetchone()
        return self._organization_row(row)

    def item_organization_save(self, item_id: str, name: str, folder: str, tags: list[str], note: str,
                               favorite: bool | None = None) -> dict:
        item_id = str(item_id).strip()[:128]
        if not item_id:
            raise ValueError("Не указан ID карточки.")
        existing = self.item_organization_get(item_id)
        is_favorite = bool(existing.get("favorite")) if existing and favorite is None else bool(favorite)
        now = self._now()
        safe_tags = list(dict.fromkeys(str(tag).strip()[:32] for tag in tags if str(tag).strip()))[:12]
        with self._db.tx() as c:
            c.execute(
                "INSERT INTO item_organization(user_id,connection_id,item_id,name,folder,tags_json,favorite,note,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET name=excluded.name,folder=excluded.folder, "
                "tags_json=excluded.tags_json,favorite=excluded.favorite,note=excluded.note,updated_at=excluded.updated_at",
                (self.user_id, self.connection_id, item_id, str(name or "")[:140], str(folder or "")[:40],
                 json.dumps(safe_tags, ensure_ascii=False), int(is_favorite), str(note or "")[:300], now, now),
            )
        return self.item_organization_get(item_id) or {}

    def item_organization_toggle_favorite(self, item_id: str, name: str = "") -> bool:
        existing = self.item_organization_get(item_id)
        new_value = not bool(existing and existing.get("favorite"))
        self.item_organization_save(
            item_id, name or (existing or {}).get("name", ""),
            (existing or {}).get("folder", ""), (existing or {}).get("tags", []),
            (existing or {}).get("note", ""), favorite=new_value,
        )
        return new_value

    def item_organization_list(self, *, favorites_only: bool = False, folder: str | None = None,
                               limit: int = 40) -> list[dict]:
        selected_folder = str(folder)[:40] if folder is not None else None
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT o.item_id,COALESCE(NULLIF(o.name,''),i.name,'') AS name,o.folder,o.tags_json,o.favorite,o.note,o.updated_at, "
                "i.price,i.status,i.created_at,i.approval_date FROM item_organization o "
                "LEFT JOIN items_cache i ON i.user_id=o.user_id AND i.item_id=o.item_id "
                "AND COALESCE(i.connection_id,0)=COALESCE(o.connection_id,0) "
                "WHERE o.user_id=? AND (? IS NULL OR o.connection_id=?) "
                "AND (?=0 OR o.favorite=1) AND (? IS NULL OR o.folder=?) "
                "ORDER BY o.favorite DESC,o.folder,o.updated_at DESC LIMIT ?",
                (self.user_id, *self._cxp, int(favorites_only), selected_folder, selected_folder,
                 max(1, min(int(limit), 100))),
            ).fetchall()
        return [self._organization_row(row) for row in rows]

    def item_organization_folders(self) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute(
                "SELECT folder,COUNT(*) AS count,SUM(favorite) AS favorites FROM item_organization "
                "WHERE user_id=? AND (? IS NULL OR connection_id=?) AND folder<>'' "
                "GROUP BY folder ORDER BY folder LIMIT 40",
                (self.user_id, *self._cxp),
            )]
