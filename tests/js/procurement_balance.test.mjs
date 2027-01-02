import assert from "node:assert/strict";
import { test } from "node:test";

globalThis.document = { getElementById: () => null, querySelector: () => null };
globalThis.window = { Telegram: { WebApp: { initData: "fixture" } }, setTimeout, clearTimeout };
const { balanceMarkup, canReadBalance, mountBalance, rubles } = await import("../../bot/miniapp/static/js/procurement-balance.js?v=273");
const { canCredit, creditRequest, submitAttestation } = await import("../../bot/miniapp/static/js/procurement-credit.js?v=273");

const owner = { can_manage_connections: true, active_connection_status: "active",
  connections: [{ active: true, id: 7, status: "active" }] };
const snapshot = { status: "ready", currency: "RUB", available_minor: 0, reserved_minor: 1, spent_minor: 24,
  history: ["hold", "capture", "hold", "release", "hold", "credit"].map((kind, i) => ({
    kind, amount_minor: [1,24,24,2,2,25][i], recorded_at: "2026-01-01T10:20:00Z", payment_id: "PRIVATE" })),
  has_more: false };

test("seller-wide read independent of store, never implies permission to attest", () => {
  assert.equal(canReadBalance(owner), true);
  for (const changes of [{ active_connection_status: "error" },
    { connections: [] }, { connections: [...owner.connections, ...owner.connections] }]) {
    assert.equal(canReadBalance({ ...owner, ...changes }), true);
  }
  assert.equal(canReadBalance({ ...owner, can_manage_connections: false }), false);
  assert.equal(canReadBalance(), false);
  for (const value of [undefined, false, "true", 1, null, true]) {
    assert.equal(canCredit({ user: { can_manual_procurement_credit: value }, dashboard: { ...owner, plan: "OWNER" } }), value === true);
  }
});

test("wallet mounts for disconnected seller and requests signed account-wide balance", async () => {
  const { state } = await import("../../bot/miniapp/static/js/core.js?v=266");
  const previous = state.bootstrap;
  const prevGet = document.getElementById;
  const prevFetch = globalThis.fetch;
  const box = { innerHTML: "", textContent: "", isConnected: true };
  const button = { disabled: false, addEventListener() {} };
  const root = { hidden: true, innerHTML: "", lastElementChild: box, querySelector: () => button };
  const requests = [];
  try {
    document.getElementById = id => id === "rub-account" ? root : null;
    state.bootstrap = { dashboard: { can_manage_connections: true, connections: [], active_connection_status: "auth_failed" } };
    globalThis.fetch = async (path, options) => {
      requests.push([path, options.headers.Authorization]);
      return { ok: true, json: async () => snapshot };
    };
    mountBalance();
    await new Promise(resolve => setTimeout(resolve, 0));
    assert.equal(root.hidden, false);
    assert.deepEqual(requests, [["/api/procurement/balance", "tma fixture"]]);
    assert.match(box.innerHTML, /0,00 ₽/);
    assert.equal(button.disabled, false);
    root.hidden = true;
    state.bootstrap.dashboard.can_manage_connections = false;
    mountBalance();
    assert.equal(root.hidden, true);
    assert.equal(requests.length, 1);
  } finally {
    state.bootstrap = previous;
    document.getElementById = prevGet;
    globalThis.fetch = prevFetch;
  }
});

test("unverified and incomplete balances never fabricate zeros or expose partial results", () => {
  const empty = { status: "not_configured", currency: null, available_minor: null,
    reserved_minor: null, spent_minor: null, history: [], has_more: false };
  for (const [data, label] of [[empty, "Счёт не настроен"],
    [{ ...empty, status: "unfunded", currency: "RUB" }, "Счёт не пополнен"]]) {
    const text = balanceMarkup(data);
    assert.match(text, /0,00 ₽/);
    assert.ok(text.includes(label));
  }
  for (const status of ["unknown", "not_configured", "unfunded"]) {
    assert.doesNotMatch(balanceMarkup({ ...snapshot, status }), /₽/);
  }
  for (const changes of [{ currency: "USD" }, { available_minor: null }, { reserved_minor: -1 },
    { spent_minor: 2 ** 53 }, { history: null }, { history: [{ ...snapshot.history[0], kind: "constructor" }] },
    { history: [{ ...snapshot.history[0], amount_minor: 2 ** 53 }] }]) {
    assert.doesNotMatch(balanceMarkup({ ...snapshot, ...changes }), /₽/);
  }
});

test("public journal preserves ordering, reserve semantics, limit and exact kopecks", () => {
  const text = balanceMarkup({ ...snapshot, history: [...snapshot.history, { ...snapshot.history[0], kind: "refund" }] });
  assert.match(text, /0,00 ₽.*Из доступных в резерв.*Из резерва в расходы.*Вернулось в доступные средства.*Зачисление/s);
  assert.doesNotMatch(text, /PRIVATE|последние 50/);
  assert.match(text, /Возврат поставщика/);
  const many = balanceMarkup({ ...snapshot, history: Array(50).fill(snapshot.history[0]), has_more: true });
  assert.equal(many.match(/<li>/g).length, 50);
  assert.match(many, /последние 50/);
  assert.equal(rubles(Number.MAX_SAFE_INTEGER).replaceAll(" ", ""), "90071992547409,91 ₽");
});

test("external payment keeps leading zeros, exact integers and fixed fields", () => {
  assert.deepEqual(creditRequest("7", "123,4", "0001-Z._"), { seller_telegram_id: 7, amount_minor: 12340,
    currency: "RUB", payment_id: "0001-Z._", attestation: "external_payment_received_and_checked" });
  assert.equal(creditRequest("7", "90071992547409.91", "0").amount_minor, Number.MAX_SAFE_INTEGER);
  assert.equal(creditRequest("7", "0.01", "0").amount_minor, 1);
  for (const amount of ["0", "90071992547409,92", "1e5", "0.001", "-2", "1.", "1 000"]) {
    assert.equal(creditRequest("1", amount, "A"), null);
  }
  for (const id of ["0", "9007199254740992", "7.1", "1e3"]) assert.equal(creditRequest(id, "1", "A"), null);
  for (const id of ["", "a", "-AB", "1 2", "A".repeat(97), "<script>"]) assert.equal(creditRequest("1", "1", id), null);
});

test("credit responses distinguish replay, conflict, refusal and an unresolved first attempt", async () => {
  const body = creditRequest("7", "1", "0001");
  for (const status of ["recorded", "already_recorded"]) {
    const send = async (path, options) => {
      assert.equal(path, "/api/admin/procurement/credit");
      assert.equal(options.method, "POST");
      assert.strictEqual(options.body, body);
      return { status, entry_id: 1 };
    };
    assert.equal(await submitAttestation(send, body, true), status);
  }
  for (const status of [400, 401, 403, 404, 409, 503, undefined]) {
    const failed = async () => { throw Object.assign(new Error(), { status }); };
    assert.equal(await submitAttestation(failed, body, false), status < 500 ? status : "unknown");
    assert.equal(await submitAttestation(failed, body, true), status === 409 ? 409 : "unknown");
  }
  assert.equal(await submitAttestation(async () => ({ status: "recorded" }), body, false), "unknown");
});
