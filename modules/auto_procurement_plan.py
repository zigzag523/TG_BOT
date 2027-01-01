"""Internal financial planning for a verified paid Playerok deal.

Inputs are evidence from trusted server adapters, not a public DTO. This
module cannot approve a rule, reserve funds, call a provider or send anything.
A plan is a candidate for a later independently guarded durable claim.
"""
from dataclasses import dataclass, field
from decimal import Decimal, DecimalException, localcontext
import re

from core.deal_safety import explicit_payment_time
from core.sale_amounts import verified_credit
from modules.procurement_quote import PriceEvidence, FXEvidence, Charges, SaleScope, assess_quote
from plugins.order_journal import digest

MAX_MINOR=2**53-1
_UNKNOWN={"unknown","none","null","n/a","?","-","неизвестно"}


def _text(x):
    return (type(x) is str and 0<len(x)<=128 and x==x.strip() and x.isprintable()
            and x.casefold() not in _UNKNOWN)


def _ref(x):
    return _text(x) and bool(re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}",x))


def _revision(x):
    return type(x) is str and bool(re.fullmatch(r"[0-9a-f]{64}",x))


def _minor(x,minimum=0):
    return type(x) is int and minimum<=x<=MAX_MINOR


@dataclass(frozen=True)
class ProductIdentity:
    """Explicit structured commercial identity; never parsed from display title."""
    game: str
    kind: str
    amount: str
    unit: str
    region: str
    platform: str
    fulfillment: str
    variant: str
    terms: str

    def valid(self):
        return (all(_text(x) for x in (self.game,self.kind,self.unit,self.region,self.platform,
                                        self.fulfillment,self.variant,self.terms))
                and self.fulfillment in ("voucher_code","direct_topup")
                and type(self.amount) is str and bool(re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,6})?",self.amount))
                and Decimal(self.amount)>0
                and format(Decimal(self.amount).normalize(),"f")==self.amount)


@dataclass(frozen=True)
class ApprovedRoute:
    provider: str
    operator_account: str
    sku: str
    credential_revision: str
    identity_reference: str
    provider_authority_reference: str
    distribution_authority_reference: str

    def key(self):
        return self.provider,self.operator_account,self.sku

    def valid(self):
        return all(_ref(x) for x in (self.provider,self.operator_account,self.sku,self.identity_reference,
                                      self.provider_authority_reference,self.distribution_authority_reference)) and _revision(self.credential_revision)


@dataclass(frozen=True)
class ApprovedRule:
    """Only a future durable, independently approved rule loader may produce this."""
    rule_id: str
    rule_revision: str
    user_id: int
    telegram_id: int
    connection_id: int
    account_id: str
    item_id: str
    listing_revision: str
    seller_credential_revision: str
    product: ProductIdentity
    routes: tuple[ApprovedRoute,...]
    seller_confirmation_reference: str
    owner_review_reference: str
    approved_at: int
    max_minor: int
    min_profit_minor: int
    daily_minor: int
    daily_count: int
    max_paid_age_seconds: int
    fallback: str
    enabled: bool

    def valid(self):
        return (all(_ref(x) for x in (self.rule_id,self.account_id,self.item_id,self.seller_confirmation_reference,
                                     self.owner_review_reference))
                and all(_revision(x) for x in (self.rule_revision,self.listing_revision,self.seller_credential_revision))
                and all(_minor(x,1) for x in (self.user_id,self.telegram_id,self.connection_id,self.max_minor,
                                               self.daily_minor,self.daily_count))
                and _minor(self.min_profit_minor) and type(self.approved_at) is int and self.approved_at>0
                and type(self.max_paid_age_seconds) is int and 0<self.max_paid_age_seconds<=7*86400
                and self.fallback in ("STOP","NEXT") and type(self.enabled) is bool
                and type(self.product) is ProductIdentity and self.product.valid()
                and type(self.routes) is tuple and 1<=len(self.routes)<=32
                and all(type(x) is ApprovedRoute and x.valid() for x in self.routes)
                and len({x.key() for x in self.routes})==len(self.routes))


@dataclass(frozen=True)
class PaidObservation:
    """Authenticated bound-account detail and matching stored amount provenance."""
    user_id: int
    telegram_id: int
    connection_id: int
    verified_account_id: str
    seller_credential_revision: str
    listing_revision: str
    rule_revision: str
    observed_at: int
    permissions_current: bool
    settlement_currency: str
    current_deal: dict = field(repr=False)
    stored_sale: dict = field(repr=False)


@dataclass(frozen=True)
class BudgetObservation:
    user_id: int
    connection_id: int
    account_id: str
    item_id: str
    rule_revision: str
    currency: str
    status: str
    available_minor: int
    used_minor: int
    used_count: int
    period_start: int
    period_end: int
    observed_at: int


