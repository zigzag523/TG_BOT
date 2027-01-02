import assert from "node:assert/strict";
import {test} from "node:test";
globalThis.document={getElementById:()=>null};
globalThis.window={Telegram:{WebApp:{initData:"signed"}},setTimeout,clearTimeout,localStorage:{getItem:()=>null}};
const {mountG2bulkAccount,g2bulkVariableMarkup}=await import("../../bot/miniapp/static/js/screens/g2bulk_account.js?v=327");
const {applyBootstrap}=await import("../../bot/miniapp/static/js/core.js?v=266");
const account="USR2604117F2N9QK4WD8M";
const body={shop:"7",product_id:"7",card_value:"10",value_currency:"EUR"};
const quote={...body,product_id:7,user_uid:account,currency:"USD",quantity:1,total_usd:"8.5",can_submit:false,quote_reserved:false,price_basis:"public_variable_preview"};
const dashboard={can_manage_connections:true,active_connection_status:"active",connections:[{id:7,active:true,status:"active"}]};
test("exact read-only quote and scope",()=>{
 assert.match(g2bulkVariableMarkup(quote,body,account),/8.5 USD/);
 assert.doesNotMatch(g2bulkVariableMarkup({...quote,user_uid:"other"},body,account),/8.5/);
 assert.doesNotMatch(g2bulkVariableMarkup({...quote,quote_reserved:true},body,account),/8.5/);
});
test("explicit signed status/connect; key field immediately emptied; no external preview on mount",async()=>{
 class Node extends EventTarget{constructor(){super();this.value="";this.isConnected=true;this.disabled=false;this.innerHTML="";this.textContent="";}}
 const host=new Node(),nodes=Object.fromEntries(["status","profile","connect","key","result","product","value","currency","preview","quote"].map(k=>[k,new Node()]));
 host.querySelector=s=>nodes[s.match(/data-g2-(\w+)/)?.[1]]||null;
 applyBootstrap({user:{can_read_g2bulk_account:true},dashboard});
 let calls=[];
 globalThis.fetch=async(path,opts)=>{calls.push([path,opts.method,opts.body]);return {ok:true,json:async()=>({shop:"7",connected:true,user_uid:account,can_submit:false})};};
 mountG2bulkAccount(host);assert.equal(calls.length,0);
 assert.match(host.innerHTML,/^<details><summary[^>]*>G2Bulk/);assert.doesNotMatch(host.innerHTML,/^<details[^>]*\bopen\b/);
 nodes.status.dispatchEvent(new Event("click"));await new Promise(r=>setImmediate(r));
 assert.equal(calls[0][0],"/api/plugins/g2bulk/account/status?shop=7");
 nodes.key.value="synthetic-key";nodes.connect.dispatchEvent(new Event("click"));assert.equal(nodes.key.value,"");
 await new Promise(r=>setImmediate(r));assert.equal(calls[1][1],"POST");assert.deepEqual(JSON.parse(calls[1][2]),{shop:"7",token:"synthetic-key"});
 assert.doesNotMatch(nodes.result.innerHTML,/synthetic-key/);
 applyBootstrap({user:{can_read_g2bulk_account:false},dashboard});
 mountG2bulkAccount(host);assert.equal(host.textContent,"");
});
