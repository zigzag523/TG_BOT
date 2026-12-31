import { api, beginRead, esc, state } from "../core.js?v=202";
import { mountAutoTest } from "./procurement_auto_test.js?v=232";

export const root = "/api/procurement/mock";
export const isDemo = data => data?.demo === true && data.currency === "TEST";
export const post = (path, body) => api(path, { method: "POST", body });
export const testAmount = amount => Number.isSafeInteger(amount) ? `${amount} TEST` : "—";
export const productLabel = product => ({ "demo-60": "Демо · 60 единиц", "demo-120": "Демо · 120 единиц" }[product] || "Демо-товар");
export const resultName = result => ({
  SUCCESS: "Подтверждён", DECLINED: "Отклонён", REFUNDED: "Резерв возвращён",
  UNKNOWN: "Нужна сверка", delivered: "Тестовая выдача подтверждена",
  duplicate: "Событие уже обработано", delivery_review: "Выдача требует проверки",
  ignored: "Нет действия для этой сделки", blocked: "Остановлено проверками"
}[result] || "Состояние уточняется");

const pendingKey = shop => "pa.procurementTest.pending." + shop;
const pending = new Map();
function readPending(shop) {
  try {
    const id = pending.get(shop) || sessionStorage.getItem(pendingKey(shop));
    return /^[a-f0-9]{32}$/.test(id || "") ? id : null;
  } catch { return pending.get(shop) || null; }
}
function remember(shop, id) {
  if (id) pending.set(shop, id);
  else pending.delete(shop);
  try {
    if (id) sessionStorage.setItem(pendingKey(shop), id);
    else sessionStorage.removeItem(pendingKey(shop));
  } catch { /* The open Mini App can still check the saved in-memory ID. */ }
}

function quoteRow(row) {
  return `<div class="procurement-row">
    <strong>${esc(row.provider)} · ${testAmount(row.total)}</strong>
    <div class="muted">Цена ${testAmount(row.base)} · сбор ${testAmount(row.fee)} · наценка ${testAmount(row.markup)}</div>
    ${row.within_limit === false ? '<small>Выше лимита</small>' : ""}
  </div>`;
}

