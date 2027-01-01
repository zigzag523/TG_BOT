import assert from "node:assert/strict";
import {test} from "node:test";
globalThis.document={getElementById:()=>null};
globalThis.window={Telegram:{WebApp:{initData:"signed"}},localStorage:{getItem:()=>null},setTimeout,clearTimeout};
const {exactQuoteSelection,quoteRequest,exactQuoteMarkup,mountExactQuote,exactQuoteControls}=
  await import("../../bot/miniapp/static/js/screens/catalogue_exact_quote.js?v=302");
const {state,applyBootstrap}=await import("../../bot/miniapp/static/js/core.js?v=266");
const {catalogueRows}=await import("../../bot/miniapp/static/js/screens/product_catalogue.js?v=302");
const now=Date.now(), stamp=new Date(now).toISOString(), id="01a042ce-7bf4-7880-83bc-d9688237c93c";
const sku={sku_id:id,sku_code:id,name:"50 Robux",kind:"fixed",currency:"USD",price_usd:"0.81",
  in_stock:true,available:true,stock:2,required_fields:[]};
const snapshot={catalog_schema_version:2,priority_game:"catalogue",brands:[
  {name:"Roblox",slug:"roblox",region:"us",section:"vouchers",category_slug:"gift-cards",loaded_at:stamp,
    products:[{category_slug:"gift-cards",fulfillment_type:"gift_card_code",skus:[sku]}]}]};
const row=catalogueRows(snapshot,now)[0];
const dashboard={can_manage_connections:true,active_connection_status:"active",connections:[{id:7,active:true,status:"active"}]};
const body=exactQuoteSelection(row,dashboard,now).body;
const payload={...body,status:"preview",preview_id:"a".repeat(32),sku_name:row.name,region:"us",provider_price_usd:"0.80",
  currency:"RUB",base_minor:8000,fee_minor:100,markup_minor:200,total_minor:8300,expires_at:Math.floor(now/1000)+120,
  balance_status:"ready",available_minor:8000,shortfall_minor:300,can_submit:false};

test("eligible exact normalized voucher and verified owner only; no upfront request",()=>{
  assert.equal(row.exactVoucher,true);
  assert.match(exactQuoteControls(row,dashboard),/Получить точную цену/);
  for (const changed of [{exactVoucher:false},{section:"topups"},{status:"out"},{loadedAt:"2000-01-01"},{region:null}])
    assert.equal(exactQuoteSelection({...row,...changed},dashboard,now).body,undefined);
  assert.equal(exactQuoteSelection(row,{...dashboard,can_manage_connections:false}).body,undefined);
  const raw=structuredClone(snapshot);raw.brands[0].products[0].skus[0].required_fields=["player_id"];
  assert.equal(catalogueRows(raw,now)[0].exactVoucher,false);
  const keys=new Map();
  let generated=0;const key=()=>String(++generated).padStart(32,"0");
  const selection=exactQuoteSelection(row,dashboard,now);
  const first=quoteRequest(selection,keys,key).body;
  assert.deepEqual(quoteRequest(selection,keys,key).body,first);
  const changed=exactQuoteSelection({...row,loadedAt:new Date(now-1000).toISOString()},dashboard,now);
  assert.notEqual(quoteRequest(changed,keys,key).body.request_key,first.request_key);
  const newer=exactQuoteSelection({...row,snapshotGeneration:"changed server snapshot"},dashboard,now);
  assert.notEqual(quoteRequest(newer,keys,key).body.request_key,first.request_key);
  assert.equal(generated,3);
});

test("only exact confirmed echo, valid costs and expiry show price; unknown balance is not zero",()=>{
  const good=exactQuoteMarkup(payload,body,row,now);
  assert.match(good.html,/Подтверждённая цена/);assert.match(good.html,/0\.80 USD/);
  assert.match(good.html,/83,00 ₽/);assert.match(good.html,/3,00 ₽/);
  assert.match(good.html,/Ничего не резервируется/);
  for(const changes of [{can_submit:true},{shop:"8"},{sku_id:"incorrect"},{section:"topups"},{observed_at:"old"},{region:"GB"},
    {sku_name:"other"},{currency:"USD"},{total_minor:8800},{fee_minor:-1},{expires_at:Math.floor(now/1000)-1},{preview_id:"x"},
    {provider_price_usd:"not known"}]){
    const invalid=exactQuoteMarkup({...payload,...changes},body,row,now);
    assert.equal(invalid.expiry,null);assert.doesNotMatch(invalid.html,/Подтверждённая цена/);
  }
  for(const status of ["unfunded","not_configured","unknown"]){
    const view=exactQuoteMarkup({...payload,balance_status:status,available_minor:null,shortfall_minor:null},body,row,now);
    assert.doesNotMatch(view.html,/Доступно на счёте|Не хватает/);
  }
  assert.match(exactQuoteMarkup({...payload,shortfall_minor:0},body,row,now).html,/Баланс TG_BOT не подтверждён/);
  assert.match(exactQuoteMarkup({status:"unavailable",reason:"snapshot_changed",can_submit:false},body,row,now).html,/Каталог изменился/);
});

