"""Read-only seller readiness: exact current rule, merchant offer and RUB budget.

No payment evidence is synthesized from a listing price. An explicitly hypothetical margin uses the current listing price and seller
fee settings rather than an actual transaction. Actual profit and automatic
purchase eligibility remain unknown until an actual compatible paid deal is
authenticated. This route must never initiate a hold or provider order.
"""
import asyncio
from dataclasses import asdict
from decimal import Decimal, DecimalException

from database.procurement_budget import BudgetUnavailable, rule_budget_snapshot
from modules.auto_procurement_plan import ApprovedRoute
from modules.procurement_quote import assess_quote, estimate_hypothetical_sale
from modules.profit import commission_rate
from modules.yupay_paid_offers import PaidVoucherOfferReader
from plugins.order_contracts import require, token


def _fee_bps(value):
    # Use seller's explicit configured fee, not a default or historical guess.
    if type(value) not in (int,float,str):
        return None
    try:
        bps=Decimal(str(value))*100
        if not bps.is_finite() or not 0<=bps<10000 or bps!=bps.to_integral_value():
            return None
        return int(bps)
    except (DecimalException,ValueError,OverflowError):
        return None


async def rule_readiness(setup, actor, rule_id, revision):
    require(token(rule_id) and len(rule_id)==32 and type(revision) is str and len(revision)==64,
            "invalid_rule_request")
    ctx=await asyncio.to_thread(setup.rules._seller,actor)
    def checked(c):
        current_ctx=setup.rules._seller(actor)
        require(current_ctx.user_id==ctx.user_id and current_ctx.scope.connection_id==ctx.scope.connection_id,
                "seller_scope")
        row,payload=setup.rules._read(c,rule_id)
        require((row["user_id"],row["telegram_id"],row["connection_id"],row["payload_digest"])==
                (ctx.user_id,actor,ctx.scope.connection_id,revision),"seller_scope")
        setup.rules._current(c,row)
        owner=setup.perms.require_owner(setup.perms.config.owner_telegram_id)
        routes=tuple(ApprovedRoute(**route) for route in payload["routes"])
        setup.rules._routes_current(c,owner,routes)
        setup.rules._mapping_routes_current(c,row,payload,routes,strict_requests=True)
        approvals=c.execute("SELECT role,actor_telegram_id,payload_digest FROM auto_procurement_rule_approvals WHERE rule_id=?",
                            (rule_id,)).fetchall()
        require({tuple(a) for a in approvals}=={("seller",actor,revision),("owner",owner.telegram_id,revision)},
                "rule_review_missing")
        first=routes[0].identity_reference.removeprefix("mapping:")
        return dict(row),first,setup._mapping(c,first,ctx.user_id)
    def snapshot():
        with setup.repo.db.tx(write=False) as c:
            return checked(c)
    row,mid,value=await asyncio.to_thread(snapshot)
    listing=await setup.mappings.read_listing(actor,row["connection_id"],row["item_id"])
    proof,_=setup._draft_proofs(listing,mid,value)
    reader=PaidVoucherOfferReader(setup.perms,setup.mappings.secrets,
                                transport_factory=setup.mappings.transport_factory)
    offers=await asyncio.to_thread(reader.read,actor,rule_id,proof)
    def amounts():
        with setup.repo.db.tx(write=False) as c:
            require(checked(c)==(row,mid,value),"rule_changed")
            current,payload=setup.rules._read(c,rule_id)
            setup.rules._check_listing(c,current,payload,proof)
            owner=setup.perms.require_owner(setup.perms.config.owner_telegram_id)
            latest=c.execute("SELECT policy_id,merchant_id FROM yupay_operator_funding_policies WHERE owner_user_id=? "
                             "ORDER BY observed_at DESC,rowid DESC LIMIT 1",(owner.id,)).fetchone()
            require(latest and latest["policy_id"]==offers.policy_id,"funding_changed")
            require(not c.execute("SELECT 1 FROM yupay_live_manual_orders WHERE merchant_id=? "
                                  "AND state IN ('unknown','pending') UNION ALL "
                                  "SELECT 1 FROM yupay_paid_voucher_orders WHERE merchant_id=? "
                                  "AND state IN ('unknown','pending') LIMIT 1",
                                  (latest["merchant_id"],latest["merchant_id"])).fetchone(),"merchant_order_unresolved")
            settings=ctx.scope.get_settings()
            sale_bps=_fee_bps(commission_rate(settings,row["item_id"]))
            withdrawal_bps=_fee_bps(settings.get("withdraw_fee_percent"))
            try:
                budget=rule_budget_snapshot(c,rule_id,revision,ctx.user_id,row["account_id"])
            except BudgetUnavailable:
                budget=None
        now=setup.mappings._now()
        require(0<=now-offers.observed_at<=60 and 0<=now-listing.observed_at<=60,"paid_offer_stale")
        candidates=[]
        for offer in offers.offers:
            cost=assess_quote(offer.price,offer.fx,offer.charges,expected_provider=offer.route.provider,
                              expected_sku=offer.route.sku,now=now)
            if cost.cost_basis!="verified" or cost.total_minor is None:
                continue
            enough=(budget is not None and offer.provider_funds_sufficient and
                    cost.total_minor<=min(budget["available_minor"],budget["max_minor"],
                                          budget["daily_minor"]-budget["used_minor"]) and
                    budget["used_count"]<budget["daily_count"])
            forecast=estimate_hypothetical_sale(cost,planned_sale_minor=listing.observation.listing_price_minor,
                            commission_bps=sale_bps,withdrawal_bps=withdrawal_bps)
            estimated=None if forecast is None else asdict(forecast)|dict(
                min_profit_ok=forecast.profit_minor>=offers.rule.min_profit_minor,
                sale_bps=sale_bps,withdrawal_bps=withdrawal_bps,
                observed_at=listing.observed_at)
            candidates.append(dict(provider=offer.route.provider,sku_id=offer.route.sku,
                    price_usd=offer.price.amount,total_minor=cost.total_minor,
                    budget_ok=bool(enough),expires_at=offer.price.expires_at,forecast=estimated))
        candidates.sort(key=lambda x:(not x["budget_ok"],x["total_minor"],x["provider"],x["sku_id"]))
        return dict(rule_id=rule_id,revision=revision,shop=row["connection_id"],
                    currency="RUB",offers=candidates,
                    budget=None if budget is None else {k:budget[k] for k in
                        ("available_minor","used_minor","used_count","daily_minor","daily_count","period_end")},
                    payment_verified=False,profit_minor=None,can_submit=False,
                    status="offers_checked" if candidates else "no_available_offer")
    return await asyncio.to_thread(amounts)
