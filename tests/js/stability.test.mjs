import assert from "node:assert/strict";
import { test } from "node:test";

class Element extends EventTarget {
  constructor(){super();this.dataset={};this.style={};this.classList={add(){},remove(){},toggle(){},contains(){return false;}};this.isConnected=true;this.value="";this.disabled=false;this.innerHTML="";}
  setAttribute(){} removeAttribute(){} querySelectorAll(){return [];} querySelector(){return new Element();} focus(){}
}
const nodes=new Map(), byId=id=>{if(!nodes.has(id))nodes.set(id,new Element());return nodes.get(id);};
let switchButtons=[];
globalThis.document={body:new Element(),documentElement:new Element(),getElementById:byId,querySelectorAll:s=>s==="[data-connection-switch]"?switchButtons:[],querySelector:()=>null,createElement:()=>new Element(),addEventListener(){}};
globalThis.window={Telegram:{WebApp:{initData:"test",ready(){},expand(){},setHeaderColor(){},setBackgroundColor(){}}},localStorage:{getItem(){return null;},setItem(){}},matchMedia:()=>({matches:false}),setTimeout:(fn,ms)=>ms===1800?setTimeout(fn,0):setTimeout(fn,ms),clearTimeout,scrollTo(){}};
let pending=[];
globalThis.fetch=(path,opts)=>new Promise(resolve=>pending.push({path,opts,resolve}));
const core=await import("../../bot/miniapp/static/js/core.js?v=191");
const analytics=await import("../../bot/miniapp/static/js/screens/analytics.js?v=194");
const items=await import("../../bot/miniapp/static/js/screens/items.js?v=197");
const wallet=await import("../../bot/miniapp/static/js/screens/wallet.js?v=193");
const crm=await import("../../bot/miniapp/static/js/screens/crm.js?v=196");
const response=data=>({ok:true,status:200,json:async()=>data});
function resolve(path,data) {const i=pending.findIndex(x=>x.path===path);assert.notEqual(i,-1,"Missing "+path);pending.splice(i,1)[0].resolve(response(data));}
function setup(){pending=[];core.state.bootstrap={dashboard:{features:[],connections:[{id:1,active:true}]}};core.state.selectedItemIds.clear();core.state.items=[];core.state.itemPage=1;core.state.itemStatus="ALL";core.state.itemQuery="";core.state.itemFolders=[];core.state.itemFavoritesOnly=false;core.state.itemFolderFilter="";nodes.clear();}
function finance(value){return {sales:{confirmed_count:1,revenue:value,waiting_count:0,waiting_total:0},start_at:"2026-12-01",end_at:"2026-12-30"};}

test("slow old finance response cannot overwrite newer selected period",async()=>{
 setup();let older=analytics.loadFinancials(7),newer=analytics.loadFinancials(90);
 resolve("/api/finance?days=90",finance(999));await newer;
 resolve("/api/finance?days=7",finance(111));await older;
 assert.match(byId("finance-content").innerHTML,/999 ₽/);assert.doesNotMatch(byId("finance-content").innerHTML,/111 ₽/);
});

test("finance compares gross and known profit in one summary while keeping unknown amounts honest",async()=>{
  setup();const first=analytics.loadFinancials(30);
  resolve("/api/finance?days=30",{...finance(250),profit:{net_count:1,net_profit:0},refunds:{count:null,amount:null},cancellations:{count:0,amount:0}});
  await first;
  const html=byId("finance-content").innerHTML;
  const headline=html.match(/<div class="kpi-grid finance-headline">[\s\S]*?<\/div>\s*<p class="muted finance-coverage">/)[0];
  assert.match(headline,/Выручка до возвратов/);
  assert.match(headline,/250 ₽/);
  assert.match(headline,/Прибыль до вывода/);
  assert.match(headline,/0 ₽/);
  assert.match(html,/Сделки с возвратом · записи[\s\S]*?Нет данных/);
  assert.match(html,/Источники и ограничения расчёта/);
  assert.match(html,/Возвраты не вычитаются автоматически/);
  const second=analytics.loadFinancials(7);
  resolve("/api/finance?days=7",{...finance(10),profit:{net_count:0,net_profit:0},refunds:{count:3,amount:null}});
  await second;
  const unknown=byId("finance-content").innerHTML;
  assert.match(unknown,/Прибыль пока не рассчитана/);
  assert.match(unknown,/3 · сумма неизвестна/);
  const large=analytics.loadFinancials(90);
  resolve("/api/finance?days=90",{...finance(999999999.99),profit:{net_count:1,net_profit:-12345678.01}});
  await large;
  assert.equal((byId("finance-content").innerHTML.match(/finance-kpi-long/g)||[]).length,2);
});

test("old item page cannot overwrite new filter results",async()=>{
 setup();core.state.itemStatus="APPROVED";let older=items.loadItems();core.state.itemStatus="EXPIRED";let newer=items.loadItems();
 const newerOrg=pending.filter(x=>x.path==="/api/items/organization").at(-1);
 pending.splice(pending.indexOf(newerOrg),1)[0].resolve(response({folders:[]}));
 resolve("/api/items?status=EXPIRED&page=1",{items:[{id:"new",name:"New"}],page:1});await newer;
 resolve("/api/items/organization",{folders:[]});resolve("/api/items?status=APPROVED&page=1",{items:[{id:"old",name:"Old"}],page:1});await older;
 assert.deepEqual(core.state.items.map(x=>x.id),["new"]);
});

test("older heatmap period cannot repaint current selection",async()=>{
 setup();let older=wallet.loadSalesHeatmap("7"),newer=wallet.loadSalesHeatmap("90");
 resolve("/api/seller-tools/heatmap?days=90",{sales_count:90,hours:[],weekdays:[]});await newer;
 resolve("/api/seller-tools/heatmap?days=7",{sales_count:7,hours:[],weekdays:[]});await older;
 assert.match(byId("heatmap-content").innerHTML,/90 подтверждённых/);
});

test("navigating away stops job polling without canceling server job",async()=>{
 setup();const container=new Element();container.isConnected=false;
 const poll=core.pollJob("id",container,"job");
 // If the broken path polls, resolve immediately; don't wait for the 30s network timeout.
 await new Promise(r=>setTimeout(r,15));
 const requested=pending.length;
 if(requested) resolve("/api/jobs/id",{status:"succeeded",result:{message:"ok"}});
 await poll;
 assert.equal(requested,0);
});

test("account switch clears selected items and stale per-account data",async()=>{
 setup();core.state.selectedItemIds.add("old-account-item");core.state.items=[{id:"old"}];core.state.selectedChat="old-chat";core.state.buyers=[{buyer_id:"old-buyer"}];core.state.relistPreview={confirmation_token:"old"};
 const button=new Element();button.dataset.connectionSwitch="2";switchButtons=[button];
 let done;const completed=new Promise(resolve=>done=resolve);
 core.registerAppAction("bootstrap",()=>{done();});
 core.bindConnectionSwitch();button.dispatchEvent(new Event("click"));
 resolve("/api/accounts/active",{message:"ok"});await completed;
 assert.equal(core.state.selectedItemIds.size,0);
 assert.deepEqual(core.state.items,[]);assert.deepEqual(core.state.buyers,[]);assert.equal(core.state.selectedChat,"");assert.equal(core.state.relistPreview,null);
});

test("opening another chat before an earlier response cannot expose the wrong conversation",async()=>{
 setup();const older=crm.openChat("old-chat"),newer=crm.openChat("new-chat");
 resolve("/api/chats/new-chat",{participants:[{label:"New buyer"}],messages_available:true,messages:[]});await newer;
 resolve("/api/chats/old-chat",{participants:[{label:"Old buyer"}],messages_available:true,messages:[]});await older;
 assert.match(byId("chat-detail").innerHTML,/New buyer/);
 assert.doesNotMatch(byId("chat-detail").innerHTML,/Old buyer/);
 assert.equal(core.state.selectedChat,"new-chat");
});

test("malformed successful response is not accepted as a completed write",async()=>{
 setup();const write=core.api("/api/example",{method:"POST",body:{}});
 pending.shift().resolve({ok:true,status:200,json:async()=>{throw new SyntaxError("invalid JSON");}});
 await assert.rejects(write,/исход|результат/i);
});

test("competitor recommendations failure does not hide existing watch list",async()=>{
 setup();const competitors=await import("../../bot/miniapp/static/js/screens/competitors.js?v=191");
 const request=competitors.loadCompetitors();
 resolve("/api/competitors",{items:[{id:42,title:"Existing competitor",enabled:true,history:[]}]});
 await new Promise(r=>setTimeout(r,0));
 const failed=pending.findIndex(x=>x.path==="/api/competitors/recommendations");
 assert.notEqual(failed,-1);
 pending.splice(failed,1)[0].resolve({ok:false,status:503,json:async()=>({message:"Recommendations unavailable"})});
 await request;
 assert.match(byId("competitor-watch-list").innerHTML,/Existing competitor|data-toggle-competitor="42"/);
 assert.match(byId("competitor-recommendations").innerHTML,/Недоступ|недоступ|Recommendations unavailable/i);
});

test("account switch cannot race a pending mutation; uncertain switch refreshes from server",async()=>{
 setup();const button=new Element();button.dataset.connectionSwitch="2";switchButtons=[button];core.bindConnectionSwitch();
 const write=core.api("/api/example",{method:"POST",body:{}});
 button.dispatchEvent(new Event("click"));
 assert.equal(pending.filter(x=>x.path==="/api/accounts/active").length,0);
 resolve("/api/example",{ok:true});await write;
 let completed;const done=new Promise(resolve=>completed=resolve);
 core.registerAppAction("bootstrap",()=>{completed();});
 core.state.selectedItemIds.add("old");
 button.dispatchEvent(new Event("click"));
 // Server could already have changed the account before transport failed.
 const switchRequest=pending.find(x=>x.path==="/api/accounts/active");
 pending.splice(pending.indexOf(switchRequest),1)[0].resolve({ok:false,status:504,json:async()=>({message:"timeout"})});
 await done;
 assert.equal(core.state.selectedItemIds.size,0);
 assert.equal(core.state.bootstrap,null);
});

