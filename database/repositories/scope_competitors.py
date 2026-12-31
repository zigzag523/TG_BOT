"""Данные одного пользователя `UserScope`: мониторинг конкурентов и правила переоценки.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

import json
import sqlite3


class ScopeCompetitorsMixin:
    """Мониторинг конкурентов и правила переоценки."""

    def competitor_watch_add(self, item_id: str, label: str, price: float, threshold_percent: float = 5.0,
                             *, own_item_id: str | None = None, floor: int | None = None) -> int | None:
        now = self._now()
        try:
            with self._db.tx() as c:
                existing = None
                if own_item_id is not None:
                    if not self.connection_id or not own_item_id or own_item_id == item_id or not floor:
                        raise ValueError("invalid_link")
                    existing = c.execute(
                        "SELECT id FROM competitor_price_watches WHERE user_id=? AND connection_id=? AND item_id=?",
                        (self.user_id, self.connection_id, item_id),
                    ).fetchone()
                if existing:
                    watch_id = existing["id"]
                else:
                    cur = c.execute(
                        "INSERT INTO competitor_price_watches(user_id,connection_id,item_id,label,threshold_percent,baseline_price,last_price,last_alert_price,last_checked_at,created_at,updated_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (self.user_id, self.connection_id, str(item_id), str(label or "")[:140], float(threshold_percent), float(price),
                         float(price), float(price), now, now, now),
                    )
                    watch_id = int(cur.lastrowid)
                    c.execute(
                        "INSERT INTO competitor_price_history(watch_id,user_id,connection_id,price,recorded_at) "
                        "VALUES (?,?,?,?,?)",
                        (watch_id, self.user_id, self.connection_id, float(price), now),
                    )
                if own_item_id is not None:
                    # UNIQUE(watch_id): never overwrite an existing pricing rule.
                    c.execute(
                        "INSERT INTO competitor_price_rules(user_id,connection_id,watch_id,own_item_id,"
                        "strategy,adjustment,min_price,auto_apply,created_at,updated_at) "
                        "VALUES (?,?,?,?,'match',0,?,0,?,?)",
                        (self.user_id, self.connection_id, watch_id, own_item_id, floor, now, now),
                    )
                return watch_id
        except sqlite3.IntegrityError:
            return None

    def competitor_price_snapshot(self, watch_id: int, price: float, recorded_at: str | None = None) -> bool:
        """Сохраняет только изменение цены; ограничивает историю последними 120 точками."""
        value = float(price)
        if value <= 0:
            return False
        at = str(recorded_at or self._now())
        with self._db.tx() as c:
            watch = c.execute(
                "SELECT id FROM competitor_price_watches WHERE id=? AND user_id=? "
                "AND (? IS NULL OR connection_id=?)",
                (int(watch_id), self.user_id, *self._cxp),
            ).fetchone()
            if watch is None:
                return False
            last = c.execute(
                "SELECT price FROM competitor_price_history WHERE watch_id=? AND user_id=? "
                "AND (? IS NULL OR connection_id=?) ORDER BY id DESC LIMIT 1",
                (int(watch_id), self.user_id, *self._cxp),
            ).fetchone()
            if last is not None and float(last["price"]) == value:
                return False
            c.execute(
                "INSERT INTO competitor_price_history(watch_id,user_id,connection_id,price,recorded_at) "
                "VALUES (?,?,?,?,?)",
                (int(watch_id), self.user_id, self.connection_id, value, at),
            )
            c.execute(
                "DELETE FROM competitor_price_history WHERE watch_id=? AND user_id=? AND id NOT IN "
                "(SELECT id FROM competitor_price_history WHERE watch_id=? AND user_id=? ORDER BY id DESC LIMIT 120)",
                (int(watch_id), self.user_id, int(watch_id), self.user_id),
            )
            return True

    def competitor_watch_history(self, watch_id: int, limit: int = 30) -> dict | None:
        """Возвращает историю только для наблюдения текущего пользователя/подключения."""
        with self._db.tx(write=False) as c:
            watch = c.execute(
                "SELECT id,item_id,label,baseline_price,last_price FROM competitor_price_watches "
                "WHERE id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                (int(watch_id), self.user_id, *self._cxp),
            ).fetchone()
            if watch is None:
                return None
            rows = [dict(r) for r in c.execute(
                "SELECT price,recorded_at FROM competitor_price_history WHERE watch_id=? AND user_id=? "
                "AND (? IS NULL OR connection_id=?) ORDER BY id DESC LIMIT ?",
                (int(watch_id), self.user_id, *self._cxp, max(1, min(int(limit), 120))),
            )]
            return {"watch": dict(watch), "points": list(reversed(rows))}

    def competitor_recent_points(self, watch_ids: list[int]) -> dict[int, list[dict]]:
        """Latest 12 points per visible watch in chronological order."""
        grouped: dict[int, list[dict]] = {}
        if not watch_ids or self.connection_id is None:
            return grouped
        ids = tuple(int(value) for value in watch_ids[:60])
        with self._db.tx(write=False) as c:
            for row in c.execute(
                "SELECT watch_id,price,recorded_at FROM ("
                "SELECT watch_id,price,recorded_at,id,"
                "ROW_NUMBER() OVER (PARTITION BY watch_id ORDER BY id DESC) AS position "
                "FROM competitor_price_history WHERE user_id=? AND connection_id=? "
                "AND watch_id IN (SELECT value FROM json_each(?))) WHERE position<=12 ORDER BY id",
                (self.user_id, self.connection_id, json.dumps(ids)),
            ):
                grouped.setdefault(row["watch_id"], []).append(
                    {"price": row["price"], "recorded_at": row["recorded_at"]})
        return grouped

    def competitor_comparison_binding(self) -> tuple | None:
        """Exact verified local comparison context (never return the reference to client)."""
        cid = self.connection_id
        if type(cid) is not int or cid <= 0:
            return None
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT pc.id,pc.connection_status,pc.playerok_account_id,pc.encrypted_credentials_reference,"
                " (SELECT COUNT(*) FROM playerok_connections p WHERE p.user_id=pc.user_id "
                " AND p.connection_status<>'disabled') AS candidates,"
                " CASE WHEN json_valid(s.settings_json) THEN json_type(s.settings_json,'$.active_connection_id') END AS selection_type,"
                " CASE WHEN json_valid(s.settings_json) THEN json_extract(s.settings_json,'$.active_connection_id') END AS selected"
                " FROM playerok_connections pc LEFT JOIN user_settings s ON s.user_id=pc.user_id"
                " WHERE pc.user_id=? AND pc.id=?", (self.user_id,cid)
            ).fetchone()
        if row is None or row["connection_status"] != "active":
            return None
        selection_type, selected = row["selection_type"], row["selected"]
        if not ((selection_type in (None,"null") and row["candidates"] == 1)
                or (selection_type == "integer" and type(selected) is int and selected == cid)):
            return None
        account, reference = row["playerok_account_id"], row["encrypted_credentials_reference"]
        if (not isinstance(account,str) or not account.strip() or account != account.strip()
                or not isinstance(reference,str) or not reference.strip() or reference != reference.strip()):
            return None
        return cid, account, reference, selection_type, selected

    def competitor_watches(self, limit: int = 50) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT id,item_id,label,threshold_percent,baseline_price,last_price,last_alert_price,last_auto_price,last_checked_at,enabled "
                "FROM competitor_price_watches WHERE user_id=? AND (? IS NULL OR connection_id=?) "
                "ORDER BY enabled DESC,updated_at DESC LIMIT ?",
                (self.user_id, *self._cxp, int(limit)),
            )]

    def competitor_watch_update(self, watch_id: int, *, price: float | None = None,
                                checked_at: str | None = None, alert_price: float | None = None,
                                auto_price: float | None = None, enabled: bool | None = None) -> bool:
        with self._db.tx() as c:
            return c.execute(
                "UPDATE competitor_price_watches SET last_price=COALESCE(?,last_price), "
                "last_checked_at=COALESCE(?,last_checked_at), "
                "last_alert_price=COALESCE(?,last_alert_price), enabled=COALESCE(?,enabled), updated_at=? "
                ",last_auto_price=COALESCE(?,last_auto_price) "
                "WHERE id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                (float(price) if price is not None else None, str(checked_at) if checked_at is not None else None,
                 float(alert_price) if alert_price is not None else None,
                 (1 if enabled else 0) if enabled is not None else None, self._now(),
                 float(auto_price) if auto_price is not None else None,
                 int(watch_id), self.user_id, *self._cxp),
            ).rowcount == 1

    def competitor_watch_remove(self, watch_id: int) -> bool:
        with self._db.tx() as c:
            return c.execute("DELETE FROM competitor_price_watches WHERE id=? AND user_id=? "
                             "AND (? IS NULL OR connection_id=?)",
                             (int(watch_id), self.user_id, *self._cxp)).rowcount == 1

    def competitor_price_rules(self) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute(
                "SELECT r.id,r.watch_id,r.own_item_id,r.strategy,r.adjustment,r.min_price,r.target_profit, "
                "r.auto_apply,r.max_drop_percent,r.max_daily_drop_percent,r.cooldown_minutes, "
                "r.updated_at FROM competitor_price_rules r JOIN competitor_price_watches w ON w.id=r.watch_id "
                "WHERE r.user_id=? AND (? IS NULL OR r.connection_id=?) AND w.user_id=? "
                "AND (? IS NULL OR w.connection_id=?) ORDER BY r.updated_at DESC LIMIT 100",
                (self.user_id, *self._cxp, self.user_id, *self._cxp),
            )]

    def competitor_price_rule_get(self, watch_id: int) -> dict | None:
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT id,watch_id,own_item_id,strategy,adjustment,min_price,target_profit,"
                "auto_apply,max_drop_percent,max_daily_drop_percent,cooldown_minutes,updated_at "
                "FROM competitor_price_rules WHERE watch_id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                (int(watch_id), self.user_id, *self._cxp),
            ).fetchone()
            return dict(row) if row else None

    def competitor_price_rule_save(self, watch_id: int, own_item_id: str, strategy: str,
                                   adjustment: int, min_price: int, target_profit: int | None,
                                   auto_apply: bool = False, max_drop_percent: int = 10,
                                   max_daily_drop_percent: int = 10, cooldown_minutes: int = 60) -> bool:
        if strategy not in {"undercut", "match"}:
            raise ValueError("Недопустимая стратегия цены.")
        if not 0 <= int(adjustment) <= 100000 or int(min_price) < 1:
            raise ValueError("Некорректные параметры цены.")
        if target_profit is not None and int(target_profit) < 0:
            raise ValueError("Целевая прибыль не может быть отрицательной.")
        if (not isinstance(auto_apply, bool)
                or any(isinstance(value, bool) or not isinstance(value, int) for value in
                       (max_drop_percent, max_daily_drop_percent, cooldown_minutes))
                or not 1 <= max_drop_percent <= 25
                or not 1 <= max_daily_drop_percent <= 25
                or not 15 <= cooldown_minutes <= 1440):
            raise ValueError("Некорректные параметры авторепрайсинга.")
        now = self._now()
        with self._db.tx() as c:
            watch = c.execute(
                "SELECT id FROM competitor_price_watches WHERE id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                (int(watch_id), self.user_id, *self._cxp),
            ).fetchone()
            if watch is None:
                return False
            c.execute(
                "INSERT INTO competitor_price_rules(user_id,connection_id,watch_id,own_item_id,strategy,adjustment,min_price,target_profit,auto_apply,max_drop_percent,max_daily_drop_percent,cooldown_minutes,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(watch_id) DO UPDATE SET "
                "own_item_id=excluded.own_item_id,strategy=excluded.strategy,adjustment=excluded.adjustment, "
                "min_price=excluded.min_price,target_profit=excluded.target_profit,"
                "auto_apply=excluded.auto_apply,max_drop_percent=excluded.max_drop_percent,"
                "max_daily_drop_percent=excluded.max_daily_drop_percent,cooldown_minutes=excluded.cooldown_minutes,"
                "updated_at=excluded.updated_at "
                "WHERE competitor_price_rules.user_id=excluded.user_id "
                "AND COALESCE(competitor_price_rules.connection_id,0)=COALESCE(excluded.connection_id,0)",
                (self.user_id, self.connection_id, int(watch_id), str(own_item_id)[:128], strategy,
                 int(adjustment), int(min_price), int(target_profit) if target_profit is not None else None,
                 int(auto_apply), int(max_drop_percent), int(max_daily_drop_percent), int(cooldown_minutes), now, now),
            )
            saved = c.execute(
                "SELECT 1 FROM competitor_price_rules WHERE watch_id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                (int(watch_id), self.user_id, *self._cxp),
            ).fetchone()
            return saved is not None

    def competitor_auto_reprice_history(self, item_id: str, since: str) -> list[dict]:
        """Applied auto-reprice rows only; used for rolling 24h budget and cooldown guards."""
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute(
                "SELECT old_price,new_price,created_at,updated_at FROM price_changes "
                "WHERE user_id=? AND item_id=? AND (? IS NULL OR connection_id=?) "
                "AND reason='competitor_auto_reprice' AND status='applied' AND updated_at>=? "
                "ORDER BY updated_at ASC,id ASC LIMIT 100",
                (self.user_id, str(item_id)[:128], *self._cxp, str(since)),
            )]

    def competitor_price_rule_remove(self, watch_id: int) -> bool:
        with self._db.tx() as c:
            return c.execute(
                "DELETE FROM competitor_price_rules WHERE watch_id=? AND user_id=? AND (? IS NULL OR connection_id=?)",
                (int(watch_id), self.user_id, *self._cxp),
            ).rowcount == 1
