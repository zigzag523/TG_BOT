"""Synthetic internal plan only. No network, DB or dispatch."""
from dataclasses import replace
from datetime import datetime, timezone
import pytest

from modules.auto_procurement_plan import (ApprovedRoute,ApprovedRule,BudgetObservation,FundedOffer,
    PaidObservation,PriorAttempt,ProductIdentity,plan_auto_purchase)
from modules.procurement_quote import PriceEvidence, FXEvidence, Charges

NOW=1798790400
PAID=datetime.fromtimestamp(NOW-120,timezone.utc).isoformat()
PRODUCT=ProductIdentity("Steam","gift_card","10","USD","US","Steam","voucher_code","standard","us-credit")
A=ApprovedRoute("yupay_reseller","operator-one","sku-a","a"*64,"id-a","provider-perm-a","distribution-a")
B=ApprovedRoute("provider-b","operator-two","sku-b","b"*64,"id-b","provider-perm-b","distribution-b")
RULE=ApprovedRule("rule-one","c"*64,10,12345,7,"account-a","item-a","d"*64,"e"*64,PRODUCT,(A,B),
    "seller-confirmation","owner-review",NOW-600,10000,1000,20000,3,3600,"NEXT",True)
RAW=dict(id="deal-a",item_id="item-a",buyer_id="buyer-a",chat_id="chat-a",seller_id="account-a",
         direction="OUT",status="PAID",quantity=None,paid_at=PAID,item_price="150.00",transaction_fee="30.00",
         currency="RUB",payment_transaction_id="transaction-a",transaction_operation="SELL",payment_verified=True)
STORED=dict(playerok_deal_id="deal-a",user_id=10,connection_id=7,item_id="item-a",buyer_id="buyer-a",status="PAID",
            price="150.00",transaction_fee="30.00",paid_at=PAID,paid_at_verified=1,paid_at_source="explicit_paid_at",
            currency="RUB",payment_transaction_id="transaction-a",payment_evidence_source="authenticated_verified_payment_record")
PAID_OBS=PaidObservation(10,12345,7,"account-a","e"*64,"d"*64,"c"*64,NOW-1,True,"RUB",RAW,STORED)
BUDGET=BudgetObservation(10,7,"account-a","item-a","c"*64,"RUB","ready",15000,0,0,NOW-100,NOW+100,NOW-1)
FX=FXEvidence("USD","100","verified_funding",NOW-1,NOW+60,"verified-funding")
FEES=Charges(0,0,0,True,0,0,"verified_policy",NOW-1,NOW+60,"verified-fees")

def actual(route,price):
    return FundedOffer(route,PRODUCT,PriceEvidence(route.provider,route.sku,price,"USD","provider_quote",
        NOW-1,NOW+60,True,True,"quote-"+route.sku),FX,FEES,"funding-"+route.sku,NOW-1,True,True)
OA=actual(A,"0.80"); OB=actual(B,"0.70")

def plan(rule=RULE,paid=PAID_OBS,budget=BUDGET,offers=(OA,OB),attempts=(),other=100):
    return plan_auto_purchase(rule,paid,budget,offers,now=NOW,other_sale_cost_minor=other,attempts=attempts)

def test_exact_cheapest_funded_eligible_offer_no_execution():
    result=plan()
    assert (result.state,result.route,result.total_minor,result.paid_credit_minor,result.profit_minor)==(
        "candidate",B,7000,12000,4900)
    assert result.can_submit is False and len(result.target_digest)==64
    assert "buyer-a" not in repr(result) and "chat-a" not in repr(result)
    assert plan(offers=(OB,OA)).route==B
    assert plan(offers=(OA,replace(OB,provider_funds_sufficient=False))).route==A
    assert plan(offers=(OA,replace(OB,connection_verified=False))).route==A
    assert plan(offers=(OA,replace(OB,product=replace(PRODUCT,region="EU")))).route==A
    assert plan(offers=(OA,replace(OB,route=replace(B,credential_revision="f"*64)))).route==A
    assert plan(offers=(OA,OB,OB)).route==A

@pytest.mark.parametrize("change", [
    {"quantity":0},{"status":"SENT"},{"direction":"IN"},{"buyer_id":"wrong"},{"chat_id":""},
    {"item_id":"other"},{"seller_id":"wrong"},{"transaction_fee":None},{"item_price":"149"},
    {"paid_at":"2027-01-01T00:00:00"},{"currency":"USD"},{"payment_transaction_id":"other"},
    {"transaction_operation":"BUY"},{"payment_verified":False},
])
def test_current_paid_target_and_credit_must_match(change):
    result=plan(paid=replace(PAID_OBS,current_deal=RAW|change))
    assert result.state=="hold" and result.route is None

