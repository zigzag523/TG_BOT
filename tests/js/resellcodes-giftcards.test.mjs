import assert from "node:assert/strict";
import {test} from "node:test";
globalThis.document={getElementById:()=>null};
globalThis.window={Telegram:{WebApp:{initData:"signed"}},setTimeout,clearTimeout,localStorage:{getItem:()=>null}};
const {resellcodesGiftcardMarkup,mountResellcodesGiftcards}=await import("../../bot/miniapp/static/js/screens/resellcodes_giftcards.js?v=323");
const {applyBootstrap}=await import("../../bot/miniapp/static/js/core.js?v=266");
const body={shop:"7",page:"1",search:"",product_id:"steam_us"};
const row={product_id:body.product_id,title:"Steam <card>",region:"US",from_price_usd:"9.50",currency:"USD",reported_availability:true,can_submit:false};
const payload={shop:"7",provider:"resellcodes_rest",page:1,page_size:20,coverage_complete:false,can_submit:false,products:[row],detail:{product_id:row.product_id,title:row.title,can_submit:false,variants:[{product_id:row.product_id,variant_id:"card_10",title:"Variant",supplier_price_usd:"9.50",currency:"USD",stock:4,min_quantity:1,max_quantity:3,can_submit:false}]}};
test("ReSellCodes reference-only exact scope and selected variants",()=>{
 const html=resellcodesGiftcardMarkup(payload,body);
 assert.match(html,/Справочно: 9.50 USD/);assert.match(html,/Steam &lt;card&gt;/);assert.match(html,/Variant/);
 assert.doesNotMatch(html,/Купить|Самый выгодный|RUB/);
 assert.doesNotMatch(resellcodesGiftcardMarkup({...payload,shop:"8"},body),/9.50/);
 assert.doesNotMatch(resellcodesGiftcardMarkup(payload,{...body,product_id:"other"}),/Variant/);
});
test("only explicit signed GET, filter cancels late result",async()=>{
 class Node extends EventTarget{constructor(){super();this.value="";this.isConnected=true;this.disabled=false;this.innerHTML="";this.textContent="";}querySelectorAll(){return [];}}
 const host=new Node(),nodes=Object.fromEntries(["search","load","result","prev","next"].map(key=>[key,new Node()]));
 host.querySelector=s=>nodes[s.match(/data-resellcodes-(\w+)/)?.[1]]||null;
 applyBootstrap({user:{can_read_resellcodes_giftcards:true},dashboard:{can_manage_connections:true,active_connection_status:"active",connections:[{id:7,status:"active",active:true}]}});
 let release,calls=[];globalThis.fetch=(path,opts)=>{calls.push([path,opts.method,opts.headers.Authorization]);return new Promise(r=>release=r);};
 mountResellcodesGiftcards(host,true);assert.equal(calls.length,0);
 nodes.load.dispatchEvent(new Event("click"));assert.deepEqual(calls[0],["/api/plugins/catalogue/resellcodes/giftcards?shop=7&page=1&search=","GET","tma signed"]);
 nodes.search.value="next";nodes.search.dispatchEvent(new Event("input"));
 release({ok:true,json:async()=>payload});await new Promise(r=>setImmediate(r));assert.doesNotMatch(nodes.result.innerHTML,/9.50/);
});

test("mock or unknown route capability hides ReSellCodes even with connected provider",()=>{
 const host={isConnected:true,textContent:"old",innerHTML:"",querySelector:()=>null};
 applyBootstrap({user:{can_read_resellcodes_giftcards:false},dashboard:{can_manage_connections:true,active_connection_status:"active",connections:[{id:7,status:"active",active:true}]}});
 mountResellcodesGiftcards(host,true);assert.equal(host.textContent,"");assert.equal(host.innerHTML,"");
});

