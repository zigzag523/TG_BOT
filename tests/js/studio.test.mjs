import assert from "node:assert/strict";
import { test } from "node:test";
import { readFileSync } from "node:fs";

class NodeMock extends EventTarget {
  constructor() {
    super();
    this.dataset = {};
    this.style = {};
    this.attrs = new Map();
    this.children = [];
    this.classList = { add() {}, remove() {}, toggle() {}, contains() { return false; } };
    this.isConnected = true;
    this.hidden = false;
    this.disabled = false;
  }
  setAttribute(key, value) { this.attrs.set(key, value); }
  getAttribute(key) { return this.attrs.get(key); }
  removeAttribute(key) { this.attrs.delete(key); }
  querySelector(selector) {
    if (selector === '[aria-pressed="true"]') return this.children.find(x => x.getAttribute("aria-pressed") === "true");
    if (selector === "button") return this.children[0];
    return this.span ||= new NodeMock();
  }
  querySelectorAll() { return []; }
  append(...nodes) { this.children.push(...nodes); }
  appendChild(node) { this.children.push(node); }
  replaceChildren(...nodes) { this.children = nodes; }
  insertAdjacentElement(_position, node) { this.after = node; }
  focus() { this.focused = true; }
  click() { this.dispatchEvent(new Event("click")); }
}
const nodes = new Map();
const byId = id => {
  if (!nodes.has(id)) nodes.set(id, new NodeMock());
  return nodes.get(id);
};
const storage = new Map();
const colors = [];
globalThis.document = {
  documentElement: new NodeMock(), body: new NodeMock(),
  getElementById: byId, querySelector: () => byId("meta"), querySelectorAll: () => [],
  createElement: () => new NodeMock(),
};
globalThis.window = {
  Telegram: { WebApp: { initData: "synthetic", ready() {}, expand() {},
    setHeaderColor: color => colors.push(["header", color]),
    setBackgroundColor: color => colors.push(["background", color]),
    setBottomBarColor: color => colors.push(["bottom", color]) } },
  localStorage: { getItem: key => storage.get(key), setItem: (key, value) => storage.set(key,value) },
  matchMedia: () => ({ matches: true }), setTimeout, clearTimeout,
};
const studio = await import("../../bot/miniapp/static/js/studio.js?v=266");
const home = await import("../../bot/miniapp/static/js/screens/home.js?v=266");
const core = await import("../../bot/miniapp/static/js/core.js?v=266");

test("theme toggles locally and updates Telegram chrome; no secret state", () => {
  assert.deepEqual(colors, [], "core must not paint a hard-coded dark Telegram header");
  studio.applyStudioTheme("light");
  assert.equal(document.documentElement.dataset.theme, "light");
  assert.equal(storage.get("pa.miniapp.theme"), "light");
  assert.equal(byId("meta").getAttribute("content"), "#eff4fb");
  assert.deepEqual(colors.slice(-3), [["header","#eff4fb"],["background","#eff4fb"],["bottom","#eff4fb"]]);
  assert.equal(byId("theme-toggle").getAttribute("aria-pressed"), "true");
  studio.applyStudioTheme("unexpected");
  assert.equal(document.documentElement.dataset.theme, "dark");
  assert.equal(storage.get("pa.miniapp.theme"), "dark");
  assert.equal(byId("theme-toggle").getAttribute("aria-pressed"), "false");
});

test("period sheet commits through original select exactly once and restores focus", () => {
  const dialog = byId("studio-period-dialog");
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; dialog.dispatchEvent(new Event("close")); };
  const select = new NodeMock();
  select.value = "30";
  select.options = [{value:"7",textContent:"7 дней"}, {value:"30",textContent:"30 дней"}, {value:"90",textContent:"90 дней"}];
  Object.defineProperty(select,"selectedOptions",{get() { return select.options.filter(x=>x.value===select.value); }});
  let changes = 0;
  select.addEventListener("change", () => changes++);
  studio.enhancePeriodSelect(select,"Период");
  const trigger = select.after;
  assert.ok(select.hidden);
  trigger.click();
  assert.equal(dialog.open,true);
  assert.equal(trigger.getAttribute("aria-expanded"),"true");
  const options = byId("studio-period-options");
  assert.equal(options.children.length,3);
  assert.equal(options.children[1].getAttribute("aria-pressed"),"true");
  options.children[2].click();
  assert.equal(select.value,"90");
  assert.equal(changes,1);
  assert.equal(dialog.open,false);
  assert.equal(trigger.getAttribute("aria-expanded"),"false");
  assert.equal(trigger.focused,true);
  trigger.click();
  options.children[2].click();
  assert.equal(changes,1);
  trigger.click();
  dialog.dispatchEvent(new Event("cancel",{cancelable:true}));
  assert.equal(dialog.open,false);
  assert.equal(changes,1);
  // Old Telegram WebViews keep native period selectors.
  dialog.showModal = undefined;
  const old = new NodeMock();
  old.options = select.options;
  studio.enhancePeriodSelect(old,"Период");
  assert.equal(old.hidden,false);
  assert.equal(old.after,undefined);
});

test("graph displays only the seven validated real weekday counts", () => {
  const weekdays = ["Пн","Вт","Ср","Чт","Пт","Сб","Вс"].map((day,i)=>({day,sales:i}));
  const html = home.renderHomeWeekdays({weekdays});
  assert.match(html,/Подтверждений с датой: <strong>21<\/strong>/);
  assert.equal((html.match(/data-plot-index=/g)||[]).length,7);
  assert.equal((html.match(/class="weekday-count"/g)||[]).length,7);
  assert.equal((html.match(/data-peak="true"/g)||[]).length,1);
  assert.match(html,/Вс: 6 подтверждений/);
  assert.doesNotMatch(html,/₽|выручка/i);
  assert.match(home.renderHomeWeekdays({weekdays:weekdays.map(row=>({...row,sales:0}))}),/Нет подтверждений/);
  assert.match(home.renderHomeWeekdays({weekdays:weekdays.slice(1)}),/недоступны/);
  assert.match(home.renderHomeWeekdays({weekdays:weekdays.map(row=>({...row,sales:null}))}),/недоступны/);
  assert.match(home.renderHomeWeekdays({weekdays:weekdays.map(row=>({...row,sales:-1}))}),/недоступны/);
});