@pytest.mark.parametrize("change", [
    {"paid_at_verified":0},{"paid_at_source":"inferred"},{"buyer_id":"other"},{"connection_id":8},
    {"price":149},{"status":"ROLLED_BACK"},{"playerok_deal_id":"other"},
    {"currency":"USD"},{"payment_transaction_id":"other"},{"payment_evidence_source":"guessed"},
])
def test_stored_paid_credit_and_scope_must_match(change):
    assert plan(paid=replace(PAID_OBS,stored_sale=STORED|change)).state=="hold"

def test_rule_revision_permission_balance_budget_and_unknown_data():
    for change in ({"permissions_current":False},{"verified_account_id":"other"},{"connection_id":8},
                   {"seller_credential_revision":"f"*64},{"listing_revision":"f"*64},
                   {"rule_revision":"f"*64},{"observed_at":NOW-61}):
        assert plan(paid=replace(PAID_OBS,**change)).state=="hold"
    assert plan(rule=replace(RULE,enabled=False)).state=="hold"
    assert plan(rule=replace(RULE,approved_at=NOW-1)).state=="hold"
    assert plan(rule=replace(RULE,product=replace(PRODUCT,amount="0"))).state=="hold"
    assert plan(rule=replace(RULE,min_profit_minor=5000)).state=="hold"
    assert plan(rule=replace(RULE,max_minor=6999)).state=="hold"
    assert plan(budget=replace(BUDGET,available_minor=6999)).state=="hold"
    assert plan(budget=replace(BUDGET,used_minor=13001)).state=="hold"
    assert plan(budget=replace(BUDGET,used_count=3)).state=="hold"
    assert plan(budget=replace(BUDGET,status="unknown")).state=="hold"
    assert plan(budget=replace(BUDGET,connection_id=8)).state=="hold"
    assert plan(other=None).state=="hold"
    assert plan(offers=(replace(OA,price=replace(OA.price,source="reference")),)).state=="hold"
    assert plan(offers=(replace(OA,price=replace(OA.price,observed_at=NOW-100)),)).state=="hold"
    assert plan(offers=(replace(OA,fx=replace(FX,source="manual_estimate")),)).state=="hold"

def test_fallback_only_final_proof_no_retry_same_route():
    a=PriorAttempt(*B.key(),"DECLINED_NO_CHARGE","verified-refusal",10,"account-a","deal-a","c"*64,plan().target_digest)
    assert plan(attempts=(a,)).route==A
    assert plan(attempts=(replace(a,outcome="REFUNDED_FULL"),)).route==A
    for change in ({"outcome":"UNKNOWN"},{"outcome":"SUCCESS"},{"proof_reference":None},{"deal_id":"other"},{"account_id":"other"},{"rule_revision":"f"*64},{"target_digest":"f"*64}):
        assert plan(attempts=(replace(a,**change),)).state=="hold"
    assert plan(attempts=(a,a)).state=="hold"
    assert plan(rule=replace(RULE,fallback="STOP"),attempts=(a,)).state=="hold"
    assert plan(offers=(OB,),attempts=(a,)).state=="hold"


def test_no_default_currency_account_quantity_or_payment_reference():
    for field in ("seller_id","currency","quantity","payment_transaction_id","payment_verified","transaction_operation"):
        raw=dict(RAW);raw.pop(field)
        assert plan(paid=replace(PAID_OBS,current_deal=raw)).state=="hold"
    for field in ("currency","payment_transaction_id","payment_evidence_source"):
        stored=dict(STORED);stored.pop(field)
        assert plan(paid=replace(PAID_OBS,stored_sale=stored)).state=="hold"

def test_exact_payment_credit_is_pinned_to_target_and_fractional_credit_blocks():
    first=plan()
    changed=replace(PAID_OBS,current_deal=RAW|{"item_price":"151.00"},
                    stored_sale=STORED|{"price":"151.00"})
    second=plan(paid=changed)
    assert first.state==second.state=="candidate"
    assert second.paid_credit_minor==12100
    assert first.target_digest!=second.target_digest
    equivalent=replace(PAID_OBS,current_deal=RAW|{"item_price":"150.0"},
                       stored_sale=STORED|{"price":"150"})
    assert plan(paid=equivalent).target_digest==first.target_digest
    fractional=replace(PAID_OBS,current_deal=RAW|{"item_price":"150.001"},
                       stored_sale=STORED|{"price":"150.001"})
    assert plan(paid=fractional).state=="hold"