test("server refusal keeps HTTP status and uncertain server failures warn against blind retry",async()=>{
 setup();const refused=core.api("/api/example",{method:"POST",body:{}});
 pending.shift().resolve({ok:false,status:403,json:async()=>({message:"Denied",error:"forbidden"})});
 await assert.rejects(refused,e=>e.status===403&&e.code==="forbidden"&&e.message==="Denied");
 const failed=core.api("/api/example",{method:"POST",body:{}});
 pending.shift().resolve({ok:false,status:504,json:async()=>({message:"Timeout"})});
 await assert.rejects(failed,e=>e.status===504&&/исход операции неизвестен/i.test(e.message));
});

test("external account change detected at bootstrap invalidates old selections",()=>{
 setup();core.state.selectedItemIds.add("old");
 core.applyBootstrap({dashboard:{features:[],connections:[{id:2,active:true}]}});
 assert.equal(core.state.selectedItemIds.size,0);
 assert.equal(core.state.bootstrap.dashboard.connections[0].id,2);
});

test("CRM opens permitted chats first and falls back to buyers when chats are unavailable",async()=>{
  setup(); core.state.crmTab="chats";
  core.state.bootstrap.dashboard.features=["new_messages","new_sales"];
  crm.renderCrm();
  assert.equal(core.state.crmTab,"chats");
  assert.equal(pending[0].path,"/api/chats");
  resolve("/api/chats",{items:[],unread_chats:0});
  await new Promise(r=>setImmediate(r));
  assert.match(byId("crm-content").innerHTML,/Входящие чаты/);
  setup();core.state.crmTab="chats";core.state.bootstrap.dashboard.features=["new_sales"];
  crm.renderCrm();
  assert.equal(core.state.crmTab,"buyers");
  assert.equal(pending[0].path,"/api/buyers?limit=50&offset=0&sort=spent");
  resolve("/api/buyers?limit=50&offset=0&sort=spent",{items:[],total:0,has_next:false});
  await new Promise(r=>setImmediate(r));
  assert.match(byId("crm-content").innerHTML,/База покупателей/);
});
test("inbox eliminates duplicate cursors and overlapping chat IDs",async()=>{
 setup();core.state.selectedChat="";core.state.chats=[{id:"chat1",participants:[]}];core.state.chatCursor="cursor";
 const request=crm.loadChatInbox("cursor",true);
 resolve("/api/chats?cursor=cursor",{items:[{id:"chat1",participants:[]},{id:"chat2",participants:[]}],end_cursor:"cursor",has_next:true,unread_chats:0});await request;
 assert.deepEqual(core.state.chats.map(x=>x.id),["chat1","chat2"]);
 assert.equal(core.state.chatHasNext,false);
});

test("listing wizard discards old category responses and downloads without asking for secrets",async()=>{
 setup();core.state.bootstrap.dashboard.features=["items_list","excel_import_listing"];
 items.renderItems();
 assert.ok(core.view.innerHTML.indexOf('id="items-results"') < core.view.innerHTML.indexOf('class="panel section-spaced studio-import"'));
 assert.match(core.view.innerHTML,/<details[^>]*id="catalog-items-list" open><summary[^>]*>Свернуть список товаров<\/summary><div id="items-results"/);
 assert.ok(core.view.innerHTML.indexOf('id="catalog-items-list"') < core.view.innerHTML.indexOf('class="panel section-spaced studio-import"'));
 assert.match(core.view.innerHTML,/Поиск по всему сохранённому каталогу/);
 assert.match(core.view.innerHTML,/Правила Playerok запрещают автоматическое создание и удаление карточек/);
 resolve("/api/items?status=ALL&page=1",{items:[],page:1});
 resolve("/api/items/organization",{folders:[]});
 await new Promise(r=>setTimeout(r,0));
 const game=byId("listing-game"), category=byId("listing-category"), obtaining=byId("listing-obtaining");
 byId("listing-upload-mode").value="create";
 game.value="old";game.dispatchEvent(new Event("change"));
 game.value="new";game.dispatchEvent(new Event("change"));
 resolve("/api/listing-catalog/games/new/categories?mode=create",{items:[{id:"new-category",label:"New category"}]});
 await new Promise(r=>setTimeout(r,0));
 resolve("/api/listing-catalog/games/old/categories?mode=create",{items:[{id:"old-category",label:"Old category"}]});
 await new Promise(r=>setTimeout(r,0));
 assert.match(category.innerHTML,/New category/);assert.doesNotMatch(category.innerHTML,/Old category/);
 category.value="new-category";category.dispatchEvent(new Event("change"));
 resolve("/api/listing-catalog/categories/new-category/obtaining?mode=create",{items:[{id:"obt",name:"Sale"}]});
 resolve("/api/listing-catalog/categories/new-category/options?mode=create",{items:[]});
 await new Promise(r=>setTimeout(r,0));
 obtaining.value="obt";obtaining.dispatchEvent(new Event("change"));
 resolve("/api/listing-catalog/categories/new-category/data-fields?obtaining_id=obt&mode=create",
  {items:[{id:"login",label:"Логин",type:"ITEM_DATA",input_type:"INPUT",required:true}]});
 await new Promise(r=>setTimeout(r,0));
 assert.match(byId("listing-data-fields").innerHTML,/Логин/);
 assert.doesNotMatch(byId("listing-data-fields").innerHTML,/<input|<textarea/);
 assert.equal(byId("listing-template").disabled,false);
});

const displayPrefs = await import("../../bot/miniapp/static/js/display-prefs.js?v=191");
const tick = () => new Promise(resolve => setImmediate(resolve));
function walletSetup() {
  setup();
  Object.assign(core.state,{sellerTransactions:[],sellerTransactionsCursor:null,sellerTransactionsHasNext:false,
    sellerTransactionsLoading:false,sellerTransactionsLoaded:false,sellerTransactionsStale:false,
    sellerTransactionsTotal:null,sellerTransactionsFilter:"all",walletAutoLoading:false,walletPartial:false,walletCursors:new Set()});
}
const walletPage=(id,next=null)=>({items:[{id,direction:"IN",status:"CONFIRMED",value:10}],
  has_next:next!==null,end_cursor:next});
const reviewPage=(id,next=null)=>({items:[{id,rating:5,status:"APPROVED"}],has_next:next!==null,end_cursor:next});

