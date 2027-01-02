"""Internal single-submit orchestration for the exact paid YuPay voucher.

No HTTP endpoint or listener registration. The actual rule loader and schema
currently keep every rule stopped, and the live payment/expense readers are
not installed. A future explicit activation plus authenticated evidence is
required before the public internal entrypoint can reach the provider.
"""
import asyncio
from dataclasses import asdict
import json
import sqlite3
from uuid import uuid4

from database.procurement_budget import BudgetUnavailable, PaidRuleClaim, rule_budget_snapshot
from database.procurement_settlement import Conflict, InsufficientFunds
from modules.auto_procurement_plan import BudgetObservation, _paid_sale, plan_auto_purchase
from modules.auto_procurement_rules import AutoRuleStore
from modules.yupay_paid_delivery import PaidVoucherDelivery
from modules.yupay_paid_offers import PaidVoucherOfferReader
from modules.yupay_paid_voucher import PaidVoucherReceipts, PaidVoucherTerms
from plugins.order_contracts import require, token
from plugins.order_journal import digest
from plugins.yupay_live_contract import Pin, stamp, usd
from plugins.yupay_merchant_transport import YuPayMerchantTransport, Submit


class PaidVoucherSubmitter:
    def __init__(self,perms,connections,secrets,*,transport_factory=YuPayMerchantTransport):
        self.perms,self.repo,self.secrets=perms,perms.repo,secrets
        self.rules=AutoRuleStore(perms)
        self.offers=PaidVoucherOfferReader(perms,secrets,transport_factory=transport_factory)
        self.delivery=PaidVoucherDelivery(perms,connections,secrets)
        self.receipts=PaidVoucherReceipts(perms,secrets,transport_factory=transport_factory)
        self.transport_factory=transport_factory

    def _now(self):
        return int(self.repo.clock().timestamp())

    def _activation(self,c,rule):
        require(self.perms.config.mock_mode is False and self.perms.config.yupay_live_purchase is True
                and rule.enabled is True,"paid_activation_required")
        slot=c.execute("SELECT stopped,stop_generation FROM auto_procurement_rule_slots "
                       "WHERE user_id=? AND account_id=? AND item_id=? AND current_rule_id=?",
                       (rule.user_id,rule.account_id,rule.item_id,rule.rule_id)).fetchone()
        require(slot and slot["stopped"]==0 and type(slot["stop_generation"]) is int
                and slot["stop_generation"]>=0,"paid_activation_required")
        return slot["stop_generation"]

    def _prior(self,actor,rule,deal_id):
        """A persisted exact deal claim is never permission to issue another POST."""
        with self.repo.db.tx(write=False) as c:
            prior=c.execute("SELECT purchase_id FROM procurement_purchases WHERE user_id=? AND account_id=? AND deal_id=?",
                            (rule.user_id,rule.account_id,deal_id)).fetchone()
            if prior is None:
                return None
            try:
                terms,_,_=self.receipts._load(c,actor,prior["purchase_id"])
            except ValueError:
                return "UNKNOWN"
        status=self.receipts._ledger(terms.purchase()).status(terms.purchase())
        return status.status if status else "UNKNOWN"

    def _attempt(self,terms,transport,*,guard,before_submit,before_read,fulfillment_claim=None):
        """Low-level internal transport bridge; both trusted guards are mandatory.

        The caller is responsible for verified activation and current payment.
        The first guard runs INSIDE the durable ledger write; the second runs
        after commit, immediately at the actual provider dispatch boundary.
        This private primitive is not a rule activation or public API.
        """
        require(self.perms.config.mock_mode is False and self.perms.config.yupay_live_purchase is True
                and type(terms) is PaidVoucherTerms and type(transport) is YuPayMerchantTransport
                and callable(guard) and callable(before_submit) and callable(before_read),"paid_submission_unavailable")
        p=terms.purchase()
        request=terms.request()
        ledger=self.receipts._ledger(p)
        try:
            prior=ledger.status(p)
        except Conflict:
            return "UNKNOWN"
        if prior is not None:
            return prior.status
        def claim(exact,balance):
            if exact!=request:
                return False
            def checked(c):
                require(self.perms.config.mock_mode is False and self.perms.config.yupay_live_purchase is True,
                        "paid_submission_unavailable")
                guard(c)
            try:
                _,won=ledger.reserve(p,guard=checked,fulfillment_claim=fulfillment_claim,paid_rule=terms.claim,
                        after_paid_hold=lambda c:self.receipts.register(c,terms,balance))
                return won
            except (ValueError,PermissionError,BudgetUnavailable,InsufficientFunds,Conflict,sqlite3.IntegrityError):
                return False
        def pre_send(exact):
            require(exact==request and self.perms.config.yupay_live_purchase is True
                    and self.perms.config.mock_mode is False,"paid_submission_unavailable")
            with self.repo.db.tx(write=False) as c:
                before_submit(c)
            return True
        def pre_profile():
            require(self.perms.config.yupay_live_purchase is True and self.perms.config.mock_mode is False,
                    "paid_submission_unavailable")
            with self.repo.db.tx(write=False) as c:
                before_read(c)
            return True
        try:
            outcome=transport.submit_once(request,expected_merchant=terms.merchant_id,claim=claim,
                                          before_submit=pre_send,before_profile=pre_profile)
        except Exception:
            # An unexpected transport/claim failure must not leak provider
            # details or be treated as permission to retry an existing hold.
            try:
                existing=ledger.status(p)
                return existing.status if existing else "NOT_STARTED"
            except (Conflict,ValueError,sqlite3.Error):
                return "UNKNOWN"
        if type(outcome) is not Submit:
            return "UNKNOWN"
        if outcome.state=="not_started":
            try:
                existing=ledger.status(p)
            except Conflict:
                return "UNKNOWN"
            return existing.status if existing else "NOT_STARTED"
        try:
            with self.repo.db.tx(durable=True) as c:
                row=c.execute("SELECT claimed_at,state FROM yupay_paid_voucher_orders WHERE order_id=? AND fingerprint=?",
                              (p.purchase_id,p.fingerprint)).fetchone()
                require(row,"paid_hold_missing")
                if outcome.state=="pending":
                    pin=outcome.pin
                    require(type(pin) is Pin and pin.operation==p.purchase_id and pin.sku==request.sku
                            and token(pin.reference) and usd(pin.charged_usd)<=usd(request.cap)
                            and pin.request_digest==digest([request.section,request.body()])
                            and row["claimed_at"]-60<=stamp(pin.created).timestamp()<=self._now()+60,"paid_pin_mismatch")
                    encoded=json.dumps(asdict(pin),sort_keys=True,separators=(",",":"))
                    c.execute("UPDATE yupay_paid_voucher_orders SET state='pending',remote_ref=?,pin_json=? "
                              "WHERE order_id=? AND fingerprint=? AND state='unknown'",
                              (pin.reference,encoded,p.purchase_id,p.fingerprint))
                elif outcome.state in ("declined","not_sent") and outcome.pin is None:
                    # Documented definitive provider rejection OR a local guard
                    # that prevented the POST entirely. Neither can spend.
                    c.execute("UPDATE yupay_paid_voucher_orders SET state='declined' WHERE order_id=? "
                              "AND fingerprint=? AND state='unknown'",(p.purchase_id,p.fingerprint))
        except (ValueError,TypeError,sqlite3.Error,OverflowError):
            return "UNKNOWN"
        try:
            return ledger.reconcile(p,"yupay-paid:"+p.purchase_id).status
        except (Conflict,ValueError,sqlite3.Error):
            return "UNKNOWN"

    async def submit(self,actor,rule_id,listing_proof,deal_id,*,read_paid,read_other_cost,fulfillment_claim=None):
        """Future internal entrypoint, NOT registered or enabled in this build.

        read_paid(client, rule, deal_id) is a trusted authenticated adapter.
        read_other_cost(db, rule, paid) rechecks server-owned RUB expense
        evidence; no assumed zero, browser-supplied fee or stale forecast.
        """
        if self.perms.config.mock_mode is not False or self.perms.config.yupay_live_purchase is not True:
            return "DISABLED"
        require(token(deal_id) and callable(read_paid) and callable(read_other_cost),"paid_submission_scope")
        rule=await asyncio.to_thread(self.rules.reviewed,actor,rule_id,listing_proof)
        if not rule.enabled:
            return "DISABLED"
        with self.repo.db.tx(write=False) as c:
            generation=self._activation(c,rule)
        prior=await asyncio.to_thread(self._prior,actor,rule,deal_id)
        if prior:
            return prior
        client=self.delivery._client(actor,rule)
        paid=await asyncio.wait_for(read_paid(client,rule,deal_id),timeout=15)
        sale=_paid_sale(rule,paid,self._now())
        require(sale and sale[1].deal_id==deal_id,"paid_payment_unverified")
        current=await asyncio.to_thread(self.offers.read,actor,rule_id,listing_proof)
        require(current.rule==rule,"paid_rule_changed")
        fresh=await asyncio.wait_for(client.get_deal(deal_id),timeout=10)
        require(self.delivery._same_deal(fresh,paid) and self.delivery._client(actor,rule) is client,
                "paid_payment_changed")

        def prepare():
            snapshot=self.offers._snapshot(actor,rule_id,listing_proof)
            require(snapshot[0]==rule and snapshot[3]["policy_id"]==current.policy_id,"paid_route_changed")
            _,owner_id,ref,policy,mappings=snapshot

            def current_scope(c):
                require(self._activation(c,rule)==generation and
                        self.rules.reviewed(actor,rule_id,listing_proof)==rule and
                        self.delivery._client(actor,rule) is client and
                        self.delivery._local_paid(c,rule,paid),"paid_scope_changed")
                observed=_paid_sale(rule,paid,self._now())
                require(observed and observed[2]==sale[2],"paid_payment_changed")
                owner=self.perms.require_owner(self.perms.config.owner_telegram_id)
                require(owner.id==owner_id,"paid_operator_changed")
                self.offers.funding._current(c,owner,ref)
                row,payload=self.rules._read(c,rule_id)
                self.rules._check_listing(c,row,payload,listing_proof)
                self.rules._routes_current(c,owner,rule.routes)
                self.rules._mapping_routes_current(c,row,payload,rule.routes,strict_requests=True)
                latest=c.execute("SELECT policy_id FROM yupay_operator_funding_policies WHERE owner_user_id=? "
                                 "ORDER BY observed_at DESC,rowid DESC LIMIT 1",(owner_id,)).fetchone()
                require(latest and latest["policy_id"]==policy["policy_id"],"paid_funding_changed")
                return read_other_cost(c,rule,paid)

            def plan(c):
                expense=current_scope(c)
                view=rule_budget_snapshot(c,rule_id,rule.rule_revision,rule.user_id,rule.account_id)
                budget=BudgetObservation(**{k:view[k] for k in BudgetObservation.__dataclass_fields__})
                return plan_auto_purchase(rule,paid,budget,current.offers,now=self._now(),
                                          other_sale_cost_minor=expense),expense

            with self.repo.db.tx(write=False) as c:
                selection,expense=plan(c)
            if selection.state!="candidate":
                return "NOT_STARTED"
            selected=next(o for o in current.offers if o.route==selection.route and o.price.reference==selection.price_reference)
            route,mapped,expiry=next(m for m in mappings if m[0]==selection.route)
            terms=PaidVoucherTerms(uuid4().hex,rule.user_id,rule.account_id,deal_id,selection.total_minor,
                         PaidRuleClaim(rule_id,rule.rule_revision,selection.target_digest),
                         route.operator_account,policy["policy_id"],selected.price)

            def guard(c):
                current_plan,current_expense=plan(c)
                require(current_plan==selection and current_expense==expense,"paid_plan_changed")
            def final_guard(c):
                require(current_scope(c)==expense,"paid_expense_changed")
                # The winning hold is now counted in the budget. Check its
                # immutable claim/generation, not a second hypothetical hold.
                claim=c.execute("SELECT a.rule_stop_generation,a.target_digest FROM procurement_paid_claims a "
                                "JOIN yupay_paid_voucher_orders o ON o.order_id=a.purchase_id "
                                "WHERE a.purchase_id=? AND o.state='unknown'",(terms.order_id,)).fetchone()
                require(claim and tuple(claim)==(generation,selection.target_digest),"paid_claim_changed")
                require(self._now()<min(selected.price.expires_at,expiry,policy["expires_at"]),
                        "paid_quote_stale")

            def pre_read(c):
                require(current_scope(c)==expense and self._now()<min(selected.price.expires_at,expiry,policy["expires_at"]),
                        "paid_read_scope")
            def ensure_read():
                with self.repo.db.tx(write=False) as c:
                    pre_read(c)
            key=self.secrets.get(ref,owner_id)
            ensure_read()
            with self.transport_factory(key) as transport:
                ensure_read()
                # Fresh exact brand/SKU immediately before shared deposit/claim.
                row=transport.brand("vouchers",mapped["brand"])
                ensure_read()
                now=self._now()
                latest_price=self.offers._price(row,mapped,route,now,min(now+60,expiry,policy["expires_at"]))
                require(latest_price is not None and usd(latest_price.amount)==usd(selected.price.amount)
                        and self._now()<selected.price.expires_at,"paid_quote_changed")
                return self._attempt(terms,transport,guard=guard,before_submit=final_guard,before_read=pre_read,
                                     fulfillment_claim=fulfillment_claim)
        return await asyncio.to_thread(prepare)
