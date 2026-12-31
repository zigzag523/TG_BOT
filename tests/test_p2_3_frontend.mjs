// Regression for P2-3: search/filter must be clearly bounded to the loaded page.
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";

const here = new URL(".", import.meta.url);
function makeEl(id) {
  const el = {
    id, innerHTML: "", textContent: "", value: "", className: "", hidden: false, disabled: false,
    dataset: {}, listeners: {},
    addEventListener(ev, fn) { (el.listeners[ev] ||= []).push(fn); },
    querySelector() { return makeEl("qs"); },
    querySelectorAll() { return []; },
    click() {}, focus() {}, setAttribute() {}, removeAttribute() {},
  };
  return el;
}
const byId = new Map();
const getEl = (id) => { if (!byId.has(id)) byId.set(id, makeEl(id)); return byId.get(id); };

globalThis.window = {
  Telegram: { WebApp: { initData: "test-init-data" } },
  localStorage: { getItem: () => null },
  crypto: { randomUUID: () => "00000000-0000-4000-8000-000000000000" },
  setTimeout: globalThis.setTimeout, clearTimeout: globalThis.clearTimeout,
};
globalThis.document = { getElementById: getEl, querySelector: () => makeEl("qs"), querySelectorAll: () => [] };

const buyers = [
  { buyer_id: "b1", buyer_display_name: "Анна", buyer_username: "anna", segment: "regular", tags: [], note: "",
    purchase_count: 1, spent_total: 100, average_order_value: 100, refunds_count: 0, last_seen_at: null, first_seen_at: null },
  { buyer_id: "b2", buyer_display_name: "Борис", buyer_username: "boris", segment: "vip", tags: [], note: "",
    purchase_count: 2, spent_total: 300, average_order_value: 150, refunds_count: 0, last_seen_at: null, first_seen_at: null },
];
const cardsEl = makeEl("buyer-cards");
cardsEl.querySelectorAll = () => buyers.map((buyer) => ({
  dataset: { buyerCard: buyer.buyer_id },
  textContent: `${buyer.buyer_display_name} ${buyer.buyer_username}`,
  hidden: false,
}));
byId.set("buyer-cards", cardsEl);

globalThis.fetch = async (url) => {
  if (String(url).includes("/api/buyers")) {
    return new Response(JSON.stringify({
      items: buyers, total: 100, has_more: true, connection_id: "c1",
      coverage: { deals_total: 10, with_buyer: 8, without_buyer: 2 }, backfilled: 0,
    }), { status: 200, headers: { "Content-Type": "application/json" } });
  }
  throw new Error(`unexpected fetch: ${url}`);
};

const core = await import(pathToFileURL(here.pathname + "../bot/miniapp/static/js/core.js").href + "?v=202");
const { loadBuyerCRM } = await import(pathToFileURL(here.pathname + "../bot/miniapp/static/js/screens/crm.js").href + "?v=203");
core.state.bootstrap = {
  user: { first_name: "Тест" },
  dashboard: { features: ["new_sales", "new_messages"], connections: [] },
};

const box = getEl("crm-content");
await loadBuyerCRM(false);
const html = box.innerHTML;
assert.match(html, /Поиск и фильтры применяются к загруженным 2 из 100/);
assert.match(html, /Поиск по загруженным \(2 из 100\)/);
assert.match(getEl("buyer-filter-count").textContent, /Показано 2 из 2 загруженных из 100/);

// Поиск по загруженной странице находит совпадение и честно показывает границу.
getEl("buyer-search").value = "анна";
getEl("buyer-search").listeners.input[0]();
assert.match(getEl("buyer-filter-count").textContent, /Показано 1 из 2 загруженных из 100/);

// Поиск по незагруженному покупателю не выдаёт себя за поиск по всей базе.
getEl("buyer-search").value = "неизвестный";
getEl("buyer-search").listeners.input[0]();
assert.match(getEl("buyer-filter-count").textContent, /Показано 0 из 2 загруженных из 100/);

console.log("P2-3 CRM search boundary: ok");