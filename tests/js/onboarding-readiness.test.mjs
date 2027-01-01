import assert from "node:assert/strict";
import { test } from "node:test";

const nodes = new Map();
class Element extends EventTarget {
  constructor(id) {
    super(); this.id = id; this.isConnected = true; this.checked = false;
    this.style = {}; this.dataset = {}; this._html = "";
    this.classList = {add(){},remove(){},toggle(){},contains(){return false;}};
  }
  set innerHTML(value) {
    this._html = String(value);
    if (this.id === "view") {
      for (const [id,node] of nodes) if (id !== "view" && id !== "toast") {
        node.isConnected = false; nodes.delete(id);
      }
      for (const m of this._html.matchAll(/id="([^"]+)"/g)) nodes.set(m[1],new Element(m[1]));
    }
  }
  get innerHTML(){return this._html;}
  querySelectorAll(){return [];}
}
const root = new Element("view");
nodes.set("view",root); nodes.set("toast",new Element("toast"));
globalThis.document = {body:new Element("body"),documentElement:new Element("html"),
  getElementById:id=>nodes.get(id)||null,querySelectorAll:()=>[],querySelector:()=>null,addEventListener(){}};
globalThis.window = {Telegram:{WebApp:{initData:"signed-fixture",ready(){},expand(){},setHeaderColor(){},setBackgroundColor(){}}},
  localStorage:{getItem(){return null;},setItem(){throw Error("no persistent cache");}},setTimeout,clearTimeout};
let calls=[];
globalThis.fetch = async(path,opts)=>{calls.push({path,opts});return {ok:false,status:403,json:async()=>({message:"fixture denied"})};};
const core = await import("../../bot/miniapp/static/js/core.js?v=266");
const {renderAccount} = await import("../../bot/miniapp/static/js/screens/account.js?v=266");
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const ready = {version:1,connection_id:1,connection:"recorded",catalog_access:"allowed",first_snapshot:"observed"};
function dashboard(projection=ready,connections=[{id:1,active:true,status:"active",label:"Store 1"}]) {
  return {user:{first_name:"Fixture"},dashboard:{connections,features:["items_list"],onboarding_readiness:projection}};
}
async function render(data){calls=[];core.applyBootstrap(data);renderAccount();await tick();}
test("actual account screen adds a local next step without any new request",async()=>{
  const nav=[];core.registerAppAction("navigate",target=>nav.push(target));
  await render(dashboard());
  assert.match(root.innerHTML,/Первый результат/);
  assert.match(root.innerHTML,/Получен ранее/);
  assert.match(root.innerHTML,/авторизация Playerok и разрешение/);
  assert.ok(nodes.get("onboarding-overview"));
  nodes.get("onboarding-overview").dispatchEvent(new Event("click"));
  assert.deepEqual(nav,["home"]);
  const baseline=calls.map(r=>r.path).sort();
  assert.ok(calls.every(r=>r.opts?.method === "GET"));
  await render(dashboard(null));
  assert.doesNotMatch(root.innerHTML,/Первый результат/);
  assert.deepEqual(calls.map(r=>r.path).sort(),baseline);
});
test("unknown, disabled and mismatched shop never offer first-value link",async()=>{
  await render(dashboard({...ready,connection:"unverified"}));
  assert.match(root.innerHTML,/Нет локального подтверждения/);
  assert.equal(nodes.has("onboarding-overview"),false);
  await render(dashboard({...ready,catalog_access:"disabled"}));
  assert.match(root.innerHTML,/Недоступен на текущем тарифе/);
  assert.equal(nodes.has("onboarding-overview"),false);
  await render(dashboard({...ready,connection_id:null,connection:"disabled",first_snapshot:"unknown"},[]));
  assert.match(root.innerHTML,/Подключения отключены/);
  await render(dashboard(ready,[{id:2,active:true,status:"active"}]));
  assert.doesNotMatch(root.innerHTML,/Первый результат/);
  await render(dashboard());
  const obsolete=nodes.get("onboarding-overview");
  const nav=[];core.registerAppAction("navigate",target=>nav.push(target));
  await render(dashboard({...ready,connection_id:2,first_snapshot:"unknown"},[{id:2,active:true,status:"active"}]));
  obsolete.dispatchEvent(new Event("click"));
  assert.deepEqual(nav,[]);
});

