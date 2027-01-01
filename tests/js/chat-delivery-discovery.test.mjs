import assert from "node:assert/strict";
import { test } from "node:test";
let nodes = new Map(), calls = [], moves = [], mobile=true, chatButtons=[];
class Element extends EventTarget {
  constructor(id){super();this.id=id;this.dataset={};this.style={};this.isConnected=true;this.hidden=true;
    this.value="";this.disabled=false;this._html="";this.classList={add(){},remove(){},toggle(){},contains(){return false;}};}
  set innerHTML(value){this._html=String(value);}
  get innerHTML(){return this._html;}
  querySelectorAll(sel){return sel==="[data-chat-open]"?chatButtons:[];}
  querySelector(){return null;}
  focus(opts){moves.push(["focus",this.id,opts]);}
  scrollIntoView(opts){moves.push(["scroll",this.id,opts]);}
  setAttribute(){} removeAttribute(){}
}
const el=id=>{if(!nodes.has(id))nodes.set(id,new Element(id));return nodes.get(id);};
globalThis.document={getElementById:el,querySelector:sel=>sel===".topbar"?{offsetHeight:58}:null,
  querySelectorAll:()=>[],body:new Element("body"),documentElement:new Element("html"),addEventListener(){}};
globalThis.window={Telegram:{WebApp:{initData:"fixture",ready(){},expand(){}}},localStorage:{getItem(){return null;}},
  matchMedia:()=>({matches:mobile}),setTimeout,clearTimeout};
const core=await import("../../bot/miniapp/static/js/core.js?v=265");
const {loadChatInbox,openChat}=await import("../../bot/miniapp/static/js/screens/crm.js?v=265");
const {syncExpiryField,loadDelivery}=await import("../../bot/miniapp/static/js/screens/delivery.js?v=265");
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const reset=()=>{nodes.clear();calls=[];moves=[];chatButtons=[];mobile=true;core.state.selectedChat="";core.state.chats=[];};
const response=data=>({ok:true,status:200,json:async()=>data});
globalThis.fetch=async(path,opts)=>{
  calls.push([path,opts.method]);
  if(path==="/api/chats")return response({items:[{id:"chat-a",participants:[{label:"Buyer A"}],unread:0}],unread_chats:0});
  if(path==="/api/chats/chat-a")return response({participants:[{label:"Buyer A"}],messages:[],messages_available:true});
  if(path==="/api/delivery")return response({connection_id:1,templates:[],attention:[]});
  throw Error("Unexpected read: "+path);
};
test("mobile explicit chat opening focuses and scrolls detail, back returns without another request",async()=>{
  reset();const opener=new Element("open-a");opener.dataset.chatOpen="chat-a";chatButtons=[opener];
  await loadChatInbox();
  assert.match(el("crm-content").innerHTML,/Выберите чат в списке/);
  assert.doesNotMatch(el("crm-content").innerHTML,/Выберите чат слева/);
  opener.dispatchEvent(new Event("click")); await tick();
  assert.equal(el("chat-back-row").hidden,false);
  assert.deepEqual(moves,[["focus","chat-back",{preventScroll:true}],["scroll","chat-detail-panel",{block:"start",behavior:"auto"}]]);
  assert.equal(el("chat-detail-panel").style.scrollMarginTop,"70px");
  assert.match(el("chat-detail").innerHTML,/Buyer A/);
  const requests=calls.length;
  el("chat-back").dispatchEvent(new Event("click"));
  assert.deepEqual(moves.slice(2),[["focus","open-a",{preventScroll:true}],["scroll","open-a",{block:"center",behavior:"auto"}]]);
  assert.equal(calls.length,requests);
  assert.equal(core.state.selectedChat,"chat-a");
});
test("desktop selection and automatic refresh do not move focus or scroll",async()=>{
  reset();mobile=false;
  await openChat("chat-a",{navigate:true});
  assert.deepEqual(moves,[]);
  mobile=true;
  await openChat("chat-a");
  assert.deepEqual(moves,[]);
});
test("UTC entry appears only for UTC; choosing another mode clears only the unused draft date",()=>{
  reset();
  el("delivery-expiry-kind").value="utc";el("delivery-expiry-at").value="2030-01-01T00:00:00Z";
  syncExpiryField();
  assert.equal(el("delivery-expiry-date-row").hidden,false);
  assert.equal(el("delivery-expiry-at").value,"2030-01-01T00:00:00Z");
  el("delivery-expiry-kind").value="never";syncExpiryField();
  assert.equal(el("delivery-expiry-date-row").hidden,true);
  assert.equal(el("delivery-expiry-at").value,"");
  assert.equal(el("delivery-expiry-kind").value,"never");
});
test("empty live template list opens first-time template setup",async()=>{
  reset();await loadDelivery();assert.equal(el("delivery-template-setup").open,true);
});