test("catalog funnel distinguishes missing counters and local confirmed sales",()=>{
  const partial={items:3,views:100,deals:null,deals_known_count:1,deals_observed_sum:2};
  const html=home.renderFunnel(partial,{confirmed_count:17},"partial");
  assert.match(html,/Известно по 1 из 3 карточек: 2/);
  assert.match(html,/Подтверждённые продажи · история[\s\S]*?17/);
  assert.match(html,/История может быть неполной/);
  assert.match(html,/Отношение счётчиков не рассчитано/);
  assert.doesNotMatch(html,/class="funnel-fill funnel-fill-deals"/);
  assert.doesNotMatch(html,/Сделок\/100 просмотров: 17/);
  assert.doesNotMatch(home.renderFunnel(partial,null),/Подтверждённые продажи · история/);
  const complete=home.renderFunnel({items:2,views:100,deals:5},{confirmed_count:17},"done");
  assert.match(complete,/Сделок\/100 просмотров: 5/);
  assert.doesNotMatch(complete,/Подтверждённые продажи · история/);
  const missing=home.renderFunnel({items:2,views:0,deals:null},{confirmed_count:0},"partial");
  assert.match(missing,/Нет полного итога/);
  assert.doesNotMatch(missing,/счётчики просмотров и сделок равны нулю/);
});

test("weekday columns scale linearly from zero and expose exact counts",()=>{
  const values=[0,5,2,9,1,0,3];
  const weekdays=["Пн","Вт","Ср","Чт","Пт","Сб","Вс"].map((day,i)=>({day,sales:values[i]}));
  const html=home.renderHomeWeekdays({weekdays});
  const heights=[...html.matchAll(/class="weekday-bar" style="height:([0-9.]+)%"/g)].map(m=>Number(m[1]));
  assert.deepEqual(heights,values.map(v=>100*v/9));
  assert.deepEqual([...html.matchAll(/data-plot-value="(\d+)"/g)].map(m=>Number(m[1])),values);
});
test("hidden statistics never request or show a graph, while navigation survives", () => {
  core.state.bootstrap={dashboard:{features:["sales_stats"],stats_visible:false,sales:{revenue:987,confirmed_count:12},plan:"PRO",connections:[]}};
  home.renderHome();
  const html=core.view.innerHTML;
  assert.match(html,/Отключено/);
  assert.doesNotMatch(html,/studio-home-period|studio-home-chart|studio-summary|987/);
  assert.match(html,/data-go="plugins"/);
  assert.doesNotMatch(html,/data-go="delivery"/);
  assert.match(html,/data-go="account"/);
  assert.doesNotMatch(html,/data-go="wallet"/);
});

