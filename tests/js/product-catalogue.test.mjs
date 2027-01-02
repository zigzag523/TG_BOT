import assert from "node:assert/strict";
import { test } from "node:test";

globalThis.window = {Telegram:{WebApp:{initData:"signed"}},localStorage:{getItem(){return null;}}};
globalThis.document = {getElementById(){return null;}};
const {catalogueRows} = await import("../../bot/miniapp/static/js/screens/product_catalogue.js?v=327");
const now=Date.parse("2027-01-01T00:10:00Z");
const brand=(name, extra={}, skus=[])=>({name,section:"topups",region:null,loaded_at:"2027-01-01T00:09:30Z",products:[{skus}],...extra});
const sku=(id,stock,in_stock=true)=>({sku_id:id,name:"Exact SKU",price_usd:"1.25",stock,in_stock});
const data={catalog_schema_version:2,priority_game:"catalogue",brands:[
  brand("Unknown game",{},[sku("a",null),sku("b",0),sku("c",3,false)]),
  brand("Failed", {last_refresh_failed:true},[sku("d",2)]),
  brand("Expired", {loaded_at:"2027-01-01T00:00:00Z"},[sku("e",2)]),
]};
test("all unclassified exact SKUs remain separate, availability is conservative",()=>{
  const rows=catalogueRows(data,now);
  assert.equal(rows.length,5);
  assert.deepEqual(Object.fromEntries(rows.map(row=>[row.id,row.status])),{a:"available",b:"out",c:"out",d:"unknown",e:"unknown"});
  assert.equal(rows.find(x=>x.id==="a").price,"1.25");
  assert.equal(rows.find(x=>x.id==="a").region,null);
});
test("an errored snapshot cannot assert availability; non-V2 data not promoted",()=>{
  assert(catalogueRows({...data,stale:true},now).every(row=>row.status==="unknown"));
  assert.deepEqual(catalogueRows({...data,priority_game:"Roblox"},now),[]);
});

test("mounted product view uses authenticated GET and only shows confirmed availability by default", async()=>{
  const {mountProductCatalogue} = await import("../../bot/miniapp/static/js/screens/product_catalogue.js?v=327");
  class Node extends EventTarget {
    constructor(){super();this.isConnected=true;this.value="";this.innerHTML="";this.textContent="";}
    querySelector(){return null;}
  }
  const nodes = Object.fromEntries(["search","status","load","result"].map(k=>[k,new Node()]));
  nodes.status.value="available";
  const host = new Node();
  host.querySelector = selector => nodes[selector.match(/catalogue-(\w+)/)?.[1]] || null;
  window.setTimeout=setTimeout; window.clearTimeout=clearTimeout;
  const fresh = new Date().toISOString();
  const response={...data,brands:[brand("Real connected brand",{loaded_at:fresh},[
    {...sku("good",3),name:"Available product"}, {...sku("bad",0),name:"Out of stock product"}
  ]),brand("Steam Wallet",{loaded_at:fresh,section:"vouchers",region:"us"},[
    {...sku("01a042ce-7bf4-7880-83bc-d9688237c93c",3),name:"10 USD"}
  ])],done:2,total:2};
  const calls=[];
  globalThis.fetch=async (path,opts)=>{calls.push([path,opts.method,opts.headers.Authorization]);return {ok:true,json:async()=>response};};
  mountProductCatalogue(host,true,()=>{});
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(calls,[["/api/plugins/yupay/catalog?game=catalogue","GET","tma signed"]]);
  assert.match(nodes.result.innerHTML,/Available product/);
  assert.match(nodes.result.innerHTML,/data-catalogue-draft="good"/);
  assert.match(nodes.result.innerHTML,/data-catalogue-estimate="good"/);
  assert.match(nodes.result.innerHTML,/data-catalogue-preview="01a042ce-7bf4-7880-83bc-d9688237c93c"/);
  assert.doesNotMatch(nodes.result.innerHTML,/data-catalogue-preview="good"/);
  assert.doesNotMatch(nodes.result.innerHTML,/Out of stock product/);
  nodes.status.value="out"; nodes.status.dispatchEvent(new Event("change"));
  assert.match(nodes.result.innerHTML,/Out of stock product/);
  assert.doesNotMatch(nodes.result.innerHTML,/data-catalogue-draft="bad"/);
  assert.doesNotMatch(nodes.result.innerHTML,/data-catalogue-estimate="bad"/);
  // Replacing the view prevents late asynchronous redraw.
  host.isConnected=false;
  // Clear the expiry timer via an explicit refresh; late response is then ignored.
  nodes.load.dispatchEvent(new Event("click"));
  await new Promise(resolve=>setImmediate(resolve));
});