@dataclass(frozen=True)
class FundedOffer:
    route: ApprovedRoute
    product: ProductIdentity
    price: PriceEvidence
    fx: FXEvidence | None
    charges: Charges
    funding_reference: str
    funding_verified_at: int
    provider_funds_sufficient: bool
    connection_verified: bool


@dataclass(frozen=True)
class PriorAttempt:
    provider: str
    operator_account: str
    sku: str
    outcome: str
    proof_reference: str | None
    user_id: int
    account_id: str
    deal_id: str
    rule_revision: str
    target_digest: str

    def key(self):
        return self.provider,self.operator_account,self.sku


@dataclass(frozen=True)
class ProcurementPlan:
    state: str
    reason: str
    route: ApprovedRoute | None = None
    total_minor: int | None = None
    paid_credit_minor: int | None = None
    profit_minor: int | None = None
    price_reference: str | None = None
    target_digest: str | None = None
    can_submit: bool = False


def _stop(reason):
    return ProcurementPlan("hold",reason)


def _exact_rub_amount(value):
    if type(value) not in (str,int,float,Decimal):
        return None
    rendered=str(value)
    if len(rendered)>40:
        return None
    try:
        with localcontext() as context:
            context.prec=48
            minor=Decimal(rendered)*100
            if not minor.is_finite() or not 0<=minor<=MAX_MINOR or minor!=minor.to_integral_value():
                return None
            return int(minor)
    except (DecimalException,ValueError,OverflowError):
        return None


def _paid_sale(rule,paid,now):
    if (type(paid) is not PaidObservation or paid.permissions_current is not True
            or not all(_minor(x,1) for x in (paid.user_id,paid.telegram_id,paid.connection_id))
            or (paid.user_id,paid.telegram_id,paid.connection_id,paid.verified_account_id,
                paid.seller_credential_revision,paid.listing_revision,paid.rule_revision)!=
            (rule.user_id,rule.telegram_id,rule.connection_id,rule.account_id,
             rule.seller_credential_revision,rule.listing_revision,rule.rule_revision)
            or paid.settlement_currency!="RUB" or type(paid.observed_at) is not int
            or not 0<=now-paid.observed_at<=60):
        return None
    raw,stored=paid.current_deal,paid.stored_sale
    if type(raw) is not dict or type(stored) is not dict:
        return None
    deal,buyer,chat=raw.get("id"),raw.get("buyer_id"),raw.get("chat_id")
    transaction=raw.get("payment_transaction_id")
    if (not all(_ref(x) for x in (deal,buyer,chat,transaction))
            or raw.get("item_id")!=rule.item_id or raw.get("direction")!="OUT" or raw.get("status")!="PAID"
            or "quantity" not in raw or raw.get("quantity") is not None or raw.get("seller_id")!=rule.account_id
            or raw.get("currency")!="RUB" or raw.get("transaction_operation")!="SELL"
            or raw.get("payment_verified") is not True
            or (stored.get("user_id"),stored.get("connection_id"),stored.get("playerok_deal_id"),
                stored.get("item_id"),stored.get("buyer_id"),stored.get("status"))!=
                (rule.user_id,rule.connection_id,deal,rule.item_id,buyer,"PAID")
            or stored.get("currency")!="RUB" or stored.get("payment_transaction_id")!=transaction
            or stored.get("payment_evidence_source")!="authenticated_verified_payment_record"
            or type(stored.get("paid_at_verified")) is not int or stored["paid_at_verified"]!=1
            or stored.get("paid_at_source")!="explicit_paid_at"):
        return None
    paid_at=explicit_payment_time(raw)
    if (paid_at is None or explicit_payment_time(stored)!=paid_at
            or not rule.approved_at<=paid_at.timestamp()<=now
            or now-paid_at.timestamp()>rule.max_paid_age_seconds):
        return None
    raw_amounts=dict(price=raw.get("item_price"),amount_basis=raw.get("amount_basis"),
                    transaction_fee=raw.get("transaction_fee"))
    # Check each money field before subtraction: a sub-kopeck difference
    # must not disappear through Decimal context rounding.
    for record in (raw_amounts,stored):
        if (_exact_rub_amount(record.get("price")) is None or
                record.get("transaction_fee") is not None and
                _exact_rub_amount(record["transaction_fee"]) is None):
            return None
    raw_credit=verified_credit(raw_amounts)
    if raw_credit is None or raw_credit!=verified_credit(stored):
        return None
    # Exact RUB kopecks, not a rounded floating point amount. A later
    # adjustment of the same transaction cannot authorize delivery of a hold
    # planned from a different verified credit.
    credit_minor=raw_credit*100
    if not 0<credit_minor<=MAX_MINOR or credit_minor!=credit_minor.to_integral_value():
        return None
    # Versioned destination AND payment amount fingerprint. No plaintext
    # buyer/chat in plan; old unversioned holds fail closed at the handoff.
    target=digest(["paid-target-v2",rule.user_id,rule.connection_id,rule.account_id,rule.item_id,deal,buyer,chat,
                   rule.listing_revision,rule.rule_revision,transaction,paid_at.isoformat(),"RUB",int(credit_minor)])
    return dict(stored,id=deal,quantity=None,currency="RUB"),SaleScope(rule.user_id,rule.connection_id,rule.item_id,deal,"RUB"),target