test("missing revenue stays distinct from zero even with an available dashboard",()=>{
  for (const [revenue, expected] of [[null,"Недоступно"],["","Недоступно"],[0,"0 ₽"],["150","150 ₽"]]) {
    core.state.bootstrap={dashboard:{features:[],connections:[],sales:{revenue}}};
    home.renderHome();
    assert.equal(core.view.innerHTML.match(/class="studio-hero-amount[^"]*">([^<]+)/)[1],expected);
  }
});

test("revenue and open weekday distribution precede actions; reopening does not refetch", async () => {
  const calls = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (path, opts) => {
    calls.push([path, opts.method]);
    return { ok: true, status: 200, json: async () => ({
      weekdays: ["Пн","Вт","Ср","Чт","Пт","Сб","Вс"].map((day, index) => ({day, sales:index+1}))
    }) };
  };
  try {
    const details = byId("home-chart-details");
    details.open = true;
    const select = byId("studio-home-period");
    select.value = "30";
    core.state.bootstrap = {dashboard:{active_connection_status:"active", plan:"PRO",
      features:["sales_stats"],stats_visible:true,wallet_history_available:true,sales_sync_state:"done",
      connections:[{id:1,status:"active",active:true}],sales:{confirmed_count:5,revenue:400,waiting_count:2,waiting_total:100}}};
    home.renderHome();
    const html = core.view.innerHTML;
    const daily = html.slice(html.indexOf('id="daily-shortcuts"'),html.indexOf('id="home-attention"'));
    assert.match(daily,/data-go="tools"/);
    assert.match(daily,/data-go="plugins"[\s\S]*?Поставщики и плагины/);
    assert.equal((html.match(/data-go="plugins"/g)||[]).length,1);
    assert.match(daily,/data-go="analytics"/);
    assert.doesNotMatch(daily,/data-go="delivery"|data-go="competitors"|data-go="account"/);
    assert.ok(html.indexOf('id="daily-shortcuts"') > html.indexOf('class="panel studio-hero"'));
    assert.match(html,/Сделки ждут подтверждения[\s\S]*?data-go="tools"/);
    assert.match(html,/<details class="panel studio-other-actions" id="home-chart-details" open>/);
    assert.match(html,/data-go="wallet"/);
    assert.equal(calls.length,1);
    details.open = true;
    details.dispatchEvent(new Event("toggle"));
    await new Promise(resolve=>setImmediate(resolve));
    assert.deepEqual(calls,[["/api/seller-tools/heatmap?days=30","GET"]]);
    assert.match(byId("studio-home-chart").innerHTML,/Подтверждений с датой/);
    details.open = false;
    details.dispatchEvent(new Event("toggle"));
    details.open = true;
    details.dispatchEvent(new Event("toggle"));
    assert.equal(calls.length,1);
  } finally { globalThis.fetch = originalFetch; }
});

test("mobile navigation promotes plugins and keeps the header menu accessible", () => {
  const html = readFileSync(new URL("../../bot/miniapp/static/index.html", import.meta.url), "utf8");
  const mobile = html.match(/<nav class="bottom-nav"[\s\S]*?<\/nav>/)[0];
  const views = [...mobile.matchAll(/data-view="([^"]+)"/g)].map(match => match[1]);
  assert.deepEqual(views, ["home", "items", "delivery", "crm", "plugins"]);
  assert.match(mobile, /Обзор[\s\S]*Товары[\s\S]*Автовыдача[\s\S]*Чаты<br>Автоответы[\s\S]*Плагины/);
  assert.match(mobile, /data-view="crm" aria-label="Чаты и автоответы"/);
  assert.doesNotMatch(mobile, /data-more-toggle/);

  const header = html.match(/<header class="topbar"[\s\S]*?<\/header>/)[0];
  assert.match(header, /<button[^>]*data-more-toggle[^>]*aria-expanded="false"[^>]*aria-haspopup="dialog"[^>]*aria-controls="more-menu"[^>]*>[\s\S]*?<span>Ещё<\/span>/);
  const menu = html.match(/<section id="more-menu"[\s\S]*?<\/section>/)[0];
  assert.match(menu, /role="dialog" aria-modal="true" aria-label="Все разделы" aria-hidden="true"/);
  assert.match(menu, /data-more-close aria-label="Закрыть меню"/);
  assert.deepEqual([...menu.matchAll(/data-view="([^"]+)"/g)].map(match => match[1]),
    ["tools", "operations", "analytics", "wallet", "competitors", "account"]);
  assert.match(menu, /data-view="wallet" data-wallet-link hidden/);

  const oldAll = document.querySelectorAll, oldOne = document.querySelector;
  const mobileNodes = views.map(view => {
    const button = new NodeMock();
    button.dataset.view = view;
    button.classList.contains = name => name === "nav-item";
    return button;
  });
  const moreButton = new NodeMock();
  document.querySelectorAll = selector =>
    selector === ".bottom-nav [data-view]" || selector === "[data-view]" ? mobileNodes : [];
  document.querySelector = selector => selector === "[data-more-toggle]" ? moreButton : null;
  try {
    core.setActiveNav("analytics");
    assert.equal(moreButton.getAttribute("aria-current"), "page");

    core.toggleMoreMenu();
    assert.equal(moreButton.getAttribute("aria-expanded"), "true");
    assert.equal(byId("more-menu").getAttribute("aria-hidden"), "false");

    core.setActiveNav("plugins");
    assert.equal(mobileNodes[4].getAttribute("aria-current"), "page");
    assert.equal(moreButton.getAttribute("aria-current"), undefined);
    assert.equal(moreButton.getAttribute("aria-expanded"), "false");
    assert.equal(byId("more-menu").getAttribute("aria-hidden"), "true");
    assert.equal(moreButton.focused, true);
  } finally {
    document.querySelectorAll = oldAll;
    document.querySelector = oldOne;
  }
});

test("home tap selects the entire weekday and announces the real count", () => {
  const mon = new NodeMock(), tue = new NodeMock(), caption = new NodeMock();
  mon.dataset = {plotIndex:"0",plotLabel:"Понедельник",plotValue:"0"};
  tue.dataset = {plotIndex:"1",plotLabel:"Вторник",plotValue:"12"};
  const container = {querySelectorAll:()=>[mon,tue],querySelector:()=>caption};
  home.bindHomeWeekdays(container);
  mon.click();
  assert.equal(caption.textContent,"Понедельник · 0 подтверждённых продаж");
  assert.equal(mon.getAttribute("aria-pressed"),"true");
  tue.click();
  assert.equal(mon.getAttribute("aria-pressed"),"false");
  assert.equal(tue.getAttribute("aria-pressed"),"true");
  assert.equal(caption.textContent,"Вторник · 12 подтверждённых продаж");
});

test("bar charts show actual values by tap without rendering untrusted item names as markup", async () => {
  const chart = await import("../../bot/miniapp/static/js/chart.js?v=266");
  const rows = [{label:"01",value:12,detail:"<item> · 12 просмотров"},{label:"02",value:0,detail:"0 просмотров"}];
  const html = chart.renderInteractiveBars(rows);
  assert.match(html,/&lt;item&gt;/);
  assert.doesNotMatch(html,/<item>/);
  assert.equal((html.match(/data-chart-index=/g)||[]).length,2);
  const a = new NodeMock(), b = new NodeMock(), detail = new NodeMock();
  a.dataset.chartIndex="0"; b.dataset.chartIndex="1";
  chart.bindInteractiveBars({querySelectorAll:()=>[a,b],querySelector:()=>detail},rows);
  a.click(); assert.equal(detail.textContent,rows[0].detail);
  b.click(); assert.equal(detail.textContent,rows[1].detail);
  assert.equal(a.getAttribute("aria-pressed"),"false");
  assert.equal(b.getAttribute("aria-pressed"),"true");
});

test("generic choices keep actual select authority, reject removed options and preserve native fallback", () => {
  const dialog = byId("studio-period-dialog");
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; dialog.dispatchEvent(new Event("close")); };
  const sel = new NodeMock();
  const old = {value:"a",textContent:"Старый вариант"}, fresh = {value:"b",textContent:"Новый вариант"};
  sel.options = [old,fresh]; sel.value = "a";
  Object.defineProperty(sel,"selectedOptions",{get(){return sel.options.filter(o=>o.value===sel.value);}});
  let changes=0; sel.addEventListener("change",()=>changes++);
  studio.enhancePeriodSelect(sel,"Категория",true);
  assert.equal(sel.hidden,true);
  const trigger = sel.after;
  trigger.click();
  const options = byId("studio-period-options");
  sel.options = [old]; options.children[1].click();
  assert.equal(sel.value,"a");
  assert.equal(changes,0);
  const native = new NodeMock(); native.options=[old,fresh]; native.multiple=true;
  studio.enhancePeriodSelect(native,"Метка",true);
  assert.equal(native.hidden,false);
  const required = new NodeMock(); required.options=[old,fresh]; required.required=true;
  studio.enhancePeriodSelect(required,"Обязательное поле",true);
  assert.equal(required.hidden,false);
});

test("review pagination deduplicates across pages, filters unpublished reviews and halts cursor loops", async () => {
  const { reviewPageProgress } = await import("../../bot/miniapp/static/js/screens/wallet.js?v=266");
  const session={items:[],seen:new Set(),total:null};
  reviewPageProgress(session,{items:[{id:"a",rating:5},{id:"hidden",status:"PENDING",rating:1}],has_next:true,end_cursor:"a"},null);
  reviewPageProgress(session,{items:[{id:"a",rating:5},{id:"b",rating:3}],has_next:true,end_cursor:"b"},"a");
  assert.equal(session.items.length,2);
  assert.equal(session.average,4);
  reviewPageProgress(session,{items:[{id:"b",rating:3}],has_next:true,end_cursor:"a"},"b");
  assert.equal(session.hasNext,false);
  assert.equal(session.stalled,true);
});

