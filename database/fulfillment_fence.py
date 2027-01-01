"""Shared account-scoped trade fence for existing delivery and paid procurement.

Only internal DB transactions call these helpers. They never authorize a purchase,
assert payment, create a rule or contact a supplier.
"""
import json
from sqlite3 import Connection



def fulfillment_key(account_id: str, deal_id: str) -> str:
    return json.dumps(["playerok", account_id, deal_id], separators=(",", ":"))


def existing_claims(c: Connection, user_id: int, account_id: str, deal_id: str):
    return c.execute(
        "SELECT id,event_type FROM processed_events WHERE user_id=? AND event_id=? "
        "AND event_type IN ('fulfillment_hold','fulfillment_local','fulfillment_kosell','fulfillment_procurement')",
        (user_id, fulfillment_key(account_id, deal_id)),
    ).fetchall()


def procurement_exists(c: Connection, user_id: int, account_id: str, deal_id: str) -> bool:
    # Immutable ledger entry is also a fence for pre-upgrade records without a marker.
    return bool(c.execute(
        "SELECT 1 FROM procurement_purchases WHERE user_id=? AND account_id=? AND deal_id=?",
        (user_id, account_id, deal_id),
    ).fetchone())


def procurement_exists_for_connection(c: Connection, user_id: int, connection_id: int | None, deal_id: str) -> bool:
    if connection_id is None:
        # No verified account to distinguish legacy same-seller rows.
        return bool(c.execute("SELECT 1 FROM procurement_purchases WHERE user_id=? AND deal_id=?",
                              (user_id, deal_id)).fetchone())
    return bool(c.execute(
        "SELECT 1 FROM playerok_connections pc JOIN procurement_purchases p "
        "ON p.user_id=pc.user_id AND p.account_id=pc.playerok_account_id "
        "WHERE pc.user_id=? AND pc.id=? AND p.deal_id=?",
        (user_id, connection_id, deal_id),
    ).fetchone())


def legacy_delivery_exists(c: Connection, user_id: int, account_id: str, deal_id: str) -> bool:
    # The system-owner licence journal predates account scoping; its exact
    # marketplace deal ID is globally unique in that journal. Do not infer
    # ownership from it, but never automate a second execution of that ID.
    if c.execute("SELECT 1 FROM license_deliveries WHERE deal_id=?", (deal_id,)).fetchone():
        return True
    # Old journal rows can belong to a previously disabled connection for the same account.
    # A legacy unbound local delivery cannot prove a different account: hold rather than duplicate.
    if c.execute("SELECT 1 FROM customer_deliveries WHERE user_id=? AND connection_id IS NULL "
                 "AND playerok_deal_id=?", (user_id, deal_id)).fetchone():
        return True
    return bool(c.execute(
        "SELECT 1 FROM playerok_connections pc WHERE pc.user_id=? AND pc.playerok_account_id=? "
        "AND (EXISTS (SELECT 1 FROM customer_deliveries d WHERE d.user_id=pc.user_id "
        "AND d.connection_id=pc.id AND d.playerok_deal_id=?) "
        "OR EXISTS (SELECT 1 FROM kosell_fulfillments f WHERE f.user_id=pc.user_id "
        "AND f.connection_id=pc.id AND f.playerok_deal_id=?) "
        "OR EXISTS (SELECT 1 FROM kosell_offline_fulfillments o WHERE o.user_id=pc.user_id "
        "AND o.connection_id=pc.id AND o.playerok_deal_id=?))",
        (user_id, account_id, deal_id, deal_id, deal_id),
    ).fetchone())
