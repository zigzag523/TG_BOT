import assert from "node:assert/strict";
import {test} from "node:test";
globalThis.window={Telegram:{WebApp:{initData:"fixture-signed"}},setTimeout,clearTimeout};
globalThis.document={getElementById:()=>null};
const {validPaidOrder,paidOrderMarkup}=await import("../../bot/miniapp/static/js/procurement-paid-orders.js?v=324");
const row={order_id:"fixture-order",shop:7,item_id:"card",deal_id:"<script>",game:"<img src=x>",amount:"50",unit:"Robux",region:"US",
  provider:"yupay_reseller",claimed_at:1,currency:"RUB",cap_minor:8000,captured_minor:7700,held_minor:0,
  financial_status:"SUCCESS",buyer_reversed:false,loss_minor:0,provider_status:"delivered",delivery_status:"sent",can_submit:false,can_reveal:false};
test("paid order history shows actual capture and exact separate delivery status",()=>{
  assert.equal(validPaidOrder(row),true);
  const html=paidOrderMarkup(row);
  assert.match(html,/Закупка оплачена/);
  assert.match(html,/Сообщение принято API/);
  assert.match(html,/&lt;script&gt;/);
  assert.match(html,/&lt;img src=x&gt;/);
  assert.doesNotMatch(html,/<button|data-order-action|<script>/);
  assert.match(paidOrderMarkup({...row,delivery_status:"unknown"}),/не повторять/);
  assert.match(paidOrderMarkup({...row,buyer_reversed:true,loss_minor:7700}),/Сделка отменена/);
  for(const changed of [{can_submit:true},{can_reveal:true},{currency:"USD"},{captured_minor:8001},{delivery_status:"fake"}])
    assert.equal(validPaidOrder({...row,...changed}),false);
});
test("owner summary never needs buyer deal id",()=>{
  const owner={...row,deal_id:null,seller_telegram_id:123};
  assert.equal(validPaidOrder(owner,true),true);
  assert.equal(validPaidOrder(owner,false),false);
  assert.doesNotMatch(paidOrderMarkup(owner,true),/Сделка Playerok/);
  assert.match(paidOrderMarkup(owner,true),/Продавец: 123/);
  assert.equal(validPaidOrder({...owner,deal_id:"foreign"},true),false);
});
