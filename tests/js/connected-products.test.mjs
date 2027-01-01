import assert from "node:assert/strict";
import {test} from "node:test";
globalThis.document={getElementById:()=>null};globalThis.window={Telegram:{WebApp:{initData:"signed"}},setTimeout,clearTimeout,localStorage:{getItem:()=>null}};
const {connectedProductMarkup,mountConnectedProducts}=await import("../../bot/miniapp/static/js/screens/connected_products.js?v=310");
const {applyBootstrap}=await import("../../bot/miniapp/static/js/core.js?v=266");
const now=Date.now(),body={shop:"7",game:"Roblox",status:"available",page:1,search:""};
const row={provider:"ReSellCodes",game:body.game,title:"50 Robux",sku_id:"sku",price:"0.85",currency:"USD",status:"available",observed_at:new Date(now).toISOString(),connected:true,public:false,stable_sku:true,can_submit:false};
const data={shop:body.shop,game:body.game,page:1,page_size:20,coverage_complete:false,can_submit:false,matched_loaded:1,rows:[row],coverage:[{provider:row.provider,connected:true,credential_verified:true,projected:1,reason:"game_limited_cache",truncated:true,projection_gap:5,reference_cap_omitted:5}],has_more:true};
test("exact cached scope and verified source; stale/public separate, no checkout or cheapest",()=>{
 const html=connectedProductMarkup(data,body,now);assert.match(html,/50 Robux/);assert.match(html,/0.85 USD/);assert.match(html,/Каталог неполный/);assert.match(html,/ограничение справочных строк: 5/);
 assert.doesNotMatch(html,/Справочно: 0.85|Купить|Самый выгодный/);
 assert.match(connectedProductMarkup(data,body,now+600001),/Справочно: 0.85/);
 assert.doesNotMatch(connectedProductMarkup({...data,shop:"8"},body,now),/0.85/);
 assert.doesNotMatch(connectedProductMarkup({...data,coverage:[{...data.coverage[0],credential_verified:false}]},body,now),/0.85/);
 const pub={...row,provider:"G2Bulk",public:true,connected:false,status:"reference"};
 assert.match(connectedProductMarkup({...data,rows:[pub]}, {...body,status:"reference"},now),/Публичные справочные предложения/);
});
test("explicit signed cached GET; change filter rejects late response",async()=>{
 class Node extends EventTarget{constructor(){super();this.value="";this.isConnected=true;this.disabled=false;this.innerHTML="";this.textContent="";}}
 const host=new Node(),nodes=Object.fromEntries(["game","status","search","load","result","prev","next","page"].map(k=>[k,new Node()]));
 nodes.game.value="Roblox";nodes.status.value="available";host.querySelector=s=>nodes[s.match(/data-connected-(\w+)/)?.[1]]||null;
 applyBootstrap({dashboard:{can_manage_connections:true,active_connection_status:"active",connections:[{id:7,status:"active",active:true}]}});
 let release,calls=[];globalThis.fetch=(path,opts)=>{calls.push([path,opts.method,opts.headers.Authorization]);return new Promise(r=>release=r);};
 mountConnectedProducts(host);assert.equal(calls.length,0);nodes.load.dispatchEvent(new Event("click"));assert.match(calls[0][0],/catalogue\/connected\?shop=7&game=Roblox&status=available/);assert.deepEqual(calls[0].slice(1),["GET","tma signed"]);
 nodes.game.value="Steam";nodes.game.dispatchEvent(new Event("change"));release({ok:true,json:async()=>data});await new Promise(r=>setImmediate(r));assert.doesNotMatch(nodes.result.innerHTML,/0.85/);
});