test("profit breakdown distinguishes actual commission, net credit and withdrawal estimate",async()=>{
  const {renderProfitBreakdown}=await import("../../bot/miniapp/static/js/screens/analytics.js?v=266");
  const html=renderProfitBreakdown({net_count:2,sales_count:3,actual_fee_count:2,
    revenue_for_net:2000,commission:300,revenue_net:1700,cost_for_net:900,net_profit:800,
    estimated_withdraw_fee:170,withdraw_fee_percent:10,profit_after_withdrawal_estimate:630,missing_cost:1});
  assert.match(html,/Прибыль до вывода/);
  assert.match(html,/Комиссия вывода \(10%, оценка\)/);
  assert.match(html,/После вывода \(оценка\)/);
  assert.match(html,/Без себестоимости: 1/);
  assert.match(renderProfitBreakdown({net_count:0,missing_cost:3}),/Прибыль не рассчитана/);
  const credit=renderProfitBreakdown({net_count:1,net_only_count:1,revenue_net:80,cost_for_net:30,
    commission:null,revenue_for_net:null,net_profit:50});
  assert.match(credit,/известно только зачисление/);
  assert.match(credit,/50 ₽/);
  assert.doesNotMatch(credit,/с известными ценой/);
});

test("dynamic select observer refreshes server-loaded options and disabled state", () => {
  const dialog = byId("studio-period-dialog");
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; dialog.dispatchEvent(new Event("close")); };
  core.state.active = "items";
  const select = new NodeMock();
  select.size = 0; select.value = ""; select.disabled = true;
  select.options = [{value:"",textContent:"Загрузка…"}];
  Object.defineProperty(select,"selectedOptions",{get(){return select.options.filter(o=>o.value===select.value);}});
  const box = new NodeMock(); box.querySelectorAll=()=>[select];
  let refresh = null;
  globalThis.MutationObserver = class {constructor(fn){refresh=fn;} observe(){}};
  try {
    studio.initStudioSelects(box);
    const trigger = select.after;
    assert.equal(trigger.disabled,true);
    assert.equal(trigger.querySelector("span").textContent,"Загрузка…");
    select.options = [{value:"new",textContent:"Новая категория"}]; select.value="new"; select.disabled=false;
    refresh();
    assert.equal(trigger.disabled,false);
    assert.equal(trigger.querySelector("span").textContent,"Новая категория");
    refresh();
    assert.equal(select.after,trigger);
  } finally { delete globalThis.MutationObserver; }
});

test("coverage labels old and incomplete metadata without exposing payloads", () => {
  const html = home.renderDataCoverage([
    { domain: "catalog", basis: "last_full_catalog_scan", status: "unknown", last_success: "2026-12-30T00:00:00Z" },
    { domain: "wallet", basis: "first_wallet_page", status: "partial", error: "rate_limited" },
    { domain: "constructor", status: "fresh", error: "<script>never</script>" },
  ]);
  assert.match(html, /Актуальность данных/);
  assert.match(html, /Полнота не подтверждена/);
  assert.match(html, /Только первая страница/);
  assert.match(html, /Лимит запросов/);
  assert.doesNotMatch(html, /<script>|constructor/);
  assert.equal(home.renderDataCoverage([]), "");
});

test("data coverage works on WebViews without Object.hasOwn", () => {
  const original = Object.hasOwn;
  try {
    Object.hasOwn = undefined;
    const html = home.renderDataCoverage([{domain:"catalog", status:"unknown", basis:"last_full_catalog_scan"}]);
    assert.match(html,/Полнота не подтверждена/);
    assert.equal(home.renderDataCoverage([{domain:"constructor", status:"fresh"}]),"");
  } finally {
    Object.hasOwn = original;
  }
});

test("dynamic picker rejects changed options and inherited disabled state after opening", () => {
  const dialog = byId("studio-period-dialog");
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; dialog.dispatchEvent(new Event("close")); };
  for (const change of [
    (sel, option) => { option.value = "new-id"; },
    (sel, option) => { option.textContent = "Новая категория"; },
    (sel, option) => { sel.matches = query => query === ":disabled"; },
  ]) {
    const select = new NodeMock(), one = {value:"a",textContent:"Выбранная"}, two = {value:"b",textContent:"Другая"};
    select.value = "a"; select.options = [one,two];
    Object.defineProperty(select,"selectedOptions",{get(){return select.options.filter(o=>o.value===select.value);}});
    let changes=0;
    select.addEventListener("change",()=>changes++);
    studio.enhancePeriodSelect(select,"Категория",true);
    select.after.click();
    const choice = byId("studio-period-options").children[1];
    change(select,two);
    choice.click();
    assert.equal(select.value,"a");
    assert.equal(changes,0);
    assert.equal(dialog.open,false);
  }
});

test("long picker explains no matching or available options, without hidden selections", () => {
  const dialog = byId("studio-period-dialog");
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; dialog.dispatchEvent(new Event("close")); };
  const select = new NodeMock();
  select.options = Array.from({length:12},(_,i)=>({value:String(i),textContent:"Категория "+i}));
  select.value="0";
  Object.defineProperty(select,"selectedOptions",{get(){return select.options.filter(o=>o.value===select.value);}});
  studio.enhancePeriodSelect(select,"Категория",true);
  select.after.click();
  const children = byId("studio-period-options").children;
  const search = children.find(node=>node.type==="search");
  const status = children.find(node=>node.getAttribute("role")==="status");
  assert.ok(status);
  search.value="Нет такой"; search.dispatchEvent(new Event("input"));
  const choices=children.filter(node=>node.type==="button");
  assert.equal(choices.filter(node=>!node.hidden).length,0);
  assert.match(status.textContent,/Ничего не найдено/);
  search.value="Категория 11";search.dispatchEvent(new Event("input"));
  assert.equal(choices.filter(node=>!node.hidden).length,1);
  assert.equal(status.textContent,"");
  choices[11].click();
  assert.equal(select.value,"11");
  const empty = new NodeMock();
  empty.options=[{value:"a",textContent:"Недоступная",disabled:true}];
  empty.value="a";
  Object.defineProperty(empty,"selectedOptions",{get(){return empty.options;}});
  studio.enhancePeriodSelect(empty,"Категория",true);
  empty.after.click();
  const emptyStatus = byId("studio-period-options").children.find(node=>node.getAttribute("role")==="status");
  assert.match(emptyStatus.textContent,/Нет доступных вариантов/);
  dialog.dispatchEvent(new Event("cancel",{cancelable:true}));
});


