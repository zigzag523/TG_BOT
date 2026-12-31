import assert from "node:assert/strict";
import { test } from "node:test";

let nodes = new Map();
class Element extends EventTarget {
  constructor(id) {
    super(); this.id=id; this.isConnected=true; this.value=""; this.checked=false; this.disabled=false;
    this.style={}; this.dataset={}; this._html=""; this._text="";
    this.childrenIds=[]; this.modes=new Map();
    this.classList={add(){},remove(){},toggle(){},contains(){return false;}};
  }
  set innerHTML(value) {
    this._html=String(value); this._text="";
    if (this.id === "view") {
      for (const [id,node] of nodes) if (!["view","toast"].includes(id)) {
        node.isConnected=false;nodes.delete(id);
      }
    } else if (this.id !== "notification-settings") return;
    if (this.id === "notification-settings") {
      for (const id of this.childrenIds) { const prior=nodes.get(id); if(prior) prior.isConnected=false;nodes.delete(id); }
      for(const mode of this.modes.values()) mode.isConnected=false;
      this.childrenIds=[];this.modes.clear();
    }
    for (const m of this._html.matchAll(/id="([^"]+)"/g)) {
      const child=new Element(m[1]);nodes.set(m[1],child);this.childrenIds.push(m[1]);
    }
    for (const m of this._html.matchAll(/<input\b([^>]*)>/g)) {
      const attrs=m[1],id=attrs.match(/\bid="([^"]+)"/)?.[1],node=nodes.get(id);
      if(node){node.checked=/\bchecked\b/.test(attrs);node.value=attrs.match(/\bvalue="([^"]*)"/)?.[1]||"";}
    }
    for(const m of this._html.matchAll(/<select\b([^>]*)>([\s\S]*?)<\/select>/g)){
      const attrs=m[1],id=attrs.match(/\bid="([^"]+)"/)?.[1],mode=attrs.match(/data-notification-mode="([^"]+)"/)?.[1];
      const node=id?nodes.get(id):new Element("mode-"+mode);
      if(!node) continue;
      const options=[...m[2].matchAll(/<option\b([^>]*)>/g)];
      const chosen=options.find(option=>/\bselected\b/.test(option[1]))||options[0];
      node.value=chosen?.[1].match(/\bvalue="([^"]*)"/)?.[1]||"";
      if(mode){node.dataset.notificationMode=mode;this.modes.set(mode,node);}
    }
  }
  get innerHTML(){return this._html;}
  set textContent(value){this._text=String(value);this._html="";}
  get textContent(){return this._text;}
  querySelector(selector){
    if(selector==='[data-notification-mode="sales"]') return this.modes.get("sales")||null;
    return null;
  }
  querySelectorAll(selector){return selector==="[data-notification-mode]"?[...this.modes.values()]:[];}
  setAttribute(){} removeAttribute(){} focus(){}
}
const root=new Element("view");
nodes.set("view",root);nodes.set("toast",new Element("toast"));
const el=id=>nodes.get(id)||null;
globalThis.document={body:new Element("body"),documentElement:new Element("html"),
  getElementById:el,querySelectorAll:()=>[],querySelector:()=>null,addEventListener(){},createElement:()=>new Element("created")};
globalThis.window={Telegram:{WebApp:{initData:"signed-fixture",ready(){},expand(){},setHeaderColor(){},setBackgroundColor(){}}},
  localStorage:{getItem(){return null;},setItem(){throw Error("no persistent cache");}},
  setTimeout:(fn,ms)=>setTimeout(fn,ms===1800?0:ms),clearTimeout,matchMedia:()=>({matches:false}),scrollTo(){}};
let calls=[],pending=[];
globalThis.fetch=(path,opts)=>{
  calls.push({path,opts});
  if(path==="/api/notifications") return new Promise(resolve=>pending.push({path,opts,resolve}));
  return Promise.resolve({ok:false,status:403,json:async()=>({message:"fixture denied"})});
};
const core=await import("../../bot/miniapp/static/js/core.js?v=202");
const {renderAccount,effectiveDeadlineRouting}=await import("../../bot/miniapp/static/js/screens/account.js?v=191");
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const account=cid=>({user:{first_name:"Fixture"},dashboard:{
  features:["new_sales","new_messages"],connections:[{id:cid,active:true,status:"active"}],
  active_connection_status:"active",plan:"START"}});
const settings=(cid,sales,deadline=true)=>({modes:{sales,refunds:"silent",messages:"off"},deadlines_available:true,
  deadlines_enabled:deadline,radar_available:true,radar_enabled:true,digest_available:true,digest_enabled:false,
  digest_hour:9,digest_minute:5,timezone:"Asia/Bishkek",active_connection_id:cid});
