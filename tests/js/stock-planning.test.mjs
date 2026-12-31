import assert from "node:assert/strict";
import { test } from "node:test";
import { manualStockPlan } from "../../bot/miniapp/static/js/stock-planning.js";

test("seller-entered usage and restock lead are illustrative, not inferred demand", () => {
  assert.deepEqual(manualStockPlan(10, 2, 7, 3), {days: 5, replenish: 7});
  assert.deepEqual(manualStockPlan(0, 0.5, 1, 0), {days: 0, replenish: 1});
  assert.deepEqual(manualStockPlan(20, 1, 1, 0), {days: 20, replenish: 0});
});

test("missing, zero demand, infinities and invalid counts are unknown", () => {
  for (const args of [[10, 0, 1, 0], [10, Infinity, 1, 0], [10, 0.001, 1, 0],
    [-1, 2, 1, 0], [1.2, 2, 1, 0], [2, 1, 1.5, 0], [2, 1, 1, -1],
    [2, 1, 366, 0], [2, 1, 1, 0.5], [undefined, 1, 1, 0]])
    assert.equal(manualStockPlan(...args), null);
});
