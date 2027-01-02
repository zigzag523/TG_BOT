"""Read-only, seller-scoped history of exact paid-sale YuPay voucher orders.

Reads the durable financial and delivery journals, not provider APIs. The
status can differ from the provider receipt, e.g. captured but send unknown.
No artifact, buyer/chat ID, private provider credentials or write authority
is exposed. The ordinary manual reveal route cannot access these records.
"""
import json

from database.procurement_settlement import Purchase, Outcome, Conflict, _events, _result
from modules.auto_procurement_plan import ProductIdentity
from plugins.order_contracts import require, token


def list_paid_voucher_orders(perms, actor, *, admin=False, cursor=None):
    require(perms.config.mock_mode is False, "mock_disabled")
    uid=None
    if admin:
        perms.require_owner(actor)
    else:
        ctx=perms.authorize_basic(actor)
        require(ctx.team_role is None,"seller_scope")
        uid=ctx.user_id
    require(cursor is None or token(cursor),"invalid_paid_order_cursor")
    with perms.repo.db.tx(write=False) as c:
        if admin:
            perms.require_owner(actor)
        else:
            current=perms.authorize_basic(actor)
            require(current.team_role is None and current.user_id==uid,"seller_scope")
        base=("SELECT o.order_id,o.user_id,o.fingerprint,o.sku,o.claimed_at,o.state AS provider_state,o.actual_minor,"
              "p.account_id,p.deal_id,p.amount_minor,p.currency,a.rule_id,a.rule_revision,a.rule_stop_generation,"
              "r.connection_id,r.item_id,r.telegram_id,r.payload_json,r.payload_digest,"
              "s.current_rule_id,s.stop_generation,d.state AS delivery_state "
              "FROM yupay_paid_voucher_orders o JOIN procurement_purchases p ON p.purchase_id=o.order_id "
              "AND p.user_id=o.user_id AND p.fingerprint=o.fingerprint "
              "JOIN procurement_paid_claims a ON a.purchase_id=o.order_id "
              "JOIN auto_procurement_rule_versions r ON r.rule_id=a.rule_id AND r.user_id=p.user_id "
              "AND r.account_id=p.account_id AND r.payload_digest=a.rule_revision "
              "LEFT JOIN auto_procurement_rule_slots s ON s.user_id=r.user_id AND s.account_id=r.account_id AND s.item_id=r.item_id "
              "LEFT JOIN yupay_paid_voucher_deliveries d ON d.order_id=o.order_id "
              "WHERE (? IS NULL OR o.user_id=?)")
        params=(uid,uid)
        if cursor:
            prior=c.execute("SELECT claimed_at,order_id FROM yupay_paid_voucher_orders WHERE order_id=? "
                            "AND (? IS NULL OR user_id=?)",(cursor,uid,uid)).fetchone()
            require(prior,"invalid_paid_order_cursor")
            base+=" AND (o.claimed_at<? OR (o.claimed_at=? AND o.order_id<?))"
            params+= (prior["claimed_at"],prior["claimed_at"],cursor)
        rows=c.execute(base+" ORDER BY o.claimed_at DESC,o.order_id DESC LIMIT 21",params).fetchall()
        out=[]
        for row in rows[:20]:
            p=Purchase(row["order_id"],row["user_id"],row["account_id"],row["deal_id"],row["fingerprint"],
                       row["amount_minor"],row["currency"])
            p.validate()
            events=_events(c,p)
            require(events is not None,"paid_order_history_unavailable")
            result=_result(p,events)
            capture=events.get(Outcome.SUCCESS,(None,None))[1]
            if capture is not None and capture!=row["actual_minor"]:
                raise Conflict
            product=ProductIdentity(**json.loads(row["payload_json"])["listing"]["product"])
            require(product.valid(),"paid_order_history_unavailable")
            delivery=row["delivery_state"]
            if delivery is None:
                stopped=(row["current_rule_id"]!=row["rule_id"] or
                         row["stop_generation"]!=row["rule_stop_generation"])
                delivery="blocked" if stopped or result.buyer_reversed or result.status in ("REFUNDED","DECLINED") else "not_started"
            out.append(dict(order_id=p.purchase_id,shop=row["connection_id"],item_id=row["item_id"],
                deal_id=p.deal_id if not admin else None,game=product.game,amount=product.amount,unit=product.unit,region=product.region,
                provider="yupay_reseller",claimed_at=row["claimed_at"],currency="RUB",cap_minor=p.amount_minor,
                captured_minor=capture,held_minor=p.amount_minor if result.status=="UNKNOWN" else 0,
                financial_status=result.status,buyer_reversed=result.buyer_reversed,loss_minor=result.loss_minor,
                provider_status=row["provider_state"],delivery_status=delivery,can_submit=False,can_reveal=False,
                can_reconcile=not admin and result.status=="UNKNOWN",
                **({"seller_telegram_id":row["telegram_id"]} if admin else {})))
        return dict(orders=out,has_more=len(rows)>20,next_cursor=rows[19]["order_id"] if len(rows)>20 else None)


def reconcile_paid_voucher_order(receipts, actor, body):
    """Explicit same-seller recovery of an already committed immutable hold.

    No provider order creation, rule activation, artifact reveal or delivery.
    UNKNOWN remains held without authenticated proof; repeat recovery is safe.
    """
    require(type(body) is dict and set(body)=={"order_id","confirm"} and
            token(body.get("order_id")) and body.get("confirm") is True,"invalid_paid_recovery")
    order_id=body["order_id"]
    status=receipts.reconcile(actor,order_id)
    require(status in ("UNKNOWN","SUCCESS","REFUNDED","DECLINED"),"paid_order_history_unavailable")
    return dict(order_id=order_id,financial_status=status,can_submit=False,can_reveal=False)
