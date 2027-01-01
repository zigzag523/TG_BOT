"""Internal RUB ledger. No submission, network access or caller-provided success flags."""
from dataclasses import astuple, dataclass
from enum import Enum
import re
from sqlite3 import Connection
from typing import Callable

from database.engine import Database
from database.procurement_budget import PaidRuleClaim, check_budget, attribute
from database.fulfillment_fence import existing_claims, fulfillment_key, legacy_delivery_exists
from database.repositories.scope_procurement import MAX_MINOR, seller_balance


class Conflict(Exception):
    """Identity mismatch, inconsistent balance or contradictory final evidence."""


class InsufficientFunds(Exception):
    pass


@dataclass(frozen=True)
class Purchase:
    purchase_id: str
    user_id: int
    account_id: str
    deal_id: str
    fingerprint: str
    amount_minor: int
    currency: str

    def validate(self):
        for key in (self.purchase_id, self.account_id, self.deal_id):
            if type(key) is not str or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", key):
                raise ValueError("invalid purchase identity")
        if (type(self.user_id) is not int or not 0 < self.user_id <= MAX_MINOR
                or type(self.amount_minor) is not int or not 0 < self.amount_minor <= MAX_MINOR
                or self.currency != "RUB" or type(self.fingerprint) is not str
                or not re.fullmatch(r"[0-9a-f]{64}", self.fingerprint)):
            raise ValueError("invalid purchase terms")


class Outcome(Enum):
    SUCCESS = "SUCCESS"
    DECLINED = "DECLINED"
    REFUNDED = "REFUNDED"
    BUYER_REVERSED = "BUYER_REVERSED"


@dataclass(frozen=True)
class VerifiedProof:
    purchase: Purchase
    proof_ref: str
    outcome: Outcome
    # Proven exact RUB settlement (not the reserved cap). Legacy fixed-price
    # adapters may leave this None; partial captures require an explicit proof.
    actual_minor: int | None = None


@dataclass(frozen=True)
class Result:
    status: str
    buyer_reversed: bool
    loss_minor: int


def _events(c, p):
    row = c.execute(
        "SELECT purchase_id,user_id,account_id,deal_id,fingerprint,amount_minor,currency "
        "FROM procurement_purchases WHERE purchase_id=? OR (user_id=? AND account_id=? AND deal_id=?)",
        (p.purchase_id, p.user_id, p.account_id, p.deal_id)).fetchone()
    if row is None:
        return None
    if tuple(row) != astuple(p):
        raise Conflict
    events = {}
    for r in c.execute(
        "SELECT r.outcome,r.proof_ref,e.amount_minor,e.kind,e.reservation FROM procurement_proofs r "
        "LEFT JOIN procurement_entries e ON e.id=r.entry_id AND e.user_id=? AND e.currency=? "
        "WHERE r.purchase_id=?", (p.user_id,p.currency,p.purchase_id)):
        outcome, amount = Outcome(r["outcome"]), r["amount_minor"]
        if outcome == Outcome.BUYER_REVERSED:
            if amount is not None:
                raise Conflict
        else:
            if type(amount) is not int or not 0 < amount <= p.amount_minor:
                raise Conflict
            kind = r["kind"]
            if kind in ("capture","release") and r["reservation"] != p.purchase_id:
                raise Conflict
            if ((outcome == Outcome.SUCCESS and kind != "capture")
                    or (outcome == Outcome.DECLINED and (kind != "release" or amount != p.amount_minor))
                    or (outcome == Outcome.REFUNDED and kind not in ("release","credit"))):
                raise Conflict
        events[outcome] = (r["proof_ref"], amount)
    if Outcome.REFUNDED in events:
        expected = events[Outcome.SUCCESS][1] if Outcome.SUCCESS in events else p.amount_minor
        if events[Outcome.REFUNDED][1] != expected:
            raise Conflict
    return events


