// Runs only with the mocked owner and two real comparison projections from the Python scenario.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
const { data, card, updated } = JSON.parse(readFileSync(0, "utf8"));
const children = new Map(), stored = new Map();
const node = id => {
  if (!children.has(id)) children.set(id, { isConnected: true, dataset: {}, querySelector: node,
    querySelectorAll: sel => sel === "button" ? [node("result")] : [] });
  return children.get(id);
};
globalThis.document = { getElementById: node };
globalThis.window = { Telegram: { WebApp: { initData: "mock" } }, setTimeout, clearTimeout,
  localStorage: { getItem: k => stored.get(k), setItem: (k, v) => stored.set(k, v) } };
globalThis.fetch = async url => {
  assert.ok(url.startsWith("/api/items/cached-search?") || url === "/api/plugins/comparison/item");
  return { ok: true, json: async () => url.includes("cached-search")
    ? { connection_id: Number(data.shop), items: [{ name: card.title, id: card.item_id }] } : card };
};
const { state } = await import("../bot/miniapp/static/js/core.js?v=202");
const { supplierCost, setRate } = await import("../bot/miniapp/static/js/screens/supplier_cost.js?v=202");
const { renderItemPanel, itemEstimate } = await import("../bot/miniapp/static/js/screens/supplier_item.js?v=203");
setRate("USD", 100);
state.providerComparisonData = data;
const draw = () => {
  const current = state.providerComparisonData;
  renderItemPanel(current, current.groups.map(g => ({ ...g, offers: g.offers.map(o => supplierCost(o, 10, 2)) })),
    draw, async () => {}, Date.now());
};
draw();
node("input").value = "PUBG";
node("result").dataset.item = "0";
await node("[data-search]").onclick();
await node("result").onclick();
const estimate = () => node("[data-estimate]").innerHTML;
assert.doesNotMatch(estimate(), /Оценочная маржа/);
for (let i = 0; i < 2; i++) {
  node("select").value = "0";
  node("[data-link]").onclick();
}
assert.match(estimate(), /29,50 ₽/); // 150 * .80 * .95 - (75 * 1.10 + 2)
assert.match(estimate(), /Безубыточность от 112,00 ₽/);
assert.match(estimate(), /13,00 ₽/);
state.providerComparisonData = updated;
draw();
assert.match(estimate(), /24,00 ₽/);
const offer = supplierCost(data.groups[0].offers[0], 10, 2);
for (const bad of [{ priceExpiry: 0 }, { comparablePrice: null }, { eligible: false }])
  assert.ok(itemEstimate(card, { ...offer, ...bad }).issue);
assert.ok(itemEstimate({ ...card, withdrawal: null }, offer).issue);

updated.stats.FoxReload.connected = false;
draw();
assert.doesNotMatch(estimate(), /24,00 ₽/);
assert.match(estimate(), /Нужно проверить/);
state.providerComparisonData = { ...updated, shop: "42", item_scope: "other-store" };
draw();
assert.doesNotMatch(node("supplier-item-panel").innerHTML, /Оценочная маржа/);
