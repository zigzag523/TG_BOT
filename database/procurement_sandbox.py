"""One transaction, one authenticated shop. Only demo balances span shops."""
from __future__ import annotations

from dataclasses import dataclass
import json
from sqlite3 import Connection
from uuid import uuid4

from core.permissions import UserContext


@dataclass(frozen=True)
class Balance:
    available: int
    held: int
    spent: int
    loss: int  # subset of spent, not a second debit


class SandboxStore:
    def __init__(self, c: Connection, ctx: UserContext, account: str, now: int):
        self.c, self.now = c, now
        self.user = ctx.user_id
        self.account = account
        self.shop = (ctx.user_id, account, ctx.scope.connection_id)

    def balance(self) -> Balance:
        amounts = dict(self.c.execute(
            "SELECT kind,SUM(amount) FROM mock_procurement_journal WHERE user_id=? GROUP BY kind",
            (self.user,)))
        spent = amounts.get("CAPTURE", 0)
        reserved = amounts.get("HOLD", 0) - amounts.get("RELEASE", 0)
        return Balance(amounts.get("OPEN", 0) - reserved, reserved - spent, spent, amounts.get("LOSS", 0))

    def book(self, kind: str, amount: int, attempt: str | None = None) -> None:
        self.c.execute(
            "INSERT INTO mock_procurement_journal(user_id,attempt_id,kind,amount,recorded_at) VALUES(?,?,?,?,?)",
            (self.user, attempt, kind, amount, self.now))

    def configure(self, item: str, settings: dict | None) -> None:
        self.c.execute(
            "DELETE FROM mock_procurement_policy WHERE user_id=? AND account_id=? AND connection_id=? AND item_id=?",
            (*self.shop, item))
        if settings is not None:
            if not self.c.execute("SELECT 1 FROM mock_playerok_items WHERE user_id=? AND mock_item_id=?",
                                  (self.user, item)).fetchone():
                raise ValueError("not_owned")
            self.c.execute(
                "INSERT INTO mock_procurement_policy(user_id,account_id,connection_id,item_id,consent_at,revision,settings) "
                "VALUES (?,?,?,?,?,?,?)", (*self.shop, item, self.now, uuid4().hex, json.dumps(settings)))

    def policy(self, item: str):
        return self.c.execute(
            "SELECT * FROM mock_procurement_policy WHERE user_id=? AND account_id=? AND connection_id=? AND item_id=?",
            (*self.shop, item)).fetchone()

    def order(self, deal: str):
        return self.c.execute(
            "SELECT * FROM mock_procurement_orders WHERE user_id=? AND account_id=? AND connection_id=? AND deal_id=? "
            "ORDER BY sequence DESC LIMIT 1",
            (*self.shop, deal)).fetchone()

    def seen(self, deal: str) -> bool:
        return self.c.execute(
            "SELECT 1 FROM mock_procurement_orders WHERE user_id=? AND account_id=? AND deal_id=?",
            (self.user, self.account, deal)).fetchone() is not None

    def history(self, *, pending: bool = False) -> list[dict]:
        return [dict(row) for row in self.c.execute(
            "SELECT deal_id,sequence,item_id,created_at,provider,sku,net,total,result,delivered_at,review "
            "FROM mock_procurement_orders WHERE user_id=? AND account_id=? AND connection_id=? "
            "AND chat_id<>'' AND (?=0 OR result='UNKNOWN') ORDER BY created_at DESC,deal_id,sequence DESC LIMIT 100", (*self.shop, pending))]

    def deal(self, deal: str):
        return self.c.execute(
            "SELECT d.status,d.exact_item_id AS item_id,d.paid_at,d.price,d.fee_minor,d.currency,i.mock_item_id AS owned "
            "FROM mock_playerok_deals d LEFT JOIN mock_playerok_items i "
            "ON i.user_id=d.user_id AND i.mock_item_id=d.exact_item_id "
            "WHERE d.user_id=? AND d.mock_deal_id=?", (self.user, deal)).fetchone()

    def today(self) -> tuple[int, int]:
        return tuple(self.c.execute(
            "SELECT COUNT(*),COALESCE(SUM(total),0) FROM mock_procurement_orders "
            "WHERE user_id=? AND created_at>=? AND result IN ('UNKNOWN','SUCCESS')",
            (self.user, self.now // 86400 * 86400)).fetchone())

    def record(self, deal: str, item: str, chat: str, revision: str, paid_at: int | None, net: int | None,
               quote: dict, total: int, review: str, sequence: int) -> str:
        attempt = uuid4().hex
        self.c.execute(
            "INSERT INTO mock_procurement_orders(user_id,account_id,connection_id,deal_id,item_id,chat_id,"
            "attempt_id,revision,created_at,paid_at,net,provider,sku,quote,total,result,review,sequence) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (*self.shop, deal, item, chat, attempt, revision, self.now, paid_at, net,
             quote.get("provider", ""), quote.get("sku", ""), json.dumps(quote), total,
             "BLOCKED" if review else "UNKNOWN", review, sequence))
        if not review:
            self.book("HOLD", total, attempt)
        return attempt

    def settle(self, order, result: str) -> None:
        if order["result"] != "UNKNOWN" or result not in ("SUCCESS", "DECLINED", "REFUNDED"):
            return
        attempt = order["attempt_id"]
        success = result == "SUCCESS"
        self.book("CAPTURE" if success else "RELEASE", order["total"], attempt)
        self.c.execute(
            "UPDATE mock_procurement_orders SET result=?,review=CASE WHEN review='' THEN ? ELSE review END "
            "WHERE user_id=? AND attempt_id=?",
            (result, "" if success else "supplier_" + result.lower(), self.user, attempt))
        if success and order["review"] == "buyer_reversed":
            self.book("LOSS", order["total"], attempt)

    def review(self, order, reason: str) -> None:
        if order["review"] == "buyer_reversed":
            return
        self.c.execute("UPDATE mock_procurement_orders SET review=? WHERE user_id=? AND attempt_id=?",
                       (reason, self.user, order["attempt_id"]))
        if reason == "buyer_reversed" and order["result"] == "SUCCESS":
            self.book("LOSS", order["total"], order["attempt_id"])

    def delivered(self, order) -> None:
        self.c.execute(
            "UPDATE mock_procurement_orders SET delivered_at=? WHERE user_id=? AND attempt_id=? "
            "AND result='SUCCESS' AND delivered_at IS NULL AND review=''",
            (self.now, self.user, order["attempt_id"]))


class SupplierReceipts:
    """Fake supplier side, addressed exclusively by opaque attempt and provider."""

    def __init__(self, db, provider: str):
        self.db, self.provider = db, provider

    def remember(self, attempt: str, state: str) -> str:
        with self.db.tx() as c:
            c.execute("INSERT INTO mock_supplier_receipts(attempt_id,provider,state) "
                      "SELECT attempt_id,provider,? FROM mock_procurement_orders "
                      "WHERE attempt_id=? AND provider=? ON CONFLICT(attempt_id) DO NOTHING",
                      (state, attempt, self.provider))
        return self.lookup(attempt)

    def lookup(self, attempt: str) -> str:
        with self.db.tx(write=False) as c:
            row = c.execute("SELECT state FROM mock_supplier_receipts WHERE attempt_id=? AND provider=?",
                            (attempt, self.provider)).fetchone()
            return row["state"] if row else "UNKNOWN"


class ManualOrders:
    """Use a non-printable namespace rejected by identifier() for every sale."""

    def __init__(self, store: SandboxStore, request_id: str):
        self.store = store
        self.request_id = request_id
        self.key = "\x01manual:" + request_id

    @staticmethod
    def history(store: SandboxStore, limit: int, cursor: str | None):
        # Page by immutable consent, never by mutable attempt/result or a global ID.
        before = None
        if cursor is not None:
            consent = ManualOrders(store, cursor).consent()
            if not consent:
                raise ValueError("invalid_cursor")
            before = consent["consent_at"]
        rows = store.c.execute(
            "SELECT m.request_id,m.product,m.consent_at AS timestamp,o.result AS state,o.provider,o.total "
            "FROM mock_manual_consent m JOIN mock_procurement_orders o ON o.rowid=("
            " SELECT a.rowid FROM mock_procurement_orders a WHERE a.user_id=m.user_id "
            " AND a.account_id=m.account_id AND a.connection_id=m.connection_id "
            " AND a.deal_id=char(1)||'manual:'||m.request_id ORDER BY a.sequence DESC LIMIT 1) "
            "WHERE m.user_id=? AND m.account_id=? AND m.connection_id=? "
            "AND (? IS NULL OR (m.consent_at,m.request_id)<(?,?)) "
            "ORDER BY m.consent_at DESC,m.request_id DESC LIMIT ?",
            (*store.shop, before, before, cursor, limit + 1)).fetchall()
        return dict(demo=True, currency="TEST", orders=[dict(row) for row in rows[:limit]],
                    next_cursor=rows[limit - 1]["request_id"] if len(rows) > limit else None)

    def consent(self):
        return self.store.c.execute(
            "SELECT * FROM mock_manual_consent WHERE user_id=? AND account_id=? AND connection_id=? AND request_id=?",
            (*self.store.shop, self.request_id)).fetchone()

    def blocked(self, product, version):
        return self.store.c.execute(
            "SELECT 1 FROM mock_manual_consent m JOIN mock_procurement_orders o "
            "ON o.user_id=m.user_id AND o.account_id=m.account_id AND o.deal_id=char(1)||'manual:'||m.request_id "
            "WHERE m.user_id=? AND m.account_id=? AND (m.version=? OR m.request_id=? "
            "OR (m.product=? AND o.result='UNKNOWN')) LIMIT 1",
            (self.store.user, self.store.account, version, self.request_id, product)).fetchone()

    def confirm(self, product, ceiling, policy, version):
        self.store.c.execute(
            "INSERT INTO mock_manual_consent(user_id,account_id,connection_id,request_id,product,ceiling,policy,"
            "version,consent_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (*self.store.shop, self.request_id, product, ceiling, policy, version, self.store.now))

    def attempts(self):
        return self.store.c.execute(
            "SELECT * FROM mock_procurement_orders WHERE user_id=? AND account_id=? AND connection_id=? "
            "AND deal_id=? ORDER BY sequence", (*self.store.shop, self.key)).fetchall()
