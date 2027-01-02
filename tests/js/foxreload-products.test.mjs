import assert from 'node:assert/strict';
import {test} from 'node:test';
globalThis.document={getElementById:()=>null};
globalThis.window={Telegram:{WebApp:{initData:'signed'}},setTimeout,clearTimeout,localStorage:{getItem:()=>null}};
const {foxreloadProductMarkup,mountFoxreloadProducts}=await import('../../bot/miniapp/static/js/screens/foxreload_products.js?v=327');
const {applyBootstrap}=await import('../../bot/miniapp/static/js/core.js?v=266');
const req={shop:'7',category_id:'software'},payload={shop:'7',provider:'foxreload_rest',category_cursor:null,coverage_complete:false,can_submit:false,categories:[{category_id:'software',title:'Software <license>'}],detail:{category_id:'software',product_cursor:null,coverage_complete:false,can_submit:false,products:[{product_id:'sku',title:'License',supplier_price_rub:'12.50',currency:'RUB',stock:3,price_basis:'account_reference',can_submit:false}]}};
test('exact scope and reference-only prices',()=>{
 const html=foxreloadProductMarkup(payload,req);assert.match(html,/Справочно: 12.50 RUB/);assert.match(html,/Software &lt;license&gt;/);assert.match(html,/Остаток: 3/);assert.doesNotMatch(html,/Купить|Самый выгодный/);
 assert.doesNotMatch(foxreloadProductMarkup({...payload,shop:'8'},req),/12.50/);assert.doesNotMatch(foxreloadProductMarkup(payload,{...req,product_cursor:'other'}),/12.50/);
});
test('explicit GET; scope/close invalidates late data; mock hides',async()=>{
 class Node extends EventTarget{constructor(){super();this.isConnected=true;this.disabled=false;this.innerHTML='';this.textContent='';}querySelectorAll(){return [];}}
 const host=new Node(),nodes=Object.fromEntries(['first','result','next','more','details'].map(k=>[k,new Node()]));host.querySelector=s=>s==='details'?nodes.details:nodes[s.match(/data-fox-(\w+)/)?.[1]]||null;
 const dash={can_manage_connections:true,active_connection_status:'active',connections:[{id:7,status:'active',active:true}]};
 applyBootstrap({user:{can_read_foxreload_products:true},dashboard:dash});let release,calls=[];
 globalThis.fetch=(path,opts)=>{calls.push([path,opts.method,opts.headers.Authorization]);return new Promise(r=>release=r);};
 mountFoxreloadProducts(host,true);assert.equal(calls.length,0);nodes.first.dispatchEvent(new Event('click'));
 assert.deepEqual(calls[0],['/api/plugins/catalogue/foxreload/products?shop=7','GET','tma signed']);
 nodes.details.open=false;nodes.details.dispatchEvent(new Event('toggle'));release({ok:true,json:async()=>payload});await new Promise(r=>setImmediate(r));assert.doesNotMatch(nodes.result.innerHTML,/12.50/);
 applyBootstrap({user:{can_read_foxreload_products:false},dashboard:dash});mountFoxreloadProducts(host,true);assert.equal(host.textContent,'');
});