function manualForm(host, orders, current, shop) {
  host.innerHTML = `<form class="bulk-form">
    <label class="field-label">Тестовый товар<select class="field" name="product">
      <option value="demo-60">60 единиц</option><option value="demo-120">120 единиц</option></select></label>
    <label class="field-label">Лимит, TEST<input class="field" name="ceiling" type="number" min="1" max="1000000000" step="1" required></label>
    <label class="field-label">После отказа или возврата<select class="field" name="policy">
      <option value="STOP">Остановиться</option><option value="NEXT">Проверить другого поставщика</option></select></label>
    <button class="btn">Проверить цену TEST</button>
  </form><div data-quote class="operation-result" aria-live="polite"></div>
  <div data-manual-state aria-live="polite"></div>`;
  const form = host.querySelector("form");
  const quote = host.querySelector("[data-quote]");
  const status = host.querySelector("[data-manual-state]");
  let busy = false;
  let revision = 0;
  form.oninput = () => { revision++; quote.replaceChildren(); };
  const refreshHistory = () => { if (orders.open) void loadHistory(); };
  const refreshBalance = () => host.parentElement.dispatchEvent(new Event("test-balance-changed"));

  async function checkRequest(action, request_id, box) {
    try {
      const data = await post(root + "/" + action, { request_id });
      if (!current() || !isDemo(data) || data.request_id !== request_id) return;
      if (["SUCCESS", "DECLINED", "REFUNDED"].includes(data.state) && readPending(shop) === request_id) {
        remember(shop, null);
        if (status.contains(box)) { status.textContent = resultName(data.state) + " · " + testAmount(data.total); return; }
        paintPending();
      }
      if (action === "reconcile") refreshBalance();
      box.textContent = resultName(data.state) + " · " + testAmount(data.total);
    } catch {
      if (current()) box.textContent = "Состояние пока не подтверждено. Проверьте историю и повторите проверку статуса.";
    }
  }

  function paintPending() {
    status.replaceChildren();
    const requestId = readPending(shop);
    if (!requestId) return;
    status.innerHTML = `<p>Есть неподтверждённый результат TEST. Сначала проверьте статус этой попытки.</p>
      <button class="btn btn-quiet">Проверить статус TEST</button><div role="status"></div>`;
    const button = status.querySelector("button");
    button.onclick = async () => {
      button.disabled = true;
      await checkRequest("status", requestId, status.querySelector("[role=status]"));
      button.disabled = false;
      refreshHistory();
    };
  }
  paintPending();

  form.onsubmit = async event => {
    event.preventDefault();
    if (busy) return;
    const ticket = ++revision;
    const body = { product: form.elements.product.value, ceiling: form.elements.ceiling.valueAsNumber,
      policy: form.elements.policy.value };
    quote.textContent = "Проверяем цены TEST…";
    try {
      const data = await post(root + "/preview", body);
      if (!current() || ticket !== revision) return;
      if (!isDemo(data) || data.product !== body.product || data.ceiling !== body.ceiling || data.policy !== body.policy) {
        quote.textContent = "Не удалось подтвердить ответ TEST.";
        return;
      }
      const best = data.recommended;
      quote.innerHTML = `<p>${esc(data.message)} Проверено ${esc(data.checked)}.</p>
        ${best ? quoteRow(best) + `<div class="muted">Действует до ${esc(new Date(best.expires_at * 1000).toLocaleTimeString("ru-RU"))}</div>` : ""}
        ${data.alternatives?.length ? `<details class="comparison-diagnostics"><summary>Другие предложения TEST</summary>
          ${data.alternatives.map(quoteRow).join("")}</details>` : ""}`;
      if (!best || !/^[a-f0-9]{64}$/.test(data.version || "") || data.can_submit !== true || !shop || readPending(shop)) return;
      quote.insertAdjacentHTML("beforeend", '<button class="btn" type="button">Подтвердить закупку TEST</button>');
      const button = quote.querySelector("button");
      button.onclick = async () => {
        if (!current() || busy || ticket !== revision || readPending(shop)) return;
        if (!(best.expires_at * 1000 > Date.now())) {
          quote.textContent = "Срок цены истёк. Проверьте цену заново.";
          return;
        }
        if (!window.confirm(`Подтвердить закупку у ${best.provider} за ${testAmount(best.total)}? Лимит ${testAmount(body.ceiling)}. Реальные деньги не списываются.`)) return;
        const request_id = crypto.randomUUID().replaceAll("-", "");
        remember(shop, request_id);
        busy = true;
        button.disabled = true;
        try {
          const result = await post(root + "/execute", { ...body, version: data.version, confirm: true, request_id });
          if (isDemo(result) && result.request_id === request_id) {
            if (["SUCCESS", "DECLINED", "REFUNDED"].includes(result.state)) remember(shop, null);
            if (current()) quote.textContent = resultName(result.state) + " · " + testAmount(result.total);
          } else if (current()) quote.textContent = "Исход не подтверждён. Проверьте статус.";
        } catch (error) {
          if ([400, 401, 403, 404, 409].includes(error.status)) remember(shop, null);
          if (current()) quote.textContent = error.status === 409
            ? "Проверьте историю заказов и обновите цену."
            : "Закупка TEST не подтверждена. Проверьте историю заказов.";
        } finally {
          busy = false;
          if (current()) { paintPending(); refreshHistory(); refreshBalance(); }
        }
      };
    } catch {
      if (current() && ticket === revision) quote.textContent = "Предпросмотр TEST недоступен. Проверьте активный тестовый магазин.";
    }
  };

  const list = orders.querySelector("[data-manual-history]");
  let loading = false;
  async function loadHistory(cursor) {
    if (loading) return;
    loading = true;
    const oldMore = list.querySelector("[data-more]");
    if (oldMore) oldMore.disabled = true;
    try {
      const data = await post(root + "/history", cursor ? { cursor } : {});
      if (!current()) return;
      if (!isDemo(data) || !Array.isArray(data.orders)) throw new Error("invalid history");
      if (!cursor) list.replaceChildren();
      oldMore?.remove();
      if (!cursor && !data.orders.length) list.textContent = "Ручных заказов TEST пока нет.";
      for (const row of data.orders) {
        const card = document.createElement("article");
        card.className = "procurement-row";
        card.innerHTML = `<strong>${esc(productLabel(row.product))} · ${testAmount(row.total)}</strong>
          <div>${esc(row.provider)} · ${resultName(row.state)}</div>
          <div class="muted">${esc(new Date(row.timestamp * 1000).toLocaleString("ru-RU"))}</div>`;
        if (row.state === "UNKNOWN") {
          card.insertAdjacentHTML("beforeend", '<button class="btn btn-quiet">Сверить попытку TEST</button><div role="status"></div>');
          const button = card.querySelector("button");
          button.onclick = async () => {
            button.disabled = true;
            await checkRequest("reconcile", row.request_id, card.querySelector("[role=status]"));
            await loadHistory();
            button.disabled = false;
          };
        }
        list.append(card);
      }
      if (data.next_cursor) {
        list.insertAdjacentHTML("beforeend", '<button class="btn btn-quiet" data-more>Ещё заказы TEST</button>');
        list.querySelector("[data-more]").onclick = () => loadHistory(data.next_cursor);
      }
    } catch {
      if (current() && !cursor) list.textContent = "История ручных заказов TEST недоступна.";
    } finally {
      loading = false;
      if (oldMore) oldMore.disabled = false;
    }
  }
  orders.ontoggle = () => { if (orders.open) void loadHistory(); };
}

export async function mountProcurementTest(host, history, autoHistory, ordersNote) {
  if (!host || !history) return;
  const current = beginRead(host);
  const shop = state.bootstrap?.dashboard?.connections?.find(row => row.active)?.id;
  const catalogue = await api("/api/shared-catalog/prices").catch(() => null);
  if (!current() || catalogue?.mock !== true || !Array.isArray(catalogue.items)) return;
  host.hidden = history.hidden = false;
  ordersNote.textContent = "Здесь показываются заказы TEST. Оформление реальных закупок недоступно.";
  host.innerHTML = `<summary>Тестовые закупки · TEST</summary>
    <p>Демо · реальные деньги не списываются.</p>
    <details class="comparison-diagnostics"><summary>Общий каталог TEST</summary>
      <p class="muted">Справочные цены. Котировка рассчитывается отдельно.</p>
      ${catalogue.items.filter(row => row.mock === true && row.currency === "TEST").map(row =>
        `<div class="metric-row"><span>${esc(row.source)} · ${esc(productLabel(row.product))}</span>
          <strong>${testAmount(row.price_minor)}</strong></div>`).join("") || "<p>Общий каталог TEST пока пуст.</p>"}
    </details>
    <h3>Ручная закупка TEST</h3><div data-manual></div><details data-auto hidden class="comparison-diagnostics"></details>`;
  history.innerHTML = `<summary>Ручные заказы TEST</summary><div data-manual-history></div>`;
  manualForm(host.querySelector("[data-manual]"), history, current, shop);
  void mountAutoTest(host.querySelector("[data-auto]"), autoHistory, current, shop);
}
