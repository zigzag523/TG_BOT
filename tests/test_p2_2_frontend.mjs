// Regression for P2-2: partial history must not be described as "still loading".
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";

const here = new URL(".", import.meta.url);
const stub = () => ({ innerHTML: "", textContent: "", value: "", className: "",
  addEventListener() {}, querySelector: () => stub(), querySelectorAll: () => [] });
const viewEl = { innerHTML: "", textContent: "" };
globalThis.window = {
  Telegram: null,
  localStorage: { getItem: () => null },
  crypto: { randomUUID: () => "00000000-0000-4000-8000-000000000000" },
};
globalThis.document = { getElementById: (id) => (id === "view" ? viewEl : stub()), querySelector: () => stub(), querySelectorAll: () => [] };

const core = await import(pathToFileURL(here.pathname + "../bot/miniapp/static/js/core.js").href + "?v=265");
const { renderHome } = await import(pathToFileURL(here.pathname + "../bot/miniapp/static/js/screens/home.js").href + "?v=265");

function renderWith(state) {
  core.state.bootstrap = {
    user: { first_name: "Тест" },
    dashboard: {
      plan: "PRO", connections: [], wallet_history_available: false,
      sales: { confirmed_count: 1, revenue: 100, waiting_count: 0, frozen_balance: 0 },
      sales_sync_state: state,
    },
  };
  renderHome();
  return viewEl.innerHTML;
}

assert.match(renderWith("partial"), /загружена частично/);
assert.doesNotMatch(renderWith("partial"), /ещё загружается/);
assert.match(renderWith("running"), /ещё загружается/);
assert.doesNotMatch(renderWith("done"), /загружена частично|ещё загружается/);

console.log("P2-2 home partial history: ok");