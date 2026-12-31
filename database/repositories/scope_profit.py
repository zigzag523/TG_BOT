"""Данные одного пользователя `UserScope`: прибыль, себестоимость и кеш каталога.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json

from .support import DealNotFound

class ScopeProfitMixin:
    """Прибыль, себестоимость и кеш каталога."""

    def set_profit(self, deal_id: int, cost_price: float) -> float:
        cost = float(cost_price)
        if not cost >= 0 or cost == float("inf"):
            raise ValueError("Себестоимость должна быть неотрицательным числом.")
        with self._db.tx() as c:
            r = c.execute("SELECT price FROM deals WHERE user_id = ? AND id = ? AND (? IS NULL OR connection_id = ?)",
                          (self.user_id, deal_id, *self._cxp)).fetchone()
            if r is None:
                raise DealNotFound("Сделка не найдена.")
            if r["price"] is None:
                raise ValueError("У сделки неизвестна цена — прибыль не считается.")
            profit = r["price"] - cost
            c.execute(
                "INSERT INTO profit_records(user_id, deal_id, cost_price, profit) VALUES (?,?,?,?) "
                "ON CONFLICT(deal_id) DO UPDATE SET cost_price = excluded.cost_price, profit = excluded.profit, "
                "is_default = 0, cost_version_id = NULL, cost_event_at = NULL WHERE profit_records.user_id = excluded.user_id",
                (self.user_id, deal_id, cost, profit))
            return profit

    def get_profit(self, deal_id: int) -> dict | None:
        with self._db.tx(write=False) as c:
            r = c.execute(
                "SELECT p.deal_id,p.cost_price,p.profit FROM profit_records p JOIN deals d "
                "ON d.id=p.deal_id AND d.user_id=p.user_id WHERE p.user_id=? AND p.deal_id=? "
                "AND (? IS NULL OR d.connection_id=?)",
                (self.user_id, deal_id, *self._cxp),
            ).fetchone()
            return dict(r) if r else None

    def list_profit(self) -> list[dict]:
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute(
                "SELECT p.deal_id,p.cost_price,p.profit FROM profit_records p JOIN deals d "
                "ON d.id=p.deal_id AND d.user_id=p.user_id WHERE p.user_id=? "
                "AND (? IS NULL OR d.connection_id=?) ORDER BY p.deal_id",
                (self.user_id, *self._cxp))]

    def set_catalog_item_cost_default(self, item_id: str, cost_price_rub: float,
                                      source_amount: float, source_currency: str,
                                      fx_rate: float | None = None) -> None:
        """Запоминает себестоимость новой карточки в рамках конкретного подключения."""
        item = str(item_id).strip()
        currency = str(source_currency).upper()
        values = (float(cost_price_rub), float(source_amount))
        if self.connection_id is None or not item or len(item) > 128 or currency not in {"RUB", "USDT"}:
            raise ValueError("Некорректная себестоимость товара.")
        if any(not (v >= 0 and v < 1e12) for v in values):
            raise ValueError("Себестоимость должна быть неотрицательной.")
        rate = float(fx_rate) if fx_rate is not None else None
        if rate is not None and not (0 < rate < 1e9):
            raise ValueError("Некорректный курс пересчёта.")
        with self._db.tx() as c:
            self._write_item_cost(c, item, values[0], values[1], currency, rate)

    def _write_item_cost(self, c, item, rub, amount, currency, rate):
        c.execute(
            "INSERT INTO playerok_item_cost_defaults(user_id,connection_id,item_id,cost_price_rub,source_amount,source_currency,fx_rate,updated_at) "
            "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(user_id,connection_id,item_id) DO UPDATE SET "
            "cost_price_rub=excluded.cost_price_rub,source_amount=excluded.source_amount,"
            "source_currency=excluded.source_currency,fx_rate=excluded.fx_rate,updated_at=excluded.updated_at",
            (self.user_id, self.connection_id, item, rub, amount, currency, rate, self._now()),
        )
        self._append_cost_version(c, item, rub)

    def set_shop_sale_cost(self, telegram_id: int, expected_account: str, rub: float | None) -> None:
        """Owner opt-in only. Never trust the first-shop fallback from active_connection_id."""
        if not self.connection_id or not expected_account or (rub is not None and
                (type(rub) not in (int, float) or not 0 <= rub <= 1e9)):
            raise ValueError("invalid_shop_cost")
        with self._db.tx() as c:
            row = c.execute(
                "SELECT s.settings_json FROM users u JOIN user_settings s ON s.user_id=u.id "
                "JOIN playerok_connections p ON p.user_id=u.id "
                "WHERE u.id=? AND u.telegram_id=? AND u.status='active' AND p.id=? AND p.playerok_account_id=?",
                (self.user_id, telegram_id, self.connection_id, expected_account),
            ).fetchone()
            selected = json.loads(row["settings_json"]).get("active_connection_id") if row else None
            if type(selected) is not int or selected != self.connection_id:
                raise ValueError("stale_shop")
            self._append_cost_version(c, "", rub, general=True)

    def _append_cost_version(self, c, item, rub, *, general=False):
        if item.startswith("catalog:"):  # Template key, not a sold listing.
            return
        if not general and not item.strip():
            raise ValueError("invalid_cost_item")
        effective = self._repo.clock().astimezone(timezone.utc).isoformat(timespec="microseconds")
        written = c.execute(
            "INSERT INTO item_cost_versions(user_id,connection_id,account_id,item_id,effective_at,cost_price_rub,is_general) "
            "SELECT user_id,id,playerok_account_id,?,?,?,? FROM playerok_connections "
            "WHERE user_id=? AND id=? AND connection_status='active' AND trim(playerok_account_id)<>''",
            (item, effective, rub, int(general), self.user_id, self.connection_id),
        )
        if written.rowcount != 1:
            raise ValueError("inactive_shop")

    def _capture_sale_cost(self, c, deal_id, item_id, confirmed_at):
        """Called only on first live confirmation, in the deal write transaction."""
        if not self.connection_id or not str(item_id or "").strip() or not confirmed_at:
            return
        try:
            event = (confirmed_at if isinstance(confirmed_at, datetime) else
                     datetime.fromisoformat(str(confirmed_at).replace("Z", "+00:00")))
            if event.tzinfo is None or event > self._repo.clock():
                return
            stamp = event.astimezone(timezone.utc).isoformat(timespec="microseconds")
        except (TypeError, ValueError, OverflowError):
            return
        # Match the persisted item too. A conflicting confirmation must not
        # attach the cost of a different listing to an existing PAID deal.
        c.execute(
            """
            INSERT INTO profit_records(user_id, deal_id, cost_price, profit, cost_version_id, cost_event_at, is_default)
            SELECT d.user_id, d.id, v.cost_price_rub, d.price-v.cost_price_rub, v.id, ?, v.is_general
            FROM deals d JOIN playerok_connections p ON p.user_id=d.user_id AND p.id=d.connection_id
            -- Select IDs before testing cost. An explicit item clear blocks the shop fallback.
            JOIN item_cost_versions v ON v.id=COALESCE(
                (SELECT id FROM item_cost_versions
                 WHERE user_id=d.user_id AND connection_id=d.connection_id AND account_id=p.playerok_account_id
                   AND item_id=d.item_id AND is_general=0 AND effective_at<=?
                 ORDER BY effective_at DESC, id DESC LIMIT 1),
                (SELECT id FROM item_cost_versions
                 WHERE user_id=d.user_id AND connection_id=d.connection_id AND account_id=p.playerok_account_id
                   AND item_id='' AND is_general=1 AND effective_at<=?
                 ORDER BY effective_at DESC, id DESC LIMIT 1)
            )
            WHERE d.user_id=? AND d.connection_id=? AND d.id=? AND d.item_id=?
              AND p.connection_status='active' AND d.category='success'
              AND d.price IS NOT NULL AND v.cost_price_rub IS NOT NULL
            ON CONFLICT(deal_id) DO NOTHING
            """,
            (stamp, stamp, stamp, self.user_id, self.connection_id, deal_id, item_id),
        )

    def apply_cost_preview(self, rows: list[dict]) -> None:
        """Compare and write all approved values under one SQLite write lock."""
        if not self.connection_id or not 1 <= len(rows) <= 20:
            raise ValueError("invalid_cost_batch")
        with self._db.tx() as c:
            for row in rows:
                key = (self.user_id, self.connection_id, row["id"])
                current = c.execute(
                    "SELECT item_id,cost_price_rub,source_amount,source_currency,fx_rate,updated_at "
                    "FROM playerok_item_cost_defaults WHERE user_id=? AND connection_id=? AND item_id=?", key,
                ).fetchone()
                if (dict(current) if current else None) != row["before"]:
                    raise ValueError("stale_cost")
                value = row["cost_price"]
                if not 0 <= value < 1e12:
                    raise ValueError("invalid_cost")
                self._write_item_cost(c, row["id"], value, value, "RUB", None)

    def catalog_item_cost_defaults(self) -> dict[str, float]:
        if self.connection_id is None:
            return {}
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT item_id,cost_price_rub FROM playerok_item_cost_defaults WHERE user_id=? AND connection_id=?",
                (self.user_id, self.connection_id),
            ).fetchall()
        return {str(row["item_id"]): float(row["cost_price_rub"]) for row in rows}

    def clear_catalog_item_cost_default(self, item_id: str) -> bool:
        """Удаляет себестоимость карточки только в текущем подключении Playerok."""
        item = str(item_id or "").strip()
        if self.connection_id is None or not item or len(item) > 128:
            return False
        with self._db.tx() as c:
            cur = c.execute(
                "DELETE FROM playerok_item_cost_defaults WHERE user_id=? AND connection_id=? AND item_id=?",
                (self.user_id, self.connection_id, item),
            )
            if cur.rowcount:
                self._append_cost_version(c, item, None)
        return cur.rowcount > 0

    def catalog_item_cost(self, item_id: str) -> dict | None:
        if self.connection_id is None:
            return None
        with self._db.tx(write=False) as c:
            row = c.execute(
                "SELECT item_id,cost_price_rub,source_amount,source_currency,fx_rate,updated_at "
                "FROM playerok_item_cost_defaults WHERE user_id=? AND connection_id=? AND item_id=?",
                (self.user_id, self.connection_id, str(item_id)),
            ).fetchone()
        return dict(row) if row else None

    def catalog_usage_record(self, *, game_id: str, game_name: str, category_id: str,
                             category_name: str, obtaining_type_id: str, obtaining_name: str,
                             options: list[dict] | None = None) -> None:
        """Учитывает созданную карточку для персонального списка популярных позиций."""
        if self.connection_id is None:
            return
        values = [str(value).strip() for value in
                  (game_id, game_name, category_id, category_name, obtaining_type_id, obtaining_name)]
        if any(not value or len(value) > 160 for value in values):
            return
        game_id, game_name, category_id, category_name, obtaining_type_id, obtaining_name = values
        safe_options = []
        for option in options or []:
            if not isinstance(option, dict):
                continue
            safe = {key: str(option.get(key) or "")[:160] for key in ("id", "field", "value", "group", "label", "type")}
            if safe["id"]:
                safe_options.append(safe)
        safe_options.sort(key=lambda row: (row["field"], row["id"], row["value"]))
        options_json = json.dumps(safe_options, ensure_ascii=False, separators=(",", ":"))
        variant = json.dumps(
            [(row["field"], row["id"], row["value"]) for row in safe_options],
            ensure_ascii=False, separators=(",", ":"),
        )
        catalog_key = hashlib.sha256(
            "|".join((game_id, category_id, obtaining_type_id, variant)).encode("utf-8")
        ).hexdigest()
        with self._db.tx() as c:
            c.execute(
                "INSERT INTO playerok_catalog_usage(user_id,connection_id,catalog_key,game_id,game_name,"
                "category_id,category_name,obtaining_type_id,obtaining_name,options_json,selected_count,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,1,?) ON CONFLICT(user_id,connection_id,catalog_key) DO UPDATE SET "
                "game_name=excluded.game_name,category_name=excluded.category_name,"
                "obtaining_name=excluded.obtaining_name,options_json=excluded.options_json,"
                "selected_count=playerok_catalog_usage.selected_count+1,updated_at=excluded.updated_at",
                (self.user_id, self.connection_id, catalog_key, game_id, game_name, category_id,
                 category_name, obtaining_type_id, obtaining_name, options_json, self._now()),
            )

    def catalog_usage_popular(self, limit: int = 12) -> list[dict]:
        if self.connection_id is None:
            return []
        safe_limit = max(1, min(int(limit), 30))
        with self._db.tx(write=False) as c:
            rows = c.execute(
                "SELECT game_id,game_name,category_id,category_name,obtaining_type_id,obtaining_name,"
                "options_json,selected_count,updated_at FROM playerok_catalog_usage WHERE user_id=? AND connection_id=? "
                "ORDER BY selected_count DESC,updated_at DESC LIMIT ?",
                (self.user_id, self.connection_id, safe_limit),
            ).fetchall()
        return [dict(row) for row in rows]
