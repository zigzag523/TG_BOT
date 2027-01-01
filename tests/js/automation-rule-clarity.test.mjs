import assert from "node:assert/strict";
import { test } from "node:test";
let nodes=new Map(), payload=[], responseData={}, delay=null;
class Element extends EventTarget {
  constructor(id){super();this.id=id;this.isConnected=true;this.dataset={};this.style={};this.value="";this.innerHTML="";this.disabled=false;
    this.classList={add(){},remove(){},toggle(){},contains(){return false;}};}
  querySelectorAll(){return [];}
  querySelector(){return null;}
  setAttribute(){} removeAttribute(){}
}
const el=id=>{if(!nodes.has(id))nodes.set(id,new Element(id));return nodes.get(id);};
globalThis.document={getElementById:el,body:new Element("body"),documentElement:new Element("html"),querySelectorAll:()=>[],
  querySelector:()=>null,addEventListener(){}};
globalThis.window={Telegram:{WebApp:{initData:"fixture",ready(){},expand(){}}},localStorage:{getItem(){return null;}},
  setTimeout,clearTimeout};
const {loadAutomations}=await import("../../bot/miniapp/static/js/screens/operations.js?v=264");
const res=data=>({ok:true,status:200,json:async()=>data});
globalThis.fetch=async(path,opts)=>{
  payload.push({path,method:opts.method,body:opts.body?JSON.parse(opts.body):undefined});
  if(opts.method==="GET"&&delay){const pending=delay;delay=null;return await pending;}
  return res(opts.method==="GET"?responseData:{message:"fixture saved"});
};
async function setup(items,features=["automation_repeat","relist_expired"]){
  nodes.clear();payload=[]; responseData={available:true,items};
  el("automation-type").value="relist_expired";
  await loadAutomations(new Set(features));
}
const tick=()=>new Promise(resolve=>setImmediate(resolve));
test("rules explain timing, scope, action and distinct paused/obsolete/event states",async()=>{
  await setup([
    {id:1,type:"relist_expired",enabled:true,interval_minutes:360,limit:3,next_run_at:"2030-01-01T01:00:00Z"},
    {id:2,type:"auto_discount",enabled:false,item_id:"<img>",percent:5,interval_hours:24,min_price:50,last_result:"queued:10"},
    {id:3,type:"event_workflow",enabled:true,trigger:"deal_paid",item_id:"abc",min_price:100,actions:[{type:"notify_owner",delay_minutes:60,message:"<script>"}],pending_steps:2},
    {id:4,type:"recreate_auto",enabled:false,interval_minutes:360}
  ]);
  const html=el("automation-list").innerHTML;
  for(const expected of ["Повторная публикация истёкших карточек","каждые 6 ч","Лимит за запуск: 3","бесплатной опции","На паузе","Защитная цена","применение ещё не подтверждено","Покупатель оплатил","уведомления владельцу","Отложено шагов: 2","Срабатывает при новом подходящем событии","Не выполняется","Запуск заблокирован"])assert.ok(html.includes(expected),expected);
  assert.doesNotMatch(html,/<img>|<script>/);
  assert.match(html,/data-task-toggle="4" data-enabled="0" disabled/);
  assert.match(el("automation-create-area").innerHTML,/Создать и включить правило/);
  assert.doesNotMatch(el("automation-create-area").innerHTML,/value="recreate_auto"/);
  assert.match(el("automation-interval-wrap").innerHTML,/min="15" max="1440"/);
});
test("relist input validation matches backend and preserves exact existing create action",async()=>{
  await setup([]);
  el("automation-interval").value="1441";el("automation-limit").value="4";
  el("automation-create").dispatchEvent(new Event("click")); await tick();
  assert.equal(payload.filter(x=>x.method==="POST").length,0);
  el("automation-interval").value="15";
  el("automation-create").dispatchEvent(new Event("click")); await tick();
  const writes=payload.filter(x=>x.method==="POST");
  assert.deepEqual(writes,[{path:"/api/automations",method:"POST",body:{type:"relist_expired",settings:{interval_minutes:15,limit:4}}}]);
});
test("unavailable service has no misleading creation form and old async result cannot replace current list",async()=>{
  nodes.clear();responseData={available:false,items:[]};
  await loadAutomations(new Set(["automation_repeat","relist_expired"]));
  assert.match(el("automation-list").innerHTML,/сейчас недоступен/);
  assert.equal(el("automation-create-area").innerHTML,"");
  const features=new Set();
  let resolveOld;delay=new Promise(resolve=>resolveOld=resolve);
  const old=loadAutomations(features);
  responseData={available:true,items:[{id:5,type:"event_workflow",trigger:"deal_failed",enabled:false}]};
  await loadAutomations(features);
  resolveOld(res({available:true,items:[{id:9,type:"relist_expired",enabled:true}]}));await old;
  assert.match(el("automation-list").innerHTML,/Правило #5/);
  assert.doesNotMatch(el("automation-list").innerHTML,/Правило #9/);
});


test("malformed rule response and unconfirmed state never become active", async()=>{
  nodes.clear();responseData={available:true};
  await loadAutomations(new Set(["automation_repeat"]));
  assert.match(el("automation-list").innerHTML,/сейчас недоступен/);
  assert.equal(el("automation-create-area").innerHTML,"");
  const hasOwn=Object.hasOwn;
  try {
    Object.hasOwn=undefined;
    await setup([{id:6,type:"relist_expired",enabled:"false",interval_minutes:60}]);
    const html=el("automation-list").innerHTML;
    assert.match(html,/Состояние не подтверждено/);
    assert.match(html,/data-task-toggle="6" data-enabled="0" disabled/);
    assert.doesNotMatch(html,/>Включено</);
  } finally {Object.hasOwn=hasOwn;}
});
