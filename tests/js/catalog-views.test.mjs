import assert from "node:assert/strict";
import { test } from "node:test";

let nodes = new Map();
class Element extends EventTarget {
  constructor(id) {
    super(); this.id = id; this.isConnected = true; this.value = ""; this.checked = false;
    this.disabled = false; this.style = {}; this.dataset = {}; this._html = ""; this._text = "";
    this.classList = {add(){},remove(){},toggle(){},contains(){return false;}};
  }
  set innerHTML(value) {
    this._html = String(value); this._text = "";
    // Model replacement of the actual catalog surface, including stale nodes.
    if (this.id === "view") {
      for (const [id, node] of nodes) if (id !== "view" && id !== "toast") {
        node.isConnected = false; nodes.delete(id);
      }
      for (const m of this._html.matchAll(/id="([^"]+)"/g)) nodes.set(m[1], new Element(m[1]));
    }
  }
  get innerHTML() { return this._html; }
  set textContent(value) { this._text = String(value); this._html = ""; }
  get textContent() { return this._text; }
  setAttribute(){} removeAttribute(){} focus(){}
  querySelectorAll(){return [];}
  querySelector(){return null;}
  click(){ if (!this.disabled) this.dispatchEvent(new Event("click")); }
}
const root = new Element("view");
const toast = new Element("toast");
nodes.set("view", root); nodes.set("toast", toast);
const el = id => nodes.get(id) || null;
globalThis.document = {body:new Element("body"), documentElement:new Element("html"), getElementById:el,
  querySelectorAll:()=>[], querySelector:()=>null, addEventListener(){}, createElement:()=>new Element("created")};
globalThis.window = {Telegram:{WebApp:{initData:"signed-fixture",ready(){},expand(){},setHeaderColor(){},setBackgroundColor(){}}},
  localStorage:{getItem(){return null;},setItem(){throw Error("no persistent cache");}}, matchMedia:()=>({matches:false}),
  setTimeout, clearTimeout, scrollTo(){}};
let pending=[], history=[];
globalThis.fetch = (path, opts) => new Promise(resolve => { const entry={path,opts,resolve};pending.push(entry);history.push(entry);});
const core = await import("../../bot/miniapp/static/js/core.js?v=266");
const items = await import("../../bot/miniapp/static/js/screens/items.js?v=266");
const views = await import("../../bot/miniapp/static/js/catalog-views.js?v=266");
const flush = () => new Promise(resolve=>setImmediate(resolve));
const reply = async (path,data,status=200) => {
  const i=pending.findIndex(r=>r.path===path);assert.notEqual(i,-1,"missing request: "+path);
  pending.splice(i,1)[0].resolve({ok:status===200,status,json:async()=>data});
  await flush();
};
function dashboard(cid=1,extra={}) {return {dashboard:{features:["items_list"],catalog_saved_views_available:true,
  connections:[{id:cid,active:true,status:"active",label:"Аккаунт "+cid}],...extra}};}
function setup() {
  assert.equal(pending.length,0,"unresolved request");
  root.innerHTML=""; history=[];
  core.applyBootstrap(dashboard());
  core.state.itemStatus="ALL";core.state.itemFavoritesOnly=false;
  core.state.selectedItemIds.clear(); core.state.items=[];
  core.state.relistPreview=null;core.state.recreatePreview="";
}
const slot = (number, status=null, fav=null, revision=0) => ({slot:number,revision,status,favorites_only:fav});
const slots = (cid, first=slot(1)) => ({version:1,connection_id:cid,slots:[first,...[2,3,4,5].map(n=>slot(n))]});
const prefPath = cid=>`/api/items/saved-views?connection_id=${cid}`;
const boundPath = (cid,status,fav)=>`/api/items/bound-page?connection_id=${cid}&status=${status}&favorites_only=${fav}`;
const page = (cid,status,fav,name)=>({version:1,connection_id:cid,status,favorites_only:fav,read_only:true,
  page:1,page_size:24,loaded_count:2,has_next:true,coverage:"first_page_only",items:[{name,status,favorite:true}]});
