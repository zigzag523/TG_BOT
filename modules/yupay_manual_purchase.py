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
from modules.yupay_operator_funding import OperatorFunding
from modules.catalogue_selection import catalogue_binding_digest

MAX_CONSENTED_INTENTS_PER_DAY=200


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
    funding_policy_id: str = ""
    catalogue_revision: str = ""  # opaque exact server cache/credential snapshot, encrypted with intent
    preview_id: str = ""
    preview_consent_digest: str = ""
    catalogue_identity: str = ""  # encrypted digest of seller shop + supplier revision

    def identity_payload(self):
        value=asdict(self)
        for optional in ("catalogue_revision","preview_id","preview_consent_digest","catalogue_identity"):
            if not value[optional]:
                value.pop(optional)
        return value

    def purchase(self):
        self.request.validate()
        require(type(self.connection_id) is int and self.connection_id > 0 and token(self.brand)
                and isinstance(self.region,str) and bool(self.region) and isinstance(self.denomination,str) and bool(self.denomination)
                and type(self.expires_at) is int and isinstance(self.merchant_id,str) and bool(self.merchant_id), "checkout")
        p = Purchase(self.request.operation, self.user_id, self.account_id, "manual:" + self.request.operation,
                     digest(self.identity_payload()), self.total_minor, "RUB")
        p.validate()
        return p


@dataclass(frozen=True)
class VoucherSelection:
    """Internal verified catalogue candidate, never a free-form title search."""
    connection_id: int
    account_id: str
    brand: str
    region: str
    denomination: str
    sku: str
    catalogue_revision: str = ""
    selection_expires_at: int | None = None
    catalogue_identity: str = ""