test("all local Mini App module imports agree on their cache version", async () => {
  const {readdir, readFile} = await import("node:fs/promises");
  const {fileURLToPath} = await import("node:url");
  const {dirname, resolve} = await import("node:path");
  const root=fileURLToPath(new URL("../../bot/miniapp/static/",import.meta.url));
  const versions=new Map();
  async function visit(dir) {
    for (const entry of await readdir(dir,{withFileTypes:true})) {
      const path=resolve(dir,entry.name);
      if (entry.isDirectory()) {await visit(path);continue;}
      if (!entry.isFile() || !path.endsWith(".js")) continue;
      const source=await readFile(path,"utf8");
      for (const match of source.matchAll(/^import\s+[^;]*?from\s+["'](\.[^"']+)["']/gm)) {
        const [target,query=""]=match[1].split("?");
        const canonical=resolve(dirname(path),target);
        if (!versions.has(canonical)) versions.set(canonical,query);
        else assert.equal(query,versions.get(canonical),`Inconsistent module cache version: ${target} imported by ${path}`);
      }
    }
  }
  await visit(root);
});

test("new supplier expenses survive returning to the comparison screen", async () => {
  const { saveProviderComparePrefs } = await import("../../bot/miniapp/static/js/screens/providers.js?v=266");
  byId("provider-usd-rub-rate").value = "80";
  byId("provider-ogpixelpay-fee").value = "6.5";
  byId("provider-shop2topup-fixed").value = "12";
  byId("provider-gamesdrop-fee").value = "3";
  saveProviderComparePrefs();
  const prefs = core.readProviderComparePrefs();
  assert.equal(prefs.fees.ogpixelpay, 6.5);
  assert.equal(prefs.fixed.shop2topup, 12);
  assert.equal(prefs.fees.gamesdrop, 3);
  assert.equal(core.providerComparePrefs.fees.ogpixelpay, 6.5);
});

test("supplier comparison shows expired USDT quotes without ranking or USD conversion", async () => {
  const { renderSupplierComparison } = await import("../../bot/miniapp/static/js/screens/providers.js?v=266");
  const game = "PUBG Mobile";
  const data = core.state.providerComparisonData;
  const offer = { title: "60 UC", currency: "USDT", price: "0.96", provider: "Game TopUp Distribution",
    basis: "quote", expires_at: "2020-01-01T00:00:00Z", preview: true, stock_known: true, available: true };
  try {
    core.state.providerComparisonData = { game, partners: { gtd: offer.provider, steamru: "Steam.ru" }, stats: {},
      groups: [{ nominal: "60 UC", offers: [offer, { ...offer, provider: "Steam.ru", price: "1",
        currency: "USD", basis: "fixed", stock_known: false }] }] };
    renderSupplierComparison();
    const html = byId("provider-comparison-result").innerHTML;
    assert.match(html, /0,96 USDT/);
    assert.match(html, /срок истёк/);
    assert.match(html, /Цена фиксированного пакета/);
    assert.doesNotMatch(html, /compare-offer-best/);
  } finally {
    core.state.providerComparisonData = data;
  }
});

test("supplier comparison preserves opaque Topix units, IDR and gift-card face currency", async () => {
  const { renderSupplierComparison } = await import("../../bot/miniapp/static/js/screens/providers.js?v=266");
  const previous = core.state.providerComparisonData;
  const partners = { topix: "Topix", digiflazz: "Digiflazz", reloadly: "Reloadly" };
  const offers = [
    { provider: "Digiflazz", title: "60 UC", currency: "IDR", price: "14500", basis: "digiflazz" },
    { provider: "Topix", title: "60 UC", currency: "USD", price: "1", basis: "topix" },
  ];
  try {
    core.state.providerComparisonData = { game: "PUBG Mobile", partners, stats: {},
      groups: [{ nominal: "60 UC", offers }], unmatched: {
        Topix: [{ ...offers[1], title: "86" }],
        Reloadly: [{ basis: "reloadly", title: "10 GBP", price: "17500", currency: "NGN", region: "GB",
          delivery: "gift_card_code" }],
      } };
    renderSupplierComparison();
    const html = byId("provider-comparison-result").innerHTML;
    assert.match(html, / IDR/);
    assert.match(html, /10 GBP/);
    assert.match(html, / NGN/);
    assert.match(html, />86<\/strong>/);
    assert.doesNotMatch(html, /compare-offer-best/);
  } finally {
    core.state.providerComparisonData = previous;
  }
});

test("supplier rates change the confirmed minimum and expire independently of fees and quotes", async () => {
  const { renderSupplierComparison, saveProviderComparePrefs } = await import("../../bot/miniapp/static/js/screens/providers.js?v=266");
  const { setRate, readRates, supplierCost } = await import("../../bot/miniapp/static/js/screens/supplier_cost.js?v=266");
  const old = core.state.providerComparisonData;
  const now = Date.now();
  const quote = { title: "60 UC", price: "1", stock_known: true, available: true,
    game: "PUBG Mobile", quantity: "60", unit: "UC", region: "GLOBAL", delivery: "direct_topup",
    platform: "mobile", product_type: "currency",
    cache_loaded_at: new Date(now).toISOString(), cache_fresh: true };
  const usd = { ...quote, provider: "ReSellCodes", currency: "USD" };
  const usdt = { ...quote, provider: "Game TopUp Distribution", currency: "USDT" };
  const group = { nominal: "60 UC", identity_confirmed: true, confirmed: true, prices_fresh: true, offers: [usd, usdt] };
  const render = () => {
    renderSupplierComparison();
    return byId("provider-comparison-result").innerHTML;
  };
  try {
    core.state.providerComparisonData = { game: "PUBG Mobile", groups: [group], stats: {
      [usd.provider]: {connected:true, sync_status:"ok"}, [usdt.provider]: {connected:true, sync_status:"ok"}
    } };
    byId("provider-gtd-fee").value = "10";
    byId("provider-gtd-fixed").value = "2";
    setRate("USD", 100, now);
    setRate("IDR", 0.005, now);
    saveProviderComparePrefs();
    const missing = render();
    assert.match(missing, /1 USDT/);
    assert.match(missing, /Нужен курс USDT/);
    assert.doesNotMatch(missing, /compare-offer-best/);
    setRate("USDT", 80, now);
    const prefs = core.readProviderComparePrefs();
    assert.equal(readRates().USD.enteredAt, now);
    assert.equal(supplierCost(usdt, prefs.fees.gtd, prefs.fixed.gtd, now, readRates()).comparablePrice, 90);
    assert.equal(supplierCost({ ...quote, price: "16000", currency: "IDR" }).comparablePrice, 80);
    assert.match(render(), /compare-offer-best[^]*?Game TopUp Distribution<\/strong>[^]*?90,00 ₽/);
    assert.match(render(), /<details class="procurement-more"><summary>Другие предложения · 1/);
    for (const change of [{region:null}, {platform:null}, {variant:"fast"}, {delivery:"login_topup"},
      {available:false}, {cache_fresh:false}, {currency_assumed:true}, {preview:true}, {quantity:"600"}]) {
      group.offers = [usd, {...usdt, ...change}];
      assert.doesNotMatch(render(), /compare-offer-best|Выгоднее по расчёту/);
    }
    group.offers = [usd, usdt];
    const stats = core.state.providerComparisonData.stats[usd.provider];
    stats.sync_status = "error";
    assert.doesNotMatch(render(), /compare-offer-best/);
    stats.sync_status = "ok";
    setRate("USDT", 95, now);
    assert.match(render(), /compare-offer-best[^]*?ReSellCodes<\/strong>[^]*?100,00 ₽/);
    setRate("USDT", 80, now - 86400000);
    saveProviderComparePrefs();
    assert.equal(readRates().USDT.enteredAt, now - 86400000);
    assert.doesNotMatch(render(), /compare-offer-best/);
    setRate("USDT", 80, now);
    usdt.expires_at = new Date(now - 1).toISOString();
    assert.doesNotMatch(render(), /compare-offer-best/);
    delete usdt.expires_at;
    group.confirmed = false;
    assert.doesNotMatch(render(), /compare-offer-best/);
  } finally {
    for (const code of ["USD", "USDT", "IDR"]) setRate(code, null);
    core.state.providerComparisonData = { groups: [], stats: {} };
    render();
    core.state.providerComparisonData = old;
  }
});


