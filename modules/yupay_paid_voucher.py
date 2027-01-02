"""Paid-sale YuPay voucher receipt sink, using the actual Merchant v2 GET.

No registered endpoint or live submission. The immutable provider journal must
be created INSIDE the winning paid ledger hold transaction, not after a POST.
A future executor must separately establish current PAID evidence and activation
before invoking that transaction. No buyer chat or voucher plaintext in SQLite.
"""
from dataclasses import asdict, dataclass, replace
import json
import sqlite3

from database.procurement_budget import PaidRuleClaim
from database.procurement_settlement import Purchase, PurchaseLedger, VerifiedProof, Outcome, Conflict
from modules.auto_procurement_rules import operator_revision
from modules.procurement_quote import PriceEvidence, assess_quote
from modules.yupay_operator_funding import OperatorFunding
from plugins.order_contracts import require, token
from plugins.order_journal import digest
from plugins.yupay_live_contract import Request, Pin, usd
from plugins.yupay_merchant_transport import YuPayMerchantTransport


@dataclass(frozen=True)
class PaidVoucherTerms:
    order_id: str
    user_id: int
    account_id: str
    deal_id: str
    amount_minor: int
    claim: PaidRuleClaim
    merchant_id: str
    policy_id: str
    price: PriceEvidence

    def request(self):
        require(type(self.price) is PriceEvidence and type(self.price.amount) is str
                and self.price.currency=="USD" and self.price.provider=="yupay_reseller"
                and token(self.merchant_id) and token(self.policy_id), "voucher_quote")
        request=Request(self.order_id,self.price.sku,"vouchers",self.price.amount)
        request.validate()
        return request

    def purchase(self):
        self.request()
        require(type(self.claim) is PaidRuleClaim and self.claim.valid()
                and type(self.deal_id) is str and not self.deal_id.startswith(("manual:","intent:")),
                "paid_voucher_claim")
        p=Purchase(self.order_id,self.user_id,self.account_id,self.deal_id,digest(asdict(self)),self.amount_minor,"RUB")
        p.validate()
        return p

    def cost(self,policy,now,actual_usd=None):
        fx,charges=OperatorFunding.quote_inputs(policy)
        price=self.price
        if actual_usd is not None:
            require(usd(actual_usd)<=usd(self.request().cap),"cap_exceeded")
            price=replace(price,amount=actual_usd)
        result=assess_quote(price,fx,charges,expected_provider="yupay_reseller",
                            expected_sku=self.request().sku,now=now)
        require(result.cost_basis=="verified" and type(result.total_minor) is int
                and 0<result.total_minor<=self.amount_minor,"paid_cost_unverified")
        if actual_usd is None:
            require(result.total_minor==self.amount_minor,"paid_cost_changed")
        return result.total_minor