@dataclass(frozen=True)
class PreviewConsent:
    """Trusted server-cache observation explicitly acknowledged by the seller.

    No owner approval, payment authorization, or provider write is implied.
    """
    user_id: int
    catalogue_revision: str
    preview_id: str
    sku: str
    provider_price_usd: str
    base_minor: int
    fee_minor: int
    markup_minor: int
    total_minor: int
    funding_policy_id: str
    expires_at: int

    def validate(self):
        require(type(self.user_id) is int and self.user_id>0
                and type(self.catalogue_revision) is str and len(self.catalogue_revision)==64
                and token(self.preview_id) and len(self.preview_id)==32
                and token(self.funding_policy_id) and type(self.expires_at) is int
                and all(type(x) is int and 0<=x<=2**53-1 for x in
                        (self.base_minor,self.fee_minor,self.markup_minor,self.total_minor))
                and self.total_minor==self.base_minor+self.fee_minor+self.markup_minor
                and self.total_minor>0,"preview_consent")
        usd(self.provider_price_usd)

    def fingerprint(self):
        self.validate()
        return digest(asdict(self))

    def matches(self,proposal,cost):
        self.validate()
        return (proposal.user_id==self.user_id and proposal.catalogue_revision==self.catalogue_revision
                and proposal.request.sku==self.sku and proposal.request.section=="vouchers"
                and usd(proposal.request.cap)==usd(self.provider_price_usd)
                and proposal.funding_policy_id==self.funding_policy_id
                and cost.cost_basis=="verified"
                and (cost.base_minor,cost.fee_minor,cost.markup_minor,cost.total_minor)==
                    (self.base_minor,self.fee_minor,self.markup_minor,self.total_minor)
                and proposal.total_minor==self.total_minor)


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
        key=self.secrets.get(row["secret_ref"], row["user_id"])
        self._owner_current(owner,row)
        return owner,row,key

    def _owner_current(self,owner,row):
        live,current=self._owner_row()
        require(live.id==owner.id and live.telegram_id==owner.telegram_id
                and current["user_id"]==row["user_id"] and current["secret_ref"]==row["secret_ref"],
                "operator_changed")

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

    def _policy_current(self,c,i,owner_id,operator_ref):
        row=c.execute("SELECT * FROM yupay_operator_funding_policies WHERE owner_user_id=? "
                      "ORDER BY observed_at DESC,rowid DESC LIMIT 1",(owner_id,)).fetchone()
        require(row and row["policy_id"]==i.funding_policy_id and row["operator_key_ref"]==operator_ref
                and row["merchant_id"]==i.merchant_id and self.repo.clock().timestamp()<row["expires_at"],"funding_not_current")
        fx,charges=OperatorFunding.quote_inputs(dict(row))
        evidence=json.loads(i.cost_evidence_json)
        require(evidence["fx"]==asdict(fx) and evidence["charges"]==asdict(charges),"funding_quote_changed")
        return dict(row)

    @staticmethod
    def _selection_matches(i,selection):
        return (i.connection_id,i.account_id,i.brand,i.region,i.denomination,i.request.sku,i.catalogue_revision,i.catalogue_identity)==(
            selection.connection_id,selection.account_id,selection.brand,selection.region,selection.denomination,selection.sku,selection.catalogue_revision,selection.catalogue_identity)

    def prepare_from_operator(self,actor,selection: VoucherSelection,*,request_key: str,selection_guard=None):
        """Read exact operator offer with approved funding evidence; persist preview only."""
        require(type(selection) is VoucherSelection and token(request_key) and 16<=len(request_key)<=128,"selection")
        require(not selection.catalogue_revision or (len(selection.catalogue_revision)==64 and callable(selection_guard)), "catalogue_guard")
        if selection_guard is not None:
            selection_guard()
        ctx=self.perms.authorize_basic(actor)
        require(ctx.team_role is None,"seller_scope")
        with self.repo.db.tx(write=False) as c:
            prior=c.execute("SELECT order_id FROM yupay_live_manual_intents WHERE user_id=? AND request_key=?",
                            (ctx.user_id,request_key)).fetchone()
        if prior:
            old,_=self._load(actor,prior["order_id"])
            require(self._selection_matches(old,selection),"intent_request_conflict")
            if selection_guard is not None:
                selection_guard()
            return self._public_intent(old)
        proposal,price,fx,charges,_=self.quote_from_operator(actor,selection,selection_guard=selection_guard)
        return self.prepare(actor,proposal,request_key=request_key,price=price,fx=fx,charges=charges,
                            selection_guard=selection_guard)

    def prepare_from_consented_preview(self,actor,selection: VoucherSelection,*,request_key,consent: PreviewConsent,
                                       selection_guard):
        """Dormant internal step: persist only the exact price explicitly acknowledged."""
        require(type(consent) is PreviewConsent and type(selection) is VoucherSelection
                and token(request_key) and 16<=len(request_key)<=128 and callable(selection_guard),"preview_consent")
        consent.validate()
        ctx=self.perms.authorize(actor,Feature.PLUGINS,audit=False)
        require(ctx.team_role is None and ctx.user_id==consent.user_id
                and ctx.scope.connection_id==selection.connection_id
                and selection.catalogue_revision==consent.catalogue_revision
                and selection.sku==consent.sku,"seller_scope")
        selection_guard()
        pin=consent.fingerprint()
        with self.repo.db.tx(write=False) as c:
            prior=c.execute("SELECT order_id FROM yupay_live_manual_intents WHERE user_id=? AND request_key=?",
                            (ctx.user_id,request_key)).fetchone()
        if prior:
            old,_=self._load(actor,prior["order_id"])
            require(self._selection_matches(old,selection) and old.preview_id==consent.preview_id
                    and old.preview_consent_digest==pin,"intent_request_conflict")
            selection_guard()
            return self._public_intent(old)
        require(self.repo.clock().timestamp()<consent.expires_at,"preview_expired")
        proposal,price,fx,charges,cost=self.quote_from_operator(actor,selection,selection_guard=selection_guard)
        require(consent.matches(proposal,cost),"preview_quote_changed")
        proposal=replace(proposal,preview_id=consent.preview_id,preview_consent_digest=pin,
                         expires_at=min(proposal.expires_at,consent.expires_at))
        return self.prepare(actor,proposal,request_key=request_key,price=price,fx=fx,charges=charges,
                            selection_guard=selection_guard,consent=consent)

    def quote_from_operator(self,actor,selection: VoucherSelection,*,selection_guard=None):
        """Actual read-only operator quote. No intent file, hold or journal entry."""
        require(type(selection) is VoucherSelection and
                (not selection.catalogue_revision or callable(selection_guard)),"catalogue_guard")
        if selection_guard is not None:
            selection_guard()
        ctx=self.perms.authorize(actor,Feature.PLUGINS)
        require(ctx.team_role is None and ctx.scope.connection_id==selection.connection_id,"seller_scope")
        shop=ctx.scope.get_connection(selection.connection_id)
        require(shop and shop.status=="active" and shop.playerok_account_id==selection.account_id,"shop")
        funding=OperatorFunding(self.perms,self.secrets,transport_factory=self.transport_factory)
        policy=funding.current()
        owner,row,key=self._owner()
        require(owner.id==policy["owner_user_id"] and row["secret_ref"]==policy["operator_key_ref"],"operator_changed")
        def current():
            self._owner_current(owner,row)
            fresh=self.perms.authorize(actor,Feature.PLUGINS,audit=False)
            current_shop=fresh.scope.get_connection(selection.connection_id)
            require(fresh.team_role is None and fresh.user_id==ctx.user_id
                    and fresh.scope.connection_id==selection.connection_id and current_shop
                    and current_shop.status=="active" and current_shop.playerok_account_id==selection.account_id
                    and current_shop.credentials_ref==shop.credentials_ref and funding.current()==policy,"quote_scope_changed")
            if selection_guard is not None:
                selection_guard()
        with self.transport_factory(key) as transport:
            current()
            balance=transport._profile(policy["merchant_id"])
            current()
            with self.repo.db.tx(write=False) as c:
                funding.verify_deposit(c,policy,format(balance,"f"))
            current()
            data=transport.brand("vouchers",selection.brand)
            current()
            require(data["brand"].get("region")==selection.region,"region")
            matches=[r for r in data["skus"] if r.get("sku_id")==selection.sku]
            require(len(matches)==1,"sku")
            sku=matches[0];amount=usd(sku.get("price_usd"))
            stock=sku.get("stock")
            require(sku.get("name")==selection.denomination and sku.get("in_stock") is True
                    and (stock is None or type(stock) is int and stock>0)
                    and sku.get("fields") in (None,[]) and sku.get("currency","USD")=="USD"
                    and balance>=amount,"quote_unavailable")
        if selection_guard is not None:
            selection_guard()
        now=int(self.repo.clock().timestamp())
        expires=min(now+300,policy["expires_at"],selection.selection_expires_at if selection.selection_expires_at is not None else now+300)
        require(expires>now,"price_stale")
        price=PriceEvidence("yupay_reseller",selection.sku,format(amount,"f"),"USD","provider_quote",
                            now,expires,True,True,digest([policy["merchant_id"],asdict(selection),format(amount,"f"),now]))
        fx,charges=funding.quote_inputs(policy)
        quote=assess_quote(price,fx,charges,expected_provider="yupay_reseller",expected_sku=selection.sku,now=now)
        require(quote.cost_basis=="verified" and type(quote.total_minor) is int,"quote_unverified")
        proposal=Checkout(Request("operator-quote",selection.sku,"vouchers",format(amount,"f")),ctx.user_id,
                          selection.account_id,selection.connection_id,policy["merchant_id"],selection.brand,
                          selection.region,selection.denomination,quote.total_minor,expires,funding_policy_id=policy["policy_id"],
                          catalogue_revision=selection.catalogue_revision,catalogue_identity=selection.catalogue_identity)
        return proposal,price,fx,charges,quote

    def prepare(self, actor, proposal: Checkout, *, request_key: str, price: PriceEvidence,
                fx: FXEvidence, charges: Charges, selection_guard=None, consent: PreviewConsent | None = None):
        """Internal trusted quote adapter; seller-bound request replay never creates a second intent."""
        require(type(proposal) is Checkout and proposal.request.section == "vouchers" and not proposal.cost_evidence_json and token(proposal.funding_policy_id), "voucher_only")
        require(type(price) is PriceEvidence and type(fx) is FXEvidence and type(charges) is Charges, "trusted_quote_required")
        require(self.perms.config.mock_mode is False, "mock_disabled")
        require(token(request_key) and 16 <= len(request_key) <= 128, "request_key")
        require(not proposal.catalogue_revision or (len(proposal.catalogue_revision)==64 and callable(selection_guard)), "catalogue_guard")
        if selection_guard is not None:
            selection_guard()
        self._actor(actor,proposal)
        evidence=json.dumps({"price":asdict(price),"fx":asdict(fx),"charges":asdict(charges)},
                            sort_keys=True,separators=(",",":"),default=str)
        # Exclude any caller supplied operation ID: only the server generates it.
        normalized=replace(proposal,request=replace(proposal.request,operation="prepare-request"),cost_evidence_json=evidence)
        if consent is not None:
            require(type(consent) is PreviewConsent and proposal.preview_id==consent.preview_id
                    and proposal.preview_consent_digest==consent.fingerprint()
                    and proposal.expires_at<=consent.expires_at
                    and self.repo.clock().timestamp()<consent.expires_at,"preview_consent")
            assessment=assess_quote(price,fx,charges,expected_provider="yupay_reseller",expected_sku=proposal.request.sku,
                                    now=int(self.repo.clock().timestamp()))
            require(consent.matches(proposal,assessment),"preview_quote_changed")
            request_digest=digest(["consented-preview",consent.fingerprint(),proposal.connection_id,proposal.account_id,
                                   proposal.brand,proposal.region,proposal.denomination])
        else:
            require(not proposal.preview_id and not proposal.preview_consent_digest,"preview_consent")
            request_digest=digest(normalized.identity_payload())
        with self.repo.db.tx(write=False) as c:
            prior=self._request_replay(c,proposal.user_id,request_key,request_digest)
        if prior is not None:
            if selection_guard is not None:
                selection_guard()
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
            self._policy_current(c,i,owner.id,operator["secret_ref"])
        payload=json.dumps(asdict(i),ensure_ascii=False,sort_keys=True,separators=(",",":"))
        ref=self.secrets.put(i.user_id,payload)
        try:
            with self.repo.db.tx(durable=True) as c:
                if selection_guard is not None:
                    selection_guard()
                prior=self._request_replay(c,i.user_id,request_key,request_digest)
                if prior is None:
                    # The configured system owner is part of the authority,
                    # not merely an active historical owner connection.
                    require(self.perms.config.owner_telegram_id==owner.telegram_id,"owner_changed")
                    # Public consent must not grow encrypted intent storage
                    # without a bound. Exact replays bypass the quota.
                    if consent is not None:
                        recent=c.execute("SELECT COUNT(*) FROM yupay_live_manual_intents WHERE user_id=? AND expires_at>?",
                                         (i.user_id,int(self.repo.clock().timestamp())-86400)).fetchone()[0]
                        require(recent<MAX_CONSENTED_INTENTS_PER_DAY,"checkout_capacity")
                    self._actor(actor,i,write=True,audit=False)
                    require(self._shop(c,i)["seller_key_ref"] == shop["seller_key_ref"],"shop_changed")
                    if i.catalogue_identity:
                        self._catalogue_current(c,i,shop["seller_key_ref"])
                    require(c.execute("SELECT 1 FROM users u JOIN plugin_connections pc ON pc.user_id=u.id "
                                      "WHERE u.telegram_id=? AND u.status='active' AND pc.plugin_key='yupay_reseller' "
                                      "AND pc.secret_ref=? AND pc.status='active'",(owner.telegram_id,operator["secret_ref"])).fetchone(),"operator_changed")
                    require(self.repo.clock().timestamp() < i.expires_at,"expired")
                    self._policy_current(c,i,owner.id,operator["secret_ref"])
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

    def _catalogue_current(self, c, i, shop_ref):
        if not i.preview_id:
            return
        supplier=c.execute("SELECT secret_ref FROM plugin_connections WHERE user_id=? AND plugin_key='yupay_reseller' AND status='active'",(i.user_id,)).fetchone()
        require(supplier and supplier["secret_ref"] and i.catalogue_identity
                and catalogue_binding_digest(i.user_id,i.connection_id,i.account_id,shop_ref,supplier["secret_ref"])==i.catalogue_identity,
                "seller_supplier_changed")

    def _intent_current(self, c, i, intent):
        require(self.perms.config.owner_telegram_id==intent["owner_telegram_id"],"owner_changed")
        shop_ref=self._shop(c, i)["seller_key_ref"]
        require(shop_ref == intent["seller_key_ref"], "shop_changed")
        self._catalogue_current(c,i,shop_ref)
        require(c.execute("SELECT 1 FROM users u JOIN plugin_connections pc ON pc.user_id=u.id "
                          "WHERE u.telegram_id=? AND u.status='active' AND pc.plugin_key='yupay_reseller' "
                          "AND pc.secret_ref=? AND pc.status='active'", (intent["owner_telegram_id"], intent["operator_key_ref"])).fetchone(), "operator_changed")
        require(self.repo.clock().timestamp() < i.expires_at, "expired")
        owner=c.execute("SELECT id FROM users WHERE telegram_id=? AND status='active'",(intent["owner_telegram_id"],)).fetchone()
        require(owner,"owner_changed")
        self._policy_current(c,i,owner["id"],intent["operator_key_ref"])
        self._quote(i,int(self.repo.clock().timestamp()))

    def _reviewed(self, c, p, intent):
        return c.execute("SELECT provider_authority_ref,distribution_authority_ref FROM yupay_live_manual_reviews WHERE order_id=? AND user_id=? "
                         "AND fingerprint=? AND merchant_id=? AND owner_telegram_id=? AND operator_key_ref=?",
                         (p.purchase_id,p.user_id,p.fingerprint,intent["merchant_id"],intent["owner_telegram_id"],intent["operator_key_ref"])).fetchone()

    def review(self, admin, order_id, *, provider_authorized, distribution_authorized, provider_authority_ref, distribution_authority_ref):
        self.perms.require_owner(admin)
        require(self.perms.config.mock_mode is False, "mock_disabled")
        require(provider_authorized is True and distribution_authorized is True
                and token(provider_authority_ref) and token(distribution_authority_ref),"operator_authorization")
        i, intent = self._load(admin, order_id, admin=True)
        p = i.purchase()
        with self.repo.db.tx(write=False) as c:
            self._intent_current(c,i,intent)
            previous=self._reviewed(c,p,intent)
            if previous:
                require(tuple(previous)==(provider_authority_ref,distribution_authority_ref),"review_evidence_changed")
                return p.fingerprint
        owner, row, key = self._owner()
        require(row["secret_ref"] == intent["operator_key_ref"] and owner.telegram_id == intent["owner_telegram_id"], "operator_changed")
        def current():
            self.perms.require_owner(admin)
            self._owner_current(owner,row)
            with self.repo.db.tx(write=False) as c:
                self._intent_current(c,i,intent)
        with self.transport_factory(key) as t:
            current()
            t._profile(i.merchant_id)
            current()
            self._validate_exact(t, i)
            current()
        with self.repo.db.tx(durable=True) as c:
            self.perms.require_owner(admin)
            self._intent_current(c,i,intent)
            previous=self._reviewed(c,p,intent)
            if previous:
                require(tuple(previous)==(provider_authority_ref,distribution_authority_ref),"review_evidence_changed")
            else:
                c.execute("INSERT INTO yupay_live_manual_reviews(order_id,user_id,owner_telegram_id,merchant_id,operator_key_ref,fingerprint,provider_authority_ref,distribution_authority_ref) VALUES(?,?,?,?,?,?,?,?)",
                          (p.purchase_id,i.user_id,owner.telegram_id,i.merchant_id,row["secret_ref"],p.fingerprint,provider_authority_ref,distribution_authority_ref))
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
        def current(c):
            require(self.perms.config.mock_mode is False and self.perms.config.yupay_live_purchase is True, "live_disabled")
            # Revalidate at both the winning durable hold and the final
            # provider dispatch boundary, not only before profile reads.
            self._owner_current(owner,row)
            self._actor(actor,i,write=True,audit=False)
            self._intent_current(c,i,intent)
            require(self._reviewed(c,p,intent),"review")
        def current_read():
            with self.repo.db.tx(write=False) as c:
                current(c)
            return True
        def pre_submit(request):
            require(request==i.request,"intent_mismatch")
            with self.repo.db.tx(write=False) as c:
                current(c)
                pending=c.execute("SELECT 1 FROM yupay_live_manual_orders WHERE order_id=? AND user_id=? "
                                  "AND fingerprint=? AND state='unknown'",(p.purchase_id,p.user_id,p.fingerprint)).fetchone()
                require(pending,"hold_missing")
            # Last in-process authority check after the final hold read.
            config=self.perms.config
            require(config.owner_telegram_id==intent["owner_telegram_id"],"owner_changed")
            require(config.mock_mode is False and config.yupay_live_purchase is True,"live_disabled")
            return True
        with self.transport_factory(key) as t:
            current_read()
            self._validate_exact(t,i)
            current_read()
            if i.request.section == "topups":
                if not t.verify_player(i.brand,i.request):
                    return "NOT_STARTED"
                current_read()
            def claim(request, balance):
                require(request==i.request,"intent_mismatch")
                def guard(c):
                    current(c)
                    policy=self._policy_current(c,i,owner.id,intent["operator_key_ref"])
                    OperatorFunding.verify_deposit(c,policy,balance)
                    require(self._reviewed(c,p,intent), "review")
                    require(c.execute("SELECT 1 FROM users WHERE id=? AND telegram_id=? AND status='active'", (i.user_id,actor)).fetchone(), "seller_changed")
                    c.execute("INSERT INTO yupay_live_manual_orders(order_id,user_id,fingerprint,merchant_id,claimed_at) VALUES(?,?,?,?,?)", (p.purchase_id,i.user_id,p.fingerprint,i.merchant_id,int(self.repo.clock().timestamp())))
                try:
                    _, won = ledger.reserve(p,guard=guard)
                    return won
                except (ValueError, InsufficientFunds, Conflict, sqlite3.IntegrityError):
                    return False
            result = t.submit_once(i.request,expected_merchant=i.merchant_id,claim=claim,
                                   before_profile=current_read,before_submit=pre_submit)
        if result.state == "not_started":
            raced = ledger.status(p)
            return raced.status if raced else "NOT_STARTED"
        try:
            with self.repo.db.tx(durable=True) as c:
                if result.pin:
                    c.execute("UPDATE yupay_live_manual_orders SET state='pending',remote_ref=?,pin_json=? WHERE order_id=? AND fingerprint=? AND state='unknown'", (result.pin.reference,json.dumps(asdict(result.pin)),p.purchase_id,p.fingerprint))
                elif result.state in ("declined","not_sent"):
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
        owner,operator,key=self._owner()
        def current_scope():
            self._actor(actor,i)
            self._owner_current(owner,operator)
        with self.transport_factory(key) as t:
            current_scope()
            if row["pin_json"] and row["state"] == "pending":
                encoded=row["pin_json"]
                pin=Pin(**json.loads(encoded))
                obs,code=t.read_private_delivery(i.request,pin,expected_merchant=i.merchant_id,before_read=current_scope)
            elif row["state"] == "unknown" and not row["pin_json"]:
                pin,obs,code=t.recover_private_delivery(i.request,expected_merchant=i.merchant_id,
                    claimed_at=row["claimed_at"],now=int(self.repo.clock().timestamp()),before_read=current_scope)
                if pin is None:
                    return "UNKNOWN"
                encoded=json.dumps(asdict(pin))
                with self.repo.db.tx(durable=True) as c:
                    current_scope()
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
                    current_scope()
                    changed=c.execute("UPDATE yupay_live_manual_orders SET state=?,artifact_ref=?,artifact_digest=?,actual_minor=? WHERE order_id=? AND fingerprint=? AND state='pending' AND pin_json=?", (obs.state,ref,obs.artifact_digest,actual,p.purchase_id,p.fingerprint,encoded)).rowcount
                if not changed and ref:
                    self.secrets.delete(ref,i.user_id)
            except BaseException:
                if ref:
                    self.secrets.delete(ref,i.user_id)
                raise
        return ledger.reconcile(p,"yupay-live:"+p.purchase_id).status

    def retrieve_code(self, actor, order_id):
        """Explicit seller reveal, durably exclusive with future delivery use.

        Same authenticated seller may re-read the same revealed code after
        restart or lost UI response; never release a code to a different target.
        No registered HTTP route or automatic send.
        """
        i,_intent=self._load(actor,order_id)
        self._actor(actor,i)
        p=i.purchase()
        require(i.request.section=="vouchers","not_delivered")
        ledger=self._ledger(p,voucher=True)
        target=digest(["manual_reveal",i.user_id,actor])
        with self.repo.db.tx(durable=True) as c:
            self._actor(actor,i,write=False,audit=False)
            current=ledger.status(p)
            require(current and current.status=="SUCCESS" and not current.buyer_reversed,"not_delivered")
            row=c.execute("SELECT artifact_ref,artifact_digest,pin_json,remote_ref FROM yupay_live_manual_orders "
                          "WHERE order_id=? AND fingerprint=? AND user_id=? AND state='delivered'",
                          (p.purchase_id,p.fingerprint,p.user_id)).fetchone()
            require(row and row["artifact_ref"] and row["artifact_digest"] and row["pin_json"],"artifact_missing")
            pin=Pin(**json.loads(row["pin_json"]))
            require(pin.operation==p.purchase_id and pin.sku==i.request.sku and pin.reference==row["remote_ref"]
                    and pin.request_digest==digest([i.request.section,i.request.body()]),"artifact_mismatch")
            prior=c.execute("SELECT user_id,fingerprint,artifact_digest,kind,target_digest FROM yupay_artifact_dispositions "
                            "WHERE order_id=?",(p.purchase_id,)).fetchone()
            identity=(p.user_id,p.fingerprint,row["artifact_digest"],"manual_reveal",target)
            require(prior is None or tuple(prior)==identity,"artifact_already_assigned")
            code=self.secrets.get(row["artifact_ref"],i.user_id)
            require(type(code) is str and digest([pin.request_digest,pin.reference,code])==row["artifact_digest"],
                    "artifact_mismatch")
            self._actor(actor,i,write=False,audit=False)
            require(c.execute("SELECT 1 FROM users WHERE id=? AND telegram_id=? AND status='active'",
                              (i.user_id,actor)).fetchone(),"seller_changed")
            if prior is None:
                c.execute("INSERT INTO yupay_artifact_dispositions(order_id,user_id,fingerprint,artifact_digest,kind,target_digest) "
                          "VALUES(?,?,?,?,?,?)",(p.purchase_id,*identity))
        return code