test("supplier interface separates management and comparison while retaining expenses and secondary actions", () => {
  const source = readFileSync(new URL("../../bot/miniapp/static/js/screens/plugins.js", import.meta.url), "utf8");
  const screen = source.slice(source.indexOf('view.innerHTML ='), source.indexOf('const list = document.getElementById("plugin-list")'));
  assert.match(screen, /id="provider-comparison-panel">/);
  assert.match(screen, /id="supplier-management"/);
  assert.match(screen, /id="supplier-partner-controls"/);
  assert.match(screen, /id="supplier-tab-compare"[^>]+aria-pressed="true"/);
  assert.match(screen, /id="supplier-tab-orders"[^>]+aria-pressed="false"/);
  assert.match(screen, /id="supplier-tab-connections"[^>]+aria-pressed="false"/);
  assert.ok(screen.indexOf('id="provider-comparison-result"') < screen.indexOf('id="kosell-panel"'));
  assert.ok(screen.indexOf('id="provider-comparison-filter"') < screen.indexOf('id="provider-extra-costs"'));
  assert.match(screen, /<details[^>]*id="provider-extra-costs"[^>]*><summary>Комиссии/);
  assert.match(screen, /<details[^>]*id="provider-advanced-filters"[^>]*><summary>Дополнительные фильтры/);
  for (const id of ["provider-refresh-prices", "provider-compare-run", "provider-open-connections", "provider-comparison-filter-apply",
    "provider-resellcodes-fee", "provider-g2bulk-currency", "supplier-item-panel", "provider-resellcodes"]) {
    assert.ok(screen.includes(`id="${id}"`), id);
  }
});

test("reference search filters single offers, adds their countries, and never ranks them", async () => {
  const { renderSupplierComparison } = await import("../../bot/miniapp/static/js/screens/providers.js?v=266");
  const { filterReferenceOffers } = await import("../../bot/miniapp/static/js/screens/supplier_reference.js?v=266");
  const previous = { ...core.state };
  const regionSelect = byId("provider-comparison-region");
  const previousOptions = regionSelect.options;
  const previousDataset = { ...regionSelect.dataset };
  const previousHTML = regionSelect.innerHTML;
  try {
    regionSelect.options = [];
    regionSelect.dataset = {};
    regionSelect.innerHTML = '<option value="all">Все</option>';
    core.state.providerComparisonData = { game: "Steam", vouchers: true, groups: [],
      stats: { Reloadly: { unpaired_candidates: 50 } },
      unmatched: { Reloadly: [
        { title: "10 GBP", price: "12", currency: "USD", region: "GB", delivery: "gift_card_code", product_type: "gift_card" },
        { title: "25 USD", price: "24", currency: "USD", region: "US", delivery: "gift_card_code", product_type: "gift_card" },
      ] } };
    Object.assign(core.state, { providerComparisonSearch: "10 GBP", providerComparisonStatus: "all",
      providerComparisonType: "gift_card", providerComparisonRegion: "all", providerComparisonDelivery: "all" });
    renderSupplierComparison();
    const html = byId("provider-comparison-result").innerHTML;
    assert.match(regionSelect.innerHTML, /<option>GB<\/option>/);
    assert.match(regionSelect.innerHTML, /<option>US<\/option>/);
    assert.match(html, /<details class="comparison-diagnostics" open><summary>Reloadly/);
    assert.match(html, /<strong>10 GBP<\/strong>/);
    assert.doesNotMatch(html, /<strong>25 USD<\/strong>|compare-offer-best/);
    assert.match(html, /не весь его каталог/);
    const data = core.state.providerComparisonData;
    assert.equal(filterReferenceOffers(data, { region: "US", search: "10 GBP" })[0].matches.length, 0);
    assert.equal(filterReferenceOffers(data, { delivery: "direct_topup" })[0].matches.length, 0);
    assert.equal(filterReferenceOffers(data, { type: "currency" })[0].matches.length, 0);
    core.state.providerComparisonStatus = "confirmed";
    renderSupplierComparison();
    assert.doesNotMatch(byId("provider-comparison-result").innerHTML, /<strong>10 GBP<\/strong>/);
  } finally {
    Object.assign(core.state, previous);
    regionSelect.options = previousOptions;
    regionSelect.dataset = previousDataset;
    regionSelect.innerHTML = previousHTML;
  }
});

