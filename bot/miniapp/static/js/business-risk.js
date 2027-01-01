/** Local observed business evidence, no trading actions or automated notifications. */
import { api, beginRead, esc, money, number, state } from "./core.js?v=264";

function currentStore() {
  const d = state.bootstrap?.dashboard;
  if (d?.business_risks_available !== true || !Array.isArray(d.features) || !d.features.includes("sales_stats")
      || !d.features.some(value => value === "profit" || value === "auto_delivery") || !Array.isArray(d.connections)) return null;
  const active = d.connections.filter(row => row?.active === true);
  return active.length === 1 && active[0].status === "active" && Number.isSafeInteger(active[0].id) && active[0].id > 0
    ? active[0].id : null;
}

export function businessRiskMarkup() {
  return currentStore() ? '<section class="panel"><details><summary class="section-title">Бизнес-риски · локальные наблюдения</summary><p class="muted">Отдельно от технических ошибок. Сверьте конкретные финансовые и складские наблюдения; это не полное обнаружение аномалий.</p><button id="business-risk-read" type="button" class="btn btn-quiet">Проверить локальные данные</button><div id="business-risk-result" aria-live="polite"></div></details></section>' : "";
}

function lossAmount(value) {
  return value === 0 ? "менее 0,01 ₽" : money(value);
}

export function renderBusinessRisks(data) {
  if (data?.version !== 1 || data.read_only !== true || data.coverage !== "local_observations_only" || data.currency !== "RUB") {
    return '<p class="muted">Не удалось подтвердить область локального отчёта.</p>';
  }
  const f = data.financial || {}, s = data.inventory || {};
  let financial = '<p class="muted">Финансовый сигнал неизвестен: учёт прибыли недоступен или данные не прочитаны.</p>';
  if (f.status === "period_too_large") financial = '<p class="muted">Слишком много локальных записей; финансовый сигнал не рассчитан.</p>';
  if (f.status === "observed" && Array.isArray(f.groups)) {
    financial = `<p class="muted">Период записей: ${esc(data.period_start)} — ${esc(data.period_end)} UTC (конец исключён). Локальных продаж: ${number(f.observed_sales)}; вклад известен по ${number(f.known_contribution_count)}, неизвестен по ${number(f.unknown_contribution_count)}.${f.invalid_date_count ? " Неподтверждённых дат в выборке: " + number(f.invalid_date_count) + "." : ""}</p>
      ${f.negative_count == null ? '<p class="muted">Недостаточно известного вклада для вывода.</p>' : f.negative_count === 0 ? '<p class="muted">Среди продаж с известным вкладом отрицательного вклада не найдено; это не исключает другие потери.</p>' :
      `<div class="metric-row"><span>Продажи с отрицательным вкладом: ${number(f.negative_count)}</span><strong>${lossAmount(f.known_loss)}</strong></div>
      <p class="muted">Модуль суммы отрицательных вкладов, без зачёта положительных продаж. Вклад = известное зачисление минус записанная себестоимость, до возвратов, вывода и прочих расходов. Проверьте себестоимость и зачисление вручную.</p>
      ${f.groups.map(row => `<div class="metric-row"><div><strong>${row.item_id == null ? "Карточка не определена" : "Карточка " + esc(row.item_id)}</strong><div class="muted">Отрицательных продаж: ${number(row.negative_count)} · последняя сохранённая дата: ${esc(row.last_sale_at)}</div></div><strong>${lossAmount(row.known_loss)}</strong></div>`).join("")}
      ${f.truncated ? '<p class="muted">Показаны первые 20 групп по сумме отрицательного вклада.</p>' : ""}`}`;
  }
  let stock = '<p class="muted">Складской сигнал неизвестен: данные не прочитаны или функция недоступна.</p>';
  if (s.status === "unverified_history") stock = '<p class="muted">История склада не подтверждена. Сигнал о доступных позициях не рассчитан.</p>';
  if (s.status === "observed" && Array.isArray(s.groups)) {
    stock = `<p class="muted">Сохранённые PAID без локальной записи автовыдачи сопоставлены только с включённым одноразовым пулом той же карточки.</p>
      ${s.groups.length ? s.groups.map(row => `<div class="metric-row"><div><strong>Карточка ${esc(row.item_id)}</strong>
        <div class="muted">PAID без локальной записи: ${number(row.observed_paid)} · подтверждённых доступных позиций в локальном пуле: ${number(row.verified_available)}.</div></div></div>`).join("") :
        '<p class="muted">Совпадений по этому условию в сохранённых записях нет.</p>'}
      ${s.truncated ? '<p class="muted">Показаны первые 20 совпавших пулов.</p>' : ""}
      <p class="muted">Сверьте фактические сделки и склад вручную. Это не доказательство отсутствия выдачи или товара, не количество нужных позиций и не срок исполнения.</p>`;
  }
  return `<p class="muted">Локальный снимок на ${esc(data.as_of)}. Полнота и текущее состояние Playerok неизвестны.</p>
    <div class="section-title">Отрицательный вклад по наблюдаемым продажам</div>${financial}
    <div class="section-title">PAID и локальный одноразовый пул</div>${stock}
    <p class="muted">Только просмотр. Не создаёт сигналов в техническом радаре, не запускает уведомления, выдачу, возвраты или изменение цен.</p>`;
}

export async function loadBusinessRisks() {
  const cid = currentStore();
  const box = document.getElementById("business-risk-result");
  if (cid === null || !box) return;
  const current = beginRead(box);
  box.textContent = "Читаем локальные данные…";
  try {
    const result = await api(`/api/seller-tools/business-risks?connection_id=${encodeURIComponent(cid)}`);
    if (!current() || currentStore() !== cid) return;
    if (result.connection_id !== cid) {
      box.textContent = "Область отчёта не подтверждена.";
      return;
    }
    box.innerHTML = renderBusinessRisks(result);
  } catch (_) {
    if (current() && currentStore() === cid) box.textContent = "Локальная проверка недоступна для текущего магазина.";
  }
}

export function bindBusinessRisks() {
  document.getElementById("business-risk-read")?.addEventListener("click", () => { void loadBusinessRisks(); });
}
