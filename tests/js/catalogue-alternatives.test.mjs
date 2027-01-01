import assert from "node:assert/strict";
import {test} from "node:test";
globalThis.document={getElementById:()=>null};
globalThis.window={Telegram:{WebApp:{initData:"signed"}},setTimeout,clearTimeout,localStorage:{getItem:()=>null}};
const {catalogueAlternatives,mountCatalogueAlternatives}=await import("../../bot/miniapp/static/js/screens/catalogue_alternatives.js?v=314");
const {state,applyBootstrap}=await import("../../bot/miniapp/static/js/core.js?v=266");
const id="01a042ce-7bf4-7880-83bc-d9688237c93c",ref="v1-"+"a".repeat(64),stamp=new Date().toISOString();
const row={id,status:"available",section:"vouchers",region:"us",price:"9.7700",name:"10 USD",brand:"Steam Wallet",loadedAt:stamp};
const offer={provider:"YuPay",source_id:id,link_ref:ref,game:"Steam",category_slug:"gift-cards",category:"Steam Wallet · Steam Wallet",title:"10 USD",
  region:"US",delivery:"gift_card_code",currency:"USD",price:"9.77",cache_fresh:true,cache_loaded_at:stamp,
  stock_known:true,available:true,platform:null,product_type:"gift_card",unit:"usd",quantity:"10",nominal:"10 USD",variant:null};
const alt={...offer,provider:"ReSellCodes",source_id:"some-other-exact-sku",link_ref:"v1-"+"b".repeat(64),currency:"RUB",price:"1050"};
const data={game:"Steam",vouchers:true,shop:"7",item_scope:"scope-proof",groups:[{identity_confirmed:true,offers:[offer,alt]}],standalone_offers:[],
  stats:{YuPay:{connected:true,sync_status:"ok"},ReSellCodes:{connected:true,sync_status:"ok",credential_verified:true}}};
const dashboard={connections:[{id:7,active:true,status:"active"}]};
const resolve=(changed=data, r=row, d=dashboard)=>catalogueAlternatives(r,changed,d,Date.parse(stamp)+1000);
test("same exact group only, cross-currency values shown without ranking",()=>{
  assert.deepEqual(resolve().offers,[offer,alt]);
  const one=resolve({...data,groups:[],standalone_offers:[offer]});
  assert.deepEqual(one.offers,[offer]);assert.match(one.reason,/Нет сравнимых/);
  const incompatible=resolve({...data,groups:[{identity_confirmed:false,offers:[offer,alt]}]});
  assert.equal(incompatible.offers.length,0);
  assert.equal(resolve(data,{...row,section:"topups"}).offers.length,0);
  assert.equal(resolve(data,row,{connections:[{id:8,active:true,status:"active"}]}).offers.length,0);
});
test("reject reference, stale, incompatible, ambiguous and non-connected alternatives",()=>{
  for(const fields of [{preview:true},{credential_unverified:true},{currency_assumed:true},{stock_known:false},
    {available:false},{cache_fresh:false},{cache_refresh_failed:true},{cache_loaded_at:"2020-01-01"},
    {expires_at:stamp},{region:"GB"},{delivery:"direct"},{quantity:"20"},{unit:"eur"},{variant:"fast"},
    {platform:"mobile"},{activation_country:"GB",country_compatibility:"allowed"},{price:"0"}]){
    assert.deepEqual(resolve({...data,groups:[{identity_confirmed:true,offers:[offer,{...alt,...fields}]}]}).offers,[offer],JSON.stringify(fields));
  }
  for(const fields of [{credential_verified:undefined},{credential_verified:false},{credential_verified:"true"},{connected:false},{sync_status:"error"},{available:true}]){
    assert.deepEqual(resolve({...data,stats:{...data.stats,ReSellCodes:{...data.stats.ReSellCodes,...fields}}}).offers,[offer]);
  }
  assert.deepEqual(resolve({...data,groups:[{identity_confirmed:true,offers:[offer,alt,{...alt,link_ref:"v1-"+"c".repeat(64)}]}]}).offers,[offer]);
});
test("explicit click calls only saved comparison GET; late account change invalidates",async()=>{
  class Node extends EventTarget{constructor(){super();this.isConnected=true;this.value="";this.dataset={};this.innerHTML="";this.textContent="";}}
  const host=new Node(),selector=new Node(),button=new Node(),result=new Node();
  selector.value="Steam";host.dataset.catalogueAlternatives=id;
  host.querySelector=key=>({"[data-alternative-game]":selector,"[data-alternative-load]":button,"[data-alternative-result]":result})[key];
  applyBootstrap({dashboard});
  let release,calls=[];
  globalThis.fetch=(path,opts)=>{calls.push([path,opts.method]);return new Promise(resolve=>release=resolve);};
  mountCatalogueAlternatives(host,()=>row);assert.equal(calls.length,0);
  button.dispatchEvent(new Event("click"));
  assert.deepEqual(calls,[["/api/plugins/comparison?game=Steam","GET"]]);
  release({ok:true,json:async()=>data});await new Promise(r=>setImmediate(r));
  assert.match(result.innerHTML,/9\.77 USD/);assert.match(result.innerHTML,/1050 RUB/);
  assert.match(result.innerHTML,/Не рейтинг итоговой стоимости/);
  selector.dispatchEvent(new Event("change"));result.innerHTML="";
  button.dispatchEvent(new Event("click"));
  applyBootstrap({dashboard:{connections:[{id:8,active:true,status:"active"}]}});
  release({ok:true,json:async()=>data});await new Promise(r=>setImmediate(r));
  assert.equal(result.innerHTML,"");
});
