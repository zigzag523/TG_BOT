import assert from "node:assert/strict";
import {test} from "node:test";
globalThis.window={Telegram:{WebApp:{initData:"fixture-signed"}},setTimeout,clearTimeout};
globalThis.document={getElementById:()=>null};
const {state}=await import("../../bot/miniapp/static/js/core.js?v=266");
const {ruleTerms,ruleFormMarkup,ruleCard,reviewRuleBody,validRule,readinessMarkup,equivalentMappings}=await import("../../bot/miniapp/static/js/procurement-rule-setup.js?v=328");
const vals={max_rub:"500,50",min_profit_rub:"20",daily_rub:"1000",daily_count:"5",age_hours:"24"};
const terms={max_minor:50050,min_profit_minor:2000,daily_minor:100000,daily_count:5,max_paid_age_seconds:86400,fallback:"STOP"};
test("seller must explicitly set valid bounded RUB terms",()=>{
  assert.deepEqual(ruleTerms(vals),terms);
  for(const change of [{max_rub:"0"},{max_rub:"500.001"},{min_profit_rub:"-3"},{daily_rub:""},{daily_count:"0"},{age_hours:"169"}])assert.equal(ruleTerms({...vals,...change}),null);
  const mapping={status:"approved",can_submit:false,mapping_id:"a".repeat(32),request_id:"b".repeat(32),revision:"c".repeat(64),shop:7};
  state.bootstrap={user:{can_request_procurement_mapping:true},dashboard:{can_manage_connections:true,active_connection_status:"active",connections:[{id:7,active:true,status:"active"}]}};
  assert.match(ruleFormMarkup(mapping),/Сохранить выключенное правило/);
  assert.equal(ruleFormMarkup({...mapping,shop:8}),"");
  assert.equal(ruleFormMarkup({...mapping,status:"pending"}),"");
  assert.equal(ruleFormMarkup({...mapping,can_submit:true}),"");
});
test("owner reviews only disabled exact rule and cannot activate it",()=>{
  const row={rule_id:"a".repeat(32),revision:"b".repeat(64),version:1,shop:7,item_id:"item",sku_ids:["sku-1"],
    product:{game:"<img src=x>",amount:"50",unit:"Robux"},terms,status:"awaiting_owner",can_review:true,can_submit:false};
  assert.equal(validRule(row),true);
  assert.equal(reviewRuleBody(row,false,"owner-doc"),null);
  assert.deepEqual(reviewRuleBody(row,true,"owner-doc"),{rule_id:row.rule_id,revision:row.revision,review_reference:"owner-doc",confirm:true});
  assert.equal(reviewRuleBody({...row,can_submit:true},true,"owner-doc"),null);
  assert.equal(reviewRuleBody({...row,status:"reviewed_disabled"},true,"owner-doc"),null);
  assert.match(ruleCard(row,true),/Автозакупка выключена/);
  assert.match(ruleCard(row,true),/&lt;img src=x&gt;/);
  assert.doesNotMatch(ruleCard(row,false),/data-rule-review>/);
});

test("readiness is a fresh scoped quote and budget, never payment or activation",()=>{
  const row={rule_id:"a".repeat(32),revision:"b".repeat(64),version:1,shop:7,item_id:"item",sku_ids:["sku-1"],
    product:{game:"Roblox",amount:"50",unit:"Robux"},terms,status:"reviewed_disabled",can_review:false,can_submit:false};
  const data={rule_id:row.rule_id,revision:row.revision,shop:7,currency:"RUB",can_submit:false,payment_verified:false,profit_minor:null,
    status:"offers_checked",offers:[{provider:"yupay_reseller",sku_id:"sku-1",total_minor:7500,budget_ok:true,expires_at:101,forecast:null}],
    budget:{available_minor:10000,used_minor:0,used_count:0,daily_minor:100000,daily_count:5}};
  assert.match(ruleCard(row,false),/Проверить цену и баланс/);
  assert.doesNotMatch(ruleCard(row,true),/data-rule-readiness>/);
  const result=readinessMarkup(data,row,100);
  assert.match(result,/В пределах бюджета/);
  assert.match(result,/Снимок проверки, не гарантия цены или остатка/);
  assert.match(result,/прибыль по сделке неизвестна/);
  assert.match(result,/Автозакупка выключена/);
  const f={planned_sale_minor:15000,commission_minor:3000,withdrawal_minor:960,net_minor:11040,profit_minor:3540,
    min_profit_ok:true,sale_bps:2000,withdrawal_bps:800,observed_at:100,estimate_only:true,can_submit:false};
  const forecast=readinessMarkup({...data,offers:[{...data.offers[0],forecast:f}]},row,100);
  assert.match(forecast,/Оценка прибыли/);
  assert.match(forecast,/Вывод 8%/);
  assert.match(forecast,/Только прогноз/);
  assert.match(forecast,/прибыль по сделке неизвестна/);
  assert.match(readinessMarkup({...data,offers:[{...data.offers[0],forecast:{...f,profit_minor:5}}]},row,100),/Сведения устарели/);
  for(const changed of [{shop:8},{can_submit:true},{profit_minor:1},{payment_verified:true},{offers:[{...data.offers[0],sku_id:"other"}]}]){
    assert.match(readinessMarkup({...data,...changed},row,100),/Сведения устарели/);
  }
  assert.match(readinessMarkup(data,row,101),/Сведения устарели/);
});

test("only explicit equivalent approved mappings of the same card are selectable",()=>{
  state.bootstrap={user:{can_request_procurement_mapping:true},dashboard:{can_manage_connections:true,active_connection_status:"active",connections:[{id:7,active:true,status:"active"}]}};
  const primary={status:"approved",can_submit:false,mapping_id:"a".repeat(32),request_id:"b".repeat(32),revision:"c".repeat(64),
    shop:7,item_id:"card",sku_id:"sku-1",sku_name:"50 Robux",
    product:{game:"Roblox",kind:"gift_card",amount:"50",unit:"Robux",region:"US",platform:"Roblox",fulfillment:"voucher_code",variant:"standard",terms:"fixture"}};
  const alternative={...primary,mapping_id:"d".repeat(32),request_id:"e".repeat(32),sku_id:"sku-2",sku_name:"<img src=x>"};
  const other={...alternative,mapping_id:"f".repeat(32),request_id:"1".repeat(32),sku_id:"sku-3"};
  assert.deepEqual(equivalentMappings(primary,[primary,alternative,alternative,{...other,item_id:"different"},{...other,shop:8},
    {...other,product:{...primary.product,region:"EU"}},{...other,product:{...primary.product,amount:"100"}},
    {...other,status:"pending"},{...other,sku_id:"sku-2"}]),[alternative]);
  const html=ruleFormMarkup(primary,[alternative,{...other,product:{...primary.product,terms:"different"}}]);
  assert.match(html,/Другие проверенные варианты/);
  assert.match(html,/data-rule-alternative="dddddddddddddddddddddddddddddddd"/);
  assert.match(html,/&lt;img src=x&gt;/);
  assert.doesNotMatch(html,/<img|data-rule-alternative="ffffffffffffffffffffffffffffffff"/);
});
