import assert from "node:assert/strict";
import {test} from "node:test";
const children=new Map(), store=new Map();
const node=id=>{
  if (!children.has(id)) children.set(id,{isConnected:true,dataset:{},querySelector:node,
    querySelectorAll:sel=>sel==="button"?[node("result")]:[], focus(){},scrollIntoView(){},closest:()=>node("comparison-details")});
  return children.get(id);
};
globalThis.document={getElementById:node};
globalThis.window={Telegram:{WebApp:{initData:"signed"}},setTimeout,clearTimeout,
  localStorage:{getItem:k=>store.get(k),setItem:(k,v)=>store.set(k,v)}};
const {cataloguePreviewOffer,openCataloguePreview}=await import("../../bot/miniapp/static/js/screens/catalogue_listing_preview.js?v=314");
const {renderItemPanel}=await import("../../bot/miniapp/static/js/screens/supplier_item.js?v=314");
const {state}=await import("../../bot/miniapp/static/js/core.js?v=266");
const {setRate,supplierCost}=await import("../../bot/miniapp/static/js/screens/supplier_cost.js?v=266");
const id="01a042ce-7bf4-7880-83bc-d9688237c93c",ref="v1-"+"a".repeat(64);
const stamp=new Date().toISOString();
const row={id,status:"available",section:"vouchers",region:"us",price:"9.7700",name:"10 USD",brand:"Steam Wallet",loadedAt:stamp};
const offer={provider:"YuPay",source_id:id,link_ref:ref,game:"Steam",category_slug:"gift-cards",category:"Steam Wallet · Steam Wallet",title:"10 USD",
  region:"US",delivery:"gift_card_code",currency:"USD",price:"9.77",cache_fresh:true,cache_loaded_at:stamp,
  stock_known:true,available:true,platform:null,product_type:"gift_card",unit:"usd",quantity:"10",nominal:"10 USD",variant:null};
const data={game:"Steam",vouchers:true,shop:"7",item_scope:"scope-proof",groups:[],standalone_offers:[offer],
  stats:{YuPay:{connected:true,sync_status:"ok"}}};
const dashboard={connections:[{id:7,active:true,status:"active"}]};

test("exact current voucher UUID only; reject mismatch, unsupported product, stale and foreign shop",()=>{
  assert.deepEqual(cataloguePreviewOffer(row,data,dashboard),{ref,game:"Steam"});
  for(const change of [{source_id:"01a042ce-7bf4-7880-83bc-d9688237c93d"},{region:"GB"},
    {price:"9.78"},{cache_fresh:false},{available:false},{credential_unverified:true},{title:"20 USD"},{preview:true}]) {
    assert.equal(cataloguePreviewOffer(row,{...data,standalone_offers:[{...offer,...change}]},dashboard).ref,undefined);
  }
  assert.equal(cataloguePreviewOffer(row,{...data,standalone_offers:[offer,offer]},dashboard).ref,undefined);
  assert.equal(cataloguePreviewOffer({...row,section:"topups"},data,dashboard).ref,undefined);
  assert.equal(cataloguePreviewOffer({...row,region:null},data,dashboard).ref,undefined);
  assert.equal(cataloguePreviewOffer(row,data,{connections:[{id:8,active:true,status:"active"}]}).ref,undefined);
});
test("catalogue action opens existing shop search and one explicit preview-only confirmation",async()=>{
  const card={scope:data.item_scope,item_id:"seller-listing",title:"Steam 10 USD US",price:1300,commission:10,withdrawal:4,
    status:"APPROVED",observed:stamp,version:"item-version",routes:[],can_submit:false,compatibility_status:"unverified",compatibility_reason:"Только предварительная оценка"};
  const calls=[];
  globalThis.fetch=async (url,options)=>{
    const body=JSON.parse(options.body||"{}");calls.push({url,body});
    if(url.startsWith("/api/items/cached-search?"))return {ok:true,json:async()=>({connection_id:7,items:[{id:card.item_id,name:card.title}]})};
    assert.equal(url,"/api/plugins/comparison/item");
    return {ok:true,json:async()=>({...card,routes:body.routes||[]})};
  };
  setRate("USD",100);
  state.bootstrap={dashboard};state.providerComparisonData=data;
  const draw=()=>{
    const current=state.providerComparisonData, calculated=supplierCost(current.standalone_offers[0],0,0);
    renderItemPanel(current,[{standalone:true,confirmed:true,offers:[calculated]}],draw,async()=>{state.providerComparisonData={...data};draw();},Date.now());
  };
  draw();
  assert.match(openCataloguePreview(row),/Выберите свою карточку/);
  assert.equal(calls.length,0);
  assert.equal(node("details").open,true);
  node("input").value="Steam";node("result").dataset.item="0";
  await node("[data-search]").onclick();await node("result").onclick();
  assert.match(calls[0].url,/connection_id=7/);
  assert.deepEqual(calls[1].body,{scope:"scope-proof",game:"Steam",item_id:"seller-listing"});
  assert.match(node("[data-estimate]").innerHTML,/data-preview-confirm/);
  assert.match(node("[data-estimate]").innerHTML,/только расчёт/);
  await node("[data-preview-confirm]").onclick();
  assert.deepEqual(calls[2].body,{scope:"scope-proof",game:"Steam",item_id:"seller-listing",version:"item-version",routes:[ref]});
  assert.match(node("[data-estimate]").innerHTML,/Автозакупка и выдача отключены/);
  assert.equal(calls.length,3);
});
