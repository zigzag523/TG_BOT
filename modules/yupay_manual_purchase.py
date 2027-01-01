"""Ordinary internal checkout executor. Not yet registered as an HTTP handler.

System owner must approve an exact provider intent and local RUB total.
Never enable live spending before account/distribution verification. The
upstream transport sends only after atomic ledger hold + durable live claim.
User-facing preview/recovery must preserve the original recipient securely.
"""
from dataclasses import asdict, dataclass, replace
import json
import sqlite3
import uuid

from core.permissions import Feature
from database.procurement_settlement import Purchase, PurchaseLedger, VerifiedProof, Outcome, Conflict, InsufficientFunds
from plugins.order_contracts import require, token
from plugins.order_journal import digest
from plugins.yupay_live_contract import Request, Pin, usd
from plugins.yupay_merchant_transport import YuPayMerchantTransport
from modules.procurement_quote import PriceEvidence, FXEvidence, Charges, assess_quote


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
    cost_evidence_json: str = ""  # canonical trusted quote inputs, encrypted with intent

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

    def _owner_row(self):
        owner = self.perms.require_owner(self.perms.config.owner_telegram_id)
        ctx = self.perms.authorize_basic(owner.telegram_id)
        row = ctx.scope.get_plugin_connection("yupay_reseller")
        require(row and row["status"] == "active" and row["user_id"] == ctx.user_id, "owner_connection")
        return owner, row

    def _owner(self):
        owner, row = self._owner_row()
        return owner, row, self.secrets.get(row["secret_ref"], row["user_id"])

    def _validate_exact(self, transport, i):
        data = transport.brand(i.request.section, i.brand)
        require(data["brand"].get("region") == i.region, "region")
        rows = [row for row in data["skus"] if row.get("sku_id") == i.request.sku]
        require(len(rows) == 1, "sku")
        row = rows[0]
        require(row.get("name") == i.denomination and row.get("in_stock") is True
                and row.get("currency", "USD") == "USD" and usd(row.get("price_usd")) == usd(i.request.cap), "quote_changed")
        stock = row.get("stock")
        require(stock is None or type(stock) is int and stock > 0, "stock_unavailable")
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

    @staticmethod
    def _quote(i, now, *, actual_usd=None):
        # Proven funding rate and fee policy are pinned to the claim time.
        # Re-evaluate the same contract for the actual supplier charge, never
        # multiply by an unverified client FX or reuse the reserved maximum.
        values = json.loads(i.cost_evidence_json)
        price = PriceEvidence(**values["price"])
        fx = FXEvidence(**values["fx"])
        charges = Charges(**values["charges"])
        require(price.currency == "USD" and usd(str(price.amount)) == usd(i.request.cap), "quote_amount")
        if actual_usd is not None:
            require(usd(actual_usd) <= usd(i.request.cap), "cap_exceeded")
            price = replace(price, amount=actual_usd)
        result = assess_quote(price,fx,charges,expected_provider="yupay_reseller",expected_sku=i.request.sku,now=now)
        require(result.cost_basis == "verified" and type(result.total_minor) is int
                and 0 < result.total_minor <= i.total_minor, "quote_unverified")
        if actual_usd is None:
            require(result.total_minor == i.total_minor, "quote_total_changed")
        return result.total_minor

    @staticmethod
    def _public_intent(i):
        p=i.purchase()
        return {"order_id":p.purchase_id,"fingerprint":p.fingerprint,
                "total_minor":i.total_minor,"expires_at":i.expires_at}

    @staticmethod
    def _request_replay(c, user_id, request_key, request_digest):
        row=c.execute("SELECT order_id,request_digest FROM yupay_live_manual_intents "
                      "WHERE user_id=? AND request_key=?",(user_id,request_key)).fetchone()
        if row:
            require(row["request_digest"] == request_digest,"intent_request_conflict")
            return row["order_id"]
        return None

    def prepare(self, actor, proposal: Checkout, *, request_key: str, price: PriceEvidence,
                fx: FXEvidence, charges: Charges):
        """Internal trusted quote adapter; seller-bound request replay never creates a second intent."""
        require(type(proposal) is Checkout and proposal.request.section == "vouchers" and not proposal.cost_evidence_json, "voucher_only")
        require(type(price) is PriceEvidence and type(fx) is FXEvidence and type(charges) is Charges, "trusted_quote_required")
        require(self.perms.config.mock_mode is False, "mock_disabled")
        require(token(request_key) and 16 <= len(request_key) <= 128, "request_key")
        self._actor(actor,proposal)
        evidence=json.dumps({"price":asdict(price),"fx":asdict(fx),"charges":asdict(charges)},
                            sort_keys=True,separators=(",",":"),default=str)
        # Exclude any caller supplied operation ID: only the server generates it.
        normalized=replace(proposal,request=replace(proposal.request,operation="prepare-request"),cost_evidence_json=evidence)
        request_digest=digest(asdict(normalized))
        with self.repo.db.tx(write=False) as c:
            prior=self._request_replay(c,proposal.user_id,request_key,request_digest)
        if prior is not None:
            return self._public_intent(self._load(actor,prior)[0])
        i=replace(normalized,request=replace(normalized.request,operation=uuid.uuid4().hex))
        self._actor(actor,i,write=True)
        p=i.purchase()
        now=int(self.repo.clock().timestamp())
        require(now < i.expires_at <= min(now+300,price.expires_at,fx.expires_at,charges.expires_at),"expired")
        self._quote(i,now)
        owner,operator=self._owner_row()
        with self.repo.db.tx(write=False) as c:
            shop=self._shop(c,i)
        payload=json.dumps(asdict(i),ensure_ascii=False,sort_keys=True,separators=(",",":"))
        ref=self.secrets.put(i.user_id,payload)
        try:
            with self.repo.db.tx(durable=True) as c:
                prior=self._request_replay(c,i.user_id,request_key,request_digest)
                if prior is None:
                    self._actor(actor,i,write=True,audit=False)
                    require(self._shop(c,i)["seller_key_ref"] == shop["seller_key_ref"],"shop_changed")
                    require(c.execute("SELECT 1 FROM users u JOIN plugin_connections pc ON pc.user_id=u.id "
                                      "WHERE u.telegram_id=? AND u.status='active' AND pc.plugin_key='yupay_reseller' "
                                      "AND pc.secret_ref=? AND pc.status='active'",(owner.telegram_id,operator["secret_ref"])).fetchone(),"operator_changed")
                    require(self.repo.clock().timestamp() < i.expires_at,"expired")
                    c.execute("INSERT INTO yupay_live_manual_intents(order_id,user_id,request_key,request_digest,connection_id,account_id,seller_key_ref,"
                              "owner_telegram_id,merchant_id,operator_key_ref,payload_ref,fingerprint,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                              (p.purchase_id,i.user_id,request_key,request_digest,i.connection_id,i.account_id,shop["seller_key_ref"],
                               owner.telegram_id,i.merchant_id,operator["secret_ref"],ref,p.fingerprint,i.expires_at))
        except BaseException:
            self.secrets.delete(ref,i.user_id)
            raise
        if prior is not None:
            self.secrets.delete(ref,i.user_id)
            return self._public_intent(self._load(actor,prior)[0])
        return self._public_intent(i)

    def _load(self, actor, order_id, *, admin=False):
        require(token(order_id), "intent")
        if admin:
            self.perms.require_owner(actor)
            uid = None
        else:
            ctx = self.perms.authorize_basic(actor)
            require(ctx.team_role is None, "seller_scope")
            uid = ctx.user_id
        with self.repo.db.tx(write=False) as c:
            row = c.execute("SELECT * FROM yupay_live_manual_intents WHERE order_id=? AND (? IS NULL OR user_id=?)",
                            (order_id,uid,uid)).fetchone()
            require(row, "intent")
            row = dict(row)
        payload = json.loads(self.secrets.get(row["payload_ref"],row["user_id"]))
        request = payload.pop("request")
        request["recipient"] = tuple(tuple(pair) for pair in request["recipient"])
        i = Checkout(Request(**request), **payload)
        p = i.purchase()
        require(p.purchase_id == order_id and p.fingerprint == row["fingerprint"]
                and (i.user_id,i.account_id,i.connection_id,i.merchant_id,i.expires_at) ==
                (row["user_id"],row["account_id"],row["connection_id"],row["merchant_id"],row["expires_at"]), "intent_mismatch")
        return i, row

    def _intent_current(self, c, i, intent):
        require(self._shop(c, i)["seller_key_ref"] == intent["seller_key_ref"], "shop_changed")
        require(c.execute("SELECT 1 FROM users u JOIN plugin_connections pc ON pc.user_id=u.id "
                          "WHERE u.telegram_id=? AND u.status='active' AND pc.plugin_key='yupay_reseller' "
                          "AND pc.secret_ref=? AND pc.status='active'", (intent["owner_telegram_id"], intent["operator_key_ref"])).fetchone(), "operator_changed")
        require(self.repo.clock().timestamp() < i.expires_at, "expired")
        self._quote(i,int(self.repo.clock().timestamp()))

    def _reviewed(self, c, p, intent):
        return c.execute("SELECT 1 FROM yupay_live_manual_reviews WHERE order_id=? AND user_id=? "
                         "AND fingerprint=? AND merchant_id=? AND owner_telegram_id=? AND operator_key_ref=?",
                         (p.purchase_id,p.user_id,p.fingerprint,intent["merchant_id"],intent["owner_telegram_id"],intent["operator_key_ref"])).fetchone()

    def review(self, admin, order_id, *, provider_authorized, distribution_authorized):
        self.perms.require_owner(admin)
        require(self.perms.config.mock_mode is False, "mock_disabled")
        require(provider_authorized is True and distribution_authorized is True, "operator_authorization")
        i, intent = self._load(admin, order_id, admin=True)
        p = i.purchase()
        with self.repo.db.tx(write=False) as c:
            self._intent_current(c,i,intent)
            if self._reviewed(c,p,intent):
                return p.fingerprint
        owner, row, key = self._owner()
        require(row["secret_ref"] == intent["operator_key_ref"] and owner.telegram_id == intent["owner_telegram_id"], "operator_changed")
        with self.transport_factory(key) as t:
            t._profile(i.merchant_id)
            self._validate_exact(t, i)
        with self.repo.db.tx(durable=True) as c:
            self._intent_current(c,i,intent)
            if not self._reviewed(c,p,intent):
                c.execute("INSERT INTO yupay_live_manual_reviews(order_id,user_id,owner_telegram_id,merchant_id,operator_key_ref,fingerprint) VALUES(?,?,?,?,?,?)",
                          (p.purchase_id,i.user_id,owner.telegram_id,i.merchant_id,row["secret_ref"],p.fingerprint))
        return p.fingerprint

    def _shop(self, c, i):
        row = c.execute("SELECT pc.encrypted_credentials_reference AS seller_key_ref FROM playerok_connections pc JOIN users u ON u.id=pc.user_id WHERE pc.user_id=? AND pc.id=? AND pc.playerok_account_id=? AND pc.connection_status='active' AND u.status='active'", (i.user_id,i.connection_id,i.account_id)).fetchone()
        require(row and row["seller_key_ref"], "shop")
        return row

    def _actor(self, actor, i, *, write=False, audit=True):
        ctx = self.perms.authorize(actor, Feature.PLUGINS, audit=audit) if write else self.perms.authorize_basic(actor)
        require(ctx.team_role is None and ctx.user_id == i.user_id
                and (not write or ctx.scope.connection_id == i.connection_id), "seller_scope")

    def _ledger(self, p, *, voucher):
        def lookup(c, ref):
            row = c.execute("SELECT state,fingerprint,artifact_ref,artifact_digest,actual_minor FROM yupay_live_manual_orders WHERE order_id=? AND user_id=?", (p.purchase_id,p.user_id)).fetchone()
            if not row or row["fingerprint"] != p.fingerprint:
                return None
            mapping = {"delivered": Outcome.SUCCESS, "refunded": Outcome.REFUNDED, "declined": Outcome.DECLINED}
            outcome = mapping.get(row["state"])
            if outcome is Outcome.SUCCESS and voucher and not (row["artifact_ref"] and row["artifact_digest"]):
                return None
            if outcome is Outcome.SUCCESS:
                actual = row["actual_minor"]
                if type(actual) is not int or not 0 < actual <= p.amount_minor:
                    return None
                return VerifiedProof(p,ref,outcome,actual)
            return VerifiedProof(p, ref, outcome) if outcome else None
        return PurchaseLedger(self.repo.db, lookup)

    def submit(self, actor, order_id, *, consent_digest):
        require(self.perms.config.mock_mode is False and self.perms.config.yupay_live_purchase is True, "live_disabled")
        i, intent = self._load(actor, order_id)
        p = i.purchase()
        require(consent_digest == p.fingerprint, "consent")
        ledger = self._ledger(p,voucher=i.request.section == "vouchers")
        existing = ledger.status(p)
        if existing is not None:
            return existing.status
        self._actor(actor,i,write=True)
        with self.repo.db.tx(write=False) as c:
            self._intent_current(c,i,intent)
            if not self._reviewed(c,p,intent):
                return "NOT_STARTED"
        owner, row, key = self._owner()
        require(row["secret_ref"] == intent["operator_key_ref"] and owner.telegram_id == intent["owner_telegram_id"], "operator_changed")
        with self.transport_factory(key) as t:
            self._validate_exact(t,i)
            if i.request.section == "topups" and not t.verify_player(i.brand,i.request):
                return "NOT_STARTED"
            def claim(request, balance):
                def guard(c):
                    require(self.perms.config.mock_mode is False and self.perms.config.yupay_live_purchase is True, "live_disabled")
                    self._actor(actor,i,write=True,audit=False)
                    self._intent_current(c,i,intent)
                    require(self._reviewed(c,p,intent), "review")
                    require(c.execute("SELECT 1 FROM users WHERE id=? AND telegram_id=? AND status='active'", (i.user_id,actor)).fetchone(), "seller_changed")
                    c.execute("INSERT INTO yupay_live_manual_orders(order_id,user_id,fingerprint,merchant_id,claimed_at) VALUES(?,?,?,?,?)", (p.purchase_id,i.user_id,p.fingerprint,i.merchant_id,int(self.repo.clock().timestamp())))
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
            with self.repo.db.tx(durable=True) as c:
                if result.pin:
                    c.execute("UPDATE yupay_live_manual_orders SET state='pending',remote_ref=?,pin_json=? WHERE order_id=? AND fingerprint=? AND state='unknown'", (result.pin.reference,json.dumps(asdict(result.pin)),p.purchase_id,p.fingerprint))
                elif result.state == "declined":
                    c.execute("UPDATE yupay_live_manual_orders SET state='declined' WHERE order_id=? AND fingerprint=? AND state='unknown'", (p.purchase_id,p.fingerprint))
        except sqlite3.IntegrityError:
            return "UNKNOWN"
        return ledger.reconcile(p,"yupay-live:"+p.purchase_id).status

    def reconcile(self, actor, order_id):
        require(self.perms.config.mock_mode is False, "mock_disabled")
        i, _intent = self._load(actor,order_id)
        self._actor(actor,i)
        p=i.purchase();ledger=self._ledger(p,voucher=i.request.section == "vouchers")
        current=ledger.status(p)
        if current is None or current.status != "UNKNOWN":
            return current.status if current else "NOT_STARTED"
        with self.repo.db.tx(write=False) as c:
            row=c.execute("SELECT * FROM yupay_live_manual_orders WHERE order_id=? AND fingerprint=? AND user_id=?", (p.purchase_id,p.fingerprint,p.user_id)).fetchone()
        if not row or row["state"] not in ("unknown","pending"):
            return ledger.reconcile(p,"yupay-live:"+p.purchase_id).status
        _, _, key=self._owner()
        with self.transport_factory(key) as t:
            if row["pin_json"] and row["state"] == "pending":
                pin=Pin(**json.loads(row["pin_json"]))
                obs,code=t.read_private_delivery(i.request,pin,expected_merchant=i.merchant_id)
            elif row["state"] == "unknown" and not row["pin_json"]:
                pin,obs,code=t.recover_private_delivery(i.request,expected_merchant=i.merchant_id,
                    claimed_at=row["claimed_at"],now=int(self.repo.clock().timestamp()))
                if pin is None:
                    return "UNKNOWN"
                encoded=json.dumps(asdict(pin))
                with self.repo.db.tx(durable=True) as c:
                    c.execute("UPDATE yupay_live_manual_orders SET state='pending',remote_ref=?,pin_json=? "
                              "WHERE order_id=? AND fingerprint=? AND state='unknown' AND pin_json IS NULL",
                              (pin.reference,encoded,p.purchase_id,p.fingerprint))
                    current=c.execute("SELECT state,pin_json FROM yupay_live_manual_orders WHERE order_id=? AND fingerprint=?",
                                      (p.purchase_id,p.fingerprint)).fetchone()
                    if not current or current["state"] != "pending" or current["pin_json"] != encoded:
                        return "UNKNOWN"
            else:
                return "UNKNOWN"
        actual = None
        if obs.state == "delivered":
            try:
                actual = self._quote(i,row["claimed_at"],actual_usd=pin.charged_usd)
            except (ValueError,TypeError,KeyError):
                return "UNKNOWN"  # unverified cost never releases or overcaptures
        ref=None
        if obs.state == "delivered" and i.request.section == "vouchers":
            require(code and obs.artifact_digest, "artifact")
            ref=self.secrets.put(i.user_id,code)
        if obs.state in ("delivered","refunded"):
            try:
                with self.repo.db.tx(durable=True) as c:
                    changed=c.execute("UPDATE yupay_live_manual_orders SET state=?,artifact_ref=?,artifact_digest=?,actual_minor=? WHERE order_id=? AND fingerprint=? AND state='pending'", (obs.state,ref,obs.artifact_digest,actual,p.purchase_id,p.fingerprint)).rowcount
                if not changed and ref:
                    self.secrets.delete(ref,i.user_id)
            except BaseException:
                if ref:
                    self.secrets.delete(ref,i.user_id)
                raise
        return ledger.reconcile(p,"yupay-live:"+p.purchase_id).status

    def retrieve_code(self, actor, order_id):
        """Internal explicit seller reveal only after durable capture; no logging."""
        i, _intent = self._load(actor,order_id)
        self._actor(actor,i)
        p=i.purchase()
        current=self._ledger(p,voucher=i.request.section == "vouchers").status(p)
        require(i.request.section == "vouchers" and current and current.status == "SUCCESS", "not_delivered")
        with self.repo.db.tx(write=False) as c:
            row=c.execute("SELECT artifact_ref FROM yupay_live_manual_orders WHERE order_id=? AND fingerprint=? AND user_id=? AND state='delivered'", (p.purchase_id,p.fingerprint,p.user_id)).fetchone()
        require(row and row["artifact_ref"], "artifact_missing")
        return self.secrets.get(row["artifact_ref"],i.user_id)