async function open(cid){core.applyBootstrap(account(cid));renderAccount();await tick();}
function reply(method,data,status=200){
  const i=pending.findIndex(row=>row.opts.method===method);assert.notEqual(i,-1,method);
  pending.splice(i,1)[0].resolve({ok:status===200,status,json:async()=>data});
}
const preview=()=>el("deadline-routing-preview")?.textContent||"";
const sales=()=>el("notification-settings").modes.get("sales");
const change=node=>node.dispatchEvent(new Event("change"));
const clickSave=()=>el("save-notifications").dispatchEvent(new Event("click"));
const postCount=()=>calls.filter(row=>row.opts.method==="POST").length;

test("pure effective settings mirror both worker flags and unknown state",()=>{
  assert.equal(effectiveDeadlineRouting("off",true,true),"blocked_sales");
  assert.equal(effectiveDeadlineRouting("silent",true,true),"eligible_normal_despite_silent");
  assert.equal(effectiveDeadlineRouting("sound",true,true),"eligible_normal");
  assert.equal(effectiveDeadlineRouting("off",false,true),"disabled");
  assert.equal(effectiveDeadlineRouting("silent",true,false),"unknown");
  assert.equal(effectiveDeadlineRouting("invalid",true,true),"unknown");
  assert.equal(effectiveDeadlineRouting("off","true",true),"unknown");
});

test("actual Account shows saved conflict and unsaved changes; only existing Save posts unchanged flags",async()=>{
  calls=[];await open(1);reply("GET",settings(1,"off"));await tick();
  assert.match(preview(),/По загруженным настройкам: Внимание/);
  assert.match(preview(),/не отправляет их/);
  assert.equal(el("notify-deadlines").checked,true);
  assert.equal(sales().value,"off");
  sales().value="silent";change(sales());
  assert.match(preview(),/Предпросмотр \(не сохранено\)/);
  assert.match(preview(),/Без звука» на них не распространяется/);
  assert.match(preview(),/обычная доставка Telegram/);
  assert.match(preview(),/Последние загруженные настройки: Внимание/);
  assert.equal(el("notify-deadlines").checked,true);
  el("notify-deadlines").checked=false;change(el("notify-deadlines"));
  assert.match(preview(),/выключены своим переключателем/);
  assert.equal(postCount(),0);
  clickSave();
  assert.equal(postCount(),1);
  assert.match(preview(),/Сохранение в процессе/);
  const req=pending.find(row=>row.opts.method==="POST");
  assert.equal(req.path,"/api/notifications");
  assert.deepEqual(JSON.parse(req.opts.body),{sales:"silent",refunds:"silent",messages:"off",radar:true,
    deadlines:false,digest_enabled:false,digest_hour:9,digest_minute:5,timezone:"Asia/Bishkek"});
  reply("POST",settings(1,"silent",false));await tick();
  reply("GET",settings(1,"silent",false));await tick();
  assert.match(preview(),/^По загруженным настройкам: Напоминания о сроках выключены/);
  assert.doesNotMatch(preview(),/Предпросмотр|Сохранение в процессе|не подтверждено/);
  assert.equal(postCount(),1);
  assert.ok(calls.every(row=>row.path!=="/api/notifications/test"));
});

test("failed or uncertain Save cannot turn a draft into saved state",async()=>{
  calls=[];await open(1);reply("GET",settings(1,"sound"));await tick();
  sales().value="off";change(sales());
  assert.match(preview(),/Предпросмотр/);
  assert.equal(postCount(),0);
  clickSave();reply("POST",{message:"timeout fixture"},504);await tick();
  assert.match(preview(),/Сохранение не подтверждено/);
  assert.match(preview(),/Текущий выбор: Внимание/);
  assert.match(preview(),/Последние загруженные настройки: Напоминания разрешены/);
  assert.equal(el("notify-deadlines").checked,true);
  assert.equal(sales().value,"off");
  assert.equal(postCount(),1);
  assert.equal(pending.length,0);
});

test("stale or wrong-shop response and unknown grants cannot show a verified effect",async()=>{
  calls=[];await open(1);const old=el("notification-settings");
  await open(2);
  reply("GET",settings(1,"off"));await tick();
  assert.equal(old.isConnected,false);
  assert.equal(preview(),"");
  reply("GET",settings(1,"off"));await tick();
  assert.match(preview(),/^Эффект настроек неизвестен/);
  assert.doesNotMatch(preview(),/Внимание|разрешены/);
  sales().value="silent";change(sales());
  assert.match(preview(),/^Эффект настроек неизвестен/);
  await open(2);reply("GET",{...settings(2,"off"),modes:{refunds:"sound"}});await tick();
  assert.match(preview(),/^Эффект настроек неизвестен/);
  await open(2);reply("GET",{...settings(2,"off"),deadlines_available:false});await tick();
  assert.equal(el("deadline-routing-preview"),null);
  const noStore=account(2);noStore.dashboard.connections=[];noStore.dashboard.active_connection_status="not_connected";
  core.applyBootstrap(noStore);renderAccount();await tick();
  reply("GET",settings(null,"off"));await tick();
  assert.match(preview(),/^Эффект настроек неизвестен/);
  assert.equal(postCount(),0);
  assert.equal(pending.length,0);
});
