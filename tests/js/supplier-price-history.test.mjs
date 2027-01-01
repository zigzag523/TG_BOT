import assert from "node:assert/strict";
import { test } from "node:test";
import { observeSupplierPrices, priceChangeLabel } from "../../bot/miniapp/static/js/screens/supplier_price_history.js?v=264";
test("only a new verified quote on the same store and exact SKU reports a native price change", () => {
  let saved = "", writes = 0;
  const storage = { getItem: () => saved || null, setItem: (_key, value) => { saved = value; writes++; } };
  const base = Date.parse("2026-12-31T11:00:00Z");
  const ref = "v1-" + "a".repeat(64), scope = "v1-" + "1".repeat(64);
  const row = { provider: "G2Bulk", link_ref: ref, price: "9.1500", currency: "USD",
    stock_known: true, available: true, cache_fresh: true, cache_loaded_at: new Date(base).toISOString() };
  const data = { item_scope: scope, stats: { G2Bulk: { available: true, sync_status: "ok" } }, groups: [{ offers: [row] }] };
  assert.equal(observeSupplierPrices(data, base, storage).size, 0);
  assert.equal(observeSupplierPrices(data, base + 100, storage).size, 0);
  assert.equal(writes, 1);
  const newer = { ...row, price: "9.40", cache_loaded_at: new Date(base + 1000).toISOString() };
  const next = { ...data, groups: [{ offers: [newer] }] };
  const change = observeSupplierPrices(next, base + 1000, storage).get(ref);
  assert.equal(change.direction, "up");
  assert.equal(change.previousPrice, "9.15");
  assert.match(priceChangeLabel(change), /предыдущая проверка на этом устройстве/);
  assert.equal(observeSupplierPrices(next, base + 2000, storage).get(ref).previousPrice, "9.15");
  assert.equal(writes, 2);
  assert.equal(observeSupplierPrices(data, base + 2000, storage).size, 0);
  assert.equal(observeSupplierPrices({ ...next, item_scope: "v1-" + "2".repeat(64) }, base + 2000, storage).size, 0);
  assert.equal(observeSupplierPrices({ ...next, groups: [{ offers: [{ ...newer, currency: "RUB", cache_loaded_at: new Date(base + 3000).toISOString() }] }] }, base + 3000, storage).size, 0);
  assert.equal(observeSupplierPrices({ ...next, groups: [{ offers: [{ ...newer, preview: true }] }] }, base + 4000, storage).size, 0);
  assert.equal(observeSupplierPrices(next, base + 3600000, storage).size, 0);
});
test("device history has a fixed cap", () => {
  let saved = "";
  const storage = { getItem: () => saved || null, setItem: (_key, value) => { saved = value; } };
  const now = Date.now();
  const offers = Array.from({ length: 400 }, (_, i) => ({
    provider: "G2Bulk", link_ref: "v1-" + i.toString(16).padStart(64, "0"), price: "1", currency: "USD",
    stock_known: true, available: true, cache_fresh: true, cache_loaded_at: new Date(now).toISOString()
  }));
  observeSupplierPrices({ item_scope: "v1-" + "a".repeat(64), groups: [{ offers }],
    stats: { G2Bulk: { available: true, sync_status: "ok" } } }, now, storage);
  assert.equal(JSON.parse(saved).length, 300);
});

test("history is optional when Telegram WebView blocks local storage", () => {
  const former = globalThis.window;
  globalThis.window = {};
  Object.defineProperty(globalThis.window, "localStorage", { get() { throw new Error("blocked"); } });
  try { assert.equal(observeSupplierPrices({ item_scope: "v1-" + "a".repeat(64) }).size, 0); }
  finally { globalThis.window = former; }
});

test("GamesDrop native EUR and KZT observations stay separate", () => {
  let saved = "";
  const storage = { getItem: () => saved || null, setItem: (_key, value) => { saved = value; } };
  const now = Date.now();
  const ref = "v1-" + "a".repeat(64);
  const row = { provider: "GamesDrop", link_ref: ref, price: "450", currency: "KZT",
    stock_known: true, available: true, cache_fresh: true, cache_loaded_at: new Date(now).toISOString() };
  const data = { item_scope: "v1-" + "b".repeat(64), stats: { GamesDrop: { connected: true, sync_status: "ok" } },
    groups: [{ offers: [row] }] };
  observeSupplierPrices(data, now, storage);
  const updated = { ...row, price: "460", cache_loaded_at: new Date(now + 1000).toISOString() };
  assert.equal(observeSupplierPrices({ ...data, groups: [{ offers: [updated] }] }, now + 1000, storage).get(ref).currency, "KZT");
  const eur = { ...updated, price: "1", currency: "EUR", cache_loaded_at: new Date(now + 2000).toISOString() };
  assert.equal(observeSupplierPrices({ ...data, groups: [{ offers: [eur] }] }, now + 2000, storage).size, 0);
  const eurNew = { ...eur, price: "1.1", cache_loaded_at: new Date(now + 3000).toISOString() };
  assert.equal(observeSupplierPrices({ ...data, groups: [{ offers: [eurNew] }] }, now + 3000, storage).get(ref).currency, "EUR");
});
