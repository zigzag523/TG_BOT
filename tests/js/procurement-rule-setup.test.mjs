import assert from "node:assert/strict";
import {test} from "node:test";
globalThis.window={Telegram:{WebApp:{initData:"fixture-signed"}},setTimeout,clearTimeout};
globalThis.document={getElementById:()=>null};
const {state}=await import("../../bot/miniapp/static/js/core.js?v=266");
const {ruleTerms,ruleFormMarkup,ruleCard,reviewRuleBody,validRule}=await import("../../bot/miniapp/static/js/procurement-rule-setup.js?v=316");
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
