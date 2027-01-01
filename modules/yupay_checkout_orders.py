"""Signed seller checkout application boundary; no automatic provider action."""
from core.permissions import AccessDenied
from modules.yupay_manual_purchase import ManualPurchase
from plugins.order_contracts import require, token


def _consented(purchase, actor, order_id, *, admin=False):
    i, intent = purchase._load(actor, order_id, admin=admin)
    require(i.preview_id and i.preview_consent_digest and i.request.section=="vouchers","checkout_unknown")
    return i,intent


def order_status(purchase, actor, order_id, *, admin=False):
    i,intent=_consented(purchase,actor,order_id,admin=admin)
    p=i.purchase()
    ledger=purchase._ledger(p,voucher=True)
    current=ledger.status(p)
    now=int(purchase.repo.clock().timestamp())
    with purchase.repo.db.tx(write=False) as c:
        reviewed=bool(purchase._reviewed(c,p,intent))
        row=c.execute("SELECT state,actual_minor,artifact_ref FROM yupay_live_manual_orders WHERE order_id=? AND user_id=? AND fingerprint=?",
                      (p.purchase_id,p.user_id,p.fingerprint)).fetchone()
        disposition=c.execute("SELECT kind FROM yupay_artifact_dispositions WHERE order_id=?",(p.purchase_id,)).fetchone()
        fresh=False
        if not current and now<i.expires_at:
            try:
                purchase._intent_current(c,i,intent)
                fresh=True
            except (ValueError,PermissionError):
                pass
        seller=c.execute("SELECT telegram_id FROM users WHERE id=? AND status='active'",(i.user_id,)).fetchone()
        require(seller,"checkout_unknown")
    if admin:
        purchase.perms.require_owner(actor)
    else:
        purchase._actor(actor,i,write=False,audit=False)
    allowed=False
    block_reason=None
    available=None
    if not admin and fresh and reviewed:
        if purchase.perms.config.yupay_live_purchase is not True:
            block_reason="disabled"
        else:
            try:
                purchase._actor(actor,i,write=True,audit=False)
                ctx=purchase.perms.authorize_basic(actor)
                balance=ctx.scope.procurement_balance(actor_telegram_id=actor)
                if balance["status"]=="ready" and balance["currency"]=="RUB" and type(balance["available_minor"]) is int:
                    available=balance["available_minor"]
                    allowed=available>=i.total_minor
                    if not allowed:
                        block_reason="insufficient_balance"
                else:
                    block_reason="balance_unverified"
            except (ValueError,AccessDenied,PermissionError):
                block_reason="shop_or_grant_changed"
    status=("BUYER_REVERSED" if current.buyer_reversed else current.status) if current else "EXPIRED" if not fresh else "READY" if reviewed else "AWAITING_REVIEW"
    reveal=(not admin and current is not None and current.status=="SUCCESS" and not current.buyer_reversed
            and row and row["state"]=="delivered" and row["artifact_ref"] is not None
            and (not disposition or disposition["kind"]=="manual_reveal"))
    return dict(order_id=order_id,fingerprint=p.fingerprint,shop=str(i.connection_id),sku_id=i.request.sku,
                sku_name=i.denomination,region=i.region,provider_price_usd=i.request.cap,total_minor=i.total_minor,currency="RUB",
                expires_at=i.expires_at,status=status,actual_minor=row["actual_minor"] if row and current and current.status=="SUCCESS" else None,
                can_submit=allowed,submit_block_reason=block_reason,available_minor=available,can_reconcile=bool(not admin and current and current.status=="UNKNOWN"),
                can_reveal=bool(reveal),can_review=bool(admin and fresh and not reviewed),
                live_enabled=purchase.perms.config.yupay_live_purchase is True,
                **({"seller_telegram_id":seller["telegram_id"],"merchant_id":i.merchant_id} if admin else {}))


def list_orders(purchase,actor,*,admin=False,cursor=None):
    if admin:
        purchase.perms.require_owner(actor)
        uid=None
    else:
        ctx=purchase.perms.authorize_basic(actor)
        require(ctx.team_role is None,"seller_scope")
        uid=ctx.user_id
    with purchase.repo.db.tx(write=False) as c:
        if cursor is not None:
            require(token(cursor) and len(cursor)==32,"invalid_checkout_cursor")
            prior=c.execute("SELECT created_at,order_id FROM yupay_live_manual_intents WHERE order_id=? "
                            "AND (? IS NULL OR user_id=?)",(cursor,uid,uid)).fetchone()
            require(prior,"invalid_checkout_cursor")
            rows=c.execute("SELECT order_id FROM yupay_live_manual_intents WHERE (? IS NULL OR user_id=?) "
                           "AND (created_at<? OR (created_at=? AND order_id<?)) "
                           "ORDER BY created_at DESC,order_id DESC LIMIT 21",
                           (uid,uid,prior["created_at"],prior["created_at"],prior["order_id"])).fetchall()
        else:
            rows=c.execute("SELECT order_id FROM yupay_live_manual_intents WHERE (? IS NULL OR user_id=?) "
                           "ORDER BY created_at DESC,order_id DESC LIMIT 21",(uid,uid)).fetchall()
    out=[]
    for row in rows[:20]:
        try:
            out.append(order_status(purchase,actor,row["order_id"],admin=admin))
        except ValueError as exc:
            if str(exc)!="checkout_unknown":
                raise
    return {"orders":out,"has_more":len(rows)>20,"next_cursor":rows[19]["order_id"] if len(rows)>20 else None}


def action(purchase,actor,kind,body):
    keys={"order_id","fingerprint","confirm"}
    if kind=="review":
        keys|={"provider_authority_ref","distribution_authority_ref"}
    require(type(body) is dict and set(body)==keys and body["confirm"] is True
            and token(body["order_id"]) and len(body["order_id"])==32
            and type(body["fingerprint"]) is str and len(body["fingerprint"])==64,"invalid_checkout_action")
    admin=kind=="review"
    i,_=_consented(purchase,actor,body["order_id"],admin=admin)
    require(i.purchase().fingerprint==body["fingerprint"],"checkout_changed")
    order=body["order_id"]
    if kind=="review":
        purchase.review(actor,order,provider_authorized=True,distribution_authorized=True,
            provider_authority_ref=body["provider_authority_ref"],distribution_authority_ref=body["distribution_authority_ref"])
    elif kind=="submit":
        if purchase.perms.config.yupay_live_purchase is not True:
            raise PermissionError("Закупки отключены владельцем сервиса.")
        purchase.submit(actor,order,consent_digest=body["fingerprint"])
    elif kind=="reconcile":
        purchase.reconcile(actor,order)
    elif kind=="reveal":
        code=purchase.retrieve_code(actor,order)
        return {"order_id":order,"code":code}
    else:
        raise ValueError("invalid_checkout_action")
    return order_status(purchase,actor,order,admin=admin)
