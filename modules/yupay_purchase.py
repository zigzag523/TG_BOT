"""Explicit seller intent on ordinary repository models. Offline fixtures ONLY.

No handlers, client flags, runtime registrations or provider credentials.
Actor IDs are server-authenticated identities supplied by the internal caller.
"""
from dataclasses import asdict, dataclass
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

import httpx

from database.procurement_settlement import (
    Conflict, InsufficientFunds, Outcome, Purchase, PurchaseLedger, VerifiedProof,
)
from database.repositories.scope_procurement import MAX_MINOR
from plugins.order_contracts import Order, require, token
from plugins.order_journal import digest
from plugins.yupay_receipts import ReceiptJournal, exact_price, matches
from plugins.yupay_v2 import ApprovedSKU, YuPayV2, quote


@dataclass(frozen=True)
class CardProduct:
    """Explicit reviewed product. The exact title is only a drift check, never a parser."""
    title: str
    brand: str
    denomination: str
    region: str
    fulfillment: str


@dataclass(frozen=True)
class Intent:
    key: str
    user_id: int
    account_id: str
    connection_id: int
    item_id: str
    operator: str
    product: CardProduct
    sku: ApprovedSKU
    recipient: tuple[tuple[str, str], ...]
    usd_cents: int
    kopecks_per_usd: int
    fee_minor: int
    total_minor: int
    expires_at: int

    def terms(self):
        require(all(token(k) for k in (self.key, self.account_id, self.item_id, self.operator)))
        require(type(self.sku) is ApprovedSKU and type(self.product) is CardProduct)
        product, sku = self.product, self.sku
        require(product.title and product.region and
                (product.brand, product.denomination, product.region) == (sku.brand, sku.denomination, sku.region),
                "product_mismatch")
        require((product.fulfillment == "voucher_code" and sku.section == "vouchers"
                 and not sku.fields and not self.recipient)
                or (product.fulfillment == "topup_receipt" and sku.section == "topups"
                    and sku.fields and self.recipient), "delivery_mismatch")
        require(type(self.recipient) is tuple and len(dict(self.recipient)) == len(self.recipient)
                and tuple(sorted(self.recipient)) == self.recipient)
        require(all(type(n) is int and 0 < n <= MAX_MINOR for n in (
            self.user_id, self.connection_id, self.usd_cents, self.kopecks_per_usd, self.total_minor, self.expires_at)))
        require(type(self.fee_minor) is int and self.fee_minor >= 0 and
                (self.usd_cents * self.kopecks_per_usd + 99) // 100 + self.fee_minor == self.total_minor)
        operation = digest(["yupay-intent-v1", self.user_id, self.account_id, self.key])
        order = Order("yupay_reseller", self.sku.sku_id, operation,
                      f"{self.usd_cents // 100}.{self.usd_cents % 100:02}", "USD", dict(self.recipient))
        fingerprint = digest([asdict(self.sku), asdict(order)])
        purchase = Purchase(operation, self.user_id, self.account_id, "intent:" + operation,
                            digest([asdict(self), fingerprint, "RUB"]), self.total_minor, "RUB")
        purchase.validate()
        return purchase, order, fingerprint


class OfflineYuPay:
    """Use only on a disposable fixture database with a synthetic operator route."""

    def __init__(self, perms, operator, transport, *, fixture_dir: TemporaryDirectory):
        require(type(fixture_dir) is TemporaryDirectory
                and Path(perms.repo.db.path).resolve().parent == Path(fixture_dir.name).resolve(),
                "disposable_fixture_required")
        require(perms.config.mock_mode is False and type(transport) is httpx.MockTransport and token(operator))
        self.perms, self.repo = perms, perms.repo
        self.operator, self.transport = operator, transport

    def _check(self, c, i):
        require(i.operator == self.operator and self.repo.clock().timestamp() < i.expires_at, "expired_route")
        require(c.execute(
            "SELECT 1 FROM items_cache i JOIN playerok_connections p ON p.user_id=i.user_id AND p.id=i.connection_id "
            "JOIN users u ON u.id=i.user_id WHERE i.user_id=? AND i.connection_id=? AND i.item_id=? "
            "AND i.status='ACTIVE' AND i.name=? AND p.playerok_account_id=? AND p.connection_status='active' AND u.status='active'",
            (i.user_id, i.connection_id, i.item_id, i.product.title, i.account_id)).fetchone(), "card_unavailable")

    def review_fixture(self, admin, i: Intent, detail):
        """System owner pins one exact synthetic operator route, recipient, FX rate and fee."""
        owner = self.perms.require_owner(admin)
        p, order, _ = i.terms()
        sku = i.sku
        item = quote(detail, sku.section, sku.brand, sku.region, order)
        line = next(x for x in detail["skus"] if x["sku_id"] == sku.sku_id)
        fields = tuple(sorted((f["key"], f["type"], f["required"], f.get("pattern")) for f in line.get("fields") or ()))
        require(exact_price(line, order)
                and item.variant == sku.denomination and detail["brand"]["name"] == sku.brand_name
                and fields == sku.fields, "unverified_quote")
        with self.repo.db.tx() as c:
            self._check(c, i)
            if not self._reviewed(c, p):
                require(not c.execute("SELECT 1 FROM yupay_intent_reviews WHERE order_id=?",
                                      (p.purchase_id,)).fetchone(), "review_conflict")
                c.execute("INSERT INTO yupay_intent_reviews(order_id,owner_telegram_id,fingerprint) "
                          "VALUES (?,?,?)", (p.purchase_id, owner.telegram_id, p.fingerprint))
        return p.fingerprint

    def _reviewed(self, c, p):
        return c.execute(
            "SELECT 1 FROM yupay_intent_reviews r JOIN users u ON u.telegram_id=r.owner_telegram_id "
            "WHERE r.order_id=? AND r.fingerprint=? AND r.owner_telegram_id=? AND u.status='active'",
            (p.purchase_id, p.fingerprint, self.perms.config.owner_telegram_id)).fetchone()

    def submit(self, actor, i: Intent, *, consent_digest):
        return self._run(actor, i, consent_digest, submit=True)

    def reconcile(self, actor, i: Intent):
        return self._run(actor, i, None, submit=False)

    def _run(self, actor, i, consent, *, submit):
        ctx = self.perms.authorize_basic(actor)
        if ctx.team_role is not None or ctx.user_id != i.user_id or i.operator != self.operator:
            raise PermissionError("seller_scope")
        try:
            p, order, fp = i.terms()
        except (TypeError, ValueError):
            return "BLOCKED"
        scope = (str(p.user_id), p.account_id, str(i.connection_id), order.provider)
        ref = "yupay:" + p.purchase_id

        def guard(c):
            self._check(c, i)
            require(c.execute("SELECT 1 FROM users WHERE id=? AND telegram_id=? AND status='active'",
                              (i.user_id, actor)).fetchone(), "seller_changed")
            require(self._reviewed(c, p), "missing_review")

        def claim_guard(c):
            guard(c)
            require(c.execute("SELECT 1 FROM procurement_purchases WHERE purchase_id=? AND user_id=? "
                              "AND fingerprint=? AND amount_minor=? AND currency='RUB'",
                              (p.purchase_id, p.user_id, p.fingerprint, p.amount_minor)).fetchone(), "missing_hold")

        journal = ReceiptJournal(self.repo.db.path, scope, order, fp, self.transport, claim_guard)

        def lookup(c, key):
            entry = journal._get(c, order.operation_id)
            if not entry or not entry.final:
                return None
            if (key != ref or entry.fingerprint != fp or entry.price_cap != order.unit_cap
                    or not matches(c, entry, entry.state)):
                raise Conflict
            if entry.state == "delivered" and bool(entry.artifact_digest) != (i.sku.section == "vouchers"):
                raise Conflict
            if entry.state == "declined":
                if entry.remote_ref or entry.evidence:
                    raise Conflict
                outcome = Outcome.DECLINED
            else:
                if not entry.remote_ref or not entry.evidence or not matches(c, entry, "pin"):
                    raise Conflict
                outcome = Outcome.SUCCESS if entry.state == "delivered" else Outcome.REFUNDED
            return VerifiedProof(p, ref, outcome)

        ledger = PurchaseLedger(self.repo.db, lookup)
        adapter = YuPayV2(httpx.MockTransport(journal.send), journal=journal, approved=(i.sku,))
        try:
            state = ledger.status(p)
            if state and state.status != "UNKNOWN":
                return state.status
            if submit:
                require(ctx.scope.connection_id == i.connection_id and consent == p.fingerprint, "consent")
                if state is None:
                    def reserve_guard(c):
                        guard(c)
                        require(not journal._get(c, order.operation_id), "preexisting_order")

                    state, created = ledger.reserve(p, guard=reserve_guard)
                    if created:
                        adapter.submit(i.sku.section, i.sku.brand, i.sku.region, order)
            elif state and journal.get(order.operation_id):
                adapter.reconcile(order)
            if state is None:
                return "BLOCKED"
            # Even after a crash between journal commit and settlement, use only persisted evidence.
            return ledger.reconcile(p, ref).status
        except (ValueError, Conflict, InsufficientFunds, sqlite3.IntegrityError):
            return "BLOCKED"
