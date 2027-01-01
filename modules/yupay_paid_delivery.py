"""Single durable private voucher delivery for an already settled paid order.

The payment reader is an INTERNAL authenticated adapter; there is no HTTP
route, browser input or inferred payment proof. Until that adapter can obtain
the actual marketplace evidence, this module is not wired to production.
"""
import asyncio
import json

from core.deal_safety import explicit_payment_time
from core.sale_amounts import verified_credit
from modules.auto_procurement_identity import IdentityMappings
from modules.auto_procurement_plan import _paid_sale
from modules.auto_procurement_rules import AutoRuleStore
from modules.yupay_paid_voucher import PaidVoucherReceipts
from plugins.order_contracts import require
from plugins.order_journal import digest
from plugins.yupay_live_contract import Pin


class PaidVoucherDelivery:
    def __init__(self,perms,connections,secrets):
        self.perms,self.repo,self.connections,self.secrets=perms,perms.repo,connections,secrets
        self.rules=AutoRuleStore(perms)
        self.identity=IdentityMappings(perms,connections,secrets)
        self.receipts=PaidVoucherReceipts(perms,secrets)

    def _now(self):
        return int(self.repo.clock().timestamp())

    def _client(self,actor,rule):
        ctx,conn,revision=self.identity._seller_connection(actor,rule.connection_id,selected=False)
        require(ctx.user_id==rule.user_id and conn.playerok_account_id==rule.account_id
                and revision==rule.seller_credential_revision,"paid_delivery_scope")
        return self.connections.verified_cached_client(ctx,conn)

    @staticmethod
    def _same_deal(fresh,paid):
        raw=paid.current_deal
        return (type(fresh) is dict and all(fresh.get(k)==raw.get(k) for k in
                ("id","item_id","buyer_id","chat_id","direction","status"))
                and fresh.get("quantity") is None and verified_credit(dict(price=fresh.get("item_price"),
                   amount_basis=fresh.get("amount_basis"),transaction_fee=fresh.get("transaction_fee")))==
                   verified_credit(paid.stored_sale))

    @staticmethod
    def _local_paid(c,rule,paid):
        raw=paid.current_deal
        row=c.execute("SELECT * FROM deals WHERE user_id=? AND connection_id=? AND playerok_deal_id=?",
                      (rule.user_id,rule.connection_id,raw["id"])).fetchone()
        if row is None:
            return False
        row=dict(row)
        return (row["status"]=="PAID" and row["item_id"]==rule.item_id and row["buyer_id"]==raw["buyer_id"]
                and row["paid_at_verified"]==1 and row["paid_at_source"]=="explicit_paid_at"
                and explicit_payment_time(row)==explicit_payment_time(paid.stored_sale)
                and verified_credit(row)==verified_credit(paid.stored_sale))

    async def dispatch(self,actor,order_id,listing_proof,*,read_paid):
        """Send at most once, only after fresh exact current payment proof."""
        require(self.perms.config.mock_mode is False and callable(read_paid),"paid_delivery_unavailable")
        with self.repo.db.tx(write=False) as c:
            terms,row,policy=self.receipts._load(c,actor,order_id)
            prior=c.execute("SELECT state FROM yupay_paid_voucher_deliveries WHERE order_id=?",(order_id,)).fetchone()
            if prior:
                return prior["state"].upper()
            require(row["state"]=="delivered","paid_delivery_receipt_missing")
        rule=self.rules.reviewed(actor,terms.claim.rule_id,listing_proof)
        require(rule.rule_revision==terms.claim.rule_revision and rule.product.fulfillment=="voucher_code",
                "paid_delivery_rule_changed")
        client=self._client(actor,rule)
        paid=await asyncio.wait_for(read_paid(client,rule,terms.deal_id),timeout=15)
        sale=_paid_sale(rule,paid,self._now())
        require(sale and sale[1].deal_id==terms.deal_id and sale[2]==terms.claim.target_digest,
                "paid_delivery_target_changed")
        fresh=await asyncio.wait_for(client.get_deal(terms.deal_id),timeout=10)
        require(self._same_deal(fresh,paid) and self._client(actor,rule) is client,"paid_delivery_target_changed")
        # This read-only check enforces current rule, credential and approval
        # before the irreversible claim; the transaction repeats their identity.
        require(self.rules.reviewed(actor,terms.claim.rule_id,listing_proof)==rule,"paid_delivery_rule_changed")
        p=terms.purchase()
        with self.repo.db.tx(durable=True) as c:
            prior=c.execute("SELECT state FROM yupay_paid_voucher_deliveries WHERE order_id=?",(order_id,)).fetchone()
            if prior:
                return prior["state"].upper()
            require(self._client(actor,rule) is client and _paid_sale(rule,paid,self._now())
                    and self._local_paid(c,rule,paid),"paid_delivery_scope_changed")
            slot=c.execute("SELECT current_rule_id,stopped_at,stop_generation FROM auto_procurement_rule_slots "
                           "WHERE user_id=? AND account_id=? AND item_id=?",(p.user_id,p.account_id,rule.item_id)).fetchone()
            require(slot and slot["current_rule_id"]==terms.claim.rule_id
                    and slot["stop_generation"]==row["rule_stop_generation"] and slot["stopped_at"]<=row["claimed_at"],
                    "paid_delivery_rule_changed")
            artifact=c.execute("SELECT artifact_ref,artifact_digest,pin_json FROM yupay_paid_voucher_orders "
                               "WHERE order_id=? AND user_id=? AND fingerprint=? AND state='delivered'",
                               (p.purchase_id,p.user_id,p.fingerprint)).fetchone()
            require(artifact and artifact["artifact_ref"],"paid_artifact_missing")
            pin=Pin(**json.loads(artifact["pin_json"]))
            require(pin.operation==p.purchase_id and pin.sku==terms.request().sku
                    and pin.request_digest==digest([terms.request().section,terms.request().body()]),"paid_artifact_mismatch")
            # Claim trigger verifies exact captured RUB, receipt and no reversal
            # before any voucher is read, much less released to a chat.
            c.execute("INSERT INTO yupay_paid_voucher_deliveries(order_id,target_digest,artifact_digest,claimed_at) "
                      "VALUES(?,?,?,?)",(order_id,terms.claim.target_digest,artifact["artifact_digest"],self._now()))
            code=self.secrets.get(artifact["artifact_ref"],p.user_id)
            require(type(code) is str and digest([pin.request_digest,pin.reference,code])==artifact["artifact_digest"],
                    "paid_artifact_mismatch")
        state="unknown"
        def before_send():
            # The caller and actual Playerok adapter both use this guard.
            # In particular the latter calls it after awaited write/rate
            # admission, not only when send_message first becomes queued.
            require(self._client(actor,rule) is client and _paid_sale(rule,paid,self._now()),
                    "paid_delivery_scope_changed")
            require(self.rules.reviewed(actor,terms.claim.rule_id,listing_proof)==rule,
                    "paid_delivery_rule_changed")
            with self.repo.db.tx(write=False) as c:
                current=self._local_paid(c,rule,paid)
                exact=c.execute("SELECT 1 FROM auto_procurement_rule_slots WHERE user_id=? AND account_id=? "
                                "AND item_id=? AND current_rule_id=? AND stopped_at<=? AND stop_generation=?",
                                (p.user_id,p.account_id,rule.item_id,rule.rule_id,row["claimed_at"],row["rule_stop_generation"])).fetchone()
                reversed_sale=c.execute("SELECT 1 FROM procurement_proofs WHERE purchase_id=? "
                                        "AND outcome IN ('REFUNDED','BUYER_REVERSED','DECLINED')",(order_id,)).fetchone()
                require(current and exact and not reversed_sale,"paid_delivery_rule_changed")
        try:
            before_send()
            await asyncio.wait_for(client.send_message(paid.current_deal["chat_id"],code,before_send=before_send),timeout=20)
            state="sent"
        except Exception:
            # Do not log a provider error that may echo a voucher. Never retry
            # unknown outcomes, even after an explicit refusal or lost reply.
            state="unknown"
        finally:
            with self.repo.db.tx(durable=True) as c:
                c.execute("UPDATE yupay_paid_voucher_deliveries SET state=?,completed_at=? "
                          "WHERE order_id=? AND state='sending'",(state,self._now(),order_id))
        return state.upper()
