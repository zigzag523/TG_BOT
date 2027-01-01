import test from "node:test";
import assert from "node:assert/strict";
globalThis.window = { Telegram: { WebApp: { initData: "signed-test" } }, setTimeout, clearTimeout };
globalThis.document = { getElementById: () => null };
const { canManageOperator, validOperatorProfile, fundingRequest, fundingStatus } = await import("../../bot/miniapp/static/js/procurement-operator.js");
const profile = { scope:"owner_saved_connection", currency:"USD", can_submit:false, merchant_id:"merchant-a", balance_usd:"6.00", observed_at:1000, profile_revision:"a".repeat(64) };
const terms = { receipt:"REF-01", funded:"6,00", paid:"600,10", supplier:"2", supplierPercent:"1,25", markup:"0", markupPercent:"0", hours:"24" };

test("owner capability only, exact signed profile evidence", () => {
  assert.equal(canManageOperator({user:{can_check_yupay_roblox_catalog:true}}),true);
  for(const flag of [false,"true",1,null]) assert.equal(canManageOperator({user:{can_check_yupay_roblox_catalog:flag}}),false);
  assert.equal(validOperatorProfile(profile),true);
  for(const bad of [{currency:"RUB"},{can_submit:true},{profile_revision:"no"},{balance_usd:6}]) assert.equal(validOperatorProfile({...profile,...bad}),false);
});
test("decimal minor units, bounded terms, no debit/credit target", () => {
  const result=fundingRequest(profile,terms,1100);
  assert.deepEqual(result,{receipt_id:"REF-01",funded_usd:"6.00",paid_rub_minor:60010,supplier_minor:200,supplier_bps:125,
    markup_minor:0,markup_bps:0,expires_at:87500,attestation:"external_funding_received_and_checked_full_deposit",profile_observed_at:1000,profile_revision:"a".repeat(64)});
  for(const bad of [{paid:"0"},{paid:"3e2"},{supplierPercent:"100.01"},{markup:"-1"},{hours:"169"},{receipt:"card 123"},{funded:"0"}]) assert.equal(fundingRequest(profile,{...terms,...bad},1100),null);
  assert.equal(fundingRequest(profile,terms,1301),null);
  assert.equal(fundingRequest(profile,terms,999),null);
});

test("funding status stays explicit and untrusted fields cannot become markup", () => {
  assert.match(fundingStatus({...profile,funding_status:"owner_attested",funding_policy:{fx_rub_per_usd:"100.0",expires_at:2000}}),/100.0 ₽\/USD/);
  assert.match(fundingStatus({...profile,funding_status:"balance_unreconciled"}),/не совпадает/);
  assert.doesNotMatch(fundingStatus({...profile,funding_status:"owner_attested",funding_policy:{fx_rub_per_usd:"<bad>",expires_at:2000}}),/<bad>/);
});
