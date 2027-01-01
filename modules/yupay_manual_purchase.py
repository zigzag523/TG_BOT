"""Ordinary internal checkout executor. Not yet registered as an HTTP handler.

System owner must approve an exact provider intent and local RUB total.
Never enable live spending before account/distribution verification. The
upstream transport sends only after atomic ledger hold + durable live claim.
User-facing preview/recovery must preserve the original recipient securely.
"""
from dataclasses import asdict, dataclass
import json
import sqlite3

from core.permissions import Feature
from database.procurement_settlement import Purchase, PurchaseLedger, VerifiedProof, Outcome, Conflict, InsufficientFunds
from plugins.order_contracts import require, token
from plugins.order_journal import digest
from plugins.yupay_live_contract import Request, Pin, usd
from plugins.yupay_merchant_transport import YuPayMerchantTransport


@dataclass(frozen=True)
class Checkout:
    request: Request
    user_id: int
    account_id: str
    connection_id: int
    merchant_id: str
    brand: str
    region: str
    denomination: str
    total_minor: int
    expires_at: int

    def purchase(self):
        self.request.validate()
        require(type(self.connection_id) is int and self.connection_id > 0 and token(self.brand)
                and isinstance(self.region,str) and bool(self.region) and isinstance(self.denomination,str) and bool(self.denomination)
                and type(self.expires_at) is int and isinstance(self.merchant_id,str) and bool(self.merchant_id), "checkout")
        p = Purchase(self.request.operation, self.user_id, self.account_id, "manual:" + self.request.operation,
                     digest(asdict(self)), self.total_minor, "RUB")
        p.validate()
        return p


