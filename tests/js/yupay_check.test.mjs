import assert from "node:assert/strict";
import test from "node:test";

globalThis.window = { Telegram: { WebApp: { initData: "signed-test" } }, setTimeout, clearTimeout };
globalThis.document = { getElementById: () => null };
const { canCheckYuPay, renderYuPayCheck, mountYuPayCheck } = await import("../../bot/miniapp/static/js/screens/yupay_check.js");

test("only the boolean bootstrap capability enables the check", () => {
  for (const flag of [true, false, 1, "true", null, undefined]) {
    assert.equal(canCheckYuPay({ user: { can_check_yupay_roblox_catalog: flag } }), flag === true);
  }
  assert.equal(canCheckYuPay(null), false);
});

test("renders only catalog evidence, escaping dynamic text and keeping unknowns explicit", () => {
  const output = renderYuPayCheck({
    scope: "owner_saved_connection",
    readiness: "unknown",
    reason: "stock_or_region_unconfirmed",
    items: [{
      sku_id: "<img src=x>", section: "topups", denomination: "80 Robux", region: null,
      in_stock: false, stock: 0, price_usd: "0.70", required_fields: ["player_id"],
      secret: "do-not-render",
    }, { section: "vouchers", denomination: "10 USD", required_fields: [] }],
  });
  assert.match(output, /Результат проверки неизвестен/);
  assert.match(output, /&lt;img src=x&gt; · Регион: неизвестно/);
  assert.match(output, /нет в наличии · Остаток: 0 · Цена: 0.70 USD/);
  assert.match(output, /Обязательные поля: player_id/);
  assert.match(output, /Обязательные поля: нет/);
  assert.doesNotMatch(output, /<img|do-not-render/);
  assert.doesNotMatch(renderYuPayCheck({ readiness: "catalog_verified", items: [{ sku_id: "wrong-scope" }] }),
    /Каталог Roblox подтверждён|wrong-scope/);
});

test("connection changes and unrecognized reasons yield safe next steps", () => {
  const data = { scope: "owner_saved_connection", readiness: "unknown", items: [] };
  assert.match(renderYuPayCheck({ ...data, reason: "connection_changed" }), /Подключение изменилось/);
  const unknown = renderYuPayCheck({ ...data, reason: "<script>secret</script>" });
  assert.match(unknown, /Попробуйте снова позже/);
  assert.doesNotMatch(unknown, /secret/);
});

const { state } = await import("../../bot/miniapp/static/js/core.js?v=266");

test("owner click sends only signed read-only action and tab change drops stale result", async () => {
  const prev = globalThis.fetch;
  const calls = [];
  let finish;
  const button = { disabled: false, addEventListener: (_, cb) => button.click = cb };
  const result = { textContent: "", innerHTML: "" };
  const panel = { isConnected: true, querySelector: s => s === "button" ? button : result,
    addEventListener: (_, cb) => panel.reset = cb };
  const response = { ok: true, json: async () => ({scope: "owner_saved_connection", readiness: "catalog_verified", items: [{section: "topups", denomination: "80 Robux"}]}) };
  globalThis.fetch = (url, options) => { calls.push([url, options]); return new Promise(resolve => { finish = resolve; }); };
  try {
    state.bootstrap = {user: {can_check_yupay_roblox_catalog: true}};
    mountYuPayCheck(panel);
    assert.equal(calls.length, 0);
    const first = button.click();
    assert.equal(button.disabled, true);
    await button.click();
    assert.equal(calls.length, 1);
    assert.equal(calls[0][0], "/api/admin/procurement/yupay/roblox-check");
    assert.equal(calls[0][1].method, "POST");
    assert.equal(calls[0][1].headers.Authorization, "tma signed-test");
    assert.deepEqual(JSON.parse(calls[0][1].body), {action: "check_my_saved_yupay_roblox_catalog_only"});
    finish(response); await first;
    assert.match(result.innerHTML, /80 Robux/);
    result.innerHTML = "";
    const second = button.click();
    panel.reset(); finish(response); await second;
    assert.equal(result.innerHTML, "");
    assert.equal(result.textContent, "");
    assert.equal(button.disabled, false);
    state.bootstrap = {user: {can_check_yupay_roblox_catalog: false}};
    await button.click();
    assert.equal(calls.length, 2);
  } finally { globalThis.fetch = prev; state.bootstrap = null; }
});
