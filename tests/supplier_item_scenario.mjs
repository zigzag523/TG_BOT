// Runs only with the mocked owner and two real comparison projections from the Python scenario.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
const { data, lone, card, updated, saved, disconnected } = JSON.parse(readFileSync(0, "utf8"));
const children = new Map(), stored = new Map();
let conflictMode = false;
const conflict = { compatibility_status: "conflict", compatibility_reason: "Название противоречит выбранной игре." };
const node = id => {
  if (!children.has(id)) children.set(id, { isConnected: true, dataset: {}, querySelector: node,
    querySelectorAll: sel => sel === "button" ? [node("result")] : sel === "[data-route]" ? [node("route")] : [] });
  return children.get(id);
};
globalThis.document = { getElementById: node };
globalThis.window = { Telegram: { WebApp: { initData: "mock" } }, setTimeout, clearTimeout,
  localStorage: { getItem: k => stored.get(k), setItem: (k, v) => stored.set(k, v) } };
globalThis.fetch = async (url, options) => {
  assert.ok(url.startsWith("/api/items/cached-search?") || url === "/api/plugins/comparison/item");
  const body = JSON.parse(options.body || "{}");
  if (body.routes) {
    assert.equal(body.version, card.version);
    assert.deepEqual(body.routes, saved.routes.slice(0, body.routes.length));
    return { ok: true, json: async () => ({ ...saved, ...(conflictMode ? conflict : {}), routes: body.routes }) };
  }
  return { ok: true, json: async () => url.includes("cached-search")
    ? { connection_id: Number(data.shop), items: [{ name: card.title, id: card.item_id }] } : (conflictMode ? { ...saved, ...conflict } : card) };
};
const { state } = await import("../bot/miniapp/static/js/core.js?v=266");
const { supplierCost, setRate } = await import("../bot/miniapp/static/js/screens/supplier_cost.js?v=266");
const { renderItemPanel, itemEstimate } = await import("../bot/miniapp/static/js/screens/supplier_item.js?v=277");
setRate("USD", 100);
state.providerComparisonData = lone || data;
const draw = () => {
  const current = state.providerComparisonData;
  const pairs = current.groups.map(g => ({ ...g, offers: g.offers.map(o => supplierCost(o, 10, 2)) }));
  for (const row of current.standalone_offers || []) {
    const offer = supplierCost(row, 10, 2);
    pairs.push({ game: offer.game, nominal: offer.nominal, standalone: true, confirmed: offer.eligible, offers: [offer] });
  }
  renderItemPanel(current, pairs,
    draw, async () => { state.providerComparisonData = { ...data }; draw(); }, Date.now());
};
draw();
node("input").value = "PUBG";
node("result").dataset.item = "0";
await node("[data-search]").onclick();
await node("result").onclick();
const estimate = () => node("[data-estimate]").innerHTML;
assert.doesNotMatch(estimate(), /Оценочная маржа/);
assert.match(estimate(), /Совместимость/);
node("select").value = "0";
node("[data-link]").onclick();
if (saved) {
  assert.match(estimate(), /Разрешить для расчёта/);
  node("route").dataset.route = "0";
  await node("route").onclick();
  assert.match(estimate(), /Единственный вариант/);
  assert.match(estimate(), /Прямое пополнение/);
  assert.doesNotMatch(estimate(), /direct_topup/);
  assert.match(estimate(), /Автозакупка и выдача отключены/);
  node("select").value = "0";
  node("[data-link]").onclick();
  node("route").dataset.route = "1";
  await node("route").onclick();
  assert.match(estimate(), /Минимальная цена · FoxReload/);
  assert.match(estimate(), /84,50 ₽/);
  assert.match(estimate(), /120,50 ₽/);
  // Changing the actual exchange rate reverses the ranking.
  setRate("USD", 80);
  draw();
  assert.match(estimate(), /Минимальная цена · ReSellCodes/);
  assert.match(estimate(), /81,20 ₽/);
  setRate("USD", 100);
  for (const changes of [{ stock_known: false }, { available: false }, { cache_fresh: false }]) {
    const snapshot = structuredClone(data);
    Object.assign(snapshot.groups[0].offers.find(row => row.provider === "FoxReload"), changes);
    state.providerComparisonData = snapshot;
    draw();
    assert.match(estimate(), /Единственный вариант · ReSellCodes/);
  }
  state.providerComparisonData = disconnected;
  draw();
  assert.match(estimate(), /Единственный вариант · ReSellCodes/);
  assert.match(estimate(), /SKU исчез или изменился/);
  assert.doesNotMatch(estimate(), /FoxReload · fox-60-uc/);
  setRate("USD", null);
  draw();
  assert.match(estimate(), /Нет доступных маршрутов/);
  // Existing routes remain removable, even if current verified card contradicts the game.
  conflictMode = true;
  setRate("USD", 100);
  state.providerComparisonData = data;
  draw();
  await node("[data-search]").onclick();
  await node("result").onclick();
  assert.match(estimate(), /Название противоречит выбранной игре/);
  assert.match(estimate(), /Расчёт недоступен/);
  assert.match(estimate(), /Исключить из расчёта/);
  assert.doesNotMatch(estimate(), /data-link|Разрешить для расчёта|Оценочная маржа|Минимальная цена|Единственный вариант/);
  assert.ok(itemEstimate({ ...card, ...conflict }, supplierCost(data.groups[0].offers[0], 10, 2)).issue);
  node("route").dataset.route = "1";
  await node("route").onclick();
  assert.match(estimate(), /Исключить из расчёта/);
  assert.match(estimate(), /Отвязать/);
  assert.doesNotMatch(estimate(), /Разрешить для расчёта|Оценочная маржа/);
  process.exit(0);
}
assert.match(estimate(), /29,50 ₽/);
assert.match(estimate(), /Нет сравнимого аналога/);
assert.doesNotMatch(estimate(), /13,00 ₽/);
const original = lone.standalone_offers[0];
state.providerComparisonData = { ...lone, standalone_offers: [{ ...original, cache_fresh: false }] };
draw();
assert.doesNotMatch(estimate(), /Оценочная маржа/);
state.providerComparisonData = data;
draw();
assert.match(estimate(), /29,50 ₽/);
assert.doesNotMatch(estimate(), /Нет сравнимого аналога/);
node("select").value = "0";
node("[data-link]").onclick();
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
