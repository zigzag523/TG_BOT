"""Normal seller quote and consent boundary. No submit, account debit or delivery."""
from uuid import UUID, uuid4
from collections import OrderedDict
from threading import Lock

from core.permissions import Feature
from modules.catalogue_selection import select_catalogue_sku, revalidate_catalogue_selection
from modules.yupay_manual_purchase import ManualPurchase, VoucherSelection, PreviewConsent
from modules.yupay_operator_funding import OperatorFunding
from plugins.order_contracts import require, token
from plugins.order_journal import digest


SAFE_REASONS = frozenset({
    "no_scope","connection_missing","connection_changed","snapshot_unavailable","sku_unknown",
    "snapshot_changed","price_stale","availability_unknown","voucher_identity_unverified",
    "operator_missing","operator_connection","operator_changed","operator_not_confirmed",
    "funding_not_current","deposit_provenance","merchant_order_unresolved","quote_unavailable",
    "quote_unverified","intent_request_conflict","expired","region","sku","shop_changed","shop",
})


class PreviewCache:
    """Bounded process-local observation cache; never stores buyer data or keys."""
    def __init__(self,limit=256):
        self.limit=limit
        self.rows=OrderedDict()
        self.lock=Lock()

    def get(self,key,revision,now):
        with self.lock:
            row=self.rows.get(key)
            if not row:
                return None
            old_revision,view,policy_id=row
            require(old_revision==revision,"intent_request_conflict")
            if now>=view["expires_at"]:
                return None
            self.rows.move_to_end(key)
            return dict(view),policy_id

    def put(self,key,revision,view,policy_id,now):
        with self.lock:
            prior=self.rows.get(key)
            require(not prior or prior[0]==revision,"intent_request_conflict")
            if prior and prior[2]==policy_id and now<prior[1]["expires_at"]:
                self.rows.move_to_end(key)
                return dict(prior[1])
            self.rows[key]=(revision,dict(view),policy_id)
            self.rows.move_to_end(key)
            while len(self.rows)>self.limit:
                self.rows.popitem(last=False)
            return dict(view)

    def acknowledge(self,*,user_id,preview_request_key,revision,preview_id,expected_total_minor,confirm,now):
        """Only an explicit acknowledgement of a stored unexpired observation.
        Used only by the signed prepare boundary with exact server selection.
        """
        require(type(confirm) is bool and confirm is True and type(expected_total_minor) is int,
                "preview_consent")
        stored=self.get((user_id,preview_request_key),revision,now)
        require(stored is not None,"preview_expired")
        view,policy_id=stored
        require(view["preview_id"]==preview_id and view["total_minor"]==expected_total_minor
                and view["currency"]=="RUB" and view["can_submit"] is False,"preview_consent")
        consent=PreviewConsent(user_id,revision,preview_id,view["sku_id"],view["provider_price_usd"],
                view["base_minor"],view["fee_minor"],view["markup_minor"],view["total_minor"],policy_id,view["expires_at"])
        consent.validate()
        return consent


def _selected_quote(perms, actor, body):
    require(type(body) is dict and set(body)=={"shop","sku_id","section","observed_at","request_key"},
            "invalid_preview")
    require(token(body["request_key"]) and 16<=len(body["request_key"])<=128,"invalid_request_key")
    def authorized():
        current=perms.authorize(actor,Feature.PLUGINS,audit=False)
        if current.team_role is not None or str(current.scope.connection_id)!=body["shop"]:
            raise PermissionError("Требуется выбранный магазин владельца.")
        return current
    ctx=authorized()
    clock=perms.repo.clock
    selection,reason=select_catalogue_sku(ctx,shop=body["shop"],sku_id=body["sku_id"],
        section=body["section"],observed_at=body["observed_at"],now=clock())
    if reason:
        raise ValueError(reason)
    if (selection.section!="vouchers" or not selection.brand_slug or not selection.region
            or not selection.sku_name or selection.required_fields!=()
            or str(UUID(selection.sku_id))!=selection.sku_id):
        raise ValueError("voucher_identity_unverified")
    shop=ctx.scope.get_connection(ctx.scope.connection_id)
    require(shop and shop.status=="active" and shop.playerok_account_id,"shop")
    def guard():
        current=authorized()
        require(current.user_id==ctx.user_id,"connection_changed")
        reason=revalidate_catalogue_selection(current,selection,now=clock())
        if reason:
            raise ValueError(reason)
    revision=digest([selection._identity_fingerprint,selection._snapshot_fingerprint,
                     selection.sku_id,selection.section,selection.observed_at])
    exact=VoucherSelection(shop.id,shop.playerok_account_id,selection.brand_slug,selection.region,
                           selection.sku_name,selection.sku_id,revision,selection.expires_at,selection._identity_fingerprint)
    return ctx,selection,exact,revision,guard,authorized