test("GamesDrop KZT and EUR use distinct explicit rates, never USD parity", async () => {
  const { supplierCost } = await import("../../bot/miniapp/static/js/screens/supplier_cost.js?v=266");
  const now = Date.now();
  const quote = { price: "450", currency: "KZT", cache_fresh: true, stock_known: true, available: true,
    cache_loaded_at: new Date(now).toISOString() };
  const entries = { USD: { value: 100, enteredAt: now, source: "manual" },
    KZT: { value: 0.2, enteredAt: now, source: "manual" },
    EUR: { value: 110, enteredAt: now, source: "manual" } };
  assert.equal(supplierCost(quote, 0, 0, now, { USD: entries.USD }).eligible, false);
  assert.equal(supplierCost(quote, 0, 0, now, entries).comparablePrice, 90);
  assert.equal(supplierCost({ ...quote, price: "1", currency: "EUR" }, 0, 0, now, entries).comparablePrice, 110);
  assert.equal(supplierCost(quote, 0, 0, now,
    { ...entries, KZT: { ...entries.KZT, enteredAt: now - 86400001 } }).eligible, false);
});


test("supplier tabs switch panels without re-rendering or refreshing stored credentials", async () => {
  const { selectSupplierTab } = await import("../../bot/miniapp/static/js/screens/plugins.js?v=266");
  const partnerHost=byId("supplier-partner-controls");
  partnerHost.innerHTML="provider form draft";
  const compare=byId("provider-comparison-panel"), manage=byId("supplier-management");
  selectSupplierTab(true);
  assert.equal(compare.hidden,false);
  assert.equal(manage.hidden,true);
  assert.equal(byId("supplier-tab-compare").getAttribute("aria-pressed"),"true");
  selectSupplierTab(false);
  assert.equal(compare.hidden,true);
  assert.equal(manage.hidden,false);
  assert.equal(partnerHost.innerHTML,"provider form draft");
});


test("supplier background refresh only runs in comparison, leaves cached results and game selector usable", async () => {
  const { bindPriceRefresh } = await import("../../bot/miniapp/static/js/screens/refresh_prices.js?v=266");
  const button = byId("provider-refresh-prices"), select=byId("provider-compare-game"), panel=byId("provider-comparison-panel");
  const resultBox=byId("provider-comparison-result");
  const previous=core.state.providerComparisonData;
  const oldFetch=globalThis.fetch;
  try {
    button.disabled=false;select.value="Roblox";select.disabled=false;panel.hidden=true;
    core.state.providerComparisonData={game:"Roblox",shop:"auto-test-shop",item_scope:"verified"};
    resultBox.innerHTML="cached prices";
    let requests=[], finish;
    globalThis.fetch=async (_path, options)=>{requests.push(JSON.parse(options.body));await new Promise(r=>{finish=r;});return {ok:true,json:async()=>({game:"Roblox",shop:"auto-test-shop",results:[{provider:"FoxReload",status:"updated",checked_at:new Date().toISOString()}]})};};
    let reloads=[];
    const refresh=bindPriceRefresh(async silent=>{reloads.push(silent);});
    await refresh();
    assert.equal(requests.length,0);
    panel.hidden=false;
    const active=refresh();
    await new Promise(r=>setImmediate(r));
    assert.equal(requests.length,1);
    assert.equal(select.disabled,false);
    assert.equal(resultBox.innerHTML,"cached prices");
    assert.equal(requests[0].game,"Roblox");
    finish();
    await active;
    assert.deepEqual(reloads,[true]);
    await refresh();
    assert.equal(requests.length,1);
  } finally {core.state.providerComparisonData=previous;globalThis.fetch=oldFetch;}
});

test("supplier filters use exact structured quantity, availability and same-offer region/delivery", async () => {
  const { offerMatches, filterReferenceOffers, quantityKey } = await import("../../bot/miniapp/static/js/screens/supplier_reference.js?v=266");
  const { renderSupplierComparison } = await import("../../bot/miniapp/static/js/screens/providers.js?v=266");
  const previous = { ...core.state };
  const a = {provider:"Supplier A", game:"Roblox", title:"42 Robux", nominal:"42 Robux", quantity:"42", unit:"robux",
    product_type:"currency", region:"US", delivery:"direct_topup", stock_known:true, available:true, currency:"RUB", price:"42"};
  const b = {...a, provider:"Supplier B", region:"GLOBAL", delivery:"gift_card_code", available:false, price:"45"};
  const unknown = {...a, title:"opaque 42", quantity:"", unit:"", stock_known:false, available:false};
  const filter = {quantity:quantityKey(a), stock:"available", region:"US", delivery:"direct_topup"};
  assert.equal(offerMatches(a,filter),true);
  assert.equal(offerMatches(b,filter),false);
  assert.equal(offerMatches(unknown,filter),false);
  assert.equal(offerMatches(unknown,{stock:"unknown",quantity:"unknown"}),true);
  assert.equal(offerMatches({...a,stock_mode:"on_demand"},{stock:"on_demand"}),true);
  assert.equal(filterReferenceOffers({game:"Roblox",unmatched:{"Supplier A":[a,unknown]}},filter)[0].matches.length,1);
  try {
    core.state.providerComparisonData = { game:"Roblox", groups:[{game:"Roblox", nominal:"42 Robux", quantity:"42",
      unit:"robux", product_type:"currency", offers:[a,b]}], stats:{} };
    Object.assign(core.state, {providerComparisonSearch:"",providerComparisonStatus:"all",providerComparisonType:"all",
      providerComparisonRegion:"US",providerComparisonDelivery:"gift_card_code",providerComparisonQuantity:quantityKey(a),providerComparisonStock:"all"});
    renderSupplierComparison();
    assert.doesNotMatch(byId("provider-comparison-result").innerHTML, /class="comparison-card"/);
    core.state.providerComparisonDelivery="direct_topup";
    renderSupplierComparison();
    const html=byId("provider-comparison-result").innerHTML;
    assert.match(html, /Показаны предложения по фильтру/);
    assert.match(html, /<strong>Supplier A<\/strong>/);
    assert.doesNotMatch(html, /<strong>Supplier B<\/strong>|compare-offer-best/);
  } finally { Object.assign(core.state,previous); }
});

