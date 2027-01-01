import assert from "node:assert/strict";
import {test} from "node:test";
globalThis.window={Telegram:{WebApp:{initData:"signed"}},setTimeout,clearTimeout,localStorage:{getItem(){return null;}}};
globalThis.document={getElementById(){return null;}};
const {catalogueEstimateBody,catalogueEstimateMarkup,mountCatalogueEstimate}=await import("../../bot/miniapp/static/js/screens/catalogue_estimate.js?v=278");
const {state}=await import("../../bot/miniapp/static/js/core.js?v=266");
const row={id:"01a042ce-7bf4-7880-83bc-d9688237c93c",section:"vouchers",status:"available",loadedAt:new Date().toISOString(),price:"1.20",name:"10 USD",brand:"Steam Wallet",region:"us"};
const dashboard={connections:[{id:7,active:true,status:"active"}]};
const values={usd_rub:"95",supplier_fee_rub:"0",supplier_fee_percent:"0",funding_fee_rub:"0",funding_in_fx:"yes",
  markup_rub:"0",markup_percent:"0",commission_percent:"10",withdrawal_percent:"4"};
const estimate=body=>({shop:body.shop,sku_id:body.sku_id,section:body.section,observed_at:body.observed_at,currency:"RUB",
  estimate_only:true,can_submit:false,status:"estimate",base_minor:11400,fee_minor:0,markup_minor:0,total_minor:11400,
  planned_sale_minor:15000,commission_minor:1500,withdrawal_minor:540,net_minor:12960,profit_minor:1560});

test("planned amount requires explicit inputs and exact shop; SKU price not sent by client",()=>{
  const {body}=catalogueEstimateBody(row,dashboard,"150,00",values);
  assert.equal(body.shop,"7");
  assert.equal(body.planned_sale_rub,"150.00");
  assert.equal(body.funding_in_fx,true);
  assert.deepEqual([body.sku_id,body.section,body.observed_at],[row.id,row.section,row.loadedAt]);
  assert.equal("price" in body,false);
  assert.equal("price_usd" in body,false);
  assert.equal(catalogueEstimateBody(row,dashboard,"150",{...values,supplier_fee_rub:""}).body,undefined);
  assert.equal(catalogueEstimateBody(row,dashboard,"150",{...values,funding_fee_rub:"5"}).body,undefined);
  assert.equal(catalogueEstimateBody(row,dashboard,"150",{...values,funding_in_fx:""}).body,undefined);
  assert.equal(catalogueEstimateBody(row,{connections:[]},"150",values).body,undefined);
});
test("only exact server hypothetical result renders; unknown/stale/malformed never shows figures",()=>{
  const {body}=catalogueEstimateBody(row,dashboard,"150",values);
  const ok=estimate(body);
  assert.match(catalogueEstimateMarkup(ok,body),/Предварительная оценка/);
  assert.match(catalogueEstimateMarkup(ok,body),/15,60 ₽/);
  assert.match(catalogueEstimateMarkup({...ok,profit_minor:-10},body),/−0,10 ₽/);
  for(const bad of [{...ok,can_submit:true},{...ok,estimate_only:false},{...ok,profit_minor:NaN},{...ok,sku_id:"other"},{...ok,shop:"8"},
    {...ok,status:"unknown",reason_message:"Товар недоступен"}]) assert.doesNotMatch(catalogueEstimateMarkup(bad,body),/15,60 ₽/);
});
test("mounted estimate reuses draft sale price and ignores late response after input change",async()=>{
  class Node extends EventTarget{constructor(){super();this.isConnected=true;this.value="";this.innerHTML="";this.textContent="";}}
  const host=new Node(), price=new Node(), nodes=Object.fromEntries([...Object.keys(values),"run","result"].map(k=>[k,new Node()]));
  host.querySelector=selector=>nodes[selector.match(/data-estimate-([\w_]+)/)?.[1]];
  price.value="150";state.bootstrap={dashboard};let source=row;mountCatalogueEstimate(host,row,()=>source,price);
  for(const [k,v] of Object.entries(values))nodes[k].value=v;
  let calls=[],pending=[];
  globalThis.fetch=(url,opts)=>new Promise(resolve=>{calls.push({url,opts});pending.push(resolve);});
  const flush=()=>new Promise(resolve=>setImmediate(resolve));
  nodes.run.dispatchEvent(new Event("click"));
  assert.equal(calls[0].url,"/api/plugins/yupay/catalog/estimate");
  assert.equal(calls[0].opts.method,"POST");
  const body=JSON.parse(calls[0].opts.body);
  assert.equal(body.planned_sale_rub,"150");
  price.value="160";price.dispatchEvent(new Event("input"));
  pending[0]({ok:true,json:async()=>estimate(body)});await flush();
  assert.doesNotMatch(nodes.result.innerHTML,/Предварительная оценка/);
  price.value="150";price.dispatchEvent(new Event("input"));
  nodes.run.dispatchEvent(new Event("click"));
  pending[1]({ok:true,json:async()=>estimate(JSON.parse(calls[1].opts.body))});await flush();
  assert.match(nodes.result.innerHTML,/15,60 ₽/);
  nodes.run.dispatchEvent(new Event("click"));
  source={...row,status:"unknown"};
  pending[2]({ok:true,json:async()=>estimate(JSON.parse(calls[2].opts.body))});await flush();
  assert.match(nodes.result.textContent,/Обновите подтверждённый товар/);
});
