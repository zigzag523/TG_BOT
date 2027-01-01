import assert from "node:assert/strict";
import {test} from "node:test";
globalThis.window={Telegram:{WebApp:{initData:"signed"}},localStorage:{getItem:()=>null}};
globalThis.document={getElementById:()=>null};
const {orderAction,orderMarkup,validOrder}=await import("../../bot/miniapp/static/js/procurement-orders.js?v=314");
const {prepareQuoteBody}=await import("../../bot/miniapp/static/js/screens/catalogue_exact_quote.js?v=314");
const o={order_id:"a".repeat(32),fingerprint:"b".repeat(64),sku_name:"<img src=x>",sku_id:"sku-exact",provider_price_usd:"0.80",region:"US",currency:"RUB",
 total_minor:8000,actual_minor:null,expires_at:Math.floor(Date.now()/1000)+120,status:"READY",
 can_submit:true,can_review:false,can_reconcile:false,can_reveal:false,live_enabled:true};
test("only approved exact action; no disabled checkout or forged status; escaped title",()=>{
 assert.equal(validOrder(o),true);
 assert.deepEqual(orderAction(o,"submit",true),{order_id:o.order_id,fingerprint:o.fingerprint,confirm:true});
 assert.equal(orderAction(o,"submit",false),null);
 assert.equal(orderAction({...o,live_enabled:false},"submit",true),null);
 assert.equal(orderAction({...o,status:"UNKNOWN"},"submit",true),null);
 assert.match(orderMarkup(o),/&lt;img src=x&gt;/);
 assert.doesNotMatch(orderMarkup({...o,live_enabled:false}),/data-order-action="submit"/);
 const pending={...o,status:"AWAITING_REVIEW",can_submit:false,can_review:true};
 assert.equal(orderAction(pending,"review",true),null);
 assert.equal(orderAction(pending,"review",true,{provider:"doc-A",distribution:"doc-B"}).distribution_authority_ref,"doc-B");
 assert.doesNotMatch(orderMarkup(pending,false),/data-order-action="review"/);
 assert.match(orderMarkup(pending,true),/data-order-action="review"/);
});
test("only correct sufficient exact quote can create intent, not submit",()=>{
 const now=Date.now(),stamp=new Date(now-1000).toISOString();
 const body={shop:"1",sku_id:"01a042ce-7bf4-7880-83bc-d9688237c93b",section:"vouchers",observed_at:stamp,request_key:"c".repeat(32)};
 const row={name:"50 Robux",region:"us",loadedAt:stamp};
 const quote={...body,status:"preview",preview_id:"d".repeat(32),sku_name:row.name,region:row.region,provider_price_usd:"0.80",currency:"RUB",base_minor:8000,fee_minor:0,markup_minor:0,total_minor:8000,
 expires_at:Math.floor(now/1000)+120,balance_status:"ready",available_minor:9000,shortfall_minor:0,can_submit:false};
 assert.deepEqual(prepareQuoteBody(quote,body,row,now),{...body,preview_id:quote.preview_id,expected_total_minor:8000,confirm:true});
 for(const change of [{available_minor:7000},{shortfall_minor:1},{total_minor:1},{can_submit:true},{expires_at:Math.floor(now/1000)-1}])assert.equal(prepareQuoteBody({...quote,...change},body,row,now),null);
});

test("normal order list requires route capability, loads only when opened, clears on close",async()=>{
 const {mountProcurementOrders}=await import("../../bot/miniapp/static/js/procurement-orders.js?v=314");
 const {state}=await import("../../bot/miniapp/static/js/core.js?v=266");
 const button={},list={textContent:"",innerHTML:"",querySelectorAll:()=>[]};
 const box={isConnected:true,open:false,hidden:true,querySelector:k=>k==="[data-order-refresh]"?button:list};
 document.getElementById=id=>id==="yupay-seller-orders"?box:null;
 window.setTimeout=setTimeout;window.clearTimeout=clearTimeout;
 let calls=0;
 globalThis.fetch=async (url,opts)=>{
   calls++;assert.equal(url,"/api/procurement/yupay/orders");assert.equal(opts.method,"GET");
   return {ok:true,json:async()=>({orders:[],has_more:false,next_cursor:null})};
 };
 state.bootstrap={user:{can_read_procurement_orders:false},dashboard:{can_manage_connections:true}};
 mountProcurementOrders();assert.equal(box.hidden,true);assert.equal(calls,0);
 state.bootstrap.user.can_read_procurement_orders=true;
 mountProcurementOrders();assert.equal(box.hidden,false);assert.equal(calls,0);
 box.open=true;box.ontoggle();await new Promise(resolve=>setTimeout(resolve,0));assert.equal(calls,1);
 assert.match(list.innerHTML,/Нет сохранённых заказов/);
 box.open=false;box.ontoggle();assert.match(list.textContent,/Откройте список/);
});
