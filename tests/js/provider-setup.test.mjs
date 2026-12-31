import assert from "node:assert/strict";
import { test } from "node:test";
globalThis.document = { getElementById: () => ({}) };
globalThis.window = { Telegram: { WebApp: { initData: "mock" } },
  localStorage: { getItem: () => null, setItem() {} }, setTimeout, clearTimeout };
const { state } = await import("../../bot/miniapp/static/js/core.js?v=202");
const { partnerControls, partnerSetupStatus, bindPartners } = await import("../../bot/miniapp/static/js/screens/partner_controls.js?v=208");
test("supplier setup distinguishes stored credentials, unverified catalog, stale snapshot and success", async () => {
  const now = Date.now();
  const game = "PUBG Mobile";
  const data = { shop: "17", game, partners: { ogpixelpay: "OGPixelPay" },
    stats: { OGPixelPay: { connected: false } } };
  assert.match(partnerControls(data), /ogpixelpay\.com\/partners\/wholesale\/docs/);
  assert.match(partnerControls(data), /Сохранить и проверить каталог/);
  assert.match(partnerSetupStatus({ connected: true }, game, now), /не проверен/);
  const good = { connected: true, loaded: true, sync_status: "ok", snapshot_game: game,
    last_success_at: new Date(now).toISOString(), candidates: 2 };
  assert.match(partnerSetupStatus(good, game, now), /2 предложений/);
  assert.match(partnerSetupStatus({ ...good, snapshot_game: "Roblox" }, game, now), /другой игры/);
  assert.match(partnerSetupStatus({ ...good, sync_status: "error" }, game, now), /старый снимок/);
  assert.match(partnerSetupStatus({ ...good, last_success_at: new Date(now - 3600000).toISOString() }, game, now), /устарел/);
  state.providerComparisonData = data;
  const input = { value: "synthetic-test-key" }, status = {};
  let handler, reloaded = 0, requests = [];
  const row = { dataset: { partner: "ogpixelpay" }, isConnected: true,
    querySelector: sel => sel === "input" ? input : sel === "[role=status]" ? status : null,
    addEventListener(_event, cb) { handler = cb; }, closest: () => ({}) };
  const box = { querySelectorAll: () => [row], querySelector: () => row };
  globalThis.fetch = async (_url, options) => {
    const body = JSON.parse(options.body);
    requests.push(body);
    if (body.action === "connect") return { ok: true, json: async () => ({ connected: true }) };
    return { ok: false, status: 400, json: async () => ({ error: "catalog_unavailable" }) };
  };
  bindPartners(box, data, async () => { reloaded++; });
  await handler({ target: { dataset: { action: "connect" } } });
  assert.equal(requests.length, 2);
  assert.equal(requests[0].token, "synthetic-test-key");
  assert.deepEqual(requests[1], { action: "refresh", provider: "ogpixelpay", game, shop: "17" });
  assert.equal(input.value, "");
  assert.match(status.textContent, /Ключ сохранён/);
  assert.equal(reloaded, 1);
});