test("supplier preview cost reason is visible before expanding reference details", async () => {
  const { renderSupplierComparison } = await import("../../bot/miniapp/static/js/screens/providers.js?v=266");
  const previous = { ...core.state };
  const reason = "Валюта баланса отличается: итоговое списание зависит от конвертации <test>";
  const offer = {provider:"GamesDrop", game:"PUBG Mobile", title:"60 UC", nominal:"60 UC",
    unit:"UC", quantity:"60", product_type:"currency", region:"GLOBAL", delivery:"direct_topup",
    platform:"mobile", stock_known:true, available:true, currency:"RUB", price:"42",
    preview:true, reason, source_id:"1001", cache_fresh:true,
    cache_loaded_at:"2020-01-01T00:00:00Z"};
  try {
    Object.assign(core.state, {providerComparisonData:{game:"PUBG Mobile", groups:[{nominal:"60 UC",
      confirmed:false, offers:[offer]}], unmatched:{GamesDrop:[{...offer,title:"90 UC",source_id:"1002"}]},
      stats:{GamesDrop:{connected:true,sync_status:"ok",unpaired_candidates:1}}},providerComparisonSearch:"",
      providerComparisonStatus:"all",providerComparisonType:"all",providerComparisonRegion:"all",
      providerComparisonDelivery:"all",providerComparisonStock:"all",providerComparisonProvider:"all",
      providerComparisonQuantity:"all"});
    renderSupplierComparison();
    const html = byId("provider-comparison-result").innerHTML;
    const escaped = core.esc(reason);
    assert.ok(html.includes('<div class="procurement-note">'+escaped+'</div>'), "pair warning must be visible");
    const reference = html.split('class="comparison-reference-row"')[1].split('<details')[0];
    assert.ok(reference.includes(escaped), "reference warning must be visible before details");
    assert.doesNotMatch(html, /compare-offer-best|<test>/);
  } finally { Object.assign(core.state, previous); }
});

test("G2Bulk copy differentiates documented USD from unknown legacy prices", async () => {
  const { renderSupplierComparison } = await import("../../bot/miniapp/static/js/screens/providers.js?v=266");
  const source = readFileSync(new URL("../../bot/miniapp/static/js/screens/plugins.js", import.meta.url), "utf8");
  assert.match(source, /Валюта неуточнённых цен G2Bulk/);
  assert.match(source, /Новые номиналы и цены ваучеров за единицу документированы в USD/);
  assert.match(source, /Ручной выбор применяется только к строкам без валюты/);
  assert.doesNotMatch(source, /\(валюта, регион, остаток\) в схеме не заявлена/);
  const old = core.state.providerComparisonData;
  try {
    core.state.providerComparisonData = {game:"PUBG Mobile",groups:[],
      stats:{G2Bulk:{raw_offers:1,missing_currency:1,loaded:true,sync_status:"ok"}}};
    renderSupplierComparison();
    const html = byId("provider-comparison-result").innerHTML;
    assert.match(html, /В сохранённых строках нет подтверждённой валюты/);
    assert.match(html, /останутся справочными/);
  } finally {core.state.providerComparisonData=old;}
});

test("G2Bulk top-up requirements are visible in comparison and reference rows", async () => {
  const { renderSupplierComparison } = await import("../../bot/miniapp/static/js/screens/providers.js?v=266");
  const previous = { ...core.state };
  const offer = {provider:"G2Bulk", game:"PUBG Mobile", title:"60 UC", nominal:"60 UC",
    unit:"UC", quantity:"60", product_type:"currency", delivery:"direct_topup",
    stock_known:true, available:true, currency:"USD", price:"1.25",
    preview:true, reason:"Требуется проверка региона", source_id:"test-60",
    topup_info:{fields:["userid","serverid","charname"], notes:"Не действует для региона <test>"}};
  try {
    Object.assign(core.state, {providerComparisonSearch:"", providerComparisonStatus:"all",
      providerComparisonType:"all", providerComparisonRegion:"all", providerComparisonDelivery:"all",
      providerComparisonStock:"all", providerComparisonProvider:"all", providerComparisonQuantity:"all",
      providerComparisonData:{game:"PUBG Mobile", groups:[{nominal:"60 UC", confirmed:false, offers:[offer]}],
        unmatched:{G2Bulk:[{...offer,title:"90 UC",source_id:"test-90"},
          {...offer,title:"120 UC",source_id:"test-120",topup_info:null},
          {...offer,title:"Ваучер",source_id:"voucher",delivery:"gift_card_code",product_type:"gift_card"}]}}});
    renderSupplierComparison();
    const html = byId("provider-comparison-result").innerHTML;
    const pair = html.split('class="compare-offer-details"')[0];
    const [, reference, unknown, voucher] = html.split('class="comparison-reference-row"');
    for (const block of [pair, reference.split("<details")[0]]) {
      assert.match(block, /Для пополнения нужны: ID игрока, ID сервера, имя персонажа/);
      assert.match(block, /Не действует для региона &lt;test&gt;/);
      assert.match(block, /Требуется проверка региона/);
    }
    assert.match(unknown.split("<details")[0], /Требования к пополнению не подтверждены/);
    assert.doesNotMatch(voucher.split("<details")[0], /Для пополнения нужны|Требования к пополнению/);
    assert.doesNotMatch(html, /compare-offer-best|<test>/);
  } finally { Object.assign(core.state, previous); }
});

test("wallet snapshot respects hidden statistics, explicit zero and missing amounts", async () => {
  const { walletSnapshot } = await import("../../bot/miniapp/static/js/screens/wallet.js?v=266");
  assert.equal(walletSnapshot({stats_visible:false, sales:{frozen_balance:480}}), "");
  for (const frozen_balance of [null, undefined, false, -1, "", "x", Infinity]) {
    assert.equal(walletSnapshot({sales:{frozen_balance}}), "");
  }
  assert.match(walletSnapshot({sales:{frozen_balance:0}}), /В заморозке на Playerok[^]*0 ₽/);
  assert.doesNotMatch(walletSnapshot({sales:{frozen_balance:450, balance_at:"<test>"}}), /<test>|Доступно/);
});

test("financial chart uses only the matching sample and a common zero for losses", async () => {
  const { financeScale } = await import("../../bot/miniapp/static/js/screens/analytics.js?v=266");
  const sample = {net_count:3, revenue_for_net:200, net_profit:50};
  assert.match(financeScale(sample), /left:0%;width:100%[^]*left:0%;width:25%/);
  assert.match(financeScale({...sample,net_profit:-50}), /left:50%;width:50%[^]*left:37.5%;width:12.5%/);
  assert.match(financeScale({...sample,net_profit:0}), /left:0%;width:0%/);
  for (const override of [{net_count:0},{revenue_for_net:null,revenue:999},{net_profit:null},{net_profit:NaN}]) {
    assert.equal(financeScale({...sample,...override}), "");
  }
});
