/** Explicit, read-only diagnostic for one selected seller listing and its PAID deal. */
import { api, beginRead, esc, state } from "../core.js?v=266";

const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const fields = [
  ["exact_own_out_paid","Своя оплаченная сделка"],
  ["has_explicit_paid_at","Дата оплаты в сделке"],
  ["has_explicit_currency","Валюта операции RUB"],
  ["has_transaction_id","ID транзакции"],
  ["has_transaction_amount","Сумма транзакции"],
  ["has_transaction_operation_sell","Операция продажи SELL"],
  ["has_transaction_status","Статус транзакции известен"],
  ["transaction_status_confirmed","Транзакция подтверждена"],
  ["has_explicit_seller_id","Явный ID продавца"],
  ["has_explicit_single_quantity","Обычная, не количественная карточка"],
  ["item_sale_exact_join","Точное совпадение в списке продаж"],
  ["item_sale_explicit_paid_at","Дата оплаты в списке продаж"]
];

export function paymentEvidenceMarkup(report) {
  if (report?.can_submit !== false || !fields.every(([key]) => typeof report[key] === "boolean"))
    return '<p role="alert">Ответ проверки неполный. Автозакупка не разрешена.</p>';
  return '<div class="muted">Признаки в ответе API, не разрешение на закупку.</div>' +
    fields.map(([key,label]) => `<div class="metric-row"><span>${esc(label)}</span><strong class="${report[key] ? "good" : "muted"}">${report[key] ? "Есть" : "Не подтверждено"}</strong></div>`).join("") +
    (report.item_sale_coverage_partial === true ? '<p class="muted">Проверена только первая строка продаж.</p>' : "") +
    '<p><strong>Автозакупка отключена.</strong> Списаний и выдачи не было.</p>';
}

function selectedShop() {
  const rows = state.bootstrap?.dashboard?.connections || [];
  const active = rows.filter(row => row.active === true && row.status === "active");
  return active.length === 1 && Number.isSafeInteger(active[0].id) ? active[0].id : null;
}

export function mountPaymentEvidence(host, shop, itemId, scopeCurrent) {
  beginRead(host);
  const allowed = () => state.bootstrap?.user?.can_check_procurement_payment === true
    && selectedShop() === shop && scopeCurrent() && uuid.test(itemId);
  host.hidden = !allowed();
  host.innerHTML = "";
  if (host.hidden) return;
  host.innerHTML = `<details class="comparison-diagnostics"><summary>Проверка оплаты для автозакупки</summary>
    <p class="muted">Откройте собственную оплаченную сделку этой карточки в Playerok. Вставьте только ID сделки, не ключ или данные покупателя.</p>
    <label class="field-label">ID сделки<input class="field" maxlength="36" autocomplete="off" spellcheck="false" data-payment-deal placeholder="UUID сделки"></label>
    <button class="btn btn-quiet" type="button" data-payment-check>Проверить сведения</button>
    <div role="status" data-payment-result aria-live="polite"></div></details>`;
  const input = host.querySelector("[data-payment-deal]");
  const button = host.querySelector("[data-payment-check]");
  const result = host.querySelector("[data-payment-result]");
  input.oninput = () => { beginRead(host); button.disabled = false; result.textContent = ""; };
  button.onclick = async () => {
    const dealId = input.value.trim().toLowerCase();
    if (!allowed() || !uuid.test(dealId)) { result.textContent = "Введите точный ID своей оплаченной сделки."; return; }
    const current = beginRead(host);
    button.disabled = true;
    result.textContent = "Читаем сведения об оплате…";
    try {
      const report = await api("/api/procurement/evidence/payment", {method:"POST",timeoutMs:20000,body:{shop,deal_id:dealId,item_id:itemId}});
      if (!current() || !allowed() || input.value.trim().toLowerCase() !== dealId) return;
      result.innerHTML = paymentEvidenceMarkup(report);
    } catch (_) {
      if (current() && allowed()) result.textContent = "Не удалось прочитать сведения. Проверьте ID сделки, подключение и права. Списаний не было.";
    } finally {
      if (current() && allowed()) button.disabled = false;
    }
  };
}