def checkout_preview(perms,secrets,actor,body,*,purchase_factory=ManualPurchase,cache=None):
    try:
        ctx,selection,exact,revision,guard,authorized=_selected_quote(perms,actor,body)
    except ValueError as error:
        if str(error) in ("invalid_preview","invalid_request_key"):
            raise
        return {"status":"unavailable","reason":str(error) if str(error) in SAFE_REASONS else "quote_unavailable",
                "can_submit":False}
    clock=perms.repo.clock
    purchase=purchase_factory(perms,secrets)
    cache_key=(ctx.user_id,body["request_key"])
    try:
        cached=cache.get(cache_key,revision,int(clock().timestamp())) if cache else None
        if cached:
            view,policy_id=cached
            current_policy=OperatorFunding(perms,secrets).current()
            require(current_policy["policy_id"]==policy_id,"funding_not_current")
        else:
            proposal,price,fx,charges,cost=purchase.quote_from_operator(actor,exact,selection_guard=guard)
            view=dict(preview_id=uuid4().hex,sku_id=selection.sku_id,sku_name=selection.sku_name,
                      section=selection.section,region=selection.region,provider_price_usd=proposal.request.cap,
                      currency="RUB",base_minor=cost.base_minor,fee_minor=cost.fee_minor,
                      markup_minor=cost.markup_minor,total_minor=cost.total_minor,
                      expires_at=proposal.expires_at,can_submit=False)
            policy_id=proposal.funding_policy_id
            require(OperatorFunding(perms,secrets).current()["policy_id"]==policy_id,"funding_not_current")
            if cache:
                view=cache.put(cache_key,revision,view,policy_id,int(clock().timestamp()))
        guard()
        balance_ctx=authorized()
        require(balance_ctx.user_id==ctx.user_id,"connection_changed")
        balance=balance_ctx.scope.procurement_balance(actor_telegram_id=actor)
        guard()
        require(OperatorFunding(perms,secrets).current()["policy_id"]==policy_id,"funding_not_current")
    except ValueError as error:
        # Only stable internal reasons may leave the boundary, never upstream text.
        return {"status":"unavailable","reason":str(error) if str(error) in SAFE_REASONS else "quote_unavailable",
                "can_submit":False}
    if int(clock().timestamp())>=view["expires_at"]:
        return {"status":"unavailable","reason":"expired","can_submit":False}
    available=balance["available_minor"] if balance["status"]=="ready" and balance["currency"]=="RUB" else None
    return dict(view,status="preview",reason=None,shop=selection.shop,observed_at=selection.observed_at,
                balance_status=balance["status"],available_minor=available,
                shortfall_minor=max(0,view["total_minor"]-available) if type(available) is int else None,
                can_submit=False)


def prepare_consented_checkout(perms,secrets,actor,body,*,cache,purchase_factory=ManualPurchase):
    """One durable intent for an explicitly acknowledged, cached exact quote."""
    require(type(body) is dict and set(body)=={"shop","sku_id","section","observed_at","request_key",
            "preview_id","expected_total_minor","confirm"},"invalid_checkout")
    selection_body={k:body[k] for k in ("shop","sku_id","section","observed_at","request_key")}
    ctx,_,exact,revision,guard,_=_selected_quote(perms,actor,selection_body)
    consent=cache.acknowledge(user_id=ctx.user_id,preview_request_key=body["request_key"],revision=revision,
            preview_id=body["preview_id"],expected_total_minor=body["expected_total_minor"],confirm=body["confirm"],
            now=int(perms.repo.clock().timestamp()))
    purchase=purchase_factory(perms,secrets)
    # Deterministic key: changing a browser-generated request key cannot create
    # another intent from the same preview. A new quote needs new consent.
    return purchase.prepare_from_consented_preview(actor,exact,request_key="preview_"+consent.preview_id,
                                                     consent=consent,selection_guard=guard)