class PaidVoucherReceipts:
    def __init__(self,perms,secrets,*,transport_factory=YuPayMerchantTransport):
        self.perms,self.repo,self.secrets=perms,perms.repo,secrets
        self.transport_factory=transport_factory

    def register(self,c,terms,verified_deposit):
        """Internal after-paid-hold callback. Creates an exact journal, never sends."""
        require(self.perms.config.mock_mode is False and type(terms) is PaidVoucherTerms,"paid_voucher_scope")
        p=terms.purchase()
        # Exact attribution by the just-created paid claim and current rule.
        row=c.execute("SELECT a.*,r.payload_json,r.user_id,r.account_id FROM procurement_paid_claims a "
                      "JOIN auto_procurement_rule_versions r ON r.rule_id=a.rule_id "
                      "JOIN procurement_purchases p ON p.purchase_id=a.purchase_id "
                      "WHERE a.purchase_id=? AND p.user_id=? AND p.account_id=? AND p.deal_id=? "
                      "AND p.fingerprint=? AND p.amount_minor=?",(p.purchase_id,p.user_id,p.account_id,p.deal_id,
                      p.fingerprint,p.amount_minor)).fetchone()
        require(row and (row["rule_id"],row["rule_revision"],row["target_digest"])==
                (terms.claim.rule_id,terms.claim.rule_revision,terms.claim.target_digest),"paid_claim_changed")
        owner=self.perms.require_owner(self.perms.config.owner_telegram_id)
        policy=c.execute("SELECT * FROM yupay_operator_funding_policies WHERE owner_user_id=? "
                         "ORDER BY observed_at DESC,rowid DESC LIMIT 1",(owner.id,)).fetchone()
        require(policy and policy["policy_id"]==terms.policy_id and policy["merchant_id"]==terms.merchant_id
                and policy["owner_telegram_id"]==owner.telegram_id
                and c.execute("SELECT 1 FROM users u JOIN plugin_connections pc ON pc.user_id=u.id "
                              "WHERE u.id=? AND u.telegram_id=? AND u.status='active' AND pc.plugin_key='yupay_reseller' "
                              "AND pc.status='active' AND pc.secret_ref=?",(owner.id,owner.telegram_id,policy["operator_key_ref"])).fetchone()
                and c.execute("SELECT 1 FROM auto_procurement_rule_approvals WHERE rule_id=? AND role='owner' "
                              "AND actor_telegram_id=? AND payload_digest=?",(terms.claim.rule_id,owner.telegram_id,terms.claim.rule_revision)).fetchone(),
                "paid_funding_changed")
        payload=json.loads(row["payload_json"])
        revision=operator_revision(owner.id,"yupay_reseller",terms.merchant_id,policy["operator_key_ref"])
        require(digest(payload)==row["rule_revision"] and payload["listing"]["product"]["fulfillment"]=="voucher_code"
                and sum(route["provider"]=="yupay_reseller" and route["operator_account"]==terms.merchant_id
                        and route["sku"]==terms.request().sku and route["credential_revision"]==revision
                        for route in payload["routes"])==1,"paid_route_changed")
        terms.cost(policy,row["claimed_at"])
        OperatorFunding.verify_deposit(c,policy,verified_deposit)
        require(usd(str(verified_deposit),allow_zero=True,cents=False)>=usd(terms.request().cap),"paid_deposit_low")
        c.execute("INSERT INTO yupay_paid_voucher_orders(order_id,user_id,fingerprint,merchant_id,sku,price_cap,policy_id,price_json,claimed_at) "
                  "VALUES(?,?,?,?,?,?,?,?,?)",(p.purchase_id,p.user_id,p.fingerprint,terms.merchant_id,terms.request().sku,
                  terms.request().cap,terms.policy_id,json.dumps(asdict(terms.price),sort_keys=True,separators=(",",":")),row["claimed_at"]))

    def _load(self,c,actor,order_id):
        ctx=self.perms.authorize_basic(actor)
        require(ctx.team_role is None and token(order_id),"paid_voucher_scope")
        row=c.execute("SELECT o.*,p.account_id,p.deal_id,p.amount_minor,a.rule_id,a.rule_revision,a.target_digest,a.rule_stop_generation "
                      "FROM yupay_paid_voucher_orders o JOIN procurement_purchases p ON p.purchase_id=o.order_id "
                      "AND p.user_id=o.user_id AND p.fingerprint=o.fingerprint "
                      "JOIN procurement_paid_claims a ON a.purchase_id=p.purchase_id "
                      "JOIN users u ON u.id=p.user_id AND u.telegram_id=? AND u.status='active' "
                      "WHERE o.order_id=? AND o.user_id=?",(actor,order_id,ctx.user_id)).fetchone()
        require(row,"paid_voucher_scope")
        terms=PaidVoucherTerms(order_id,row["user_id"],row["account_id"],row["deal_id"],row["amount_minor"],
                              PaidRuleClaim(row["rule_id"],row["rule_revision"],row["target_digest"]),
                              row["merchant_id"],row["policy_id"],PriceEvidence(**json.loads(row["price_json"])))
        p=terms.purchase()
        require(p.fingerprint==row["fingerprint"] and terms.request().sku==row["sku"]
                and terms.request().cap==row["price_cap"],"paid_journal_mismatch")
        policy=c.execute("SELECT * FROM yupay_operator_funding_policies WHERE policy_id=? AND merchant_id=?",
                         (terms.policy_id,terms.merchant_id)).fetchone()
        require(policy and terms.cost(policy,row["claimed_at"])==p.amount_minor,"paid_funding_unverified")
        return terms,dict(row),dict(policy)

    def _ledger(self,p):
        def lookup(c,ref):
            require(ref=="yupay-paid:"+p.purchase_id,"paid_receipt_reference")
            row=c.execute("SELECT state,fingerprint,artifact_ref,artifact_digest,actual_minor FROM yupay_paid_voucher_orders "
                          "WHERE order_id=? AND user_id=?",(p.purchase_id,p.user_id)).fetchone()
            if not row or row["fingerprint"]!=p.fingerprint:
                return None
            if row["state"]=="delivered" and row["artifact_ref"] and row["artifact_digest"]:
                return VerifiedProof(p,ref,Outcome.SUCCESS,row["actual_minor"])
            if row["state"]=="refunded":
                return VerifiedProof(p,ref,Outcome.REFUNDED)
            if row["state"]=="declined":
                return VerifiedProof(p,ref,Outcome.DECLINED)
            return None
        return PurchaseLedger(self.repo.db,lookup)

    def reconcile(self,actor,order_id):
        """Read exact authenticated provider receipt after lost response/restart."""
        require(self.perms.config.mock_mode is False,"mock_disabled")
        with self.repo.db.tx(write=False) as c:
            terms,row,policy=self._load(c,actor,order_id)
        p=terms.purchase()
        ledger=self._ledger(p)
        status=ledger.status(p)
        require(status is not None,"paid_hold_missing")
        if status.status!="UNKNOWN":
            return status.status
        proof="yupay-paid:"+p.purchase_id
        if row["state"] in ("delivered","refunded","declined"):
            return ledger.reconcile(p,proof).status
        owner=self.perms.require_owner(self.perms.config.owner_telegram_id)
        operator=self.repo.scope(owner.id).get_plugin_connection("yupay_reseller")
        require(operator and operator["status"]=="active" and operator["user_id"]==owner.id
                and policy["owner_user_id"]==owner.id,"paid_operator_changed")
        ref_at_read=operator["secret_ref"]
        def current(c):
            # A deliberate rotation before reconciliation is allowed for the
            # same merchant, but not a rotation during an authenticated read.
            self._load(c,actor,order_id)
            require(self.perms.require_owner(self.perms.config.owner_telegram_id).id==owner.id,
                    "paid_operator_changed")
            require(c.execute("SELECT 1 FROM users u JOIN plugin_connections pc ON pc.user_id=u.id "
                              "WHERE u.id=? AND u.telegram_id=? AND u.status='active' AND pc.plugin_key='yupay_reseller' "
                              "AND pc.status='active' AND pc.secret_ref=?",
                              (owner.id,owner.telegram_id,ref_at_read)).fetchone(),"paid_operator_changed")
        def before_read():
            with self.repo.db.tx(write=False) as c:
                current(c)
        key=self.secrets.get(ref_at_read,owner.id)
        try:
            before_read()
        except (ValueError,PermissionError):
            return "UNKNOWN"
        request=terms.request()
        with self.transport_factory(key) as t:
            if row["state"]=="pending":
                pin=Pin(**json.loads(row["pin_json"]))
                obs,code=t.read_private_delivery(request,pin,expected_merchant=terms.merchant_id,before_read=before_read)
            else:
                pin,obs,code=t.recover_private_delivery(request,expected_merchant=terms.merchant_id,
                        claimed_at=row["claimed_at"],now=int(self.repo.clock().timestamp()),before_read=before_read)
        if pin is None:
            return "UNKNOWN"
        encoded=json.dumps(asdict(pin),sort_keys=True,separators=(",",":"))
        if row["state"]=="unknown":
            try:
                with self.repo.db.tx(durable=True) as c:
                    current(c)
                    # No retry POST even if another worker pinned/settled meanwhile.
                    c.execute("UPDATE yupay_paid_voucher_orders SET state='pending',remote_ref=?,pin_json=? "
                              "WHERE order_id=? AND fingerprint=? AND state='unknown'",
                              (pin.reference,encoded,p.purchase_id,p.fingerprint))
                    pinned=c.execute("SELECT state,pin_json FROM yupay_paid_voucher_orders WHERE order_id=? AND fingerprint=?",
                                      (p.purchase_id,p.fingerprint)).fetchone()
                    if not pinned or pinned["state"]!="pending" or pinned["pin_json"]!=encoded:
                        return "UNKNOWN"
            except sqlite3.IntegrityError:
                return "UNKNOWN"
        if obs.state not in ("delivered","refunded"):
            return "UNKNOWN"
        ref=actual=None
        if obs.state=="delivered":
            try:
                actual=terms.cost(policy,row["claimed_at"],pin.charged_usd)
                require(type(code) is str and code and obs.artifact_digest==digest([pin.request_digest,pin.reference,code]),
                        "paid_artifact_unverified")
            except (ValueError,TypeError,KeyError):
                return "UNKNOWN"
            ref=self.secrets.put(p.user_id,code)
        try:
            with self.repo.db.tx(durable=True) as c:
                current(c)
                changed=c.execute("UPDATE yupay_paid_voucher_orders SET state=?,artifact_ref=?,artifact_digest=?,actual_minor=? "
                                  "WHERE order_id=? AND fingerprint=? AND state='pending' AND pin_json=?",
                                  (obs.state,ref,obs.artifact_digest,actual,p.purchase_id,p.fingerprint,encoded)).rowcount
            if not changed and ref:
                self.secrets.delete(ref,p.user_id)
        except BaseException:
            if ref:
                self.secrets.delete(ref,p.user_id)
            raise
        return ledger.reconcile(p,proof).status