class ManualPurchase:
    def __init__(self, perms, secrets, *, transport_factory=YuPayMerchantTransport):
        self.perms, self.repo, self.secrets = perms, perms.repo, secrets
        self.transport_factory = transport_factory

    def _owner(self):
        owner = self.perms.require_owner(self.perms.config.owner_telegram_id)
        ctx = self.perms.authorize_basic(owner.telegram_id)
        row = ctx.scope.get_plugin_connection("yupay_reseller")
        require(row and row["status"] == "active" and row["user_id"] == ctx.user_id, "owner_connection")
        return owner, row, self.secrets.get(row["secret_ref"], ctx.user_id)

    def _validate_exact(self, transport, i):
        data = transport.brand(i.request.section, i.brand)
        require(data["brand"].get("region") == i.region, "region")
        rows = [row for row in data["skus"] if row.get("sku_id") == i.request.sku]
        require(len(rows) == 1, "sku")
        row = rows[0]
        require(row.get("name") == i.denomination and row.get("in_stock") is True
                and row.get("currency", "USD") == "USD" and usd(row.get("price_usd")) == usd(i.request.cap), "quote_changed")
        fields = row.get("fields")
        if i.request.section == "vouchers":
            require(fields in (None, []), "voucher_fields")
        else:
            require(type(fields) is list, "fields")
            names = [spec["key"] for spec in fields]
            supplied = dict(i.request.recipient)
            require(len(names) == len(set(names)) and set(supplied) <= set(names)
                    and all(spec["required"] is False or spec["key"] in supplied for spec in fields), "fields")
            from plugins.yupay_v2 import _field
            for spec in fields:
                _field(spec, supplied.get(spec["key"]))

    def review(self, admin, i, *, provider_authorized, distribution_authorized):
        # Explicit system owner per-intent attestation, not a provider API claim.
        self.perms.require_owner(admin)
        require(self.perms.config.mock_mode is False, "mock_disabled")
        require(provider_authorized is True and distribution_authorized is True, "operator_authorization")
        p = i.purchase()
        require(self.repo.clock().timestamp() < i.expires_at, "expired")
        owner, row, key = self._owner()
        with self.transport_factory(key) as t:
            t._profile(i.merchant_id)
            self._validate_exact(t, i)
        with self.repo.db.tx() as c:
            self._shop(c, i)
            require(c.execute("SELECT 1 FROM plugin_connections WHERE user_id=? AND plugin_key='yupay_reseller' AND secret_ref=? AND status='active'", (row["user_id"], row["secret_ref"])).fetchone(), "operator_changed")
            c.execute("INSERT INTO yupay_live_manual_reviews(order_id,user_id,owner_telegram_id,merchant_id,operator_key_ref,fingerprint) VALUES(?,?,?,?,?,?)", (p.purchase_id, i.user_id, owner.telegram_id, i.merchant_id, row["secret_ref"], p.fingerprint))
        return p.fingerprint

    def _shop(self, c, i):
        require(c.execute("SELECT 1 FROM playerok_connections pc JOIN users u ON u.id=pc.user_id WHERE pc.user_id=? AND pc.id=? AND pc.playerok_account_id=? AND pc.connection_status='active' AND u.status='active'", (i.user_id,i.connection_id,i.account_id)).fetchone(), "shop")

    def _actor(self, actor, i, *, write=False):
        ctx = self.perms.authorize(actor, Feature.PLUGINS) if write else self.perms.authorize_basic(actor)
        require(ctx.team_role is None and ctx.user_id == i.user_id
                and (not write or ctx.scope.connection_id == i.connection_id), "seller_scope")

    def _ledger(self, p, *, voucher):
        def lookup(c, ref):
            row = c.execute("SELECT state,fingerprint,artifact_ref,artifact_digest FROM yupay_live_manual_orders WHERE order_id=? AND user_id=?", (p.purchase_id,p.user_id)).fetchone()
            if not row or row["fingerprint"] != p.fingerprint:
                return None
            mapping = {"delivered": Outcome.SUCCESS, "refunded": Outcome.REFUNDED, "declined": Outcome.DECLINED}
            outcome = mapping.get(row["state"])
            if outcome is Outcome.SUCCESS and voucher and not (row["artifact_ref"] and row["artifact_digest"]):
                return None
            return VerifiedProof(p, ref, outcome) if outcome else None
        return PurchaseLedger(self.repo.db, lookup)

    def submit(self, actor, i, *, consent_digest):
        require(self.perms.config.mock_mode is False and self.perms.config.yupay_live_purchase is True, "live_disabled")
        self._actor(actor,i,write=True)
        p = i.purchase()
        require(consent_digest == p.fingerprint and self.repo.clock().timestamp() < i.expires_at, "consent")
        ledger = self._ledger(p,voucher=i.request.section == "vouchers")
        existing = ledger.status(p)
        if existing is not None:
            return existing.status
        owner, row, key = self._owner()
        with self.transport_factory(key) as t:
            self._validate_exact(t,i)
            if i.request.section == "topups" and not t.verify_player(i.brand,i.request):
                return "NOT_STARTED"
            def claim(request, balance):
                def guard(c):
                    self._shop(c,i)
                    require(self.repo.clock().timestamp() < i.expires_at and c.execute("SELECT 1 FROM yupay_live_manual_reviews r JOIN users u ON u.telegram_id=r.owner_telegram_id JOIN plugin_connections pc ON pc.user_id=u.id WHERE r.order_id=? AND r.user_id=? AND r.fingerprint=? AND r.merchant_id=? AND r.owner_telegram_id=? AND r.operator_key_ref=? AND pc.plugin_key='yupay_reseller' AND pc.secret_ref=r.operator_key_ref AND pc.status='active' AND u.status='active'", (p.purchase_id,i.user_id,p.fingerprint,i.merchant_id,owner.telegram_id,row["secret_ref"])).fetchone(), "review")
                    require(c.execute("SELECT 1 FROM users WHERE id=? AND telegram_id=? AND status='active'", (i.user_id,actor)).fetchone(), "seller_changed")
                    c.execute("INSERT INTO yupay_live_manual_orders(order_id,user_id,fingerprint,merchant_id) VALUES(?,?,?,?)", (p.purchase_id,i.user_id,p.fingerprint,i.merchant_id))
                try:
                    _, won = ledger.reserve(p,guard=guard)
                    return won
                except (ValueError, InsufficientFunds, Conflict, sqlite3.IntegrityError):
                    return False
            result = t.submit_once(i.request,expected_merchant=i.merchant_id,claim=claim)
        if result.state == "not_started":
            raced = ledger.status(p)
            return raced.status if raced else "NOT_STARTED"
        try:
            with self.repo.db.tx() as c:
                if result.pin:
                    c.execute("UPDATE yupay_live_manual_orders SET state='pending',remote_ref=?,pin_json=? WHERE order_id=? AND fingerprint=? AND state='unknown'", (result.pin.reference,json.dumps(asdict(result.pin)),p.purchase_id,p.fingerprint))
                elif result.state == "declined":
                    c.execute("UPDATE yupay_live_manual_orders SET state='declined' WHERE order_id=? AND fingerprint=? AND state='unknown'", (p.purchase_id,p.fingerprint))
        except sqlite3.IntegrityError:
            return "UNKNOWN"
        return ledger.reconcile(p,"yupay-live:"+p.purchase_id).status

    def reconcile(self, actor, i):
        require(self.perms.config.mock_mode is False, "mock_disabled")
        self._actor(actor,i)
        p=i.purchase();ledger=self._ledger(p,voucher=i.request.section == "vouchers")
        current=ledger.status(p)
        if current is None or current.status != "UNKNOWN":
            return current.status if current else "NOT_STARTED"
        with self.repo.db.tx(write=False) as c:
            row=c.execute("SELECT * FROM yupay_live_manual_orders WHERE order_id=? AND fingerprint=? AND user_id=?", (p.purchase_id,p.fingerprint,p.user_id)).fetchone()
        if not row or not row["pin_json"] or row["state"] != "pending":
            return ledger.reconcile(p,"yupay-live:"+p.purchase_id).status
        pin=Pin(**json.loads(row["pin_json"]))
        _, _, key=self._owner()
        with self.transport_factory(key) as t:
            obs,code=t.read_private_delivery(i.request,pin,expected_merchant=i.merchant_id)
        ref=None
        if obs.state == "delivered" and i.request.section == "vouchers":
            require(code and obs.artifact_digest, "artifact")
            ref=self.secrets.put(i.user_id,code)
        if obs.state in ("delivered","refunded"):
            try:
                with self.repo.db.tx() as c:
                    changed=c.execute("UPDATE yupay_live_manual_orders SET state=?,artifact_ref=?,artifact_digest=? WHERE order_id=? AND fingerprint=? AND state='pending'", (obs.state,ref,obs.artifact_digest,p.purchase_id,p.fingerprint)).rowcount
                if not changed and ref:
                    self.secrets.delete(ref,i.user_id)
            except BaseException:
                if ref:
                    self.secrets.delete(ref,i.user_id)
                raise
        return ledger.reconcile(p,"yupay-live:"+p.purchase_id).status

    def retrieve_code(self, actor, i):
        """Internal explicit seller reveal only after durable capture; no logging."""
        self._actor(actor,i)
        p=i.purchase()
        current=self._ledger(p,voucher=i.request.section == "vouchers").status(p)
        require(i.request.section == "vouchers" and current and current.status == "SUCCESS", "not_delivered")
        with self.repo.db.tx(write=False) as c:
            row=c.execute("SELECT artifact_ref FROM yupay_live_manual_orders WHERE order_id=? AND fingerprint=? AND user_id=? AND state='delivered'", (p.purchase_id,p.fingerprint,p.user_id)).fetchone()
        require(row and row["artifact_ref"], "artifact_missing")
        return self.secrets.get(row["artifact_ref"],i.user_id)
