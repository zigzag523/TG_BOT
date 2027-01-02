import assert from "node:assert/strict";
import {test} from "node:test";
globalThis.document={getElementById:()=>null};
globalThis.window={Telegram:{WebApp:{initData:"signed"}},setTimeout,clearTimeout,localStorage:{getItem:()=>null}};
const {bulkepinGiftcardMarkup,mountBulkepinGiftcards}=await import("../../bot/miniapp/static/js/screens/bulkepin_giftcards.js?v=322");
const {applyBootstrap}=await import("../../bot/miniapp/static/js/core.js?v=266");
const body={shop:"7",page:"1",search:"",product_id:"steam_us"};
const row={product_id:body.product_id,title:"Steam <card>",region:"US",from_price_usd:"9.50",currency:"USD",reported_availability:true,can_submit:false};
const payload={shop:"7",provider:"bulkepin",page:1,page_size:20,coverage_complete:false,can_submit:false,products:[row],detail:{product_id:row.product_id,title:row.title,can_submit:false,variants:[{product_id:row.product_id,variant_id:"card_10",title:"Variant",supplier_price_usd:"9.50",currency:"USD",can_submit:false}]}};
test("Bulk Epin reference-only exact scope and selected variants",()=>{
 const html=bulkepinGiftcardMarkup(payload,body);
 assert.match(html,/Справочно: 9.50 USD/);assert.match(html,/Steam &lt;card&gt;/);assert.match(html,/Variant/);
 assert.doesNotMatch(html,/Купить|Самый выгодный|RUB/);
 assert.doesNotMatch(bulkepinGiftcardMarkup({...payload,shop:"8"},body),/9.50/);
 assert.doesNotMatch(bulkepinGiftcardMarkup(payload,{...body,product_id:"other"}),/Variant/);
});
test("only explicit signed GET, filter cancels late result",async()=>{
 class Node extends EventTarget{constructor(){super();this.value="";this.isConnected=true;this.disabled=false;this.innerHTML="";this.textContent="";}querySelectorAll(){return [];}}
 const host=new Node(),nodes=Object.fromEntries(["search","load","result","prev","next"].map(key=>[key,new Node()]));
 host.querySelector=s=>nodes[s.match(/data-bulkepin-(\w+)/)?.[1]]||null;
 applyBootstrap({user:{can_read_bulkepin_giftcards:true},dashboard:{can_manage_connections:true,active_connection_status:"active",connections:[{id:7,status:"active",active:true}]}});
 let release,calls=[];globalThis.fetch=(path,opts)=>{calls.push([path,opts.method,opts.headers.Authorization]);return new Promise(r=>release=r);};
 mountBulkepinGiftcards(host,true);assert.equal(calls.length,0);
 nodes.load.dispatchEvent(new Event("click"));assert.deepEqual(calls[0],["/api/plugins/catalogue/bulkepin/giftcards?shop=7&page=1&search=","GET","tma signed"]);
 nodes.search.value="next";nodes.search.dispatchEvent(new Event("input"));
 release({ok:true,json:async()=>payload});await new Promise(r=>setImmediate(r));assert.doesNotMatch(nodes.result.innerHTML,/9.50/);
});

test("mock or unknown route capability hides Bulk Epin even with connected provider",()=>{
 const host={isConnected:true,textContent:"old",innerHTML:"",querySelector:()=>null};
 applyBootstrap({user:{can_read_bulkepin_giftcards:false},dashboard:{can_manage_connections:true,active_connection_status:"active",connections:[{id:7,status:"active",active:true}]}});
 mountBulkepinGiftcards(host,true);assert.equal(host.textContent,"");assert.equal(host.innerHTML,"");
});

test("real scoped roster object supports both suppliers without cross-shop flag",async()=>{
 const {cataloguePartnerConnected}=await import("../../bot/miniapp/static/js/screens/product_catalogue.js?v=322");
 const dashboard={connections:[{id:7,active:true,status:"active"}]};
 const roster={shop:"7",rows:[{key:"gtd",connected:true,status:"active"},{key:"bulkepin",connected:true,status:"active"}]};
 assert.equal(cataloguePartnerConnected(roster,"bulkepin",dashboard),true);
 assert.equal(cataloguePartnerConnected(roster,"gtd",dashboard),true);
 assert.equal(cataloguePartnerConnected({...roster,shop:"8"},"bulkepin",dashboard),false);
});
