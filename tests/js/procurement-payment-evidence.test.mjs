import assert from "node:assert/strict";
import {test} from "node:test";

globalThis.window={Telegram:{WebApp:{initData:"fixture-signed"}},setTimeout,clearTimeout};
globalThis.document={getElementById:()=>null};
const {state}=await import("../../bot/miniapp/static/js/core.js?v=266");
const {mountPaymentEvidence,paymentEvidenceMarkup,parseDealId}=await import("../../bot/miniapp/static/js/screens/procurement_payment_evidence.js?v=331");
const ITEM="00000000-0000-4000-8000-000000000001";
const DEAL="00000000-0000-4000-8000-000000000002";
const report={can_submit:false,exact_own_out:true,exact_own_out_paid:true,deal_status:"PAID",has_explicit_paid_at:false,has_explicit_currency:false,
  has_transaction_id:true,has_transaction_amount:true,has_transaction_operation_sell:true,has_transaction_status:true,transaction_status_confirmed:false,has_explicit_seller_id:false,
  has_explicit_single_quantity:true,item_sale_exact_join:true,item_sale_explicit_paid_at:true,item_sale_coverage_partial:true,raw:"SECRET"};
function fixture(){
  const input={value:""},button={},result={textContent:"",innerHTML:""};
  const host={isConnected:true,hidden:false,innerHTML:"",querySelector(k){
    return k==="[data-payment-deal]"?input:k==="[data-payment-check]"?button:result;
  }};
  state.bootstrap={user:{can_check_procurement_payment:true},dashboard:{connections:[{id:7,status:"active",active:true}]}};
  return {host,input,button,result};
}
test("renders only boolean evidence, no purchase or raw upstream values",()=>{
  const html=paymentEvidenceMarkup(report);
  assert.match(html,/Валюта операции RUB/);
  assert.match(html,/Не подтверждено/);
  assert.match(html,/Автозакупка отключена/);
  assert.match(html,/только первая страница/);
  assert.doesNotMatch(html,/SECRET/);
  assert.match(paymentEvidenceMarkup({...report,can_submit:true}),/Ответ проверки неполный/);
});
test("one explicit scoped read; no fetch on mount, reject stale input/connection",async()=>{
  const {host,input,button,result}=fixture();
  let current=true,calls=[],release;
  globalThis.fetch=(path,options)=>{calls.push({path,body:JSON.parse(options.body)});
    return new Promise(resolve=>release=()=>resolve({ok:true,json:async()=>report}));};
  mountPaymentEvidence(host,7,ITEM,()=>current);
  assert.equal(calls.length,0);
  input.value="not-uuid";await button.onclick();assert.equal(calls.length,0);
  input.value=DEAL;let pending=button.onclick();
  assert.equal(calls.length,1);assert.deepEqual(calls[0],{path:"/api/procurement/evidence/payment",body:{shop:7,deal_id:DEAL,item_id:ITEM}});
  release();await pending;assert.match(result.innerHTML,/Автозакупка отключена/);
  result.innerHTML="";
  pending=button.onclick();current=false;release();await pending;
  assert.equal(result.innerHTML,"");
  current=true;
  mountPaymentEvidence(host,7,ITEM,()=>current);
  input.value=DEAL;pending=button.onclick();
  input.value="";input.oninput();release();await pending;
  assert.equal(result.innerHTML,"");
  state.bootstrap.user.can_check_procurement_payment=false;
  mountPaymentEvidence(host,7,ITEM,()=>current);
  assert.equal(host.hidden,true);
  assert.equal(host.innerHTML,"");
});

test("direct link/UUID resolves once, no listing search, reject foreign host",async()=>{
  assert.equal(parseDealId(DEAL),DEAL);
  assert.equal(parseDealId("https://playerok.com/deal/"+DEAL),DEAL);
  assert.equal(parseDealId("https://playerok.com/deal/"+DEAL+"?foo=x"),DEAL);
  for(const wrong of ["https://evil.invalid/deal/"+DEAL,"https://playerok.com.evil.invalid/deal/"+DEAL,
    "https://evil@playerok.com/deal/"+DEAL,"http://playerok.com/deal/"+DEAL,"https://playerok.com/item/"+DEAL])assert.equal(parseDealId(wrong),null);
  const {host,input,button,result}=fixture();
  let calls=0;
  globalThis.fetch=async(url,options)=>{
    calls++;assert.equal(url,"/api/procurement/evidence/payment");
    assert.deepEqual(JSON.parse(options.body),{shop:7,deal_id:DEAL});
    return {ok:true,json:async()=>({...report,deal_status:"CONFIRMED",exact_own_out_paid:false})};
  };
  mountPaymentEvidence(host,7);
  assert.match(host.innerHTML,/Ссылка или ID сделки/);
  assert.equal(calls,0);
  input.value="https://playerok.com/deal/"+DEAL;
  await button.onclick();
  assert.equal(calls,1);
  assert.match(result.innerHTML,/Подтверждена/);
  assert.match(result.innerHTML,/Автозакупка отключена/);
});

test("transient primary failure and optional sales failure have distinct safe explanations", async()=>{
  const {host,input,button,result}=fixture();
  globalThis.fetch=async()=>({ok:false,status:502,json:async()=>({error:"paid_evidence_deal_unavailable",message:"SECRET"})});
  mountPaymentEvidence(host,7);
  input.value=DEAL;await button.onclick();
  assert.match(result.textContent,/Playerok не ответил на запрос сделки/);
  assert.doesNotMatch(result.textContent,/SECRET/);
  assert.match(paymentEvidenceMarkup({...report,item_sale_probe:"unavailable"}),/Список продаж временно недоступен/);
  assert.match(paymentEvidenceMarkup({...report,item_sale_probe:"forbidden"}),/Playerok ограничил доступ/);
  assert.match(paymentEvidenceMarkup({...report,item_sale_probe:"admission_timeout"}),/свободного слота/);
  assert.match(paymentEvidenceMarkup({...report,item_sale_probe:"read_timeout"}),/не завершилось/);
  assert.match(paymentEvidenceMarkup({...report,item_sale_probe:"invalid_response"}),/Формат списка продаж/);
});

test("transaction corroboration is optional, explicit and never a paid authorization",()=>{
  const detail={...report,transaction_detail_probe:"matched",transaction_detail_exact_join:true,
    transaction_detail_owner_match:true,transaction_detail_fee_present:true,transaction_detail_explicit_currency:false};
  const html=paymentEvidenceMarkup(detail);
  assert.match(html,/Дополнительная сверка транзакции/);
  assert.match(html,/Комиссия указана/);
  assert.match(html,/Валюта RUB указана явно/);
  assert.match(html,/Автозакупка отключена/);
  assert.match(paymentEvidenceMarkup({...detail,transaction_detail_probe:"unavailable"}),/Детали транзакции временно недоступны/);
});

test("exact listing owner evidence stays distinct from payment and raw data",()=>{
  const html=paymentEvidenceMarkup({...report,listing_owner_probe:"matched",listing_owner_exact_match:true});
  assert.match(html,/Явный ID продавца в сделке/);
  assert.match(html,/Владелец точной карточки совпадает/);
  assert.match(html,/Автозакупка отключена/);
  assert.doesNotMatch(html,/SECRET/);
  assert.match(paymentEvidenceMarkup({...report,listing_owner_probe:"missing_owner",listing_owner_exact_match:false}),/ID владельца в карточке не указан/);
  assert.doesNotMatch(paymentEvidenceMarkup({...report,listing_owner_probe:"not_checked",listing_owner_exact_match:false}),/Владелец точной карточки совпадает/);
});