def _result(p, events):
    reversed_sale = Outcome.BUYER_REVERSED in events
    status = next((o.value for o in (Outcome.REFUNDED, Outcome.SUCCESS, Outcome.DECLINED)
                   if o in events), "UNKNOWN")
    if reversed_sale and status == "SUCCESS":
        captured = events[Outcome.SUCCESS][1]
        if type(captured) is not int or not 0 < captured <= p.amount_minor:
            raise Conflict
        return Result(status, True, captured)
    return Result(status, reversed_sale, 0)


def _post(c, p, kind, amount=None):
    # A post-capture refund is an offsetting credit linked to the original capture by the proof.
    return c.execute(
        "INSERT INTO procurement_entries(user_id,currency,kind,amount_minor,evidence_ref,reservation) "
        "VALUES (?,'RUB',?,?,?,?)",
        (p.user_id, kind, p.amount_minor if amount is None else amount, f"purchase:{kind}:{p.purchase_id}",
         None if kind == "credit" else p.purchase_id)).lastrowid


class PurchaseLedger:
    def __init__(self, db: Database, lookup: Callable[[Connection, str], VerifiedProof | None]):
        self.db = db
        self.lookup = lookup

    def status(self, p: Purchase) -> Result | None:
        """Read without reserving. A missing purchase differs from a held UNKNOWN."""
        p.validate()
        with self.db.tx(write=False) as c:
            events = _events(c, p)
            return None if events is None else _result(p, events)

    def reserve(self, p: Purchase, *, guard=None, fulfillment_claim: int | None = None,
                paid_rule: PaidRuleClaim | None = None, after_paid_hold=None) -> tuple[Result, bool]:
        """Atomically hold funds and fence the exact paid-sale route.

        Manual and offline intent namespaces stay independent. A future verified
        paid executor can convert its own provisional listener claim in the same
        durable transaction. This primitive does not authorize or submit orders.
        """
        p.validate()
        paid_route = not p.deal_id.startswith(("manual:", "intent:"))
        if fulfillment_claim is not None and (not paid_route or type(fulfillment_claim) is not int or fulfillment_claim <= 0):
            raise ValueError("invalid fulfillment claim")
        if paid_rule is not None and (not paid_route or type(paid_rule) is not PaidRuleClaim or not paid_rule.valid()):
            raise ValueError("invalid paid rule claim")
        if after_paid_hold is not None and (paid_rule is None or not callable(after_paid_hold)):
            raise ValueError("invalid paid journal callback")
        with self.db.tx(durable=True) as c:
            events = _events(c, p)
            if events is not None:
                if paid_rule is not None:
                    prior=c.execute("SELECT rule_id,rule_revision,target_digest FROM procurement_paid_claims "
                                    "WHERE purchase_id=?",(p.purchase_id,)).fetchone()
                    if prior is None or tuple(prior)!=(paid_rule.rule_id,paid_rule.rule_revision,paid_rule.target_digest):
                        raise Conflict
                return _result(p, events), False
            if not c.execute(
                "SELECT 1 FROM playerok_connections pc JOIN users u ON u.id=pc.user_id "
                "WHERE pc.user_id=? AND pc.playerok_account_id=? AND pc.connection_status='active' "
                "AND u.status='active'", (p.user_id, p.account_id)).fetchone():
                raise PermissionError("inactive shop")
            if paid_route:
                claims = existing_claims(c, p.user_id, p.account_id, p.deal_id)
                if legacy_delivery_exists(c, p.user_id, p.account_id, p.deal_id):
                    raise Conflict
                if fulfillment_claim is None:
                    if claims:
                        raise Conflict
                elif len(claims) != 1 or tuple(claims[0]) != (fulfillment_claim, "fulfillment_hold"):
                    raise Conflict
            balance = seller_balance(c, p.user_id)
            if balance["status"] == "unknown":
                raise Conflict
            if balance["status"] != "ready" or balance["available_minor"] < p.amount_minor:
                raise InsufficientFunds
            if balance["spent_minor"] + balance["reserved_minor"] + p.amount_minor > MAX_MINOR:
                raise Conflict
            if guard is not None:
                guard(c)
            claimed_at=check_budget(c,paid_rule,p) if paid_rule is not None else None
            if paid_route:
                key = fulfillment_key(p.account_id, p.deal_id)
                if fulfillment_claim is None:
                    c.execute("INSERT INTO processed_events(user_id,event_id,event_type,processed_at) "
                              "VALUES(?,?,'fulfillment_procurement',strftime('%Y-%m-%dT%H:%M:%SZ','now'))",
                              (p.user_id, key))
                elif c.execute("UPDATE processed_events SET event_type='fulfillment_procurement' "
                               "WHERE id=? AND user_id=? AND event_id=? AND event_type='fulfillment_hold'",
                               (fulfillment_claim, p.user_id, key)).rowcount != 1:
                    raise Conflict
            hold = _post(c, p, "hold")
            c.execute("INSERT INTO procurement_purchases(purchase_id,user_id,account_id,deal_id,fingerprint,"
                      "amount_minor,currency,hold_id) VALUES(?,?,?,?,?,?,?,?)", (*astuple(p), hold))
            if paid_rule is not None:
                attribute(c,paid_rule,p.purchase_id,claimed_at)
                if after_paid_hold is not None:
                    after_paid_hold(c)
            return _result(p, {}), True

    def reconcile(self, p: Purchase, proof_ref: str) -> Result:
        """Resolve only from an exact, independently verified internal journal record."""
        p.validate()
        if type(proof_ref) is not str or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,192}", proof_ref):
            raise ValueError("invalid proof reference")
        with self.db.tx(durable=True) as c:
            events = _events(c, p)
            if events is None:
                raise Conflict
            if any(ref == proof_ref for ref, _amount in events.values()):
                return _result(p, events)
            if c.execute("SELECT 1 FROM procurement_proofs WHERE proof_ref=?", (proof_ref,)).fetchone():
                raise Conflict
            proof = self.lookup(c, proof_ref)
            if proof is None:
                return _result(p, events)
            if (type(proof) is not VerifiedProof or type(proof.purchase) is not Purchase
                    or proof.proof_ref != proof_ref or proof.purchase != p or type(proof.outcome) is not Outcome):
                raise Conflict
            proof.purchase.validate()
            outcome = proof.outcome
            if outcome in events:
                raise Conflict
            entry, settled = None, None
            actual = proof.actual_minor
            if actual is not None and (type(actual) is not int or not 0 < actual <= p.amount_minor):
                raise Conflict
            if outcome == Outcome.BUYER_REVERSED:
                if actual is not None:
                    raise Conflict
            else:
                status = _result(p, events).status
                if status == "UNKNOWN":
                    if outcome == Outcome.SUCCESS:
                        kind, settled = "capture", p.amount_minor if actual is None else actual
                    else:
                        # Final no-charge/refunded-before-capture releases entire hold.
                        if actual is not None:
                            raise Conflict
                        kind, settled = "release", p.amount_minor
                elif status == "SUCCESS" and outcome == Outcome.REFUNDED:
                    kind, settled = "credit", events[Outcome.SUCCESS][1]
                    if type(settled) is not int or not 0 < settled <= p.amount_minor:
                        raise Conflict
                    if actual is not None and actual != settled:
                        raise Conflict
                    # Legacy fixed-price proofs may omit amount; a partial
                    # capture requires exact full refund evidence.
                    if settled != p.amount_minor and actual is None:
                        raise Conflict
                else:
                    raise Conflict
                entry = _post(c, p, kind, settled)
            c.execute("INSERT INTO procurement_proofs(proof_ref,purchase_id,outcome,entry_id) VALUES(?,?,?,?)",
                      (proof_ref, p.purchase_id, outcome.value, entry))
            if seller_balance(c, p.user_id)["status"] != "ready":
                raise Conflict
            events[outcome] = (proof_ref, settled)
            return _result(p, events)
