"""Exact-owner local manual calendar, scoped transaction and revision CAS."""
from __future__ import annotations

from datetime import timezone
import json
from core.event_calendar import CALENDAR_SLOTS, calendar_entry


class ScopeEventCalendarMixin:
    def _calendar_binding(self, c, binding, required_features=("sales_stats",)):
        # Recheck grant and exact selection inside the same transaction. The
        # opaque ref is only compared in SQL, never returned or decrypted.
        if self.connection_id is None or binding["connection_id"] != self.connection_id:
            raise PermissionError()
        owner = c.execute("SELECT id AS user_id,telegram_id FROM users WHERE id=? AND status='active'", (self.user_id,)).fetchone()
        if owner is None or owner["telegram_id"] != binding["actor"] or binding["user_id"] != self.user_id:
            raise PermissionError()
        if not binding["service_owner"]:
            now = self._now()
            grant = c.execute("SELECT plan,enabled_features FROM subscriptions WHERE user_id=? "
                              "AND status='active' AND starts_at<=? AND expires_at>? ORDER BY expires_at DESC LIMIT 1",
                              (self.user_id, now, now)).fetchone()
            if grant is None or grant["plan"] != binding["plan"] or not set(required_features).issubset(json.loads(grant["enabled_features"])):
                raise PermissionError()
        row = c.execute("SELECT settings_json FROM user_settings WHERE user_id=?", (self.user_id,)).fetchone()
        settings = json.loads(row["settings_json"]) if row else {}
        if settings.get("stats_visible", True) is False:
            raise PermissionError()
        chosen = settings.get("active_connection_id")
        if chosen is None:
            ids = c.execute("SELECT id FROM playerok_connections WHERE user_id=? AND connection_status<>'disabled' LIMIT 2",
                            (self.user_id,)).fetchall()
            if len(ids) != 1 or ids[0]["id"] != self.connection_id:
                raise PermissionError()
        elif type(chosen) is not int or chosen != self.connection_id:
            raise PermissionError()
        if not c.execute("SELECT 1 FROM playerok_connections WHERE user_id=? AND id=? AND connection_status='active' "
                         "AND playerok_account_id=? AND encrypted_credentials_reference=? "
                         "AND trim(playerok_account_id)=playerok_account_id AND playerok_account_id<>'' "
                         "AND trim(encrypted_credentials_reference)<>''",
                         (self.user_id, self.connection_id, binding["account_id"], binding["credentials_ref"])).fetchone():
            raise PermissionError()

    def _calendar_rows(self, c, binding):
        rows = c.execute("SELECT slot,revision,title,category,event_date,source_url,updated_at FROM seller_event_calendar "
                         "WHERE user_id=? AND connection_id=? AND account_id=? ORDER BY slot",
                         (self.user_id, self.connection_id, binding["account_id"])).fetchall()
        by_slot = {row["slot"]: row for row in rows}
        return [{"slot": slot, "revision": row["revision"] if row is not None else 0,
                 "event": ({key: row[key] for key in ("title", "category", "event_date", "source_url", "updated_at")}
                           if row is not None and row["title"] is not None else None)}
                for slot in range(1, CALENDAR_SLOTS + 1) for row in (by_slot.get(slot),)]

    def seller_calendar_rows(self, binding):
        with self._db.tx(write=False) as c:
            self._calendar_binding(c, binding)
            return self._calendar_rows(c, binding)

    def seller_calendar_validate_binding(self, binding):
        with self._db.tx(write=False) as c:
            self._calendar_binding(c, binding)

    def seller_calendar_set(self, binding, slot: int, revision: int, event):
        if type(slot) is not int or not 1 <= slot <= CALENDAR_SLOTS or type(revision) is not int or not 0 <= revision < 2**63-1:
            raise ValueError("invalid_calendar_slot")
        with self._db.tx() as c:
            self._calendar_binding(c, binding)
            # A date may become past while the seller is editing. Validate
            # against today's UTC date again under the write transaction.
            entry = calendar_entry(event, self._repo.clock().astimezone(timezone.utc).date())
            scope = (self.user_id, self.connection_id, binding["account_id"])
            row = c.execute("SELECT revision,title,category,event_date,source_url FROM seller_event_calendar "
                            "WHERE user_id=? AND connection_id=? AND account_id=? AND slot=?", (*scope, slot)).fetchone()
            current = row["revision"] if row else 0
            if revision != current:
                raise ValueError("stale_calendar_event")
            if entry is not None and c.execute("SELECT 1 FROM seller_event_calendar WHERE user_id=? AND connection_id=? "
                    "AND account_id=? AND slot<>? AND title=? AND category=? AND event_date=? AND source_url=?",
                    (*scope, slot, entry["title"], entry["category"], entry["event_date"], entry["source_url"])).fetchone():
                raise ValueError("duplicate_calendar_event")
            previous = ({key: row[key] for key in ("title","category","event_date","source_url")}
                        if row and row["title"] is not None else None)
            if previous != entry:
                values = tuple(entry[key] for key in ("title","category","event_date","source_url")) if entry else (None,)*4
                c.execute("INSERT INTO seller_event_calendar(user_id,connection_id,account_id,slot,revision,title,category,"
                          "event_date,source_url,actor_telegram_id,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
                          "ON CONFLICT(user_id,connection_id,account_id,slot) DO UPDATE SET revision=excluded.revision,"
                          "title=excluded.title,category=excluded.category,event_date=excluded.event_date,"
                          "source_url=excluded.source_url,actor_telegram_id=excluded.actor_telegram_id,updated_at=excluded.updated_at",
                          (*scope, slot, current+1, *values, binding["actor"], self._now()))
            return self._calendar_rows(c, binding)
