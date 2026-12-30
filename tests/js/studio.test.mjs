import assert from "node:assert/strict";
import { test } from "node:test";

class NodeMock extends EventTarget {
  constructor() {
    super();
    this.dataset = {};
    this.style = {};
    this.attrs = new Map();
    this.children = [];
    this.classList = { add() {}, remove() {}, toggle() {} };
    this.isConnected = true;
    this.hidden = false;
    this.disabled = false;
  }
  setAttribute(key, value) { this.attrs.set(key, value); }
  getAttribute(key) { return this.attrs.get(key); }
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
const studio = await import("../../bot/miniapp/static/js/studio.js?v=144");
const home = await import("../../bot/miniapp/static/js/screens/home.js?v=144");
const core = await import("../../bot/miniapp/static/js/core.js?v=144");

test("theme toggles locally and updates Telegram chrome; no secret state", () => {
  studio.applyStudioTheme("light");
  assert.equal(document.documentElement.dataset.theme, "light");
  assert.equal(storage.get("pa.miniapp.theme"), "light");
  assert.equal(byId("meta").getAttribute("content"), "#f1f3f5");
  assert.deepEqual(colors.slice(-3), [["header","#f1f3f5"],["background","#f1f3f5"],["bottom","#f1f3f5"]]);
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
  assert.match(html,/Вс: 6 подтверждений/);
  assert.doesNotMatch(html,/₽|выручка/i);
  assert.match(home.renderHomeWeekdays({weekdays:weekdays.map(row=>({...row,sales:0}))}),/Нет подтверждений/);
  assert.match(home.renderHomeWeekdays({weekdays:weekdays.slice(1)}),/недоступны/);
  assert.match(home.renderHomeWeekdays({weekdays:weekdays.map(row=>({...row,sales:null}))}),/недоступны/);
  assert.match(home.renderHomeWeekdays({weekdays:weekdays.map(row=>({...row,sales:-1}))}),/недоступны/);
});

test("hidden statistics never request or show a graph, while navigation survives", () => {
  core.state.bootstrap={dashboard:{features:["sales_stats"],stats_visible:false,sales:null,plan:"PRO",connections:[]}};
  home.renderHome();
  const html=core.view.innerHTML;
  assert.match(html,/Отключено/);
  assert.doesNotMatch(html,/studio-home-period|studio-home-chart/);
  assert.match(html,/data-go="delivery"/);
  assert.match(html,/data-go="account"/);
  assert.doesNotMatch(html,/data-go="wallet"/);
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
  const chart = await import("../../bot/miniapp/static/js/chart.js?v=146");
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