const click = id => { assert.ok(el(id),id); el(id).click(); };

test("catalog entry switches to read-only view and only persists allowlisted scoped preferences",async()=>{
  setup();
  core.state.itemStatus="EXPIRED";core.state.itemFavoritesOnly=true;core.state.itemQuery="private query";
  core.state.itemFolderFilter="private folder";core.state.selectedItemIds.add("private item");
  core.state.relistPreview={token:"private token"};core.state.recreatePreview="private token 2";
  items.renderItems();
  assert.ok(root.innerHTML.indexOf('id="items-results"') < root.innerHTML.indexOf('id="catalog-extra-views"'));
  assert.match(root.innerHTML,/<details class="panel studio-other-actions" id="catalog-extra-views">/);
  assert.ok(el("catalog-views-open")); const oldRoot=el("items-results");
  click("catalog-views-open"); assert.equal(oldRoot.isConnected,false); assert.equal(el("items-results"),null);
  assert.equal(core.state.selectedItemIds.size,0);assert.equal(core.state.relistPreview,null);
  assert.equal(core.state.recreatePreview,"");assert.equal(core.state.itemQuery,"");assert.equal(core.state.itemFolderFilter,"");
  await reply("/api/items?status=EXPIRED&page=1",{items:[{id:"stale"}]});
  await reply("/api/items/organization",{folders:[]});
  await reply(prefPath(1),slots(1));
  assert.equal(el("catalog-view-status").value,"EXPIRED");assert.equal(el("catalog-view-favorite").checked,true);
  assert.equal(el("catalog-view-apply").disabled,true);
  const before=history.length;click("catalog-view-save");
  const req=history.at(-1);assert.equal(req.path,prefPath(1));assert.equal(req.opts.method,"POST");
  assert.equal(req.opts.headers.Authorization,"tma signed-fixture");assert.equal(req.opts.cache,"no-store");
  assert.deepEqual(JSON.parse(req.opts.body),{version:1,slot:1,revision:0,status:"EXPIRED",favorites_only:true});
  await reply(prefPath(1),{version:1,connection_id:1,saved:slot(1,"EXPIRED",true,1)});
  assert.equal(history.length,before+1);click("catalog-view-apply");
  await reply(boundPath(1,"EXPIRED",true),page(1,"EXPIRED",true,"<img onerror=evil>"));
  assert.match(el("catalog-view-results").innerHTML,/&lt;img onerror=evil&gt;/);
  assert.doesNotMatch(el("catalog-view-results").innerHTML,/<img|data-select-item|data-price-save|button/);
  assert.match(el("catalog-view-results").innerHTML,/следующих страницах/);
  assert.match(el("catalog-view-results").innerHTML,/Избранное фильтруется только на этой странице/);
  click("catalog-view-delete");
  assert.deepEqual(JSON.parse(history.at(-1).opts.body),{version:1,slot:1,revision:1,status:null,favorites_only:null});
  await reply(prefPath(1),{version:1,connection_id:1,saved:slot(1,null,null,2)});
  assert.equal(el("catalog-view-apply").disabled,true);
  assert.equal(core.state.bootstrap.dashboard.connections[0].id,1);
  assert.ok(history.every(r=>!r.path.includes("/api/accounts/active")&&!r.path.includes("/confirm")));
});

