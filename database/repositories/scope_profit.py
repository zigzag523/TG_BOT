"""Данные одного пользователя `UserScope`: прибыль, себестоимость и кеш каталога.

Вынесено из `database/repository.py` (P1-03); поведение и SQL не менялись.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json

from .support import DealCostScopeChanged, DealNotFound, redact, parse_iso, iso

class ScopeProfitMixin:
    """Прибыль, себестоимость и кеш каталога."""

    # Both period report queries below deliberately use literal SQL, including
    # the same receipt-proof CTE. Keep the exact evidence predicates in sync:
    # one immutable (seller, account, deal) receipt, original account binding,
    # exact listing, canonical prior send timestamp and valid RUB minor units.
    def period_profit_summary(self, start: str, end: str) -> dict[str, int | float | None]:
        """Read-only confirmed sales; local receipt cost supersedes estimate for reports only."""
        with self._db.tx(write=False) as c:
            r = c.execute("""
            WITH source AS (
                SELECT d.*, p.cost_price AS manual_cost, p.profit AS manual_profit,
                    CASE WHEN r.currency='RUB' AND typeof(r.unit_cost_minor)='integer'
                        AND r.unit_cost_minor BETWEEN 0 AND 9999999999
                        AND r.item_id=d.item_id AND d.item_id<>'' AND r.attempt>0
                        AND strftime('%Y-%m-%dT%H:%M:%SZ',r.sent_at)=r.sent_at
                        AND r.sent_at<=d.success_at
                        AND EXISTS (SELECT 1 FROM playerok_connections origin
                            WHERE origin.id=r.original_connection_id AND origin.user_id=d.user_id
                            AND origin.playerok_account_id=shop.playerok_account_id
                            AND (origin.id=shop.id OR origin.connection_status='disabled'))
                    THEN r.unit_cost_minor END AS receipt_minor
                FROM deals d LEFT JOIN profit_records p ON p.user_id=d.user_id AND p.deal_id=d.id
                LEFT JOIN playerok_connections shop ON shop.id=d.connection_id AND shop.user_id=d.user_id
                    AND shop.id=? AND shop.connection_status='active' AND trim(shop.playerok_account_id)<>''
                    AND shop.playerok_account_id=trim(shop.playerok_account_id)
                    AND trim(shop.encrypted_credentials_reference)<>''
                LEFT JOIN customer_stock_consumption_receipts r ON r.user_id=d.user_id
                    AND r.account_id=shop.playerok_account_id AND r.playerok_deal_id=d.playerok_deal_id
                WHERE d.user_id=? AND (? IS NULL OR d.connection_id=?) AND d.success_at>=? AND d.success_at<?
            ), priced AS (
                SELECT source.*,
                    CASE WHEN receipt_minor IS NOT NULL THEN receipt_minor/100.0 ELSE manual_cost END AS cost_price,
                    CASE WHEN receipt_minor IS NOT NULL THEN price-receipt_minor/100.0 ELSE manual_profit END AS profit,
                    CASE WHEN receipt_minor IS NOT NULL THEN 'receipt'
                        WHEN manual_cost IS NOT NULL THEN 'estimate' ELSE 'unknown' END AS cost_basis,
                    CASE WHEN status='CONFIRMED' AND category='success'
                        AND refund_at IS NULL AND cancel_at IS NULL THEN 1 ELSE 0 END AS intact_sale
                FROM source
            )
        """
                "SELECT COUNT(*) AS sales_count, "
                "CASE WHEN COUNT(*) = COUNT(CASE WHEN transaction_fee IS NOT NULL OR amount_basis='gross' "
                "THEN price END) THEN COALESCE(SUM(price),0) END AS revenue, "
                "COUNT(cost_price) AS costed_count, COALESCE(SUM(cost_price),0) AS recorded_cost, "
                "CASE WHEN COUNT(profit) = COUNT(CASE WHEN transaction_fee IS NOT NULL OR amount_basis='gross' "
                "THEN profit END) THEN SUM(profit) END AS gross_profit, "
                "COALESCE(SUM(CASE WHEN price IS NOT NULL AND cost_price IS NULL THEN 1 ELSE 0 END),0) AS missing_cost, "
                "COALESCE(SUM(CASE WHEN price IS NULL THEN 1 ELSE 0 END),0) AS missing_price, "
                "COUNT(CASE WHEN cost_basis='receipt' THEN 1 END) AS receipt_cost_count, "
                "COUNT(CASE WHEN cost_basis='estimate' THEN 1 END) AS estimated_cost_count, "
                "COUNT(CASE WHEN intact_sale=0 THEN 1 END) AS nonintact_count "
                "FROM priced",
                (self.connection_id, self.user_id, *self._cxp, start, end),
            ).fetchone()
            return {
                "sales_count": int(r["sales_count"]),
                "revenue": r["revenue"],
                "costed_count": int(r["costed_count"]),
                "recorded_cost": float(r["recorded_cost"]),
                "gross_profit": r["gross_profit"],
                "missing_cost": int(r["missing_cost"]),
                "missing_price": int(r["missing_price"]),
                "receipt_cost_count": int(r["receipt_cost_count"]),
                "estimated_cost_count": int(r["estimated_cost_count"]),
                "nonintact_count": int(r["nonintact_count"]),
            }

    def period_profit_rows(self, start: str, end: str) -> list[dict]:
        """Effective report cost with evidence; recorded historical cost is never overwritten."""
        with self._db.tx(write=False) as c:
            return [dict(r) for r in c.execute("""
            WITH source AS (
                SELECT d.*, p.cost_price AS manual_cost, p.profit AS manual_profit,
                    CASE WHEN r.currency='RUB' AND typeof(r.unit_cost_minor)='integer'
                        AND r.unit_cost_minor BETWEEN 0 AND 9999999999
                        AND r.item_id=d.item_id AND d.item_id<>'' AND r.attempt>0
                        AND strftime('%Y-%m-%dT%H:%M:%SZ',r.sent_at)=r.sent_at
                        AND r.sent_at<=d.success_at
                        AND EXISTS (SELECT 1 FROM playerok_connections origin
                            WHERE origin.id=r.original_connection_id AND origin.user_id=d.user_id
                            AND origin.playerok_account_id=shop.playerok_account_id
                            AND (origin.id=shop.id OR origin.connection_status='disabled'))
                    THEN r.unit_cost_minor END AS receipt_minor
                FROM deals d LEFT JOIN profit_records p ON p.user_id=d.user_id AND p.deal_id=d.id
                LEFT JOIN playerok_connections shop ON shop.id=d.connection_id AND shop.user_id=d.user_id
                    AND shop.id=? AND shop.connection_status='active' AND trim(shop.playerok_account_id)<>''
                    AND shop.playerok_account_id=trim(shop.playerok_account_id)
                    AND trim(shop.encrypted_credentials_reference)<>''
                LEFT JOIN customer_stock_consumption_receipts r ON r.user_id=d.user_id
                    AND r.account_id=shop.playerok_account_id AND r.playerok_deal_id=d.playerok_deal_id
                WHERE d.user_id=? AND (? IS NULL OR d.connection_id=?) AND d.success_at>=? AND d.success_at<?
            ), priced AS (
                SELECT source.*,
                    CASE WHEN receipt_minor IS NOT NULL THEN receipt_minor/100.0 ELSE manual_cost END AS cost_price,
                    CASE WHEN receipt_minor IS NOT NULL THEN price-receipt_minor/100.0 ELSE manual_profit END AS profit,
                    CASE WHEN receipt_minor IS NOT NULL THEN 'receipt'
                        WHEN manual_cost IS NOT NULL THEN 'estimate' ELSE 'unknown' END AS cost_basis,
                    CASE WHEN status='CONFIRMED' AND category='success'
                        AND refund_at IS NULL AND cancel_at IS NULL THEN 1 ELSE 0 END AS intact_sale
                FROM source
            )
        """
                "SELECT item_id,price,cost_price,transaction_fee,amount_basis,cost_basis,receipt_minor,intact_sale "
                "FROM priced WHERE price IS NOT NULL",
                (self.connection_id, self.user_id, *self._cxp, start, end))]

    def sku_period_rows(self, start: str, end: str, limit: int) -> list[dict]:
        """Bounded exact-store slice for local item economics. Never aggregate NULL scope."""
        if self.connection_id is None:
            raise PermissionError("Выберите подтверждённый магазин.")
        if type(limit) is not int or not 1 <= limit <= 10001:
            raise ValueError("invalid_sku_limit")
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute(
                "SELECT d.item_id,d.item_name,d.success_at,d.refund_at,d.price,d.transaction_fee,"
                "d.amount_basis,p.cost_price FROM deals d LEFT JOIN profit_records p "
                "ON p.user_id=d.user_id AND p.deal_id=d.id "
                "WHERE d.user_id=? AND d.connection_id=? AND "
                "((d.success_at>=? AND d.success_at<?) OR (d.refund_at>=? AND d.refund_at<?)) "
                "ORDER BY d.id DESC LIMIT ?",
                (self.user_id, self.connection_id, start, end, start, end, limit))]

    def portfolio_period_rows(self, start: str, end: str, limit: int, *, include_cost: bool) -> list[dict]:
        """Exact store, bounded snapshot; read cost data only with PROFIT authorization."""
        if self.connection_id is None:
            raise PermissionError("Выберите подтверждённый магазин.")
        if type(limit) is not int or not 1 <= limit <= 10001 or type(include_cost) is not bool:
            raise ValueError("invalid_portfolio_limit")
        args = (self.user_id, self.connection_id, start, end, start, end, limit)
        with self._db.tx(write=False) as c:
            if include_cost:
                rows = c.execute(
                    "SELECT d.success_at,d.refund_at,d.price,d.transaction_fee,d.amount_basis,p.cost_price "
                    "FROM deals d LEFT JOIN profit_records p ON p.user_id=d.user_id AND p.deal_id=d.id "
                    "WHERE d.user_id=? AND d.connection_id=? AND "
                    "((d.success_at>=? AND d.success_at<?) OR (d.refund_at>=? AND d.refund_at<?)) "
                    "ORDER BY d.id DESC LIMIT ?", args,
                )
            else:
                rows = c.execute(
                    "SELECT d.success_at,d.refund_at,d.price,d.transaction_fee,d.amount_basis,NULL AS cost_price "
                    "FROM deals d WHERE d.user_id=? AND d.connection_id=? AND "
                    "((d.success_at>=? AND d.success_at<?) OR (d.refund_at>=? AND d.refund_at<?)) "
                    "ORDER BY d.id DESC LIMIT ?", args,
                )
            return [dict(row) for row in rows]

    def _manual_cost_binding(self, c, actor: int, role: str | None, plan: str, service_owner: bool) -> dict:
        """Exact seller, actor and current store; no all-stores wildcard for writes."""
        owner = c.execute("SELECT id AS user_id,telegram_id FROM users WHERE id=? AND status='active'",
                          (self.user_id,)).fetchone()
        if owner is None:
            raise DealCostScopeChanged
        if role is None:
            if owner["telegram_id"] != actor:
                raise DealCostScopeChanged
        else:
            # Recheck the identity grant inside the same transaction as the write.
            personal = c.execute("SELECT p.id,p.status FROM users p JOIN team_members tm "
                                 "ON tm.member_telegram_id=p.telegram_id "
                                 "WHERE tm.owner_user_id=? AND p.telegram_id=?", (self.user_id, actor)).fetchone()
            if (role != "operator" or (personal and (
                    personal["status"] != "active"
                    or self._repo._user_has_personal_account(c, personal["id"])))):
                raise DealCostScopeChanged
            if not c.execute("SELECT 1 FROM team_members WHERE owner_user_id=? AND member_telegram_id=? "
                             "AND role=? AND consent_status='accepted'", (self.user_id, actor, role)).fetchone():
                raise DealCostScopeChanged

        # PermissionService remains the authority; the write transaction must
        # also fail closed if the specific grant it just authorized disappeared.
        if not service_owner:
            now = self._now()
            grant = c.execute("SELECT plan,enabled_features FROM subscriptions WHERE user_id=? "
                              "AND status='active' AND starts_at<=? AND expires_at>? ORDER BY expires_at DESC LIMIT 1",
                              (self.user_id, now, now)).fetchone()
            if grant is None or grant["plan"] != plan or "profit" not in json.loads(grant["enabled_features"]):
                raise DealCostScopeChanged

        settings = c.execute("SELECT settings_json FROM user_settings WHERE user_id=?", (self.user_id,)).fetchone()
        selected = json.loads(settings["settings_json"]).get("active_connection_id") if settings else None
        shops = c.execute("SELECT id,connection_status,playerok_account_id FROM playerok_connections "
                          "WHERE user_id=? ORDER BY id", (self.user_id,)).fetchall()
        cid = self.connection_id
        if cid is None:
            # Old local-only imports have explicitly NULL connection_id, not all stores.
            if shops or selected is not None:
                raise DealCostScopeChanged
            account = None
        else:
            candidates = [r for r in shops if r["connection_status"] != "disabled"]
            # A unique connected account can be implicit. Never silently fall
            # back from a stale selection or choose arbitrarily among accounts.
            if ((selected is not None and (type(selected) is not int or selected != cid))
                    or (selected is None and len(candidates) != 1)):
                raise DealCostScopeChanged
            shop = next((r for r in candidates if r["id"] == cid), None)
            account = shop["playerok_account_id"] if shop else None
            if (shop is None or shop["connection_status"] != "active"
                    or not account or account.strip() != account):
                raise DealCostScopeChanged
        return dict(user_id=self.user_id, connection_id=cid, account_id=account, actor=actor, role=role,
                    plan=plan, service_owner=service_owner)

    def manual_cost_binding(self, actor: int, role: str | None, plan: str, service_owner: bool) -> dict:
        with self._db.tx(write=False) as c:
            return self._manual_cost_binding(c, actor, role, plan, service_owner)

    def _assert_manual_cost_binding(self, c, binding: dict) -> None:
        if binding != self._manual_cost_binding(c, binding["actor"], binding["role"],
                                                binding["plan"], binding["service_owner"]):
            raise DealCostScopeChanged

    def _manual_cost_ref(self, c, *, pk: int | None = None, deal_key: str | None = None) -> dict | None:
        # Exact NULL for legacy local imports; never (?) IS NULL OR ... here.
        rows = c.execute(
            "SELECT id,playerok_deal_id,item_id,item_name,price,success_at FROM deals "
            "WHERE user_id=? AND connection_id IS ? AND "
            "((? IS NOT NULL AND id=?) OR (? IS NOT NULL AND playerok_deal_id=?)) LIMIT 2",
            (self.user_id, self.connection_id, pk, pk, deal_key, deal_key),
        ).fetchall()
        return dict(rows[0]) if len(rows) == 1 else None

    def manual_cost_ref(self, binding: dict, *, pk: int | None = None, deal_key: str | None = None) -> dict | None:
        with self._db.tx(write=False) as c:
            self._assert_manual_cost_binding(c, binding)
            return self._manual_cost_ref(c, pk=pk, deal_key=deal_key)

    def set_manual_deal_profit(self, binding: dict, ref: dict, cost_price: float) -> float:
        """Commit the exact displayed sale and selected store in one write transaction."""
        cost = float(cost_price)
        if not 0 <= cost <= 1e12:
            raise ValueError("Себестоимость должна быть неотрицательным числом.")
        with self._db.tx() as c:
            self._assert_manual_cost_binding(c, binding)
            row = self._manual_cost_ref(c, pk=ref["id"])
            if row is None or row != ref or row["success_at"] is None or row["price"] is None:
                raise DealCostScopeChanged
            return self._write_manual_profit(c, row["id"], row["price"], cost)

    def _write_manual_profit(self, c, deal_id: int, price: float, cost: float) -> float:
        profit = price - cost
        c.execute(
            "INSERT INTO profit_records(user_id, deal_id, cost_price, profit) VALUES (?,?,?,?) "
            "ON CONFLICT(deal_id) DO UPDATE SET cost_price = excluded.cost_price, profit = excluded.profit, "
            "is_default = 0, cost_version_id = NULL, cost_event_at = NULL WHERE profit_records.user_id = excluded.user_id",
            (self.user_id, deal_id, cost, profit))
        return profit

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
            return self._write_manual_profit(c, deal_id, r["price"], cost)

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

    def apply_item_costs(self, costs: dict, default: float | None = None, *,
                         selected_only: bool = False) -> int:
        """Only explicit selected corrections may replace a shop default snapshot.
        Manual and item-specific costs stay fixed. Reads and ingest never call this method.
        """
        if selected_only and self.connection_id is None:
            raise ValueError("Выберите аккаунт Playerok для изменения себестоимости товара.")
        valid = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e12
        default = float(default) if not selected_only and valid(default) else None
        effective_costs = dict(costs or {})
        if not selected_only:
            effective_costs.update(self.catalog_item_cost_defaults())
        if not effective_costs and default is None:
            return 0
        with self._db.tx() as c:
            return self._apply_item_costs_tx(c, effective_costs, default, selected_only=selected_only)

    def _apply_item_costs_tx(self, c, effective_costs: dict, default: float | None, *, selected_only: bool) -> int:
        """Shared correction rules; caller owns the transaction."""
        valid = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1e12
        done = 0
        rows = c.execute(
            "SELECT d.id, d.item_id, d.price, p.deal_id AS rec, p.is_default AS isdef, p.cost_price AS old "
            "FROM deals d LEFT JOIN profit_records p ON p.user_id = d.user_id AND p.deal_id = d.id "
            "WHERE d.user_id = ? AND (? IS NULL OR d.connection_id = ?) "
            "AND d.success_at IS NOT NULL AND d.price IS NOT NULL "
            "AND (p.deal_id IS NULL OR p.is_default = 1) "
            "AND (p.cost_version_id IS NULL OR (? AND EXISTS (SELECT 1 FROM item_cost_versions v "
            "JOIN playerok_connections a ON a.user_id=v.user_id AND a.id=v.connection_id "
            "WHERE v.id=p.cost_version_id AND v.connection_id=d.connection_id AND v.user_id=d.user_id "
            "AND a.connection_status='active' AND a.playerok_account_id=v.account_id)))",
            (self.user_id, *self._cxp, selected_only)).fetchall()
        for r in rows:
            item_cost = effective_costs.get(str(r["item_id"])) if r["item_id"] is not None else None
            if valid(item_cost):
                cost, is_def = float(item_cost), 0
            elif default is not None and r["rec"] is None:
                cost, is_def = default, 1
            else:
                continue
            if r["rec"] is not None and r["isdef"] == is_def and float(r["old"]) == cost:
                continue                                                  # уже актуально
            c.execute("INSERT INTO profit_records(user_id, deal_id, cost_price, profit, is_default) VALUES (?,?,?,?,?) "
                      "ON CONFLICT(deal_id) DO UPDATE SET cost_price=excluded.cost_price, profit=excluded.profit, "
                      "is_default=excluded.is_default, cost_version_id=NULL, cost_event_at=NULL "
                      "WHERE profit_records.user_id = excluded.user_id "
                      "AND profit_records.is_default = 1",
                      (self.user_id, r["id"], cost, r["price"] - cost, is_def))
            done += 1
        return done

    def set_verified_item_cost(self, binding: dict, item_id: str, amount: float | None) -> tuple[bool, int]:
        """Save/clear one verified own card and correct eligible sales atomically."""
        item = str(item_id or "").strip()
        if self.connection_id is None or not item or len(item) > 128 or any(ch.isspace() for ch in item):
            raise DealCostScopeChanged
        if amount is not None and (type(amount) not in (int, float) or not 0 <= amount < 1e12):
            raise ValueError("invalid_cost")
        with self._db.tx() as c:
            # Reuse the exact owner/actor/selection/account and grant guard from
            # single-deal costing; the active store cannot change until commit.
            self._assert_manual_cost_binding(c, binding)
            if amount is None:
                changed = self._clear_item_cost_tx(c, item)
                corrected = 0
            else:
                self._write_item_cost(c, item, amount, amount, "RUB", None)
                corrected = self._apply_item_costs_tx(c, {item: amount}, None, selected_only=True)
                changed = True
            c.execute("INSERT INTO operation_logs(user_id,operation,result,details,created_at) VALUES (?,?,?,?,?)",
                      (self.user_id, "miniapp_item_cost", "ok", redact(f"item_id={item};set={amount is not None}"), self._now()))
            return changed, corrected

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

    def cost_package_rows(self, limit: int = 201) -> list[dict]:
        """Current direct defaults with exact latest-version account evidence."""
        if self.connection_id is None or type(limit) is not int or not 1 <= limit <= 201:
            raise ValueError("invalid_cost_package")
        with self._db.tx(write=False) as c:
            return [dict(row) for row in c.execute(
                "WITH selected AS (SELECT * FROM playerok_item_cost_defaults "
                " WHERE user_id=? AND connection_id=? ORDER BY item_id LIMIT ?),"
                " latest AS (SELECT v.item_id,MAX(v.id) AS version_id FROM item_cost_versions v"
                " JOIN selected d ON d.user_id=v.user_id AND d.connection_id=v.connection_id AND d.item_id=v.item_id"
                " WHERE v.is_general=0 GROUP BY v.item_id)"
                " SELECT d.item_id,d.cost_price_rub,d.source_amount,d.source_currency,d.fx_rate,"
                " CASE WHEN v.account_id=p.playerok_account_id AND v.cost_price_rub IS NOT NULL"
                " AND v.cost_price_rub=d.cost_price_rub THEN 1 ELSE 0 END AS provenance_verified"
                " FROM selected d JOIN playerok_connections p ON p.user_id=d.user_id AND p.id=d.connection_id"
                " LEFT JOIN latest l ON l.item_id=d.item_id LEFT JOIN item_cost_versions v ON v.id=l.version_id"
                " ORDER BY d.item_id",
                (self.user_id,self.connection_id,limit),
            )]

    def cost_package_preview_rows(self, item_ids: list[str]) -> tuple[set[str],dict[str,dict]]:
        if (self.connection_id is None or not isinstance(item_ids,list) or len(item_ids)>200
                or not all(isinstance(v,str) and 1<=len(v)<=128 for v in item_ids)
                or len(set(item_ids))!=len(item_ids)):
            raise ValueError("invalid_cost_package")
        if not item_ids:
            return set(), {}
        params=(self.user_id,self.connection_id,json.dumps(item_ids))
        with self._db.tx(write=False) as c:
            # Legacy cached cards lack account provenance. Only a canonical,
            # strictly post-binding timestamp can be considered a local hint;
            # same-second, unknown, stale-prior-account rows reveal no match.
            cached=c.execute(
                "SELECT i.item_id,i.synced_at,p.updated_at AS binding_at FROM items_cache i"
                " JOIN playerok_connections p ON p.user_id=i.user_id AND p.id=i.connection_id"
                " WHERE i.user_id=? AND i.connection_id=? AND i.item_id IN (SELECT value FROM json_each(?))",
                params).fetchall()
            defaults={row["item_id"]:dict(row) for row in c.execute(
                "WITH selected AS (SELECT * FROM playerok_item_cost_defaults WHERE user_id=? AND connection_id=?"
                " AND item_id IN (SELECT value FROM json_each(?))),"
                " latest AS (SELECT v.item_id,MAX(v.id) AS version_id FROM item_cost_versions v"
                " JOIN selected d ON d.user_id=v.user_id AND d.connection_id=v.connection_id AND d.item_id=v.item_id"
                " WHERE v.is_general=0 GROUP BY v.item_id)"
                " SELECT d.item_id,d.cost_price_rub,d.source_amount,d.source_currency,d.fx_rate,"
                " CASE WHEN v.account_id=p.playerok_account_id AND v.cost_price_rub IS NOT NULL"
                " AND v.cost_price_rub=d.cost_price_rub THEN 1 ELSE 0 END AS provenance_verified"
                " FROM selected d JOIN playerok_connections p ON p.user_id=d.user_id AND p.id=d.connection_id"
                " LEFT JOIN latest l ON l.item_id=d.item_id LEFT JOIN item_cost_versions v ON v.id=l.version_id",params)}
        ids=set()
        now=self._repo.clock()
        for row in cached:
            try:
                seen,bound=parse_iso(row["synced_at"]),parse_iso(row["binding_at"])
                if iso(seen)==row["synced_at"] and iso(bound)==row["binding_at"] and bound<seen<=now:
                    ids.add(row["item_id"])
            except (TypeError,ValueError,OverflowError):
                pass
        return ids, defaults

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
            return self._clear_item_cost_tx(c, item)

    def _clear_item_cost_tx(self, c, item: str) -> bool:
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
