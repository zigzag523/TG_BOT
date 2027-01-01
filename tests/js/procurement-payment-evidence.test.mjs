import assert from "node:assert/strict";
import {test} from "node:test";

globalThis.window={Telegram:{WebApp:{initData:"fixture-signed"}},setTimeout,clearTimeout};
globalThis.document={getElementById:()=>null};
const {state}=await import("../../bot/miniapp/static/js/core.js?v=266");
const {mountPaymentEvidence,paymentEvidenceMarkup}=await import("../../bot/miniapp/static/js/screens/procurement_payment_evidence.js?v=314");
const ITEM="00000000-0000-4000-8000-000000000001";
const DEAL="00000000-0000-4000-8000-000000000002";
const report={can_submit:false,exact_own_out_paid:true,has_explicit_paid_at:false,has_explicit_currency:false,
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
  assert.match(html,/только первая строка/);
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