def plan_auto_purchase(rule,paid,budget,offers,*,now,other_sale_cost_minor,attempts=()):
    """Choose cheapest fully evidenced equivalent for this exact paid deal.

    All observations are read-only. Budget, PAID, approval and route revision
    must still be rechecked atomically at a future reserve/claim boundary.
    """
    if type(now) is not int or now<=0 or type(rule) is not ApprovedRule or not rule.valid() or not rule.enabled:
        return _stop("rule_unapproved_or_disabled")
    sale=_paid_sale(rule,paid,now)
    if sale is None:
        return _stop("paid_identity_or_credit_unknown")
    row,scope,target=sale
    if (type(budget) is not BudgetObservation or not _minor(budget.user_id,1) or budget.user_id!=rule.user_id or budget.rule_revision!=rule.rule_revision
            or type(budget.connection_id) is not int
            or (budget.connection_id,budget.account_id,budget.item_id)!=(rule.connection_id,rule.account_id,rule.item_id)
            or budget.currency!="RUB" or budget.status!="ready"
            or not all(_minor(x) for x in (budget.available_minor,budget.used_minor,budget.used_count))
            or not all(type(x) is int for x in (budget.period_start,budget.period_end,budget.observed_at))
            or not budget.period_start<=now<budget.period_end or not 0<budget.period_end-budget.period_start<=90000
            or not 0<=now-budget.observed_at<=30
            or budget.used_count>=rule.daily_count or budget.used_minor>=rule.daily_minor):
        return _stop("budget_unavailable")
    if not _minor(other_sale_cost_minor):
        return _stop("other_sale_cost_unknown")
    if type(attempts) is not tuple or len(attempts)>len(rule.routes):
        return _stop("previous_attempt_unknown")
    approved={x.key():x for x in rule.routes}
    tried=set()
    for a in attempts:
        if (type(a) is not PriorAttempt or not all(_ref(x) for x in a.key()) or a.key() not in approved or a.key() in tried
                or a.outcome not in ("DECLINED_NO_CHARGE","REFUNDED_FULL") or not _ref(a.proof_reference)
                or type(a.user_id) is not int
                or (a.user_id,a.account_id,a.deal_id,a.rule_revision,a.target_digest)!=
                    (rule.user_id,rule.account_id,scope.deal_id,rule.rule_revision,target)):
            return _stop("previous_attempt_unresolved")
        tried.add(a.key())
    if tried and rule.fallback!="NEXT":
        return _stop("fallback_disabled")
    if type(offers) is not tuple or len(offers)>64:
        return _stop("offers_unavailable")
    counts={}
    for offer in offers:
        if type(offer) is FundedOffer and type(offer.route) is ApprovedRoute and offer.route.valid():
            counts[offer.route.key()]=counts.get(offer.route.key(),0)+1
    available=[]
    for offer in offers:
        if (type(offer) is not FundedOffer or type(offer.route) is not ApprovedRoute or not offer.route.valid()
                or offer.route.key() in tried or counts.get(offer.route.key())!=1
                or approved.get(offer.route.key())!=offer.route
                or type(offer.product) is not ProductIdentity or offer.product!=rule.product
                or not _ref(offer.funding_reference) or offer.provider_funds_sufficient is not True
                or offer.connection_verified is not True
                or type(offer.funding_verified_at) is not int or not 0<=now-offer.funding_verified_at<=60
                or type(offer.price) is not PriceEvidence or type(offer.price.observed_at) is not int
                or not 0<=now-offer.price.observed_at<=60):
            continue
        cost=assess_quote(offer.price,offer.fx,offer.charges,expected_provider=offer.route.provider,
                          expected_sku=offer.route.sku,now=now,sale=row,sale_scope=scope,
                          other_sale_cost_minor=other_sale_cost_minor,max_purchase_minor=rule.max_minor,
                          min_profit_minor=rule.min_profit_minor)
        if (cost.cost_basis!="verified" or not cost.eligible or type(cost.total_minor) is not int
                or cost.total_minor>budget.available_minor or cost.total_minor>rule.daily_minor-budget.used_minor):
            continue
        available.append((cost.total_minor,offer.route.key(),offer,cost))
    if not available:
        return _stop("no_eligible_funded_offer")
    _,_,offer,cost=min(available,key=lambda x:(x[0],x[1]))
    return ProcurementPlan("candidate","verified_cost_within_rule",offer.route,cost.total_minor,cost.credit_minor,
                           cost.profit_minor,offer.price.reference,target,False)
