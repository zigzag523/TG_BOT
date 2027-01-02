import assert from "node:assert/strict";
import {test} from "node:test";
globalThis.document={getElementById:()=>null};
globalThis.window={Telegram:{WebApp:{initData:"signed"}},setTimeout,clearTimeout,localStorage:{getItem:()=>null}};
const {topixGameMarkup,mountTopixGames}=await import("../../bot/miniapp/static/js/screens/topix_games.js?v=325");
const {applyBootstrap}=await import("../../bot/miniapp/static/js/core.js?v=266");
const body={shop:"7",page:"1",search:"",product_id:"mlbb"};
const row={product_id:body.product_id,title:"Steam <card>",region:"US",from_price_usd:"9.50",currency:"USD",reported_availability:true,can_submit:false};
const payload={shop:"7",provider:"topix",page:1,page_size:20,coverage_complete:false,can_submit:false,products:[row],detail:{product_id:row.product_id,title:row.title,can_submit:false,variants:[{product_id:row.product_id,variant_id:"Weekly Elite Pack",title:"Weekly Elite Pack",supplier_price_usd:"9.50",currency:"USD",can_submit:false}]}};
test("Topix reference-only exact scope and selected variants",()=>{
 const html=topixGameMarkup(payload,body);
 assert.match(html,/Справочно: 9.50 USD/);assert.match(html,/Steam &lt;card&gt;/);assert.match(html,/Weekly Elite Pack/);
 assert.doesNotMatch(html,/Купить|Самый выгодный|RUB/);
 assert.doesNotMatch(topixGameMarkup({...payload,shop:"8"},body),/9.50/);
 assert.doesNotMatch(topixGameMarkup(payload,{...body,product_id:"other"}),/Weekly Elite Pack/);
});
test("only explicit signed GET, filter cancels late result",async()=>{
 class Node extends EventTarget{constructor(){super();this.value="";this.isConnected=true;this.disabled=false;this.innerHTML="";this.textContent="";}querySelectorAll(){return [];}}
 const host=new Node(),nodes=Object.fromEntries(["search","load","result","prev","next"].map(key=>[key,new Node()]));
 host.querySelector=s=>nodes[s.match(/data-topix-(\w+)/)?.[1]]||null;
 applyBootstrap({user:{can_read_topix_games:true},dashboard:{can_manage_connections:true,active_connection_status:"active",connections:[{id:7,status:"active",active:true}]}});
 let release,calls=[];globalThis.fetch=(path,opts)=>{calls.push([path,opts.method,opts.headers.Authorization]);return new Promise(r=>release=r);};
 mountTopixGames(host,true);assert.equal(calls.length,0);
 nodes.load.dispatchEvent(new Event("click"));assert.deepEqual(calls[0],["/api/plugins/catalogue/topix/games?shop=7&page=1&search=","GET","tma signed"]);
 nodes.search.value="next";nodes.search.dispatchEvent(new Event("input"));
 release({ok:true,json:async()=>payload});await new Promise(r=>setImmediate(r));assert.doesNotMatch(nodes.result.innerHTML,/9.50/);
});

test("mock or unknown route capability hides Topix even with connected provider",()=>{
 const host={isConnected:true,textContent:"old",innerHTML:"",querySelector:()=>null};
 applyBootstrap({user:{can_read_topix_games:false},dashboard:{can_manage_connections:true,active_connection_status:"active",connections:[{id:7,status:"active",active:true}]}});
 mountTopixGames(host,true);assert.equal(host.textContent,"");assert.equal(host.innerHTML,"");
});

test("real scoped roster object supports both suppliers without cross-shop flag",async()=>{
 const {cataloguePartnerConnected}=await import("../../bot/miniapp/static/js/screens/product_catalogue.js?v=325");
 const dashboard={connections:[{id:7,active:true,status:"active"}]};
 const roster={shop:"7",rows:[{key:"gtd",connected:true,status:"active"},{key:"topix",connected:true,status:"active"}]};
 assert.equal(cataloguePartnerConnected(roster,"topix",dashboard),true);
 assert.equal(cataloguePartnerConnected(roster,"gtd",dashboard),true);
 assert.equal(cataloguePartnerConnected({...roster,shop:"8"},"topix",dashboard),false);
});
