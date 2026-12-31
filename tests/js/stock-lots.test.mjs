import assert from "node:assert/strict";
import { test } from "node:test";

const fields = {
  toast: { classList: { add() {}, remove() {} } },
  "delivery-pool-template": { value: "*", dataset: { connectionId: "12" } },
  "delivery-stock-entries": {}, "delivery-stock-cost": {},
  "delivery-stock-import": {}, "delivery-stock-result": {}
};
globalThis.window = { Telegram: { WebApp: { initData: "synthetic" } }, setTimeout() {}, clearTimeout() {} };
globalThis.document = { getElementById: id => fields[id] };
const { importDeliveryStock, stockCostSummary, stockConsumptionSummary } = await import("../../bot/miniapp/static/js/screens/delivery.js");

test("stock import sends the typed amount exactly and resets both fields on success", async () => {
  for (const price of ["0", "1,01", ""]) {
    fields["delivery-stock-entries"].value = "synthetic";
    fields["delivery-stock-cost"].value = price;
    let request;
    globalThis.fetch = async (path, options) => {
      request = [path, options.method, JSON.parse(options.body)];
      return Response.json({ added: 1 });
    };
    await importDeliveryStock();
    assert.deepEqual(request, ["/api/delivery/stock/import", "POST", {
      connection_id: 12, item_id: "*", entries: "synthetic",
      lot: { version: 1, currency: "RUB", unit_cost: price || null }
    }]);
    assert.equal(fields["delivery-stock-cost"].value, "");
    assert.equal(fields["delivery-stock-entries"].value, "");
    assert.equal(fields["delivery-stock-import"].disabled, false);
  }
});

test("report escapes labels and distinguishes unknown, free and exact partial values", () => {
  const render = known_minor => stockCostSummary([{ item_id: "<img>", state: "available",
    known_minor, known: known_minor === null ? 0 : 1, unknown: 2 }]);
  assert.match(render(null), /н\/д/);
  assert.doesNotMatch(render(null), /0,00 ₽/);
  assert.match(render("0"), /0,00 ₽/);
  assert.match(render("9007199254740993"), /90071992547409,93 ₽/);
  assert.match(render("101"), /неизвестна: 2/);
  assert.doesNotMatch(render("101"), /<img>/);
});

test("expiry import requires opt-in and keeps the exact UTC second", async () => {
  fields["delivery-pool-template"].value = "item";
  fields["delivery-stock-entries"].value = "synthetic";
  fields["delivery-expiry-kind"] = { value: "utc" };
  fields["delivery-expiry-at"] = { value: "2030-05-01T00:00:01Z" };
  let request;
  globalThis.fetch = async (_, options) => {
    request = JSON.parse(options.body);
    return Response.json({ added: 1 });
  };
  window.confirm = () => false;
  await importDeliveryStock();
  assert.equal(request, undefined);
  window.confirm = () => true;
  await importDeliveryStock();
  assert.deepEqual(request.lot, { version: 2, enable_expiry: true, currency: "RUB", unit_cost: null,
    expiry_kind: "utc", expires_at: "2030-05-01T00:00:01Z" });
  assert.equal(fields["delivery-expiry-at"].value, "");
  assert.equal(fields["delivery-expiry-kind"].value, "");
});

test("variant opt-in binds the selected revision and submits both independent declarations", async () => {
  const selector = fields["delivery-pool-template"];
  selector.value = "exact-id";
  selector.selectedOptions = [{ dataset: { revision: "a".repeat(32) } }];
  fields["delivery-stock-entries"].value = "synthetic";
  fields["delivery-expiry-kind"] = { value: "never" };
  const item = { platform: "STORE", region: "KZ", denomination: "4000", currency: "KZT" };
  const batch = { ...item, denomination: "4000.00" };
  for (const [source, spec] of [["item", item], ["lot", batch]]) {
    for (const [name, value] of Object.entries(spec)) fields[`variant-${source}-${name}`] = { value };
  }
  let request;
  globalThis.fetch = async (_, options) => {
    request = JSON.parse(options.body);
    return Response.json({ added: 1 });
  };
  window.confirm = () => false;
  await importDeliveryStock();
  assert.equal(request, undefined);
  window.confirm = () => true;
  await importDeliveryStock();
  assert.equal(request.item_id, "exact-id");
  assert.deepEqual(request.lot, { version: 3, currency: "RUB", unit_cost: null, enable_expiry: true,
    expires_at: null, expiry_kind: "never", enable_variant: true, revision: "a".repeat(32),
    item_variant: item, lot_variant: batch });
  assert.equal(fields["variant-lot-region"].value, "");
});

test("consumption shows only durable receipt coverage, zero and unknown separately", () => {
  const html = stockConsumptionSummary([{item_id:"<img>",receipts:2,known:1,unknown:1,known_minor:"0"}]);
  assert.match(html,/0,00 ₽/);
  assert.match(html,/неизвестная: 1/);
  assert.match(html,/не полная|не расчёт/);
  assert.doesNotMatch(html,/<img>/);
  assert.match(stockConsumptionSummary([{item_id:"item",receipts:1,known:0,unknown:1,known_minor:null}]),/н\/д/);
  assert.match(stockConsumptionSummary([]),/не нулевая себестоимость/);
});