test("stale store read and stale write response do not update successor view",async()=>{
  setup(); views.renderCatalogViews(()=>{}); const old=el("catalog-view-message");
  core.applyBootstrap(dashboard(2));views.renderCatalogViews(()=>{});
  await reply(prefPath(2),slots(2,slot(1,"SOLD",false,1)));
  const fresh=el("catalog-view-message").textContent;
  await reply(prefPath(1),slots(1,slot(1,"EXPIRED",true,1)));
  assert.equal(old.isConnected,false);assert.equal(el("catalog-view-message").textContent,fresh);
  assert.equal(el("catalog-view-status").value,"SOLD");
  click("catalog-view-apply");
  core.applyBootstrap(dashboard(3));views.renderCatalogViews(()=>{});
  await reply(prefPath(3),slots(3));await reply(boundPath(2,"SOLD",false),page(2,"SOLD",false,"old shop"));
  assert.doesNotMatch(el("catalog-view-results").innerHTML,/old shop/);
  click("catalog-view-save");
  core.applyBootstrap(dashboard(4));views.renderCatalogViews(()=>{});
  await reply(prefPath(4),slots(4));
  await reply(prefPath(3),{version:1,connection_id:3,saved:slot(1,"ALL",false,1)});
  assert.equal(el("catalog-view-apply").disabled,true);
});

test("availability is fail-closed and invalid connection or response cannot enable views",async()=>{
  setup();
  for(const data of [
    dashboard(1,{catalog_saved_views_available:false}), dashboard(1,{catalog_saved_views_available:undefined}),
    dashboard(1,{features:[]}), dashboard(1,{features:"items_list"}), dashboard(1,{connections:{}}),
    dashboard(1,{connections:[{id:1,active:true,status:"pending"}]}),
    dashboard(1,{connections:[{id:1,active:true,status:"active"},{id:2,active:true,status:"active"}]}),
    dashboard(1,{connections:[{id:"1",active:true,status:"active"}]})
  ]) { core.state.bootstrap=data; assert.equal(views.catalogViewStore(),null); views.renderCatalogViews(()=>{}); }
  assert.equal(history.length,0);
  core.applyBootstrap(dashboard());views.renderCatalogViews(()=>{});
  await reply(prefPath(1),slots(9,slot(1,"SOLD",false,1)));
  assert.equal(el("catalog-view-save").disabled,true);assert.match(el("catalog-view-message").textContent,/Некорректные данные/);
});

test("failed save demands explicit re-read and never retries stale revision",async()=>{
  setup();views.renderCatalogViews(()=>{});
  await reply(prefPath(1),slots(1,slot(1,"SOLD",false,2)));
  el("catalog-view-status").value="APPROVED";click("catalog-view-save");
  assert.equal(JSON.parse(history.at(-1).opts.body).revision,2);
  await reply(prefPath(1),{error:"invalid_request",message:"stale_saved_view"},400);
  assert.equal(history.length,2);assert.equal(el("catalog-view-save").disabled,true);
  assert.match(el("catalog-view-message").textContent,/Обновите виды/);
  click("catalog-view-reload");await reply(prefPath(1),slots(1,slot(1,"EXPIRED",false,3)));
  assert.equal(el("catalog-view-status").value,"EXPIRED");assert.equal(el("catalog-view-save").disabled,false);
  click("catalog-view-apply");await reply(boundPath(1,"EXPIRED",false),page(8,"EXPIRED",false,"foreign"));
  assert.equal(el("catalog-view-results").innerHTML,"");assert.match(el("catalog-view-message").textContent,/Некорректный ответ/);
});

test("legacy delayed mutation preview loses its detached controls when entering read-only views",async()=>{
  setup();items.renderItems();
  const oldBox=new Element("bulk-preview-box");
  nodes.set("bulk-preview-box",oldBox);nodes.set("bulk-field",new Element("bulk-field"));
  nodes.set("bulk-value",new Element("bulk-value"));el("bulk-value").value="123";
  core.state.selectedItemIds.add("old");
  const preview=items.createBulkPreview();
  click("catalog-views-open");
  await reply("/api/bulk/preview",{ready:true,preview:"private result",confirmation_token:"old token"});
  await preview;
  assert.equal(oldBox.isConnected,false);
  assert.doesNotMatch(oldBox.innerHTML,/private result|bulk-confirm/);
  await reply("/api/items?status=ALL&page=1",{items:[]});await reply("/api/items/organization",{folders:[]});
  await reply(prefPath(1),slots(1));
  assert.equal(el("bulk-confirm"),null);
  assert.equal(core.state.selectedItemIds.size,0);
});
