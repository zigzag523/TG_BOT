import { api, beginRead, esc, makeRequestId, state } from "../core.js?v=265";
import { mountAutoTest } from "./procurement_auto_test.js?v=265";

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

function quoteRow(row, best = false) {
  return `<div class="procurement-row${best ? " procurement-total" : ""}">
    ${best ? '<div>Итого с расходами</div>' : ""}
    <strong>${esc(row.provider)} · ${testAmount(row.total)}</strong>
    <div class="muted">Цена ${testAmount(row.base)} · сбор ${testAmount(row.fee)}<br>Наценка ${testAmount(row.markup)}</div>
    ${row.within_limit === false ? '<small>Выше лимита</small>' : ""}
  </div>`;
}

function manualForm(host, orders, current, shop) {
  host.innerHTML = `<form class="bulk-form">
    <label class="field-label procurement-half">Тестовый товар<select class="field" name="product">
      <option value="demo-60">60 единиц</option><option value="demo-120">120 единиц</option></select></label>
    <label class="field-label procurement-half">Лимит, TEST<input class="field" inputmode="numeric" name="ceiling" type="number" min="1" max="1000000000" step="1" required></label>
    <label class="field-label">После подтверждённого отказа или возврата<select class="field" name="policy">
      <option value="STOP">Остановиться</option><option value="NEXT">Следующий в лимите</option></select></label>
    <button class="btn">Проверить цену TEST</button>
  </form><div data-quote class="operation-result" aria-live="polite"></div>
  <div data-manual-state aria-live="polite"></div>`;
  const form = host.querySelector("form");
  const quote = host.querySelector("[data-quote]");
  const status = host.querySelector("[data-manual-state]");
  const reveal = box => {
    if (host.closest("details")?.open && host.getClientRects().length) box.scrollIntoView({ block: "nearest" });
  };
  let busy = false;
  let revision = 0;
  form.oninput = () => { revision++; quote.replaceChildren(); };
  const refreshHistory = () => { if (orders.open) void loadHistory(); };
  const refreshBalance = () => host.parentElement.dispatchEvent(new Event("test-balance-changed"));

  async function checkRequest(action, request_id, box) {
    try {
      const data = await post(root + "/" + action, { request_id });
      if (!current()) return;
      if (!isDemo(data) || data.request_id !== request_id) throw new Error("invalid demo status");
      if (["SUCCESS", "DECLINED", "REFUNDED"].includes(data.state) && readPending(shop) === request_id) {
        remember(shop, null);
        if (status.contains(box)) { status.textContent = resultName(data.state) + " · " + testAmount(data.total); return; }
        paintPending();
      }
      if (action === "reconcile") refreshBalance();
      box.textContent = resultName(data.state) + " · " + testAmount(data.total)
        + (data.state === "UNKNOWN" ? ". Резерв сохраняется до сверки в разделе «Заказы»." : "");
      return true;
    } catch {
      if (current()) box.textContent = "Состояние пока не подтверждено. Проверьте историю и повторите проверку статуса.";
    }
  }

  function paintPending(held = false) {
    status.replaceChildren();
    const requestId = readPending(shop);
    if (!requestId) return;
    status.innerHTML = `<p>${held ? "Сумма TEST в резерве до сверки." : "Результат TEST не подтверждён."} Повторная закупка заблокирована. Проверьте статус или откройте «Заказы».</p>
      <button class="btn btn-quiet">Проверить статус TEST</button><div role="status"></div>`;
    const button = status.querySelector("button");
    button.onclick = async () => {
      button.disabled = true;
      const response = status.querySelector("[role=status]");
      response.textContent = "Проверяем статус TEST…";
      await checkRequest("status", requestId, response);
      reveal(status);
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
      const allowed = best && data.can_submit === true && shop && /^[a-f0-9]{64}$/.test(data.version || "");
      const hint = !best ? (data.alternatives?.length ? "Проверьте лимит и предложения." : "Проверьте цену позже.")
        : !allowed ? "Доступен только расчёт. Подтверждение TEST недоступно." : "";
      quote.innerHTML = `<p>${esc(data.message)}</p>
        <div class="muted">Проверено ${esc(data.checked)} · лимит ${testAmount(body.ceiling)}</div>
        ${best ? quoteRow(best, true) + `<div class="muted">Цена до ${esc(new Date(best.expires_at * 1000).toLocaleTimeString("ru-RU"))}</div>` : ""}
        ${data.alternatives?.length ? `<details class="procurement-more"><summary>Другие предложения TEST · ${data.alternatives.length}</summary>
          ${data.alternatives.map(row => quoteRow(row)).join("")}</details>` : ""}
        ${hint ? `<p class="procurement-notice">${hint}</p>` : ""}`;
      quote.querySelector("details")?.addEventListener("toggle", () => reveal(quote));
      if (!allowed || readPending(shop)) return;
      quote.insertAdjacentHTML("beforeend", '<button class="btn" type="button">Подтвердить закупку TEST</button>');
      const button = quote.querySelector("button");
      button.onclick = async () => {
        if (!current() || busy || ticket !== revision || readPending(shop)) return;
        if (!(best.expires_at * 1000 > Date.now())) {
          quote.textContent = "Срок цены истёк. Проверьте цену заново.";
          return;
        }
        const fallback = body.policy === "NEXT" ? "После подтверждённого отказа или возврата возможен другой поставщик в пределах лимита." : "Без смены поставщика.";
        if (!window.confirm(`${productLabel(body.product)}. Подтвердить закупку у ${best.provider} за ${testAmount(best.total)}? Лимит ${testAmount(body.ceiling)}. ${fallback} Реальные деньги не списываются.`)) return;
        const request_id = makeRequestId().replace(/-/g, "");
        remember(shop, request_id);
        busy = true;
        button.disabled = true;
        button.textContent = "Подтверждаем закупку TEST…";
        let held = false;
        try {
          const result = await post(root + "/execute", { ...body, version: data.version, confirm: true, request_id });
          if (isDemo(result) && result.request_id === request_id) {
            held = result.state === "UNKNOWN";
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
          if (current()) {
            paintPending(held);
            if (status.childElementCount) reveal(status);
            refreshHistory();
            refreshBalance();
          }
        }
      };
    } catch {
      if (current() && ticket === revision) quote.textContent = "Предпросмотр TEST недоступен. Проверьте активный тестовый магазин.";
    } finally {
      if (current() && ticket === revision) reveal(quote);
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
          card.insertAdjacentHTML("beforeend", '<p class="procurement-notice">Резерв сохраняется до сверки. Проверка не создаёт новый заказ.</p><button class="btn btn-quiet">Сверить попытку TEST</button><div role="status"></div>');
          const button = card.querySelector("button");
          button.onclick = async () => {
            button.disabled = true;
            const response = card.querySelector("[role=status]");
            response.textContent = "Сверяем заказ TEST…";
            if (await checkRequest("reconcile", row.request_id, response)) await loadHistory();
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
      if (current() && !cursor) list.textContent = "Не удалось загрузить ручные заказы TEST. Закройте и снова откройте список.";
    } finally {
      loading = false;
      if (oldMore) oldMore.disabled = false;
    }
  }
  orders.ontoggle = async () => {
    if (!orders.open) return;
    await loadHistory();
    if (current() && orders.open && orders.getClientRects().length) {
      list.querySelector("article")?.scrollIntoView({ block: "nearest" });
    }
  };
}

export async function mountProcurementTest(host, history, autoHistory, ordersNote) {
  if (!host || !history) return;
  const current = beginRead(host);
  const shop = state.bootstrap?.dashboard?.connections?.find(row => row.active)?.id;
  const catalogue = await api("/api/shared-catalog/prices").catch(() => null);
  if (!current() || catalogue?.mock !== true || !Array.isArray(catalogue.items)) return;
  host.hidden = history.hidden = false;
  const banner = host.closest(".supplier-nav")?.querySelector(".procurement-status");
  if (banner) banner.textContent = "Демо · TEST · без реальной оплаты";
  ordersNote.textContent = "Только тестовые заказы без списания денег.";
  host.innerHTML = `<summary>Тестовые закупки · TEST</summary>
    <p>TEST — условные единицы. Реальные деньги не списываются.</p>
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
