// Regression for P2-1: after PATCH the CRM card and the local list must update.
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";

const here = new URL(".", import.meta.url);
globalThis.window = {
  Telegram: null,
  localStorage: { getItem: () => null },
  crypto: { randomUUID: () => "00000000-0000-4000-8000-000000000000" },
};
const stub = () => ({ innerHTML: "", textContent: "", value: "", className: "",
  addEventListener() {}, querySelector: () => stub(), querySelectorAll: () => [] });
globalThis.document = { getElementById: () => stub(), querySelector: () => stub() };

const { applyBuyerProfileUpdate } = await import(pathToFileURL(here.pathname + "../bot/miniapp/static/js/screens/crm.js").href + "?v=265");

function makeCard() {
  const fields = new Map();
  const field = (selector) => {
    if (!fields.has(selector)) fields.set(selector, { value: "", textContent: "", className: "" });
    return fields.get(selector);
  };
  return { querySelector: (selector) => field(selector) };
}

const buyers = [{ buyer_id: "b1", segment: "regular", tags: ["old"], note: "old", purchase_count: 1 }];
const card = makeCard();
const ok = applyBuyerProfileUpdate(buyers, "b1",
  { buyer_id: "b1", segment: "vip", tags: ["new"], note: "updated" }, card);

assert.equal(ok, true);
assert.equal(buyers[0].segment, "vip");
assert.deepEqual(buyers[0].tags, ["new"]);
assert.equal(card.querySelector("[data-buyer-segment]").value, "vip");
assert.equal(card.querySelector("[data-buyer-tags]").value, "new");
assert.equal(card.querySelector("[data-buyer-note]").value, "updated");
assert.equal(card.querySelector(".crm-head .tag").textContent, "VIP");
assert.match(card.querySelector(".crm-head .tag").className, /good/);

const before = buyers.length;
assert.equal(applyBuyerProfileUpdate(buyers, "missing", { buyer_id: "missing", segment: "vip" }, card), false);
assert.equal(buyers.length, before);
assert.equal(buyers[0].segment, "vip");

console.log("P2-1 CRM profile update: ok");