test("late response does not replace current catalogue state and incomplete/stale prices are explicit", async()=>{
  const {mountProductCatalogue} = await import("../../bot/miniapp/static/js/screens/product_catalogue.js?v=327");
  class Node extends EventTarget {
    constructor(){super();this.isConnected=true;this.value="";this.innerHTML="";this.textContent="";}
    querySelector(){return null;}
  }
  const nodes = Object.fromEntries(["search","status","load","result"].map(k=>[k,new Node()]));
  nodes.status.value="all";
  const host = new Node();
  host.querySelector=selector=>nodes[selector.match(/catalogue-(\w+)/)?.[1]] || null;
  window.setTimeout=setTimeout;window.clearTimeout=clearTimeout;
  const pending=[];
  globalThis.fetch=()=>new Promise(resolve=>pending.push(resolve));
  const fresh=new Date().toISOString();
  const payload=name=>({...data,partial:false,limit_hit:true,brands:[brand("Dynamic brand",{loaded_at:fresh,last_refresh_failed:true},[
    {...sku("x",3),name}, {...sku("y",3),name:"Missing price",price_usd:null}
  ])]});
  const respond=(i,name)=>pending[i]({ok:true,json:async()=>payload(name)});
  const flush=()=>new Promise(resolve=>setImmediate(resolve));
  mountProductCatalogue(host,true,()=>{});
  nodes.load.dispatchEvent(new Event("click"));
  assert.equal(pending.length,2);
  respond(1,"Current product"); await flush();
  assert.match(nodes.result.innerHTML,/Current product/);
  assert.match(nodes.result.innerHTML,/Данные неполные/);
  assert.match(nodes.result.innerHTML,/Справочно: 1\.25 USD/);
  assert.match(nodes.result.innerHTML,/Цена неизвестна/);
  respond(0,"Old product"); await flush();
  nodes.search.dispatchEvent(new Event("input"));
  assert.match(nodes.result.innerHTML,/Current product/);
  assert.doesNotMatch(nodes.result.innerHTML,/Old product/);
});


test("product search and connected catalogue precede optional supplier panels",async()=>{
  const {mountProductCatalogue}=await import("../../bot/miniapp/static/js/screens/product_catalogue.js?v=327");
  const host={innerHTML:"",querySelector:()=>null};
  for(const connected of [false,true]){
    // A detached host is sufficient to verify both actual rendered template orders, no supplier I/O.
    if(connected){
      const stub={value:"",addEventListener(){},querySelectorAll(){return [];}};
      host.querySelector=selector=>selector.match(/data-catalogue-(search|status|load|result)/)?stub:null;
      globalThis.fetch=async()=>({ok:true,json:async()=>({brands:[],catalog_schema_version:2,priority_game:"catalogue"})});
    }
    mountProductCatalogue(host,connected,()=>{});
    const peer=host.innerHTML.indexOf("data-connected-products");
    assert(peer>=0);
    for(const provider of ["foxreload-products","topix-games","resellcodes-giftcards","bulkepin-giftcards","gtd-giftcards","g2bulk-account"])
      assert(host.innerHTML.indexOf("data-"+provider)>peer);
    if(connected)assert(host.innerHTML.indexOf("data-catalogue-search")<peer);
  }
  await new Promise(resolve=>setImmediate(resolve));
});
