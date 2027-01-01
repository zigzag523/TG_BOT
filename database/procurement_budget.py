"""Internal gross daily budget, derived from immutable holds, not browser totals.

The guarded reservation API is a ledger primitive, not permission to execute
a purchase. A future live executor must additionally verify PAID, fresh route,
scope, provider funding and explicitly activated rules. All rules remain stopped.
"""
from dataclasses import dataclass
from hashlib import sha256
import json
import re

from database.repositories.scope_procurement import MAX_MINOR, seller_balance


class BudgetUnavailable(Exception):
    pass


@dataclass(frozen=True)
class PaidRuleClaim:
    rule_id: str
    rule_revision: str
    target_digest: str

    def valid(self):
        return (type(self.rule_id) is str and bool(re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", self.rule_id))
                and all(type(x) is str and re.fullmatch(r"[0-9a-f]{64}", x)
                        for x in (self.rule_revision, self.target_digest)))


def _minor(x):
    return type(x) is int and 0 < x <= MAX_MINOR


def _rule(c, rule_id, rule_revision, user_id, account_id):
    if not (type(rule_id) is str and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", rule_id)
            and type(rule_revision) is str and re.fullmatch(r"[0-9a-f]{64}", rule_revision)):
        raise BudgetUnavailable("invalid_rule_identity")
    row=c.execute(
        "SELECT r.*,pc.encrypted_credentials_reference AS current_ref FROM auto_procurement_rule_versions r JOIN auto_procurement_rule_slots s "
        "ON s.current_rule_id=r.rule_id AND s.user_id=r.user_id AND s.account_id=r.account_id "
        "AND s.item_id=r.item_id JOIN playerok_connections pc ON pc.id=r.connection_id "
        "AND pc.user_id=r.user_id AND pc.playerok_account_id=r.account_id AND pc.connection_status='active' "
        "JOIN users u ON u.id=r.user_id AND u.telegram_id=r.telegram_id AND u.status='active' "
        "JOIN auto_procurement_rule_approvals a ON a.rule_id=r.rule_id AND a.role='seller' "
        "AND a.actor_telegram_id=r.telegram_id AND a.payload_digest=r.payload_digest "
        "JOIN auto_procurement_rule_approvals b ON b.rule_id=r.rule_id AND b.role='owner' "
        "AND b.payload_digest=r.payload_digest "
        "WHERE r.rule_id=? AND r.payload_digest=? AND r.user_id=? AND r.account_id=?",
        (rule_id,rule_revision,user_id,account_id)).fetchone()
    if row is None:
        raise BudgetUnavailable("rule_changed")
    try:
        payload=json.loads(row["payload_json"])
        digest=sha256(json.dumps(payload,sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()
        terms=payload["terms"]
        values=tuple(terms[x] for x in ("max_minor","daily_minor","daily_count"))
        listing=payload["listing"]
        if (digest!=rule_revision or not all(_minor(x) for x in values)
                or not row["current_ref"] or listing["seller_credential_revision"]!=sha256(json.dumps(
                    ["playerok",user_id,row["connection_id"],account_id,row["current_ref"]],
                    sort_keys=True,separators=(",",":"),allow_nan=False).encode()).hexdigest()
                or (listing["user_id"],listing["connection_id"],listing["account_id"],listing["item_id"])!=
                    (user_id,row["connection_id"],account_id,row["item_id"])):
            raise ValueError
    except (KeyError,TypeError,ValueError):
        raise BudgetUnavailable("rule_corrupt") from None
    return row,values


def rule_budget_snapshot(c, rule_id, rule_revision, user_id, account_id):
    """Authoritative UTC-day gross holds, spanning all versions of this card.

    A declined/refunded hold still counts that day's attempt; this does not
    confuse budget with actual spend. Unknown older holds remain in wallet
    reservations. Unattributed legacy raw purchases prevent unsafe estimates.
    """
    row, (maximum,daily,count_limit)=_rule(c,rule_id,rule_revision,user_id,account_id)
    now=c.execute("SELECT CAST(strftime('%s','now') AS INTEGER)").fetchone()[0]
    start=now-now%86400
    if c.execute("SELECT 1 FROM procurement_purchases p LEFT JOIN procurement_paid_claims k ON k.purchase_id=p.purchase_id "
                 "WHERE p.user_id=? AND p.account_id=? AND p.deal_id NOT LIKE 'manual:%' "
                 "AND p.deal_id NOT LIKE 'intent:%' AND k.purchase_id IS NULL LIMIT 1",(user_id,account_id)).fetchone():
        raise BudgetUnavailable("unattributed_paid_hold")
    used, count=0,0
    for record in c.execute(
        "SELECT p.amount_minor,k.claimed_at FROM procurement_paid_claims k "
        "JOIN procurement_purchases p ON p.purchase_id=k.purchase_id "
        "JOIN auto_procurement_rule_versions r ON r.rule_id=k.rule_id "
        "WHERE p.user_id=? AND p.account_id=? AND r.user_id=p.user_id AND r.account_id=p.account_id "
        "AND r.item_id=? AND k.claimed_at>=?",(user_id,account_id,row["item_id"],start)):
        if not _minor(record["amount_minor"]) or record["claimed_at"]>now:
            raise BudgetUnavailable("budget_corrupt")
        used+=record["amount_minor"]
        count+=1
        if used>MAX_MINOR or count>MAX_MINOR:
            raise BudgetUnavailable("budget_overflow")
    balance=seller_balance(c,user_id)
    if balance["status"]!="ready":
        raise BudgetUnavailable("balance_unavailable")
    return dict(user_id=user_id,connection_id=row["connection_id"],account_id=account_id,
                item_id=row["item_id"],rule_revision=rule_revision,currency="RUB",status="ready",
                available_minor=balance["available_minor"],used_minor=used,used_count=count,
                period_start=start,period_end=start+86400,observed_at=now,
                max_minor=maximum,daily_minor=daily,daily_count=count_limit)


def budget_snapshot(c,claim,user_id,account_id):
    if type(claim) is not PaidRuleClaim or not claim.valid():
        raise BudgetUnavailable("invalid_rule_claim")
    return rule_budget_snapshot(c,claim.rule_id,claim.rule_revision,user_id,account_id)


def check_budget(c,claim,purchase):
    view=budget_snapshot(c,claim,purchase.user_id,purchase.account_id)
    if (purchase.amount_minor>view["max_minor"] or purchase.amount_minor>view["daily_minor"]-view["used_minor"]
            or view["used_count"]>=view["daily_count"] or purchase.amount_minor>view["available_minor"]):
        raise BudgetUnavailable("daily_budget_exceeded")
    return view["observed_at"]


def attribute(c,claim,purchase_id,checked_at):
    timestamp=c.execute("SELECT CAST(strftime('%s',h.recorded_at) AS INTEGER) FROM procurement_purchases p "
                        "JOIN procurement_entries h ON h.id=p.hold_id WHERE p.purchase_id=?",(purchase_id,)).fetchone()
    if timestamp is None or type(timestamp[0]) is not int or timestamp[0]//86400!=checked_at//86400:
        raise BudgetUnavailable("budget_day_changed")
    slot=c.execute("SELECT stop_generation FROM auto_procurement_rule_slots WHERE current_rule_id=?",
                   (claim.rule_id,)).fetchone()
    if slot is None or type(slot[0]) is not int or slot[0]<0:
        raise BudgetUnavailable("rule_changed")
    c.execute("INSERT INTO procurement_paid_claims(purchase_id,rule_id,rule_revision,target_digest,claimed_at,rule_stop_generation) "
              "VALUES(?,?,?,?,?,?)",(purchase_id,claim.rule_id,claim.rule_revision,claim.target_digest,timestamp[0],slot[0]))