const activePeriod = {plan:"ULTRA",starts_at:"2026-12-01T00:00:00Z",expires_at:"2026-12-08T00:00:00Z"};
const queuedPeriod = {plan:"START",starts_at:"2026-12-08T00:00:00Z",expires_at:"2027-01-08T00:00:00Z"};
const schedule = {version:1,source:"local_subscription_records",as_of:"2026-12-02T00:00:00Z",
  state:"active",current:activePeriod,queued:[queuedPeriod],has_more:false};
const withTimeline = data => {const fixture=dashboard();fixture.dashboard.subscription_timeline=data;return fixture;};
test("account renders exact recorded UTC transitions without a new request or action",async()=>{
  await render(withTimeline(schedule));
  const section=root.innerHTML.match(/<details class="panel studio-other-actions"><summary class="section-title">Периоды подписки[\s\S]*?<\/details>/)?.[0];
  assert.ok(section);
  assert.match(section,/ULTRA[\s\S]*Действующий период/);
  assert.match(section,/START[\s\S]*Записанный будущий период/);
  assert.match(section,/2026-12-08 00:00:00 UTC/);
  assert.match(section,/не включительно/);
  assert.match(section,/не обещает автоматическое продление/);
  assert.doesNotMatch(section,/<button|license|api_key/);
  const baseline=calls.map(r=>r.path).sort();
  await render(withTimeline(null));
  assert.doesNotMatch(root.innerHTML,/Периоды подписки/);
  assert.deepEqual(calls.map(r=>r.path).sort(),baseline);
});
test("no subscription, bounded queue and unknown data don't invent validity",async()=>{
  await render(withTimeline({...schedule,state:"none",current:null,has_more:true}));
  assert.match(root.innerHTML,/действующей подписки нет/);
  assert.match(root.innerHTML,/список ограничен/);
  await render(withTimeline({...schedule,state:"unknown",current:null,queued:[]}));
  assert.match(root.innerHTML,/Периоды не подтверждены/);
  await render(withTimeline({...schedule,current:{...activePeriod,starts_at:"<script>"}}));
  assert.match(root.innerHTML,/Периоды не подтверждены/);
  assert.doesNotMatch(root.innerHTML,/<script>/);
});


test("connection stays first and rare settings do not request data before explicit opening",async()=>{
  const fixture=dashboard();
  Object.assign(fixture.dashboard,{active_connection_status:"active",can_manage_connections:true});
  await render(fixture);
  assert.ok(root.innerHTML.indexOf("Подключения Playerok") < root.innerHTML.indexOf('class="eyebrow">Профиль Telegram'));
  assert.match(root.innerHTML,/<details class="panel studio-other-actions" ><summary class="section-title">Подключить магазин или заменить API-ключ/);
  assert.match(root.innerHTML,/<details class="panel studio-other-actions" id="account-advanced">/);
  assert.ok(!calls.some(row=>row.path==="/api/team" || row.path==="/api/diagnostics"));
  const team=nodes.get("account-team-details"), diagnostics=nodes.get("account-diagnostics-details");
  team.open=true;team.dispatchEvent(new Event("toggle"));
  diagnostics.open=true;diagnostics.dispatchEvent(new Event("toggle"));
  await tick();
  assert.equal(calls.filter(row=>row.path==="/api/team").length,1);
  assert.equal(calls.filter(row=>row.path==="/api/diagnostics").length,1);
  assert.ok(calls.every(row=>row.opts.method==="GET"));
  const disconnected=dashboard(null,[]);
  Object.assign(disconnected.dashboard,{active_connection_status:"not_connected",can_manage_connections:true});
  await render(disconnected);
  assert.match(root.innerHTML,/<details class="panel studio-other-actions" open><summary class="section-title">Подключить магазин или заменить API-ключ/);
});