test("economy is opt-in session state and produces no automatic image src",()=>{
  assert.equal(displayPrefs.isLowData(),false);
  const checkbox=new Element();
  displayPrefs.bindLowDataToggle(checkbox);
  const item={id:"a",name:"Album",photo_url:"https://cdn.playerok.com/p.png"};
  assert.match(items.productMark(item),/src="https:/);
  checkbox.checked=true; checkbox.dispatchEvent(new Event("change"));
  assert.equal(displayPrefs.isLowData(),true);
  assert.doesNotMatch(items.productMark(item),/<img/);
  assert.match(items.productMark(item),/AL/);
  checkbox.checked=false; checkbox.dispatchEvent(new Event("change"));
  assert.doesNotMatch(items.productMark({...item,photo_url:"https://playerok.com.evil.example/p.png"}),/<img/);
});

test("wallet uses compact read-only heading and keeps fee summary above actual transactions",async()=>{
  walletSetup(); core.state.bootstrap.dashboard.wallet_history_available=true;
  wallet.renderWallet();
  assert.match(core.view.innerHTML,/Только просмотр операций Playerok: без платежей, вывода и изменения баланса/);
  assert.doesNotMatch(core.view.innerHTML,/class="wallet-intro panel"/);
  assert.equal(pending[0].path,"/api/seller/transactions");
  resolve("/api/seller/transactions",{items:[{id:"tx",direction:"IN",status:"CONFIRMED",operation:"SELL",value:250,fee:12}],has_next:false});
  await tick();
  const html=byId("seller-transactions-content").innerHTML;
  assert.match(html,/wallet-fees-kpi/);
  assert.match(html,/12 ₽/);
  assert.ok(html.indexOf("wallet-fees-kpi")<html.indexOf("wallet-transaction-main"));
  assert.equal(pending.length,0);
});
test("economy wallet defaults to one page and manual continuation loads one more",async()=>{
  walletSetup();displayPrefs.setLowData(true);
  try {
    const first=wallet.loadWalletHistory();resolve("/api/seller/transactions",walletPage("a","b"));await first;
    assert.equal(pending.length,0);
    assert.match(byId("seller-transactions-content").innerHTML,/История неполная/);
    const more=wallet.loadWalletHistory(true);resolve("/api/seller/transactions?cursor=b",walletPage("b","c"));await more;
    assert.equal(pending.length,0); assert.deepEqual(core.state.sellerTransactions.map(x=>x.id),["a","b"]);
  } finally {displayPrefs.setLowData(false);}
});

test("normal wallet preloads and enabling economy stops after in-flight page",async()=>{
  walletSetup();displayPrefs.setLowData(false);
  try {
    const all=wallet.loadWalletHistory();resolve("/api/seller/transactions",walletPage("a","b"));await tick();
    assert.equal(pending[0].path,"/api/seller/transactions?cursor=b");
    displayPrefs.setLowData(true);resolve("/api/seller/transactions?cursor=b",walletPage("b","c"));await all;
    assert.equal(pending.length,0);assert.equal(core.state.sellerTransactionsHasNext,true);
  } finally {displayPrefs.setLowData(false);}
});

test("economy reviews stop at one page even when observer exists; manual continuation works",async()=>{
  setup();displayPrefs.setLowData(true);
  let observers=0;globalThis.IntersectionObserver=class {constructor(){observers++;} observe(){} disconnect(){}};
  try {
    const first=wallet.loadSellerReviews();resolve("/api/seller/reviews",reviewPage("a","b"));await first;
    assert.equal(pending.length,0);assert.equal(observers,0);
    assert.match(byId("seller-reviews-content").innerHTML,/История отзывов неполная/);
    const more=wallet.loadSellerReviews(true); resolve("/api/seller/reviews?cursor=b",reviewPage("b","c")); await more;
    assert.equal(pending.length,0);assert.equal(observers,0);assert.deepEqual(core.state.sellerReviews.map(x=>x.id),["a","b"]);
  } finally {delete globalThis.IntersectionObserver; displayPrefs.setLowData(false);}
});

test("three-page normal wallet makes three GETs; economy makes one by default",async()=>{
  walletSetup();displayPrefs.setLowData(false);
  const normal=wallet.loadWalletHistory();
  resolve("/api/seller/transactions",walletPage("a","b"));await tick();
  resolve("/api/seller/transactions?cursor=b",walletPage("b","c"));await tick();
  resolve("/api/seller/transactions?cursor=c",walletPage("c"));await normal;
  assert.equal(core.state.sellerTransactions.length,3);
  walletSetup();displayPrefs.setLowData(true);
  try {
    const compact=wallet.loadWalletHistory();
    resolve("/api/seller/transactions",walletPage("a","b"));await compact;
    assert.equal(pending.length,0);assert.equal(core.state.sellerTransactions.length,1);
  } finally {displayPrefs.setLowData(false);}
});

test("economy wallet discards late response on account change without another GET",async()=>{
  walletSetup();displayPrefs.setLowData(true);
  try {
    const old=wallet.loadWalletHistory();
    core.applyBootstrap({dashboard:{features:[],connections:[{id:2,active:true}]}});
    resolve("/api/seller/transactions",walletPage("old","next"));await old;
    assert.equal(pending.length,0);assert.deepEqual(core.state.sellerTransactions,[]);
  } finally {displayPrefs.setLowData(false);}
});

test("cached search is read-only, local-only and escapes cached names",async()=>{
 setup();core.state.items=[{id:"live"}];core.state.selectedItemIds.add("live");
 byId("cached-search-query").value="abc";
 const search=items.loadCachedItems();
 assert.deepEqual(pending.map(x=>x.path),["/api/items/cached-search?connection_id=1&q=abc"]);
 resolve(pending[0].path,{connection_id:1,items:[{id:"abc",name:"<script>bad</script>",status:"APPROVED",price:1}],cached_count:51,truncated:true,
   catalog_observations:{as_of:"2026-12-01T12:00:00Z",age_window_seconds:1800,recent_count:2,older_count:48,unknown_count:1,
     oldest_at:"2026-11-01T12:00:00Z",newest_at:"2026-12-01T12:00:00Z",current_coverage:"unknown",last_attempt:"unknown"}});
 await search;
 const markup=byId("cached-search-results").innerHTML;
 assert.match(markup,/&lt;script&gt;/);
 assert.match(markup,/неполным/);
 assert.match(markup,/Первые 50/);
 assert.match(markup,/до 30 мин — 2, старше — 48, время неизвестно — 1/);
 assert.match(markup,/Последняя попытка синхронизации и текущее покрытие неизвестны/);
 assert.equal(pending.length,0);
 assert.doesNotMatch(markup,/data-item-select|<button/);
 assert.deepEqual(core.state.items.map(x=>x.id),["live"]);
 assert.deepEqual([...core.state.selectedItemIds],["live"]);
});

const operationsScreen=await import("../../bot/miniapp/static/js/screens/operations.js?v=194");
test("operation diagnostics presents actionable problems and defers raw counters",()=>{
  setup();const box=byId("control-center-state");
  operationsScreen.renderControlCenter(box,{snapshot_available:true,snapshot:{connection_status:"🟢 активно",delivery_attention:2,price_failed:1},incidents:[],warnings:[]});
  const html=box.innerHTML, index=html.indexOf('id="control-technical-details"');
  assert.ok(index>0);
  const important=html.slice(0,index), technical=html.slice(index);
  assert.match(important,/Требует внимания/);
  assert.match(important,/Выдачи, требующие проверки/);
  assert.match(important,/не повторяйте выдачу/);
  assert.match(important,/Ошибки изменения цен/);
  assert.doesNotMatch(important,/Фоновые задания|Неуспешные записи в журнале/);
  assert.match(technical,/Фоновые задания/);
  operationsScreen.renderControlCenter(box,{snapshot_available:false,warnings:["Сервис недоступен"]});
  assert.match(box.innerHTML,/Проверьте подключение Playerok/);
  assert.doesNotMatch(box.innerHTML,/Нет активных предупреждений|инцидентов не обнаружено/);
  operationsScreen.renderControlCenter(box,{snapshot_available:true,snapshot:{connection_status:"🟡 ожидает подключения"}});
  assert.match(box.innerHTML,/Проверка пока неполная/);
  assert.doesNotMatch(box.innerHTML,/Требует внимания/);
});
test("automation tab exposes existing rules first; history and legacy rules load only on demand",async()=>{
  setup();core.state.bootstrap={dashboard:{features:["automation_repeat","edit_items","relist_expired","recreate_items","excel_import_listing"],connections:[{id:1,active:true,status:"active"}]}};
  operationsScreen.renderOperations();
  const html=core.view.innerHTML;
  assert.ok(html.indexOf('id="automation-list"')<html.indexOf('id="operations-advanced"'));
  assert.ok(html.indexOf('id="price-queue"')<html.indexOf('id="operations-advanced"'));
  assert.match(html,/<details class="section-spaced studio-card-details"><summary class="section-title">Создать новое правило/);
  assert.match(html,/<details class="panel studio-other-actions" id="operations-advanced">/);
  assert.match(html,/Автоматическая замена запрещена правилами Playerok/);
  assert.deepEqual(pending.map(x=>[x.path,x.opts.method]),[["/api/operations","GET"],["/api/automations","GET"],["/api/price-queue","GET"]]);
  const hist=byId("workflow-history-details"), legacy=byId("listing-rules-details");
  hist.open=true;hist.dispatchEvent(new Event("toggle"));
  legacy.open=true;legacy.dispatchEvent(new Event("toggle"));
  assert.deepEqual(pending.slice(3).map(x=>[x.path,x.opts.method]),[["/api/automations/history","GET"],["/api/listing-rules","GET"]]);
  hist.open=false;hist.dispatchEvent(new Event("toggle"));
  hist.open=true;hist.dispatchEvent(new Event("toggle"));
  assert.equal(pending.filter(x=>x.path==="/api/automations/history").length,1);
  // Do not build real rules in the mock; settle all read requests explicitly.
  while(pending.length)pending.shift().resolve({ok:false,status:403,json:async()=>({message:"fixture denied"})});
  await new Promise(r=>setImmediate(r));
});

const toolsScreen=await import("../../bot/miniapp/static/js/screens/tools.js?v=193");
const worklist=await import("../../bot/miniapp/static/js/deal-worklist.js?v=191");
const worklistDashboard=cid=>({dashboard:{features:["sales_stats"],deal_worklist_available:true,connections:[{id:cid,active:true,status:"active"}]}});
const worklistPage=(cid,name)=>({version:1,connection_id:cid,read_only:true,as_of:"2026-12-01T12:00:00Z",coverage:"local_history_unknown",
  deadline:"unknown",payment_time:"unknown",order:"local_insert",groups:[
    {status:"PAID",local_count:31,shown_count:1,truncated:true,items:[{deal_id:"d1",item_name:name,first_recorded_at:"2026-12-01T11:00:00Z"}]},
    {status:"SENT",local_count:1,shown_count:1,truncated:false,items:[{deal_id:"d2",item_name:"Sent",first_recorded_at:null}]}
  ]});

test("tools entry keeps legacy deadline panel and loads observed worklist only on explicit tap",async()=>{
  setup();core.state.bootstrap=worklistDashboard(1);
  toolsScreen.renderTools();
  assert.match(core.view.innerHTML,/В исторических данных источник времени оплаты не всегда подтверждён/);
  assert.match(core.view.innerHTML,/Сохранённые заказы/);
  assert.deepEqual(pending.map(x=>x.path),["/api/seller-tools/deadlines"]);
  assert.match(core.view.innerHTML,/<details class="section-spaced studio-card-details" open>/);
  assert.ok(core.view.innerHTML.indexOf('id="observed-worklist-load"') < core.view.innerHTML.indexOf('id="deadlines-content"'));
  assert.match(core.view.innerHTML,/<details class="panel studio-other-actions" id="tools-advanced">/);
  const heatmap=byId("tools-heatmap-details"), reviews=byId("tools-reviews-details");
  heatmap.open=true; heatmap.dispatchEvent(new Event("toggle"));
  reviews.open=true; reviews.dispatchEvent(new Event("toggle"));
  assert.deepEqual(pending.map(x=>x.path).sort(),["/api/seller-tools/deadlines","/api/seller-tools/heatmap?days=30","/api/seller/reviews"].sort());
  heatmap.open=false; heatmap.dispatchEvent(new Event("toggle"));
  heatmap.open=true; heatmap.dispatchEvent(new Event("toggle"));
  assert.equal(pending.filter(x=>x.path.includes("heatmap")).length,1);
  resolve("/api/seller-tools/deadlines",{items:[],active_paid:0,verified:0,urgent:0,overdue:0});
  resolve("/api/seller-tools/heatmap?days=30",{available:false});
  resolve("/api/seller/reviews",{items:[],has_next:false});
  await new Promise(r=>setImmediate(r));
  byId("observed-worklist-load").dispatchEvent(new Event("click"));
  assert.deepEqual(pending.map(x=>[x.path,x.opts.method]),[["/api/seller-tools/worklist?connection_id=1","GET"]]);
  assert.equal(pending[0].opts.headers.Authorization,"tma test");
  resolve(pending[0].path,worklistPage(1,"<script>unsafe</script>"));
  await new Promise(r=>setImmediate(r));
  const html=byId("observed-worklist-result").innerHTML;
  assert.match(html,/&lt;script&gt;/);
  assert.match(html,/Время оплаты и фактический срок не подтверждены/);
  assert.match(html,/Первое локальное сохранение \(в т.ч. импорт\)/);
  assert.match(html,/список ограничен/);
  assert.match(html,/SENT · отмечены отправленными/);
  assert.match(html,/data-checklist-deal="d1" data-checklist-status="PAID"/);
  assert.doesNotMatch(html,/Просрочен|Осталось|data-confirm|data-refund|data-send/);
});

test("observed worklist rejects old-store or mismatched responses and hides ungranted entry",async()=>{
  setup();core.state.bootstrap=worklistDashboard(1);
  const old=worklist.loadObservedWorklist();
  core.applyBootstrap(worklistDashboard(2));
  resolve("/api/seller-tools/worklist?connection_id=1",worklistPage(1,"old"));
  await old;
  assert.doesNotMatch(byId("observed-worklist-result").innerHTML,/old/);
  const wrong=worklist.loadObservedWorklist();
  resolve("/api/seller-tools/worklist?connection_id=2",worklistPage(1,"wrong store"));
  await wrong;
  assert.doesNotMatch(byId("observed-worklist-result").innerHTML,/wrong store/);
  assert.match(byId("observed-worklist-result").textContent,/Некорректный ответ/);
  core.state.bootstrap.dashboard.deal_worklist_available=false;
  assert.equal(worklist.observedWorklistMarkup(),"");
  await worklist.loadObservedWorklist();
  assert.equal(pending.length,0);
});

test("cache observation age is not completeness and empty or malformed scope stays unknown",()=>{
  const data={items:[],cached_count:0,truncated:false,catalog_observations:{as_of:"2026-12-01T12:00:00Z",age_window_seconds:1800,
    recent_count:0,older_count:0,unknown_count:0,oldest_at:null,newest_at:null,current_coverage:"unknown",last_attempt:"unknown"}};
  const empty=items.renderCachedSearch(data);
  assert.match(empty,/Нет записей с подтверждённым временем наблюдения/);
  assert.match(empty,/Отсутствие результата не означает отсутствие товара/);
  assert.match(empty,/текущее покрытие неизвестны/);
  data.catalog_observations.recent_count=1;
  assert.doesNotMatch(items.renderCachedSearch(data),/Возраст записей кэша/);
});

test("contextual buyer responses use only explicit safe order facts, never credentials", () => {
  assert.match(crm.makeBuyerDraft("clarify", {item_name: "Steam 500 RUB"}), /Steam 500 RUB/);
  assert.match(crm.makeBuyerDraft("problem", {item_name: "https://external.example"}), /по вашей покупке/);
  assert.doesNotMatch(crm.makeBuyerDraft("clarify", {item_name: "0123456789ABCDEFGHijklmnopqr"}), /0123456789/);
  assert.equal(crm.makeBuyerDraft("receipt", {status: "PAID", item_name: "Steam"}), null);
  assert.match(crm.makeBuyerDraft("receipt", {status: "SENT", item_name: "Steam"}), /Steam/);
  assert.equal(crm.makeBuyerDraft("receipt", null), null);
  assert.equal(crm.makeBuyerDraft("unknown", null), null);
});

test("late buyer conversation cannot overwrite a new conversation", async () => {
  setup();
  const box = new Element();
  const old = crm.openBuyerConversation(box, "old", 1);
  const next = crm.openBuyerConversation(box, "new", 1);
  resolve("/api/buyers/new/conversation?connection_id=1", {history:[{item_name:"new-order", status:"PAID"}], messages:[]});
  await next;
  resolve("/api/buyers/old/conversation?connection_id=1", {history:[{item_name:"old-order", status:"PAID"}], messages:[]});
  await old;
  assert.match(box.innerHTML, /new-order/);
  assert.doesNotMatch(box.innerHTML, /old-order/);
});

test("seller-entered scenario calculates exact break-even and weighted hourly contribution", async () => {
  const tools = await import("../../bot/miniapp/static/js/screens/tools.js?v=193");
  assert.deepEqual(tools.breakEvenScenario("3000", "150", "1500"), {status:"ok", break_even_orders:20, goal_orders:30});
  assert.deepEqual(tools.breakEvenScenario("0", "0,01", "0"), {status:"ok", break_even_orders:0, goal_orders:0});
  assert.deepEqual(tools.breakEvenScenario("0.3", "0.10", "0.01"), {status:"ok",break_even_orders:3,goal_orders:4});
  assert.deepEqual(tools.breakEvenScenario("", "150", "500"), {status:"unknown"});
  assert.deepEqual(tools.breakEvenScenario("3000", "0", "100"), {status:"nonpositive"});
  assert.deepEqual(tools.breakEvenScenario("3000", "-1", "100"), {status:"nonpositive"});
  assert.deepEqual(tools.breakEvenScenario("3e3", "150", "100"), {status:"unknown"});
  assert.deepEqual(tools.breakEvenScenario("-3000", "150", "100"), {status:"unknown"});
  assert.deepEqual(tools.activeHourScenario("400", "100"), {status:"ok", contribution_per_hour:240});
  assert.deepEqual(tools.activeHourScenario("200", "90"), {status:"ok", contribution_per_hour:133.33});
  assert.deepEqual(tools.activeHourScenario("-200", "90"), {status:"ok", contribution_per_hour:-133.33});
  assert.deepEqual(tools.activeHourScenario("0", "60"), {status:"ok", contribution_per_hour:0});
  assert.deepEqual(tools.activeHourScenario("", "60"), {status:"unknown"});
  assert.deepEqual(tools.activeHourScenario("200", "0"), {status:"unknown"});
});

test("scenario UI calculates locally and clears stale results when assumptions change", async () => {
  setup();
  const tools = await import("../../bot/miniapp/static/js/screens/tools.js?v=193");
  tools.bindBusinessScenarios();
  byId("scenario-fixed").value = "3000";
  byId("scenario-contribution").value = "150";
  byId("scenario-target").value = "1500";
  byId("scenario-break-even").dispatchEvent(new Event("click"));
  assert.match(byId("scenario-break-even-result").textContent, /20 заказов.*30 заказов/);
  byId("scenario-target").dispatchEvent(new Event("input"));
  assert.equal(byId("scenario-break-even-result").textContent, "");
  byId("scenario-hour-contribution").value = "400";
  byId("scenario-hours-minutes").value = "100";
  byId("scenario-hour").dispatchEvent(new Event("click"));
  assert.match(byId("scenario-hour-result").textContent, /240 ₽/);
  assert.equal(pending.length, 0);
});

test("SKU economics is rendered as an explicitly incomplete covered subtotal", async () => {
  const mod = await import("../../bot/miniapp/static/js/screens/analytics.js?v=194");
  const html = mod.renderSkuEconomics({available:true,total_items:1,items:[{
    item_id:"i",name:"<script>name</script>",sales:3,refunds:1,known_contribution:100,
    covered_count:2,gross:null,fee:null,credit:null,cost:null,gross_count:1,
    fee_count:1,credit_count:2,cost_count:2
  }]});
  assert.match(html,/100 ₽.*2 из 3/);
  assert.match(html,/&lt;script&gt;/);
  assert.doesNotMatch(html,/<script>/);
  assert.match(html,/возвраты: 1/);
  assert.match(mod.renderSkuEconomics({available:false}),/меньший период/);
});

test("SKU read uses exact selected store and ignores stale reads", async () => {
  setup();
  const mod=await import("../../bot/miniapp/static/js/screens/analytics.js?v=194");
  const old=mod.loadSkuEconomics(7), next=mod.loadSkuEconomics(30);
  resolve("/api/finance/sku?days=30&connection_id=1",{connection_id:1,period_days:30,
    available:true,total_items:1,items:[{name:"new",item_id:"i",sales:1}]});
  await next;
  resolve("/api/finance/sku?days=7&connection_id=1",{connection_id:1,period_days:7,
    available:true,total_items:1,items:[{name:"old",item_id:"i",sales:1}]});
  await old;
  assert.match(byId("sku-economics-content").innerHTML,/new/);
  assert.doesNotMatch(byId("sku-economics-content").innerHTML,/old/);
});

test("support snapshot checks current scope, previews exact text and only copies on click", async () => {
  setup();
  const account=await import("../../bot/miniapp/static/js/screens/account.js?v=191");
  const container=new Element(), els=new Map();
  container.querySelector=key=>{ if(!els.has(key)) els.set(key,new Element()); return els.get(key); };
  const clipboard=[];
  window.navigator={clipboard:{writeText:async text=>clipboard.push(text)}};
  const wrong=account.loadSupportSnapshot(container,1);
  resolve("/api/diagnostics/support?connection_id=1",{connection_id:2,schema:1,text:"foreign"});
  await wrong;
  assert.doesNotMatch(container.innerHTML,/foreign/);
  const read=account.loadSupportSnapshot(container,1);
  resolve("/api/diagnostics/support?connection_id=1",{connection_id:1,schema:1,text:"safe local metadata"});
  await read;
  assert.equal(els.get("[data-support-preview]").value,"safe local metadata");
  assert.deepEqual(clipboard,[]);
  els.get("[data-support-copy]").dispatchEvent(new Event("click"));
  await Promise.resolve();
  assert.deepEqual(clipboard,["safe local metadata"]);
  assert.equal(pending.length,0);
});

test("SKU previous-period comparison is explicit and does not invent unmatched zero", async () => {
  setup();
  const mod=await import("../../bot/miniapp/static/js/screens/analytics.js?v=194");
  const promise=mod.loadSkuEconomics(30,true);
  resolve("/api/finance/sku?days=30&connection_id=1&compare=1",{
    connection_id:1,period_days:30,available:true,total_items:1,
    comparison:{available:true,matched_items:0,excluded_items:1,previous_only_items:1,known_matched_delta:null},
    items:[{item_id:"new",name:"New",sales:1,refunds:0,covered_count:1,known_contribution:200,
           contribution_delta:null}]});
  await promise;
  assert.match(byId("sku-economics-content").innerHTML,/не сопоставлено: 1/);
  assert.match(byId("sku-economics-content").innerHTML,/Нет сопоставимых/);
});

test("deal evidence is explicit, exact-store and copies only after owner click", async () => {
  setup();
  core.state.bootstrap=worklistDashboard(1);
  const mod=await import("../../bot/miniapp/static/js/deal-worklist.js?v=191");
  const box=byId("deal-evidence-result"), controls=new Map();
  box.querySelector=key=>{if(!controls.has(key))controls.set(key,new Element());return controls.get(key);};
  const copied=[];
  window.navigator={clipboard:{writeText:async text=>copied.push(text)}};
  const old=mod.loadDealEvidence("d1"), current=mod.loadDealEvidence("d2");
  resolve("/api/seller-tools/deal-evidence?connection_id=1&deal_id=d2",
          {version:1,connection_id:1,deal_id:"d2",read_only:true,text:"local observed d2"});
  await current;
  resolve("/api/seller-tools/deal-evidence?connection_id=1&deal_id=d1",
          {version:1,connection_id:1,deal_id:"d1",read_only:true,text:"old"});
  await old;
  assert.equal(controls.get("[data-evidence-preview]").value,"local observed d2");
  assert.deepEqual(copied,[]);
  controls.get("[data-evidence-copy]").dispatchEvent(new Event("click"));
  await Promise.resolve();
  assert.deepEqual(copied,["local observed d2"]);
  await mod.loadDealEvidence("bad&ref");
  assert.equal(pending.length,0);
});

test("owner portfolio renders observed coverage, unknown stores and nothing actionable", async () => {
  setup();
  const screen=await import("../../bot/miniapp/static/js/screens/analytics.js?v=194");
  core.state.bootstrap.dashboard.portfolio_coverage_available=true;
  const result=screen.loadAccountsAnalytics(30);
  const request=pending[0];
  assert.equal(request.path,"/api/analytics/portfolio?days=30");
  assert.equal(request.opts.method,"GET");
  resolve(request.path,{version:1,source:"local_deals",coverage:"observed_only",currency:"RUB",
    currency_basis:"local_model",period_days:30,start_at:"2026-11-01T00:00:00Z",end_at:"2026-12-01T00:00:00Z",
    timezone:"Asia/Bishkek",profit_available:true,truncated:false,
    accounts:[{connection_id:1,label:"<script>shop</script>",status:"observed",observation:{
      observed_sales:3,gross_count:1,gross:null,credit_known_count:2,cost_known_count:1,
      contribution_known_count:1,known_contribution:50,observed_refunds:1,refund_value_count:0,recorded_refund_value:null}},
      {connection_id:2,label:"Other",status:"unverified",observation:null}],
    aggregate:{observed_stores:1,listed_stores:2,observed_sales:3,gross:null,contribution:null}});
  await result;
  const html=byId("accounts-analytics-content").innerHTML;
  assert.match(html,/Известный вклад по 1 из 3 продаж/);
  assert.match(html,/50 ₽/);
  assert.match(html,/Подключение не подтверждено/);
  assert.match(html,/полнота истории/i);
  assert.match(html,/&lt;script&gt;shop/);
  assert.doesNotMatch(html,/<script>|<button|data-connection-switch/);
  assert.equal(pending.length,0);
  assert.equal(core.state.bootstrap.dashboard.connections[0].id,1);
});

test("owner portfolio stale period is discarded, team route is unchanged",async()=>{
  setup();
  const screen=await import("../../bot/miniapp/static/js/screens/analytics.js?v=194");
  core.state.bootstrap.dashboard.portfolio_coverage_available=true;
  const old=screen.loadAccountsAnalytics(7),current=screen.loadAccountsAnalytics(30);
  const payload={version:1,source:"local_deals",coverage:"observed_only",currency:"RUB",
    currency_basis:"local_model",period_days:30,start_at:"2026-11-01T00:00:00Z",end_at:"2026-12-01T00:00:00Z",
    timezone:"UTC",profit_available:false,accounts:[],aggregate:{observed_sales:null,observed_stores:0,listed_stores:0}};
  resolve("/api/analytics/portfolio?days=30",payload);await current;
  const html=byId("accounts-analytics-content").innerHTML;
  assert.match(html,/Итоги неизвестны/);
  resolve("/api/analytics/portfolio?days=7",{...payload,period_days:7,start_at:"old-shop"});await old;
  assert.equal(byId("accounts-analytics-content").innerHTML,html);
  core.state.bootstrap.dashboard.portfolio_coverage_available=false;
  const legacy=screen.loadAccountsAnalytics(30);
  resolve("/api/analytics/accounts?days=30",{accounts:[],aggregate:{sales_count:2,revenue:100},note:"legacy"});
  await legacy;
  assert.match(byId("accounts-analytics-content").innerHTML,/legacy/);
  assert.doesNotMatch(byId("accounts-analytics-content").innerHTML,/Итоги неизвестны/);
});

test("local finance and portfolio are accessible before opt-in catalog job finishes or fails",async()=>{
  setup();
  const screen=await import("../../bot/miniapp/static/js/screens/analytics.js?v=194");
  core.state.bootstrap.dashboard.portfolio_coverage_available=true;
  core.state.bootstrap.dashboard.connections.push({id:2,status:"pending"});
  screen.renderAnalytics();
  assert.match(core.view.innerHTML,/id="accounts-analytics-section"/);
  assert.equal(pending.length,1);
  assert.equal(pending[0].path,"/api/finance?days=30");
  assert.ok(core.view.innerHTML.indexOf('id="finance-content"') < core.view.innerHTML.indexOf('id="analytics-advanced"'));
  resolve("/api/finance?days=30",{...finance(987),profit:{net_count:1,net_profit:155}});
  await new Promise(r=>setTimeout(r,0));
  assert.match(byId("finance-content").innerHTML,/155 ₽/);
  const section=byId("accounts-analytics-section");
  byId("accounts-analytics-period").value="30";
  section.open=true;
  section.dispatchEvent(new Event("toggle"));
  assert.equal(pending.length,1);
  assert.equal(pending[0].path,"/api/analytics/portfolio?days=30");
  const advanced=byId("analytics-advanced");
  advanced.open=true;advanced.dispatchEvent(new Event("toggle"));
  assert.equal(pending.length,2);
  const live=pending.pop();
  assert.equal(live.path,"/api/analytics/jobs");
  live.resolve({ok:false,status:403,json:async()=>({message:"Unavailable fixture"})});
  resolve("/api/analytics/portfolio?days=30",{version:1,source:"local_deals",coverage:"observed_only",
    currency:"RUB",currency_basis:"local_model",period_days:30,start_at:"2026-11-01T00:00:00Z",end_at:"2026-12-01T00:00:00Z",
    timezone:"UTC",profit_available:false,accounts:[],aggregate:{observed_sales:null,observed_stores:0,listed_stores:0}});
  await new Promise(r=>setTimeout(r,0));
  assert.match(byId("accounts-analytics-content").innerHTML,/Итоги неизвестны/);
  assert.match(core.view.innerHTML,/id="accounts-analytics-section"/);
  assert.equal(pending.length,0);
});

test("manual checklist reuses exact read, requires unchanged observed PAID/SENT, and has no action API", async () => {
  setup(); core.state.bootstrap=worklistDashboard(1);
  const mod=await import("../../bot/miniapp/static/js/deal-worklist.js?v=191");
  const box=byId("manual-checklist-result");
  let fields=Array.from({length:5},()=>new Element()), progress=new Element();
  box.querySelectorAll=key=>key==="[data-manual-step]"?fields:[];
  box.querySelector=key=>key==="[data-manual-progress]"?progress:null;
  const read=mod.loadManualChecklist("d1","PAID");
  assert.equal(pending.length,1);
  assert.equal(pending[0].opts.method,"GET");
  assert.equal(pending[0].path,"/api/seller-tools/deal-evidence?connection_id=1&deal_id=d1");
  resolve(pending[0].path,{version:1,connection_id:1,deal_id:"d1",read_only:true,observed_status:"PAID"});
  await read;
  assert.match(box.innerHTML,/Сохранённый статус: PAID/);
  assert.match(box.innerHTML,/не актуальный статус Playerok/);
  assert.match(box.innerHTML,/type="checkbox"/);
  for(const field of fields) { field.checked=true; field.dispatchEvent(new Event("change")); }
  assert.match(progress.textContent,/Отмечено 5 из 5. Не подтверждает выполнение/);
  assert.equal(pending.length,0);
  const changed=mod.loadManualChecklist("d1","PAID");
  resolve(pending[0].path,{version:1,connection_id:1,deal_id:"d1",read_only:true,observed_status:"CONFIRMED"});
  await changed;
  assert.match(box.textContent,/статус изменились/);
  await mod.loadManualChecklist("d1","UNKNOWN");
  assert.equal(pending.length,0);
});

test("manual checklist drops stale read on store switch/refresh and never uses wrong record", async () => {
  setup(); core.state.bootstrap=worklistDashboard(1);
  const mod=await import("../../bot/miniapp/static/js/deal-worklist.js?v=191");
  const box=byId("manual-checklist-result");
  const data=(cid,deal,observed_status="SENT")=>({version:1,connection_id:cid,deal_id:deal,read_only:true,observed_status});
  const older=mod.loadManualChecklist("d1","SENT");
  const newer=mod.loadManualChecklist("d2","SENT");
  resolve("/api/seller-tools/deal-evidence?connection_id=1&deal_id=d2",data(1,"d2"));
  await newer;
  resolve("/api/seller-tools/deal-evidence?connection_id=1&deal_id=d1",data(1,"d1"));
  await older;
  assert.match(box.innerHTML,/проверка сделки d2/);
  assert.doesNotMatch(box.innerHTML,/проверка сделки d1/);
  const mismatch=mod.loadManualChecklist("d3","SENT");
  resolve("/api/seller-tools/deal-evidence?connection_id=1&deal_id=d3",data(1,"d2"));
  await mismatch;
  assert.match(box.textContent,/Запись или локальный статус изменились/);
  const late=mod.loadManualChecklist("d1","SENT");
  const refresh=mod.loadObservedWorklist();
  resolve("/api/seller-tools/deal-evidence?connection_id=1&deal_id=d1",data(1,"d1")); await late;
  resolve("/api/seller-tools/worklist?connection_id=1",worklistPage(1,"example")); await refresh;
  assert.equal(box.textContent,"");
  const switchRead=mod.loadManualChecklist("d1","SENT");
  core.applyBootstrap(worklistDashboard(2));
  resolve("/api/seller-tools/deal-evidence?connection_id=1&deal_id=d1",data(1,"d1"));
  await switchRead;
  assert.doesNotMatch(box.innerHTML,/проверка сделки d1/);
});

test("manual key expiry distinguishes unknown and past date without remote validity claims", async () => {
  const account=await import("../../bot/miniapp/static/js/screens/account.js?v=191");
  assert.match(account.keyLifecycleNote({mode:"unknown"}), /неизвестен/);
  assert.match(account.keyLifecycleNote({mode:"no_expiry"}), /бессрочный.*не подтверждал/);
  assert.match(account.keyLifecycleNote({mode:"date",days_remaining:-1}), /дата уже прошла/);
  assert.match(account.keyLifecycleNote({mode:"date",days_remaining:4}), /4 дн.*не проверка/);
});

test("key lifecycle fetch is read only and saving exact manual metadata requires a click", async () => {
  setup();const mod=await import("../../bot/miniapp/static/js/screens/account.js?v=191");
  const box=new Element(), nodesLocal=new Map();
  box.querySelector=key=>{if(!nodesLocal.has(key))nodesLocal.set(key,new Element());return nodesLocal.get(key);};
  const token="a".repeat(64);
  const loading=mod.loadKeyLifecycle(box,1);
  assert.deepEqual(pending.map(x=>[x.path,x.opts.method]),[["/api/accounts/key-lifecycle?connection_id=1","GET"]]);
  resolve("/api/accounts/key-lifecycle?connection_id=1",{connection_id:1,actual_expiry_verified:false,mode:"unknown",
    expiry_date:null,generation:token,revision:0});
  await loading;
  assert.equal(pending.length,0);
  nodesLocal.get("[data-key-mode]").value="date";
  nodesLocal.get("[data-key-date]").value="2026-12-31";
  nodesLocal.get("[data-key-save]").dispatchEvent(new Event("click"));
  assert.equal(pending[0].opts.method,"POST");
  assert.deepEqual(JSON.parse(pending[0].opts.body),{connection_id:1,generation:token,revision:0,mode:"date",expiry_date:"2026-12-31"});
  resolve("/api/accounts/key-lifecycle",{connection_id:1,actual_expiry_verified:false,mode:"date",
    expiry_date:"2026-12-31",generation:token,revision:1,days_remaining:2});
  await new Promise(r=>setImmediate(r));
  assert.equal(pending.length,0);
});

test("promotion manual review never treats unknown, excluded or old events as eligible", async () => {
  const tools=await import("../../bot/miniapp/static/js/screens/tools.js?v=193");
  const review=tools.promotionRefundReview;
  assert.deepEqual(review("admin_block","2026-12-01","no","confirmed","2026-12-10"),
    {status:"manual_review",review_by:"2026-12-30",elapsed_days:9});
  assert.equal(review("deal_refund","2026-12-01","yes","confirmed","2026-12-10").status,"excluded");
  assert.equal(review("unknown","2026-12-01","no","confirmed","2026-12-10").status,"unknown");
  assert.equal(review("deal_refund","2026-12-01","unknown","confirmed","2026-12-10").status,"unknown");
  assert.equal(review("admin_block","2026-12-01","no","unknown","2026-12-10").status,"unknown");
  assert.equal(review("admin_block","2026-02-30","no","confirmed","2026-12-10").status,"unknown");
  assert.equal(review("admin_block","2026-12-20","no","confirmed","2026-12-10").status,"unknown");
  assert.equal(review("admin_block","2026-12-01","no","confirmed","2026-12-31").status,"window_check");
  setup();
  tools.bindPromotionRefundReview();
  byId("promo-review-event").value="admin_block";
  byId("promo-review-calculate").dispatchEvent(new Event("click"));
  assert.match(byId("promo-review-result").textContent,/Недостаточно/);
  assert.equal(pending.length,0);
});

test("exact cached card comparison shows observed records, no currency or current-event claim", () => {
  const data={items:[{id:"abc",name:"Item",status:"APPROVED",price:25}],cached_count:1,
    record_comparison:{item_id:"abc",source:"local_raw_snapshots",state:"compared",
      previous_at:"2026-12-01T12:00:00Z",latest_at:"2026-12-01T13:00:00Z",
      price:{state:"changed",previous:0,latest:25},status:{state:"unknown"}}};
  const markup=items.renderCachedSearch(data);
  assert.match(markup,/Сравнить две сохранённые записи/);
  assert.match(markup,/0 → 25 · отличается/);
  assert.match(markup,/нет сопоставимых данных/);
  assert.match(markup,/Валюта в этих снимках не записана/);
  assert.doesNotMatch(markup,/data-item-select|<button/);
  data.record_comparison.item_id="different";
  assert.doesNotMatch(items.renderCachedSearch(data),/Сравнить две/);
});

const plan=await import("../../bot/miniapp/static/js/cash-plan.js?v=191");
test("cash plan sums exact cents and compares planned receipts with none", () => {
  const result=plan.cashPlan({horizon:7,opening:"1000",reserve:"200",flows:[
    {day:2,kind:"expense",amount:"850,01"},
    {day:3,kind:"income",amount:"500.20"},
    {day:4,kind:"expense",amount:"100.19"}
  ]});
  assert.deepEqual(result.base,{end:55000,minimum:14999,firstBelow:2,missing:5001});
  assert.deepEqual(result.conservative,{end:4980,minimum:4980,firstBelow:2,missing:15020});
  assert.equal(result.rows.length,7);
  assert.equal(result.rows[2].income,50020);
  const output=plan.cashPlanResult(result);
  assert.match(output,/Базовый план/); assert.match(output,/Консервативный план/);
  assert.match(output,/день 2/); assert.match(output,/реальные даты зачисления/);
});
test("cash plan distinguishes no inputs, zero, initial reserve deficit, and malformed rows", () => {
  const base={horizon:14,opening:"0",reserve:"10",flows:[]};
  const result=plan.cashPlan(base);
  assert.equal(result.base.firstBelow,0);
  assert.equal(result.conservative.missing,1000);
  assert.equal(plan.cashPlan({...base,opening:""}),null);
  assert.equal(plan.cashPlan({...base,horizon:8}),null);
  for (const row of [{day:15,kind:"expense",amount:"2"},{day:1,kind:"expense",amount:"0"},{day:1,kind:"bad",amount:"5"},
    {day:1,kind:"expense",amount:"1e3"},{day:1,kind:"income",amount:"-5"},{day:1,kind:"income",amount:"1.001"}]) {
    assert.equal(plan.cashPlan({...base,flows:[row]}),null);
  }
  assert.equal(plan.cashPlan({...base,flows:Array.from({length:31},()=>({day:1,kind:"expense",amount:"5"}))}),null);
  assert.equal(plan.planMinor("1000000000.01"),null);
  assert.equal(plan.planMinor("0,01"),1);
  assert.match(plan.cashPlanCard(),/не читает баланс/);
});
test("cash plan is local, deterministic and adds same-day expenses without double rounding", () => {
  const args={horizon:30,opening:"1",reserve:"0.10",flows:[
    {day:1,kind:"expense",amount:"0.20"},{day:1,kind:"expense",amount:"0.30"},{day:2,kind:"income",amount:"0.01"}]};
  assert.deepEqual(plan.cashPlan(args),plan.cashPlan(args));
  assert.equal(plan.cashPlan(args).base.end,51);
  assert.equal(plan.cashPlan(args).conservative.end,50);
  assert.equal(pending.length,0);
});

const peerPrices=await import("../../bot/miniapp/static/js/peer-prices.js?v=191");
test("peer comparison uses distinct manually confirmed same-card stored observations and configured floors", () => {
  const row=(peer,amount,own="mine",at="2026-12-31T01:00:00Z",enabled=true,floor=100)=>({
    item_id:peer,label:"<peer>",last_price:amount,last_checked_at:at,enabled,
    rule:{own_item_id:own,own_item_name:"Product <x>",min_price:floor}
  });
  const groups=peerPrices.linkedPeerGroups([
    row("a",100),row("b",120,"mine","2026-12-31T01:30:00Z",true,110),row("c",160),
    row("d",1,"mine","2026-12-31T00:59:59Z"),row("e",1,"mine","2026-12-31T01:30:01Z"),
    row("dup",77),row("DUP",88),row("mine",5),row("off",10,"mine","2026-12-31T01:30:00Z",false),
    row("different",110,"other")
  ],"2026-12-31T01:30:00Z");
  assert.equal(groups.length,2);const g=groups.find(v=>v.own==="mine");
  assert.deepEqual(g.rows.map(r=>r.reason),[null,null,null,"older","unknown","duplicate","duplicate","own","disabled"]);
  assert.equal(peerPrices.peerPriceSummary(g,["a","b","c"],false),null);
  assert.equal(peerPrices.peerPriceSummary(g,["a","b","d"],true),null);
  assert.equal(peerPrices.peerPriceSummary(g,["a","a","c"],true),null);
  assert.equal(peerPrices.peerPriceSummary(g,["a","b","different"],true),null);
  assert.deepEqual(peerPrices.peerPriceSummary(g,["a","b","c"],true),
    {count:3,min:100,max:160,median:120,configuredFloor:110});
  assert.match(peerPrices.peerPriceCard(groups,"2026-12-31T01:30:00Z"),/Product &lt;x&gt;/);
  assert.match(peerPrices.peerPriceCard(groups,"2026-12-31T01:30:00Z"),/не весь рынок/);
});
test("price comparison fails closed on unknown dates, malformed prices, missing floors and oversized lists",()=>{
  const row=(item_id,last_price,last_checked_at,min_price)=>({item_id,last_price,last_checked_at,enabled:true,rule:{own_item_id:"mine",min_price}});
  const t="2026-12-31T01:30:00Z";
  assert.deepEqual(peerPrices.linkedPeerGroups([row("a",1,t,1)],"invalid"),[]);
  assert.deepEqual(peerPrices.linkedPeerGroups(Array.from({length:61},(_,i)=>row(String(i),1,t,1)),t),[]);
  const g=peerPrices.linkedPeerGroups([row("a",1,t,1),row("b",2,t,2),row("c",3,t,null),row("d",4,t,1),row("bad","5",t,1),row("bad2",1,"2026-02-30T01:00:00Z",1)],t)[0];
  assert.equal(g.rows[4].reason,"unknown");assert.equal(g.rows[5].reason,"unknown");
  assert.deepEqual(peerPrices.peerPriceSummary(g,["a","b","c","d"],true),{count:4,min:1,max:4,median:2.5,configuredFloor:null});
});

test("recorded-sales scenario displays coverage and rolling error without confidence or actual revenue claim", async () => {
  const screen = await import("../../bot/miniapp/static/js/screens/analytics.js?v=194");
  const html = screen.renderRecordedScenario({available:true, coverage:"observed_only", source:"local_success_records",
    sales_next_7_days:7, revenue_next_7_days:null, last_7_sales:7, previous_7_sales:3, change_percent:133.3,
    observed_days:10, history_days:28, confidence:"high", history_start:"2026-11-01", history_end:"2026-11-28",
    backtest:{available:true, target:"local_record_counts", windows:8, model_mae:1.5, naive_mae:2}});
  assert.match(html,/Записей за 7 дней · сценарий/);
  assert.match(html,/Полнота истории не подтверждена/);
  assert.match(html,/8 перекрывающихся/);
  assert.match(html,/Нет сопоставимых данных/);
  assert.doesNotMatch(html,/Высокая|уверенность|Выручка · прогноз/);
  assert.doesNotMatch(screen.renderRecordedScenario({available:true,sales_next_7_days:999}),/999/);
});


test("seller intelligence request is pinned to the selected shop and rejects mismatched result", async () => {
  setup();
  const screen = await import("../../bot/miniapp/static/js/screens/analytics.js?v=194");
  const request = screen.loadSellerIntelligence();
  assert.equal(pending.length,1);
  assert.equal(pending[0].path,"/api/seller-intelligence?connection_id=1");
  resolve(pending[0].path,{connection_id:2,forecast:{available:true,sales_next_7_days:999}});
  await request;
  assert.match(byId("seller-intelligence").textContent,/Магазин изменился/);
  assert.doesNotMatch(byId("seller-intelligence").innerHTML,/999/);
  core.state.bootstrap.dashboard.connections=[{id:2,active:false}];
  await screen.loadSellerIntelligence();
  assert.equal(pending.length,0);
});

const costPackage=await import("../../bot/miniapp/static/js/cost-package.js?v=191");
test("cost portability UI only for active owner feature and renders preview inertly",()=>{
  const data={support_snapshot_available:true,features:["profit"],connections:[{active:true,status:"active",id:1}]};
  assert.match(costPackage.costPackageCard(data),/Перенос себестоимости/);
  assert.match(costPackage.costPackageCard(data),/Предпросмотр не изменяет/);
  assert.equal(costPackage.costPackageCard({...data,support_snapshot_available:false}),"");
  assert.equal(costPackage.costPackageCard({...data,features:[]}),"");
  const markup=costPackage.previewMarkup([{item_id:"<x>",status:"different",current_cost_rub:"1.00",proposed_cost_rub:"2.00"}]);
  assert.match(markup,/&lt;x&gt;/);assert.match(markup,/1.00 ₽/);assert.match(markup,/Изменений нет/);
  assert.doesNotMatch(markup,/button|<x>/);
});

test("cost package clipboard never writes from stale store or detached field",async()=>{
  setup();
  const data={support_snapshot_available:true,features:["profit"],connections:[{active:true,status:"active",id:1}]};
  core.state.bootstrap={dashboard:data};
  const copied=[];window.navigator={clipboard:{writeText:async value=>copied.push(value)}};
  costPackage.bindCostPackage(data);
  byId("cost-package-export").dispatchEvent(new Event("click"));
  resolve("/api/items/cost-package?connection_id=1",{connection_id:1,exported:0,omitted:0,truncated:false,
    package:{schema:"playerok-assistant-cost-defaults",version:1,items:[]}});
  await new Promise(r=>setTimeout(r,0));
  const button=byId("cost-package-copy"),field=byId("cost-package-export-text");
  button.dispatchEvent(new Event("click"));await new Promise(r=>setTimeout(r,0));
  assert.equal(copied.length,1);
  field.isConnected=false;button.dispatchEvent(new Event("click"));await new Promise(r=>setTimeout(r,0));
  assert.equal(copied.length,1);
  field.isConnected=true;
  core.applyBootstrap({dashboard:{support_snapshot_available:true,features:["profit"],connections:[{active:true,status:"active",id:2}]}});
  button.dispatchEvent(new Event("click"));await new Promise(r=>setTimeout(r,0));
  assert.equal(copied.length,1);
});

const multiInbox=await import("../../bot/miniapp/static/js/multi-store-inbox.js?v=191");
test("multi store inbox displays same chat ID separately, unknown counts and partial errors",()=>{
  const id="00000000-0000-0000-0000-000000000001";
  const labels=new Map([[1,"<Аккаунт 1>"],[2,"Аккаунт 2"],[3,"Аккаунт 3"]]);
  const data={read_only:true,coverage:"selected_first_pages_only",stores:[
    {connection_id:1,status:"observed",items:[{id,unread:0,last_message_at:"2026-12-01T12:00:00Z",observed_deal_statuses:["PAID"]}],excluded_count:1,has_next:true},
    {connection_id:2,status:"observed",items:[{id,unread:null,last_message_at:null,observed_deal_statuses:[]}],excluded_count:0,has_next:null},
    {connection_id:3,status:"timeout",items:[]}
  ]};
  const html=multiInbox.multiInboxMarkup(data,labels);
  assert.equal(html.split(id).length,3);
  assert.match(html,/&lt;Аккаунт 1&gt;/);assert.match(html,/Непрочитанные: 0/);
  assert.match(html,/Непрочитанные: неизвестно/);assert.match(html,/Истекло время чтения/);
  assert.match(html,/Есть следующая страница/);assert.match(html,/Наличие следующей страницы неизвестно/);
  assert.doesNotMatch(html,/data-chat-open|<button|<a |Оплачено/);assert.match(html,/Статусы сделок не загружаются/);
  const filtered=multiInbox.multiInboxMarkup(data,labels,true);
  assert.doesNotMatch(filtered,new RegExp(id));assert.match(filtered,/Неизвестные счётчики исключены/);
  assert.equal(multiInbox.multiStoreInboxCard({multi_store_inbox_available:false,connections:[]}),"");
});

test("seller reviews preserve fractional rating and count only valid published ratings", async () => {
  setup(); displayPrefs.setLowData(true);
  try {
    const load = wallet.loadSellerReviews();
    resolve("/api/seller/reviews", {items:[
      {id:"a", rating:5, status:"APPROVED"},
      {id:"b", rating:4, status:"APPROVED"},
      {id:"unknown", rating:9, status:"APPROVED"},
      {id:"hidden", rating:1, status:"PENDING"}
    ], has_next:false});
    await load;
    const html=byId("seller-reviews-content").innerHTML;
    assert.match(html,/4,5 \/ 5/);
    assert.match(html,/Оценок: 2/);
    assert.match(html,/Без оценки/);
    assert.doesNotMatch(html,/9 \/ 5/);
  } finally { displayPrefs.setLowData(false); }
});

test("seller review continuation clears already-rendered history on access denial", async () => {
  for (const status of [401,403]) {
    setup(); displayPrefs.setLowData(true);
    try {
      const first=wallet.loadSellerReviews();
      resolve("/api/seller/reviews",{items:[{id:"private",rating:5,text:"Старый отзыв"}],has_next:true,end_cursor:"next"});
      await first;
      const next=wallet.loadSellerReviews(true);
      pending.shift().resolve({ok:false,status,json:async()=>({message:"Доступ закрыт"})});
      await next;
      const html=byId("seller-reviews-content").innerHTML;
      assert.doesNotMatch(html,/Старый отзыв|seller-reviews-more/);
      assert.match(html,/Доступ закрыт/);
      assert.deepEqual(core.state.sellerReviews,[]);
      assert.equal(core.state.sellerReviewsHasNext,false);
    } finally { displayPrefs.setLowData(false); }
  }
});

test("stale seller review snapshot never replays a live cursor; local cache can continue", async () => {
  setup(); displayPrefs.setLowData(false);
  const first=wallet.loadSellerReviews();
  resolve("/api/seller/reviews",{items:[{id:"a",rating:4}],has_next:true,end_cursor:"old-live-cursor",stale:true});
  await tick();
  const extra=pending.length;
  if(extra) resolve("/api/seller/reviews?cursor=old-live-cursor",reviewPage("b"));
  await first;
  assert.equal(extra,0);
  assert.match(byId("seller-reviews-content").innerHTML,/История отзывов неполная/);

  setup(); displayPrefs.setLowData(true);
  try {
    const cached=wallet.loadSellerReviews();
    resolve("/api/seller/reviews",{items:[{id:"a",rating:4}],has_next:true,end_cursor:"local-cache:24",stale:true});
    await cached;
    assert.equal(core.state.sellerReviewsHasNext,true);
    const more=wallet.loadSellerReviews(true);
    resolve("/api/seller/reviews?cursor=local-cache%3A24",{items:[{id:"b",rating:5}],has_next:false,stale:true});
    await more;
    assert.deepEqual(core.state.sellerReviews.map(row=>row.id),["a","b"]);
  } finally {displayPrefs.setLowData(false);}
});

test("seller reviews stop continuation and automatic reads after rate limiting", async () => {
  setup(); displayPrefs.setLowData(false);
  const first=wallet.loadSellerReviews();
  resolve("/api/seller/reviews",{items:[{id:"a",rating:4}],has_next:true,end_cursor:"next"});
  await tick();
  assert.equal(pending[0].path,"/api/seller/reviews?cursor=next");
  pending.shift().resolve({ok:false,status:429,json:async()=>({message:"Повторите позже"})});
  await first;
  assert.equal(pending.length,0);
  assert.equal(core.state.sellerReviewsHasNext,false);
  assert.deepEqual(core.state.sellerReviews.map(row=>row.id),["a"]);
  const html=byId("seller-reviews-content").innerHTML;
  assert.match(html,/История отзывов неполная/);
  assert.match(html,/Повторите позже/);
  assert.doesNotMatch(html,/seller-reviews-more/);
});

test("buyer search uses actual customer fields, not shared form labels or chat contents", async () => {
  setup();
  Object.assign(core.state,{buyerSort:"spent",buyerSearch:"",buyerSegmentFilter:"all",buyers:[]});
  const alice=new Element(), bob=new Element();
  alice.dataset.buyerCard="buyer-a";bob.dataset.buyerCard="buyer-b";
  alice.textContent="VIP Чёрный список Сохранить карточку Секретная-фраза-из-чата";
  bob.textContent="VIP Чёрный список Сохранить карточку";
  byId("buyer-cards").querySelectorAll=()=>[alice,bob];
  const load=crm.loadBuyerCRM();
  resolve("/api/buyers?limit=50&offset=0&sort=spent",{connection_id:1,total:2,has_more:false,items:[
    {buyer_id:"buyer-a",buyer_display_name:"Алиса",buyer_username:"alpha",segment:"regular",tags:["постоянный"],note:"доставка"},
    {buyer_id:"buyer-b",buyer_display_name:"Боб",buyer_username:"beta",segment:"vip",tags:[],note:""}
  ]});
  await load;
  const input=byId("buyer-search");
  const search=(query,expected)=> {
    input.value=query;input.dispatchEvent(new Event("input"));
    assert.deepEqual([alice,bob].map(x=>!x.hidden),expected,query);
  };
  search("VIP",[false,true]);
  search("сохранить карточку",[false,false]);
  search("Секретная-фраза-из-чата",[false,false]);
  search("Чёрный список",[false,false]);
  search("@ALPHA",[true,false]);
  search("доставка",[true,false]);
  search("постоянный",[true,false]);
  search("buyer-b",[false,true]);
  assert.equal(pending.length,0);
});

test("buyer page failure preserves prior cards on transient error but clears them on access denial", async () => {
  for (const status of [503,429,403]) {
    setup();
    Object.assign(core.state,{buyerSort:"spent",buyerSearch:"",buyerSegmentFilter:"all",buyers:[]});
    const first=crm.loadBuyerCRM();
    resolve("/api/buyers?limit=50&offset=0&sort=spent",{
      connection_id:1,total:2,has_more:true,items:[{buyer_id:"buyer-a",buyer_display_name:"Алиса",segment:"regular",tags:[]}]});
    await first;
    const box=byId("crm-content"); assert.match(box.innerHTML,/Алиса/);
    byId("buyers-more").disabled=true;
    const next=crm.loadBuyerCRM(true);
    pending.shift().resolve({ok:false,status,json:async()=>({message:"Не удалось загрузить"})});
    await next;
    if(status===403) {
      assert.doesNotMatch(box.innerHTML,/Алиса/);
      assert.deepEqual(core.state.buyers,[]);
      assert.equal(core.state.buyerHasMore,false);
    } else {
      assert.match(box.innerHTML,/Алиса/);
      assert.equal(byId("buyers-more").disabled,false);
      assert.match(byId("buyer-load-warning").textContent,/Не удалось загрузить/);
      if (status === 503) {
        const retry=crm.loadBuyerCRM(true);
        resolve("/api/buyers?limit=50&offset=1&sort=spent",{
          connection_id:1,total:2,has_more:false,items:[{buyer_id:"buyer-b",buyer_display_name:"Боб",segment:"regular",tags:[]}]});
        await retry;
        assert.deepEqual(core.state.buyers.map(row=>row.buyer_id),["buyer-a","buyer-b"]);
        assert.match(box.innerHTML,/Алиса/);
        assert.match(box.innerHTML,/Боб/);
      }
    }
  }
});


test("single item quote groups duplicate visible terms without losing different actual prices",()=>{
 const base={id:"1",name:"Поднятие",type:"PREMIUM",price:"25",period_days:7,min_item_price:100,max_item_price:500,is_free:false};
 const data={item_name:"<товар>",item_price:200,options:[base,{...base,id:"2",price:"25.00"},{...base,id:"3",price:"35"},{...base,id:"4",price:"25",period_days:14}]};
 const html=items.renderPromotionQuote(data,"item1");
 assert.equal((html.match(/class="section-spaced promotion-quote"/g)||[]).length,1);
 assert.equal((html.match(/<strong>25 ₽<\/strong>/g)||[]).length,2);
 assert.equal((html.match(/<strong>35 ₽<\/strong>/g)||[]).length,1);
 assert.match(html,/Срок: 14 дн\./);
 assert.match(html,/&lt;товар&gt;/);
 assert.doesNotMatch(html,/PREMIUM|<button|data-purchase/);
 assert.match(items.renderPromotionQuote({options:[{type:"DEFAULT",is_free:true,price:0}]},"item1"),/Бесплатно/);
 assert.match(items.renderPromotionQuote({options:[{name:"Поднятие",price:" "}]}, "item1"),/Цена неизвестна/);
});
test("promotion estimate never renders purchase control even for a stale ready response", async () => {
  setup(); core.state.selectedItemIds.add("own-card");
  byId("bulk-promotion-option").value = "premium";
  const request=items.createBulkPromotionPreview();
  resolve("/api/items/promotion/bulk/preview", {ready:true, confirmation_token:"old-token",
    purchase_available:true, note:"Доступен только расчёт.", options:[{id:"premium",name:"Тариф",
      total_price:"25",items:[{name:"Карточка",price:"25"}]}]});
  await request;
  const html=byId("bulk-promotion-box").innerHTML;
  assert.match(html,/Тариф/);
  assert.doesNotMatch(html,/bulk-promotion-confirm|old-token|Купить|Подтвердить покупку/);
  assert.match(byId("bulk-promotion-details").innerHTML,/25/);
  assert.equal(pending.length,0);
});


test("shop team account controls never expose owner switch or credential form", async () => {
  const mod = await import("../../bot/miniapp/static/js/screens/account.js?v=191");
  const rows = [{id:1,label:"Активный",status:"active",active:true},{id:2,label:"Другой",status:"active",active:false}];
  const deny = mod.accountConnectionControls({connections:rows,active_connection_status:"active",can_manage_connections:false});
  assert.doesNotMatch(deny,/data-connection-switch|id="playerok-key"|id="save-key"/);
  assert.match(deny,/выбирает владелец/);
  assert.doesNotMatch(mod.accountConnectionControls({connections:rows,active_connection_status:"active"}), /data-connection-switch|id="save-key"/);
  const allow = mod.accountConnectionControls({connections:rows,active_connection_status:"active",can_manage_connections:true});
  assert.match(allow,/data-connection-switch="2"/);
  assert.match(allow,/id="playerok-key"/);
});

test("cohorts say observed-only, preserve fractional rates and escape labels", () => {
  const entry = {buyers:6, observed_repeat_buyers:2, median_repeat_days:null,
    windows:[{days:7,mature_buyers:6,repeat_percent:16.7},{days:30,mature_buyers:1,repeat_percent:null}]};
  const html = crm.buyerCohortCard({status:"observed", confirmed_count:12,missing_buyer_count:1,missing_paid_count:2,
    excluded_undated_buyers:1,sample_sales:9,sample_buyers:6,min_sample:5,summary:entry,
    cohorts:[{month:"<img>",...entry}]});
  assert.match(html,/История может быть неполной/);
  assert.match(html,/16,7%/);
  assert.match(html,/—<br><small class="muted">n=1/);
  assert.match(html,/&lt;img&gt;/);
  assert.doesNotMatch(html,/<img>/);
  assert.match(crm.buyerCohortCard({status:"history_too_large"}),/неполную выборку не выдаём/);
});

test("cohort query is opt-in, scoped, and stale account response cannot render", async () => {
  setup();
  Object.assign(core.state,{buyerSort:"spent",buyerSearch:"",buyerSegmentFilter:"all",buyers:[]});
  const load=crm.loadBuyerCRM();
  resolve("/api/buyers?limit=50&offset=0&sort=spent",{connection_id:1,total:0,has_more:false,items:[]});
  await load;
  assert.equal(pending.length,0);
  byId("buyer-cohorts-load").dispatchEvent(new Event("click"));
  assert.equal(pending[0].path,"/api/buyers/cohorts?connection_id=1");
  core.state.buyerConnection=2;
  resolve("/api/buyers/cohorts?connection_id=1",{connection_id:1,status:"history_too_large"});
  await new Promise(r=>setTimeout(r,0));
  assert.doesNotMatch(byId("buyer-cohorts-result").innerHTML,/предел расчёта/);
});

test("cohort monetary coverage preserves explicit zero and CSV is aggregate-only", () => {
  const entry = {buyers:5, observed_repeat_buyers:2, median_repeat_days:null,
    windows:[{days:7,mature_buyers:5,repeat_buyers:2,repeat_percent:40}]};
  const snapshot = {status:"observed",sample_sales:9,sample_buyers:5,summary:entry,min_sample:5,
    older_cohorts_omitted:1,monetary:{currency:"RUB",known_credit_rows:3,unknown_credit_rows:6,
      known_credit_total:"0.00",complete_credit_buyers:2,median_complete_buyer_credit:null},
    cohorts:[{month:"2026-11",...entry},{month:"=HYPERLINK()",...entry}],private_buyer:"private-customer"};
  const html=crm.buyerCohortCard(snapshot);
  assert.match(html,/0\.00 ₽/);
  assert.match(html,/Неизвестно: 6/);
  assert.match(html,/не расходы покупателя, прибыль/);
  const csv=crm.buyerCohortCsv(snapshot);
  assert.match(csv,/known_credit_rub/);
  assert.match(csv,/partial;total;5;2;/);
  assert.match(csv,/;9;3;6;0\.00;2;;1/);
  assert.match(csv,/partial;2026-11;/);
  assert.doesNotMatch(csv,/HYPERLINK|private-customer/);
  assert.equal(crm.buyerCohortCsv({status:"history_too_large"}), null);
});