test("signed POST only after click; 502 clears old quote and retries same key, changed shop or snapshot discards",async()=>{
  class Node extends EventTarget{
    constructor(){super();this.isConnected=true;this.dataset={};this._html="";this.disabled=false;}
    set innerHTML(v){this._html=v;}
    get innerHTML(){return this._html;}
    set textContent(v){this._html=v;}
    get textContent(){return this._html;}
  }
  const host=new Node(),button=new Node(),result=new Node(),details=new Node();
  details.open=true;host.closest=()=>details;
  host.dataset.catalogueQuote=id;
  host.querySelector=k=>({"[data-quote-load]":button,"[data-quote-result]":result})[k];
  applyBootstrap({dashboard});
  let selected=row, release;
  const calls=[],keys=new Map();
  globalThis.fetch=(path,options)=>{calls.push({path,method:options.method,auth:options.headers.Authorization,body:JSON.parse(options.body)});
    return new Promise(resolve=>release=resolve);};
  const flush=()=>new Promise(r=>setImmediate(r));
  const respond=async (json,status=200)=>{release({ok:status===200,status,json:async()=>json});await flush();};
  mountExactQuote(host,()=>selected,keys);
  assert.equal(calls.length,0);
  button.dispatchEvent(new Event("click"));
  assert.equal(calls[0].path,"/api/procurement/yupay/preview");
  assert.equal(calls[0].auth,"tma signed");assert.equal(calls[0].method,"POST");
  assert.deepEqual(Object.keys(calls[0].body).sort(),["observed_at","request_key","section","shop","sku_id"]);
  await respond(payload);
  assert.match(result.innerHTML,/83,00 ₽/);
  button.dispatchEvent(new Event("click"));assert.doesNotMatch(result.innerHTML,/83,00 ₽/);
  await respond({error:"upstream_unavailable",message:"server error"},502);
  assert.match(result.textContent,/Повторите запрос/);assert.doesNotMatch(result.innerHTML,/83,00 ₽/);
  assert.equal(button.disabled,false);
  button.dispatchEvent(new Event("click"));
  assert.equal(calls[2].body.request_key,calls[0].body.request_key);
  selected={...row,loadedAt:new Date(now-1000).toISOString()};
  await respond(payload);assert.doesNotMatch(result.innerHTML,/83,00 ₽/);
  button.dispatchEvent(new Event("click"));
  assert.notEqual(calls[3].body.request_key,calls[0].body.request_key);
  applyBootstrap({dashboard:{...dashboard,connections:[{id:8,active:true,status:"active"}]}});
  await respond({...payload,observed_at:selected.loadedAt});
  assert.doesNotMatch(result.innerHTML,/83,00 ₽/);
  details.open=false;details.dispatchEvent(new Event("toggle"));
});

test("sufficient quoted balance shows explicit prepare consent, never sends purchase",async()=>{
  class Node extends EventTarget {
    constructor(){super();this.isConnected=true;this.dataset={};this._html="";this.disabled=false;this.checked=false;}
    set innerHTML(v){this._html=v;}
    get innerHTML(){return this._html;}
    set textContent(v){this._html=v;}
    get textContent(){return this._html;}
    insertAdjacentHTML(_,v){this._html+=v;}
  }
  const host=new Node(),quote=new Node(),result=new Node(),details=new Node(),check=new Node(),prepare=new Node(),output=new Node();
  host.dataset.catalogueQuote=id;details.open=true;host.closest=()=>details;
  host.querySelector=k=>({"[data-quote-load]":quote,"[data-quote-result]":result})[k];
  result.querySelector=k=>({"[data-prepare-check]":check,"[data-prepare-order]":prepare,"[data-prepare-status]":output})[k];
  prepare.disabled=true;applyBootstrap({dashboard});
  const calls=[];let release;
  globalThis.fetch=(path,options)=>{calls.push({path,body:JSON.parse(options.body)});return new Promise(resolve=>release=resolve);};
  const flush=()=>new Promise(r=>setImmediate(r));
  mountExactQuote(host,()=>row,new Map());
  quote.dispatchEvent(new Event("click"));
  release({ok:true,status:200,json:async()=>({...payload,available_minor:9000,shortfall_minor:0})});
  await flush();
  assert.match(result.innerHTML,/Подготовить заказ YuPay/);
  assert.equal(calls.length,1);
  await prepare.onclick();assert.equal(calls.length,1);
  check.checked=true;check.onchange();
  const promise=prepare.onclick();
  assert.equal(calls[1].path,"/api/procurement/yupay/orders/prepare");
  assert.equal(calls[1].body.expected_total_minor,payload.total_minor);
  assert.equal(calls[1].body.confirm,true);
  release({ok:true,status:200,json:async()=>({order_id:"1".repeat(32),fingerprint:"2".repeat(64),total_minor:payload.total_minor})});
  await promise;
  assert.match(output.textContent,/Заказ сохранён/);
  assert.equal(calls.length,2);
  details.open=false;details.dispatchEvent(new Event("toggle"));
});
