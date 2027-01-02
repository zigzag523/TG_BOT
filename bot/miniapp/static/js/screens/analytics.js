/** Экран «Аналитика».
 *
 * Вынесено из монолитного app.js (P1-05); поведение не менялось.
 */
import { api, beginRead, date, esc, metric, money, number, pageHeader, showError, state, statusName, timestamp, view } from "../core.js?v=266";
import { enhancePeriodSelect } from "../studio.js?v=266";
import { downloadFinanceCsv } from "./operations.js?v=266";

const conversionFormat = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 });
const failedNote = "Неудачные сделки (FAILED) учитываются отдельно от возвратов. Их стоимость не входит в выручку. Если даты завершения нет, для истории используется дата обновления сделки.";
const refundNote = "Сумма сделок с возвратом взята из сохранённых записей. Фактическая сумма возврата покупателю и возврат комиссии не подтверждены.";

function profitCostEvidence(profit) {
  const total = profit?.profit_sales_count ?? profit?.sales_count;
  const receipt = profit?.receipt_cost_count, estimated = profit?.estimated_cost_count;
  const nonintact = profit?.nonintact_count, factual = profit?.actual_contribution_count;
  const net = profit?.net_count, amount = profit?.actual_contribution;
  const validCount = v => Number.isSafeInteger(v) && v >= 0;
  if (![total, receipt, estimated, nonintact, factual, net].every(validCount)
      || receipt + estimated > total || nonintact > total || factual > receipt
      || factual > net || net > total || (factual > 0 && !(typeof amount === "number" && Number.isFinite(amount))))
    return null;
  return {total, receipt, estimated, nonintact, factual, amount,
    partial: factual < total || nonintact > 0, estimatedTotal: factual !== net || nonintact > 0};
}

function profitEstimateLabel(profit) {
  const evidence = profitCostEvidence(profit);
  return !evidence || evidence.estimatedTotal ? " (оценка)" : "";
}

export function renderProfitCostCoverage(profit) {
  if (!profit) return "";
  const evidence = profitCostEvidence(profit);
  if (!evidence) return `<div class="muted">Источник себестоимости не подтверждён. Расчёт ориентировочный.</div>`;
  const {total, receipt, estimated, factual, amount, partial} = evidence;
  const unknown = total - receipt - estimated;
  const coverage = [
    `Фактическая себестоимость склада: ${number(receipt)} из ${number(total)}`,
    estimated ? `Ручная/плановая (оценка): ${number(estimated)}` : "",
    unknown ? `Неизвестна: ${number(unknown)}` : "",
  ].filter(Boolean).join(" · ");
  return `<div class="muted">${esc(coverage)}.</div>
    ${factual > 0 ? `<div class="metric-row"><span class="metric-name">Подтверждённый вклад (${number(factual)} из ${number(total)})</span><strong>${money(amount)}</strong></div>` : ""}
    ${partial ? '<div class="muted">Фактический вклад подтверждён не по всем продажам. Неполные данные, оценки и возвраты не входят в подтверждённый вклад.</div>' : ""}
  `;
}

export function renderProfitBreakdown(profit) {
  if (!profit) return "";
  const count = Number(profit.net_count) || 0;
  const total = Number(profit.profit_sales_count ?? profit.sales_count) || 0;
  const missing = Number(profit.missing_cost) || 0;
  const unknownFee = Number(profit.no_commission) || 0;
  const row = (label, value) => `<div class="metric-row compact-money-row"><span class="metric-name">${esc(label)}</span><strong>${money(value)}</strong></div>`;
  const coverage = [missing ? `Без себестоимости: ${number(missing)}` : "",
                    unknownFee ? `Без подтверждённого зачисления: ${number(unknownFee)}` : ""].filter(Boolean).join(" · ");
  if (!count) return `<div class="muted">Прибыль не рассчитана.${coverage ? " " + esc(coverage) + "." : " Нужны себестоимость и зачисление по сделке."}</div>${renderProfitCostCoverage(profit)}`;
  const actual = Number(profit.actual_fee_count) || 0;
  const estimated = Number(profit.estimated_fee_count) || 0;
  return `<div class="muted">Расчёт по ${number(count)}${total ? ` из ${number(total)}` : ""} продажам с известными зачислением и себестоимостью. До возвратов.</div>
    ${row("Выручка учтённых продаж", profit.revenue_for_net)}
    ${row("− Комиссия за продажи", profit.commission)}
    ${row("Поступило после комиссии", profit.revenue_net)}
    ${row("− Себестоимость учтённых продаж", profit.cost_for_net)}
    <div class="metric-row compact-money-total"><span>Прибыль до вывода${profitEstimateLabel(profit)}</span><strong>${money(profit.net_profit)}</strong></div>
    ${renderProfitCostCoverage(profit)}
    <div class="muted">Комиссия: ${number(actual)} по фактическим данным Playerok${profit.net_only_count ? `, для ${number(profit.net_only_count)} известно только зачисление` : ""}${estimated ? `, ${number(estimated)} по настроенным ставкам (оценка)` : ""}.</div>
    ${profit.estimated_withdraw_fee != null ? `${row(`− Комиссия вывода (${number(profit.withdraw_fee_percent)}%, оценка)`, profit.estimated_withdraw_fee)}<div class="metric-row compact-money-total"><span>После вывода (оценка)</span><strong>${money(profit.profit_after_withdrawal_estimate)}</strong></div><div class="muted">Оценка при выводе всей суммы учтённых начислений, не фактические расходы кошелька.</div>` : '<div class="muted">Комиссия вывода не включена. Её можно настроить в аккаунте.</div>'}
    ${coverage ? `<div class="muted">${esc(coverage)}. Эти сделки не входят в прибыль.</div>` : ""}`;
}

function historyCoverage(allTime) {
  const counts = [
    [allTime.missing_price, "продаж без суммы"],
    [allTime.refund_missing_price, "сделок с возвратом без суммы"],
    [allTime.cancellation_missing_price, "неудачных сделок без суммы"],
  ].filter(([n]) => Number(n) > 0);
  const dates = Number(allTime.sales_unknown_date_count || 0) + Number(allTime.refund_unknown_date_count || 0) + Number(allTime.cancellation_unknown_date_count || 0);
  return `${counts.length ? `<div class="muted">Нет суммы у: ${counts.map(([n,label]) => number(n) + " " + label).join(", ")}. Эти записи не входят в денежные итоги.</div>` : ""}
  ${dates ? `<div class="muted">${number(dates)} событий без известной даты входят в историю, но не распределяются по периодам.</div>` : ""}`;
}

function accountsPanelMarkup() {
  return `<details class="panel studio-other-actions" id="accounts-analytics-section"><summary>Сводка всех подключений</summary><label class="wallet-period-label">Период<select id="accounts-analytics-period" class="field select-field"><option value="7">7 дней</option><option value="30" selected>30 дней</option><option value="90">90 дней</option></select></label><div id="accounts-analytics-content"></div></details>`;
}

function bindAccountsPanel() {
  const period = document.getElementById("accounts-analytics-period");
  const section = document.getElementById("accounts-analytics-section");
  period?.addEventListener("change", (event) => loadAccountsAnalytics(Number(event.target.value)));
  enhancePeriodSelect(period, "Период по подключениям");
  section?.addEventListener("toggle", () => {
    if (section.open && !section.dataset.loaded) {
      section.dataset.loaded = "true";
      loadAccountsAnalytics(Number(period.value));
    }
  });
}

export function renderAnalytics() {
  const dashboard = state.bootstrap.dashboard;
  const snapshot = dashboard.analytics_snapshot;
  const ownerPortfolio = dashboard.portfolio_coverage_available === true
    && Array.isArray(dashboard.connections) && dashboard.connections.length > 1;
  const preview = snapshot ? `<section class="panel"><div class="section-note">Локальный снимок от ${esc(timestamp(snapshot.collected_at))}. Данные могут быть устаревшими.</div>
    <div class="kpi-grid">${metric("Карточек в снимке", number(snapshot.items))}${metric("Просмотры", number(snapshot.views))}${metric("Сделки", number(snapshot.deals))}</div></section>` : "";
  view.innerHTML = `
    ${pageHeader("Показатели и данные", "Аналитика", "Продажи и прибыль по сохранённой истории.")}
      <div class="section-head"><div class="section-title">Финансы за период</div><select id="finance-period" class="field select-field" style="max-width:130px"><option value="7">7 дней</option><option value="30" selected>30 дней</option><option value="90">90 дней</option></select></div>
      <section class="panel finance-report"><div id="finance-content"><div class="muted">Загружаем финансовую сводку…</div></div></section>
      ${state.bootstrap?.dashboard?.features?.includes("profit") && state.bootstrap.dashboard.connections?.some(row => row.active && row.status === "active") ? '<section class="panel"><details class="studio-card-details" open><summary class="section-title">Экономика по товарам</summary><p class="muted">Локальные данные по карточкам за выбранный выше период.</p><button id="sku-economics-load" type="button" class="btn btn-quiet">Показать расчёт</button><button id="sku-economics-compare" type="button" class="btn btn-quiet">Сравнить с предыдущим периодом</button><div id="sku-economics-content" aria-live="polite"></div></details></section>' : ""}
    <div class="action-row"><button id="export-finance" class="btn btn-quiet">↓ Скачать CSV</button></div>
    ${ownerPortfolio ? accountsPanelMarkup() : ""}
    <details class="panel studio-other-actions" id="analytics-advanced"><summary class="section-title">Каталог, прогноз и подробная статистика</summary>
      <p class="muted">Сводка за всё время и счётчики карточек. Для обновления могут потребоваться запросы к Playerok.</p>
      <div id="analytics-preview">${preview}</div><div id="analytics-results"><div class="muted">Откройте этот раздел для расчёта.</div></div>
    </details>`;
  if (ownerPortfolio) bindAccountsPanel();
    document.getElementById("export-finance").addEventListener("click", downloadFinanceCsv);
    const periodSelect = document.getElementById("finance-period");
    periodSelect.addEventListener("change", () => {
      const sku = document.getElementById("sku-economics-content");
      if (sku) { beginRead(sku); sku.textContent = "Период изменился. Нажмите «Показать расчёт»."; }
      loadFinancials(Number(periodSelect.value));
    });
    document.getElementById("sku-economics-load")?.addEventListener("click", () => loadSkuEconomics(Number(periodSelect.value)));
    document.getElementById("sku-economics-compare")?.addEventListener("click", () => loadSkuEconomics(Number(periodSelect.value), true));
    enhancePeriodSelect(periodSelect, "Период финансов");
    loadFinancials(30);
  const advanced = document.getElementById("analytics-advanced");
  let loaded = false;
  advanced?.addEventListener("toggle", () => {
    if (advanced.isConnected !== false && advanced.open && !loaded) {
      loaded = true;
      loadAnalytics();
    }
  });
}

export async function waitForAnalyticsJob(jobId, container, current = () => container?.isConnected !== false) {
  const startedAt = Date.now();
  while (Date.now() - startedAt < 45 * 60 * 1000) {
    await new Promise((resolve) => window.setTimeout(resolve, 1800));
    if (!current()) return null;
    const job = await api(`/api/jobs/${encodeURIComponent(jobId)}`, { timeoutMs: 10000 });
    if (!current()) return null;
    if (job.status === "running") {
      if (container && container.isConnected) {
        const seconds = Math.floor((Date.now() - startedAt) / 1000);
        const hint = container.querySelector(".muted");
        if (hint) hint.textContent = `Получаем карточки из Playerok. Прошло ${seconds} сек.; можно оставить раздел открытым.`;
      }
      continue;
    }
    if (job.status === "succeeded" && job.result && typeof job.result === "object") return job.result;
    throw new Error((job.result && job.result.message) || "Не удалось загрузить аналитику. Попробуйте обновить раздел.");
  }
  throw new Error("Загрузка аналитики занимает слишком много времени. Попробуйте позже.");
}

export async function loadAnalytics() {
  const container = document.getElementById("analytics-results");
  if (!container) return;
  const current = beginRead(container);
  container.innerHTML = '<div class="loader"></div><div class="muted">Анализируем каталог и сохранённые данные…</div>';
  try {
    const started = await api("/api/analytics/jobs", { method: "POST", body: {}, timeoutMs: 10000 });
    if (!current()) return;
    const data = await waitForAnalyticsJob(started.job_id, container, current);
    if (!data || !current()) return;
    document.getElementById("analytics-preview")?.replaceChildren?.();
    state.analytics = data;
    const cacheAge = Number.isFinite(Number(data.catalog_cache_age_seconds)) ? Number(data.catalog_cache_age_seconds) : null;
    const freshness = data.catalog_source === "snapshot_cache"
      ? ` Каталог и счётчики взяты из локального снимка (${cacheAge == null ? "возраст неизвестен" : `${Math.max(1, Math.round(cacheAge / 60))} мин назад`}); снимок старше 30 минут панель не использует и перечитывает Playerok.`
      : " Данные каталога запрошены у Playerok сейчас.";
    const historyNote = data.all_time?.history_status === "done" ? "Сохранённая история сделок"
      : data.all_time ? "Итоги могут быть неполными. Показаны сохранённые сделки." : "";
    const rankedItems = Array.isArray(data.top_items) ? data.top_items : [];
    const compactCard = (item, index) => {
      const viewsLabel = item.views == null ? "—" : number(item.views);
      const conversion = item.conversion_percent == null ? "—" : `${conversionFormat.format(item.conversion_percent)}`;
      const deals = item.deals == null ? "—" : number(item.deals);
      const dateLabel = item.published_at ? `Опубликован: ${date(item.published_at)}` : item.created_at ? `Создан: ${date(item.created_at)}` : "Дата неизвестна";
      return `<div class="compact-ranking-row"><span class="compact-rank">${String(index + 1).padStart(2,"0")}</span><div class="analytics-item-copy"><strong>${esc(item.name)}</strong><div class="muted">${esc(statusName(item.status))} · Сделки ${deals}${item.deals_source === "local_history" ? " (локально)" : ""} · Сделок/100 просмотров ${conversion}</div></div><div class="compact-ranking-value"><strong>${viewsLabel}</strong><span>просм.</span></div><div class="compact-rank-detail muted">${esc(dateLabel)}${item.views_delta == null || item.views_delta < 0 ? "" : ` · разница показаний +${number(item.views_delta)}`}</div></div>`;
    };
    const top = rankedItems.slice(0,5).map(compactCard).join("");
    const rest = rankedItems.slice(5).map((item,index) => compactCard(item,index+5)).join("");
    const connections = state.bootstrap?.dashboard?.connections;
    const multipleAccounts = Array.isArray(connections) && connections.length > 1
      && state.bootstrap?.dashboard?.portfolio_coverage_available !== true;
    container.innerHTML = `
      <div class="section-head"><div class="section-title">Продажи и возвраты за всё время</div><div class="section-note">${historyNote}</div></div>
      <section class="panel studio-financial-hero">${data.all_time ? `<div class="kpi-grid">${metric("Выручка до возвратов", money(data.all_time.revenue), "kpi-cyan")}${metric("Подтверждено", number(data.all_time.sales_count))}${metric("Сделки с возвратом", `${number(data.all_time.refund_count)} · из истории ${money(data.all_time.refund_amount)}`, "kpi-violet")}${metric("Неудачные сделки", `${number(data.all_time.cancellation_count)} · ${money(data.all_time.cancellation_amount)}`, "kpi-green")}</div>${data.all_time.settlement?.known_count ? `<div class="metric-row"><span class="metric-name">Комиссия Playerok (до возвратов)</span><strong>${money(data.all_time.settlement.fee)}</strong></div><div class="metric-row"><span class="metric-name">Начисления после комиссии (до возвратов)</span><strong>${money(data.all_time.settlement.net)}</strong></div>` : ""}${data.all_time.settlement?.unknown_count ? `<div class="muted">Комиссия и выручка ещё не сверены по ${number(data.all_time.settlement.unknown_count)} сделкам. Суммы могут быть неполными.</div>` : ""}<div class="metric-row"><span class="metric-name">Оплачено, ожидает завершения</span><strong>${number(data.all_time.active_count)} · ${money(data.all_time.active_amount)}</strong></div>
      ${data.all_time.net_count ? `<div class="metric-row compact-money-total"><span>Прибыль до вывода по ${number(data.all_time.net_count)} продажам${profitEstimateLabel(data.all_time)}</span><strong>${money(data.all_time.net_profit)}</strong></div>` : ""}
      ${data.all_time.profit_sales_count != null ? renderProfitCostCoverage(data.all_time) : ""}
      ${data.all_time.profit_sales_count != null ? `<details class="studio-card-details compact-finance-details"><summary>Как рассчитана прибыль</summary>${renderProfitBreakdown(data.all_time)}</details>` : ""}
      ${historyCoverage(data.all_time)}<details class="studio-card-details compact-finance-details"><summary>Как считаются итоги</summary><div class="muted">${failedNote} ${refundNote} Выручка и прибыль до возвратов.</div></details>` : `<div class="empty-state">Финансовая сводка недоступна или скрыта в настройках статистики.</div>`}</section>
      <div class="section-head"><div class="section-title">Каталог</div></div>
      <div class="kpi-grid">${metric("Карточек", number(data.items_count))}${metric("Просмотры", data.views_total == null ? "Нет данных" : number(data.views_total), "kpi-cyan")}${metric("Сделки по карточкам", data.deals_total == null ? (Number(data.local_deals_total) > 0 ? `${number(data.local_deals_total)}*` : "Нет данных") : number(data.deals_total), "kpi-violet")}${metric("Истёкшие карточки", number(data.expired_count), "kpi-green")}</div>
      <div class="muted">Счётчики Playerok: просмотры ${number(data.views_known_count || 0)} из ${number(data.items_count || 0)} карточек, сделки ${number(data.deals_known_count || 0)}. Общая сумма показывается только при наличии данных по всем карточкам. Дополнительно локальная история содержит ${number(data.local_deals_total || 0)} подтверждённых продаж по ${number(data.local_deals_items_count || 0)} карточкам; они отмечены отдельно и не подменяют счётчик Playerok.${freshness}</div>

      <div class="section-head"><div class="section-title">Соотношение счётчиков</div><div class="section-note">Наблюдаемых сделок на 100 просмотров</div></div>
      <section class="panel"><div class="kpi-value">${data.conversion_percent != null
        ? `${conversionFormat.format(data.conversion_percent)}`
        : data.conversion_sample
          ? `${conversionFormat.format(data.conversion_sample.percent)} <span class="muted">по ${number(data.conversion_sample.count)} из ${number(data.items_count)} карточек с обоими счётчиками</span>`
          : "Нет данных для расчёта"}</div><p class="muted">Не конверсия уникальных покупателей: период и определение счётчиков Playerok не подтверждены.</p><div class="muted">${data.high_views_no_deals_count == null ? "Нельзя определить: Playerok не вернул оба счётчика просмотров и сделок." : `У ${number(data.high_views_no_deals_count)} карточек не менее 30 наблюдаемых просмотров и нулевой счётчик сделок (учтены только карточки с обоими счётчиками).`}</div></section>
      <div class="section-head"><div class="section-title">Рекомендации и прогноз</div><div class="section-note">Локальная аналитика</div></div>
      <section class="panel"><div id="seller-intelligence"><div class="loader"></div><div class="muted">Анализируем синхронизированные данные</div></div></section>
      <div class="section-head"><div class="section-title">Карточки по просмотрам</div><div class="section-note">Топ ${Math.min(5, rankedItems.length)}</div></div>
      <section class="panel compact-ranking">${top || `<div class="empty-state">Нет карточек для анализа.</div>`}${rest ? `<details class="studio-card-details"><summary>Показать ещё ${number(rankedItems.length - 5)} карточек</summary>${rest}</details>` : ""}</section>
      ${multipleAccounts ? accountsPanelMarkup() : ""}
      <div class="muted" style="margin:12px 3px">Данные формируются из локальной истории сделок. Прибыль включает только продажи с учтённой себестоимостью. Выручка не равна прибыли; синхронизированные данные могут быть неполными.</div>
      <div class="button-row" style="display:flex;gap:8px;margin-top:12px"><button id="refresh-analytics" class="btn">↻ Обновить аналитику каталога</button></div>`;
    document.getElementById("refresh-analytics").addEventListener("click", loadAnalytics);
    if (multipleAccounts) bindAccountsPanel();
    loadSellerIntelligence();
  } catch (error) { if (current()) showError(container, error.message); }
}

export function renderOwnerPortfolio(data) {
  if (data?.version !== 1 || data.source !== "local_deals" || data.coverage !== "observed_only"
      || data.currency !== "RUB" || data.currency_basis !== "local_model" || !Array.isArray(data.accounts)
      || typeof data.start_at !== "string" || typeof data.end_at !== "string") {
    return '<div class="error-panel">Не удалось подтвердить область отчёта.</div>';
  }
  const statuses = { hidden: "Статистика скрыта", unverified: "Подключение не подтверждено",
    changed: "Подключение изменилось", unavailable: "Данные недоступны",
    period_too_large: "Слишком много записей; выберите меньший период" };
  const total = data.aggregate || {};
  const rows = data.accounts.map(row => {
    const o = row.observation;
    if (row.status !== "observed" || !o) return `<div class="metric-row"><strong>${esc(row.label)}</strong><span class="muted">${esc(statuses[row.status] || "Неизвестно")}</span></div>`;
    const contribution = data.profit_available === true
      ? `<div class="metric-row"><span class="metric-name">Известный вклад по ${number(o.contribution_known_count)} из ${number(o.observed_sales)} продаж</span><strong>${money(o.known_contribution)}</strong></div>
         <div class="muted">Себестоимость известна: ${number(o.cost_known_count)} из ${number(o.observed_sales)}. Вклад только для сделок с известными зачислением и себестоимостью.</div>`
      : '<div class="muted">Учёт прибыли недоступен; себестоимость не читалась.</div>';
    return `<details class="studio-card-details"><summary>${esc(row.label)} · локально ${number(o.observed_sales)} продаж</summary>
      <div class="metric-row"><span class="metric-name">Выручка известных продаж до возвратов</span><strong>${money(o.gross)}</strong></div>
      <div class="muted">Известна цена до комиссии: ${number(o.gross_count)} из ${number(o.observed_sales)} продаж; зачисление: ${number(o.credit_known_count)} из ${number(o.observed_sales)}.</div>
      ${contribution}
      <div class="metric-row"><span>Сделки с возвратом: ${number(o.observed_refunds)}</span><strong>${money(o.recorded_refund_value)}</strong></div>
      <div class="muted">Сумма записей известна: ${number(o.refund_value_count)} из ${number(o.observed_refunds)}; это не подтверждённая сумма фактических возвратов.</div>
      ${o.observed_sales === 0 ? '<p class="muted">Нет локальных продаж за этот период. Это не означает отсутствие продаж на Playerok.</p>' : ""}
      </details>`;
  }).join("");
  return `<p class="muted">Одинаковый период всех магазинов: ${esc(data.start_at)} — ${esc(data.end_at)} (UTC, конец исключён); часовой пояс периода ${esc(data.timezone || "UTC")}. ₽ — валюта локальной модели, без пересчёта валют.</p>
    <div class="section-note">Есть локальный снимок: ${number(total.observed_stores)} из ${number(total.listed_stores)} подключений. Отключённые не учитываются.${data.truncated ? " Перечень ограничен или изменился; итоги неизвестны." : ""}</div>
    <div class="kpi-grid">${metric("Локальных продаж в учтённых магазинах", number(total.observed_sales))}
      ${metric("Выручка · сумма полных локальных наблюдений", money(total.gross))}
      ${data.profit_available === true ? metric("Вклад до возвратов · сумма полных наблюдений", money(total.contribution)) : ""}</div>
    ${rows || '<div class="empty-state">Нет подтверждённых подключений для сравнения. Итоги неизвестны.</div>'}
    <p class="muted">Полнота истории Playerok не подтверждена. «—» — нет подтверждённой суммы, а не 0. Общие суммы только если все перечисленные магазины учтены и соответствующие данные всех локальных продаж известны; суммы складываются из отображаемых округлённых значений. Вклад до вывода, возвратов и прочих расходов. Список только для просмотра; активный магазин не меняется.</p>`;
}

export async function loadAccountsAnalytics(days) {
  const box = document.getElementById("accounts-analytics-content"); if (!box) return;
  const current = beginRead(box);
  try {
    const owner = state.bootstrap?.dashboard?.portfolio_coverage_available === true;
    const data = await api(owner ? `/api/analytics/portfolio?days=${days}` : `/api/analytics/accounts?days=${days}`);
    if (!current()) return;
    if (owner) {
      if (state.bootstrap?.dashboard?.portfolio_coverage_available !== true || data.period_days !== days) {
        box.textContent = "Период или права изменились. Откройте отчёт заново.";
        return;
      }
      box.innerHTML = renderOwnerPortfolio(data);
      return;
    }
    const total = data.aggregate || {};
    const rows = (data.accounts || []).map((row) => `<div class="metric-row"><div><strong>${esc(row.label)}</strong><div class="muted">${row.visible ? `${number(row.sales_count)} продаж · возвратов ${number(row.refund_count)}` : "Статистика скрыта настройкой аккаунта"}</div></div><div class="metric-value">${row.visible ? money(row.revenue) : "—"}</div></div>`).join("");
    box.innerHTML = `<div class="kpi-grid">${metric("Продаж", number(total.sales_count))}${metric("Выручка до возвратов", money(total.revenue), "kpi-cyan")}${metric("Сделки с возвратом · сумма записей", money(total.refund_amount), "kpi-violet")}${metric("Чистая прибыль", money(total.profit), "kpi-green")}</div>${rows || `<div class="empty-state">Нет подключённых аккаунтов с историей.</div>`}<div class="muted">${esc(data.note)} ${refundNote}</div>`;
  } catch (error) { if (!current()) return; box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

export function renderRecordedScenario(forecast = {}) {
  if (forecast.coverage !== "observed_only" || forecast.source !== "local_success_records") {
    return `<div class="empty-state">Нет подтверждённого источника сценария.</div>`;
  }
  const coverage = `<div class="muted">Записи за ${esc(forecast.history_start || "—")} — ${esc(forecast.history_end || "—")} (UTC). Дней с записями: ${number(forecast.observed_days)} из ${number(forecast.history_days)}. Полнота истории не подтверждена; дни без записей не означают отсутствие продаж.</div>`;
  const scenario = forecast.available
    ? `<div class="kpi-grid">${metric("Записей за 7 дней · сценарий", number(forecast.sales_next_7_days), "kpi-cyan")}${metric("Сумма до комиссии · сценарий", forecast.amount_basis !== "gross_local_model_only" || forecast.revenue_next_7_days == null ? "Нет сопоставимых данных" : money(forecast.revenue_next_7_days), "kpi-violet")}</div><div class="muted">Сохранённых записей: последние 7 дней ${number(forecast.last_7_sales)} · предыдущие ${number(forecast.previous_7_sales)}. Изменение числа записей: ${forecast.change_percent == null ? "нет сравнения" : `${forecast.change_percent > 0 ? "+" : ""}${number(forecast.change_percent)}%`}.</div><p class="muted">${esc(forecast.disclaimer || "Это не прогноз фактического спроса или выручки.")}</p>`
    : `<div class="empty-state">${esc(forecast.reason || "Недостаточно записей для сценария.")}</div>`;
  const test = forecast.backtest || {};
  const diagnostic = test.target === "local_record_counts" && test.available && Number.isInteger(test.windows) && test.windows >= 4 && Number.isFinite(test.model_mae) && Number.isFinite(test.naive_mae)
    ? `<div class="muted">Ретроспективная проверка сценария на текущем срезе записей: ${number(test.windows)} перекрывающихся 7-дневных окон. Средняя абсолютная ошибка по числу записей: модель ${conversionFormat.format(test.model_mae)}, простой повтор предыдущей недели ${conversionFormat.format(test.naive_mae)}. Неизвестно, какие записи были доступны в момент каждого окна. Это не оценка точности реального спроса.</div>`
    : `<div class="muted">Недостаточно сопоставимых исторических окон для проверки сценария.</div>`;
  return `${scenario}${coverage}${diagnostic}`;
}

export async function loadSellerIntelligence() {
  const box = document.getElementById("seller-intelligence");
  if (!box) return;
  const current = beginRead(box);
  try {
    const connection = state.bootstrap?.dashboard?.connections?.find(row => row.active)?.id;
    if (!Number.isInteger(connection) || connection <= 0) {
      box.textContent = "Выберите подтверждённый магазин.";
      return;
    }
    const data = await api(`/api/seller-intelligence?connection_id=${connection}`);
    if (!current()) return;
    if (data.connection_id !== connection) {
      box.textContent = "Магазин изменился. Повторите запрос.";
      return;
    }
    const forecastHtml = renderRecordedScenario(data.forecast || {});
    const cards = (data.insights || []).map((insight) => `<div class="crm-card"><div class="crm-head"><strong>${esc(insight.title)}</strong><span class="tag ${insight.severity === "warning" ? "warn" : insight.severity === "success" ? "good" : ""}">${insight.severity === "warning" ? "Внимание" : insight.severity === "success" ? "Хороший знак" : "Наблюдение"}</span></div><p class="muted">${esc(insight.message)}</p><div class="muted">Основание: ${esc(insight.evidence)}</div></div>`).join("");
    const metrics = data.analytics || {};
    const metricsAge = Number.isFinite(Number(metrics.metrics_age_seconds)) ? Number(metrics.metrics_age_seconds) : null;
    const metricsNote = metrics.metrics_collected_at
      ? `<div class="muted">Контрольная точка метрик: ${timestamp(metrics.metrics_collected_at)}${metricsAge == null ? "" : ` · ${metricsAge < 3600 ? `${Math.max(1, Math.round(metricsAge / 60))} мин назад` : `${Math.round(metricsAge / 3600)} ч назад`}`}${metrics.metrics_stale ? " · данных давно не обновляли, рекомендации могут быть неактуальны" : ""}.</div>`
      : `<div class="muted">Контрольная точка метрик ещё не собрана — рекомендации появятся после синхронизации каталога.</div>`;
    box.innerHTML = `${forecastHtml}<div class="section-title" style="margin-top:14px">Рекомендации продавцу</div>${cards || `<div class="empty-state">Пока нет рекомендаций.</div>`}${metricsNote}<div class="muted">Источник рекомендаций: локальные правила (${esc(data.engine || "rules")}). Внешняя генеративная модель не используется; каждую рекомендацию можно проверить по указанным метрикам.</div>`;
  } catch (error) { if (!current()) return; box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

export function renderSkuEconomics(data) {
  if (!data?.available) return '<div class="empty-state">Выберите меньший период: слишком много записей для ограниченного локального отчёта.</div>';
  if (!Array.isArray(data.items)) return '<div class="empty-state">Данные товаров недоступны.</div>';
  const count = number(data.total_items);
  const comp = data.comparison;
  const comparisonSummary = comp?.available
    ? `<div class="metric-row"><span>Изменение известного вклада по сопоставимым карточкам</span><strong>${money(comp.known_matched_delta)}</strong></div>
      <div class="muted">Сопоставлено: ${number(comp.matched_items)} · не сопоставлено: ${number(comp.excluded_items)} · только в прошлом периоде: ${number(comp.previous_only_items)}. Ранее: ${date(comp.prior_start)} — ${date(comp.prior_end)}. Это разница сохранённых наблюдений, не изменение полной прибыли или причина изменения. Отсутствующие, частичные и затронутые возвратами группы не приравниваются к нулю.</div>`
    : comp ? '<div class="muted">Предыдущий период слишком велик для ограниченного сравнения.</div>' : "";
  const explanation = "По сохранённой истории выбранного магазина и точному ID карточки. Продажи до возвратов; возвраты отдельно, без оценки их суммы. Вклад = известное зачисление минус сохранённая себестоимость, до вывода и прочих расходов.";
  const itemRows = data.items.map(row => {
    const rowMetric = (label, amount) => `<div class="metric-row compact-money-row"><span>${esc(label)}</span><strong>${money(amount)}</strong></div>`;
    return `<details class="studio-card-details"><summary>${esc(row.name)} · ${number(row.sales)} продаж · вклад ${money(row.known_contribution)} (${number(row.covered_count)} из ${number(row.sales)})</summary>
        <div class="section-note">ID: ${esc(row.item_id)} · возвраты: ${number(row.refunds)}</div>
        ${rowMetric("Выручка", row.gross)}${rowMetric("Фактическая комиссия", row.fee)}${rowMetric("Зачисление", row.credit)}${rowMetric("Себестоимость", row.cost)}
        ${comp?.available ? `<div class="metric-row"><span>Изменение вклада</span><strong>${money(row.contribution_delta)}</strong></div><div class="muted">${row.contribution_delta == null ? "Нет сопоставимых подтверждённых данных в обоих периодах." : `Ранее ${money(row.previous_contribution)} по ${number(row.previous_sales)} сделкам.`}</div>` : ""}
        <div class="muted">Известно: выручка ${number(row.gross_count)}, комиссия ${number(row.fee_count)}, зачисление ${number(row.credit_count)}, затраты ${number(row.cost_count)} из ${number(row.sales)}. «—» означает неполное покрытие, а не 0.</div></details>`;
  }).join("");
  return `<div class="muted">${esc(explanation)} Валюта локальной модели — ₽. История может быть неполной.</div>
    ${comparisonSummary}<div class="section-note">Показано ${number(data.items.length)} из ${count} карточек${data.truncated ? (comp?.available ? " (сначала сопоставимые изменения по модулю)" : " (сначала больше продаж)") : ""}.</div>
    ${data.unknown_item_sales || data.unknown_item_refunds ? `<div class="muted">Без ID карточки: продажи ${number(data.unknown_item_sales)}, возвраты ${number(data.unknown_item_refunds)}; в группы не включены.</div>` : ""}
    ${itemRows || '<div class="empty-state">В сохранённой истории за этот период нет событий с ID карточки.</div>'}`;
}

// Do not add a call to normal analytics loading. Seller opens this panel explicitly.
export async function loadSkuEconomics(days, compare = false) {
  const container = document.getElementById("sku-economics-content");
  if (!container) return;
  const current = beginRead(container);
  const connection = state.bootstrap?.dashboard?.connections?.find(row => row.active)?.id;
  if (!Number.isInteger(connection) || connection <= 0 || ![7,30,90].includes(days)) {
    container.textContent = "Выберите подключённый магазин и период.";
    return;
  }
  container.textContent = "Читаем сохранённые сделки…";
  try {
    const data = await api(`/api/finance/sku?days=${days}&connection_id=${connection}${compare ? "&compare=1" : ""}`);
    if (!current()) return;
    if (data.connection_id !== connection || data.period_days !== days) {
      container.textContent = "Магазин или период изменился. Повторите запрос.";
      return;
    }
    container.innerHTML = renderSkuEconomics(data);
  } catch (error) {
    if (current()) container.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`;
  }
}

// Only two aggregates are available. Never interpolate a time series or infer missing costs.
export function financeScale(data) {
  const revenue = data?.revenue_for_net;
  const profit = data?.net_profit;
  if (!Number.isSafeInteger(data?.net_count) || data.net_count < 1) return "";
  const amounts = [revenue, profit];
  if (!amounts.every(value => typeof value === "number" && Number.isFinite(value))) return "";
  const limit = Math.max(...amounts.map(Math.abs));
  if (!limit) return "";
  const negative = amounts.some(value => value < 0);
  const origin = negative ? 50 : 0;
  const ticks = negative ? [-limit, 0, limit] : [0, limit / 2, limit];
  const rows = amounts.map((amount, i) => {
    const width = Math.abs(amount) / limit * (100 - origin);
    const left = amount < 0 ? origin - width : origin;
    return `<div class="finance-line"><span>${i ? "Прибыль" : "Выручка"} <strong>${money(amount)}</strong></span>
      <div class="finance-track"><i style="left:${left}%;width:${width}%"></i></div></div>`;
  });
  return `<div class="finance-scale"><div class="finance-caption">Сравнение по учтённым продажам · ${number(data.net_count)}</div>
    ${rows.join("")}
    <div class="finance-ticks" aria-hidden="true">${ticks.map(value => `<span>${money(value)}</span>`).join("")}</div>
  </div>`;
}

export async function loadFinancials(days) {
  const container = document.getElementById("finance-content");
  if (!container) return;
  const current = beginRead(container);
  container.innerHTML = `<div class="muted">Загружаем финансовые данные за ${number(days)} дней…</div>`;
  try {
    const data = await api(`/api/finance?days=${encodeURIComponent(days)}`);
    if (!current()) return;
    const sales = data.sales;
    const profit = data.profit;
    if (!sales && !profit) {
      container.innerHTML = `<div class="empty-state">Финансовая аналитика недоступна на текущем тарифе или выключена настройками.</div>`;
      return;
    }
    // Keep the two amounts sellers compare together, including unknown coverage.
    const validAmount = value => (typeof value === "number" || (typeof value === "string" && value.trim())) && Number.isFinite(Number(value));
    const knownProfit = Number(profit?.net_count) > 0 && validAmount(profit?.net_profit);
    const revenue = validAmount(sales?.revenue) ? Number(sales.revenue) : null;
    const period = `<p class="finance-period">${date(data.start_at)} — ${date(data.end_at)} · ${esc(data.timezone || "UTC")}</p>`;
    const headlineMetric = (label, value, tone = "") => metric(label, value,
      `${tone} ${value.length > 12 ? "finance-kpi-long" : ""}`.trim());
    const summary = `<div class="kpi-grid finance-headline">
      ${headlineMetric("Выручка до возвратов", money(revenue), "kpi-cyan")}
      ${headlineMetric("Прибыль до вывода" + (knownProfit ? profitEstimateLabel(profit) : ""), knownProfit ? money(profit.net_profit) : "—")}
    </div>
    ${financeScale(profit)}
    <p class="muted finance-coverage">${profit ? (knownProfit ? `Прибыль по ${number(profit.net_count)} продажам с известными зачислением и себестоимостью, до возвратов.` : "Прибыль пока не рассчитана: нужна подтверждённая себестоимость и зачисление.") : "Учёт прибыли недоступен на текущем тарифе."}</p>
    ${renderProfitCostCoverage(profit)}`;
    const countAndAmount = (count, amount) => {
      if (count == null && amount == null) return "Нет данных";
      return `${number(count)} · ${amount == null ? "сумма неизвестна" : money(amount)}`;
    };
    const row = (label, value) => `<div class="metric-row finance-status-row"><div class="metric-name">${esc(label)}</div><div class="metric-value">${esc(value)}</div></div>`;
    const salesHtml = sales ? `
      <div class="section-title">Состояние сделок</div>
      ${row("Подтверждённые продажи", number(sales.confirmed_count))}
      ${row("Ожидают завершения (сейчас)", countAndAmount(sales.waiting_count, sales.waiting_total))}
      ${row("Сделки с возвратом · записи", countAndAmount(data.refunds?.count, data.refunds?.amount))}
      ${row("Неудачные сделки", countAndAmount(data.cancellations?.count, data.cancellations?.amount))}
      ${(data.refunds?.unknown_date_count || data.cancellations?.unknown_date_count) ? `<div class="muted">В истории есть события без даты Playerok: возвратов ${number(data.refunds?.unknown_date_count)} · неудачных сделок ${number(data.cancellations?.unknown_date_count)}. Они включены в общие итоги, но не могут быть отнесены к выбранному периоду.</div>` : ""}
      ${sales.missing_price_count ? `<div class="muted">Продаж без цены: ${number(sales.missing_price_count)}</div>` : ""}
    ` : '<div class="muted">Статистика сделок недоступна.</div>';
    const profitHtml = profit ? `<details class="studio-card-details"><summary>Как рассчитана прибыль</summary>${renderProfitBreakdown(profit)}</details>` : "";
    container.innerHTML = `${period}${summary}${salesHtml}${profitHtml}
      <p class="muted finance-coverage">Возвраты не вычитаются автоматически.</p>
      <details class="studio-card-details"><summary>Источники и ограничения расчёта</summary><p class="muted">${failedNote}</p><p class="muted">${refundNote} Вывод средств учитывается только как оценка по вашей настройке.</p></details>`;
  } catch (error) {
    if (!current()) return;
    const retry = !error.status || error.status >= 500
      ? '<div class="error-actions"><button type="button" class="btn btn-quiet" data-finance-retry>Повторить загрузку сводки</button></div>'
      : "";
    container.innerHTML = `<div class="error-panel"><div role="alert">${esc(error.message)}</div>${retry}</div>`;
    container.querySelector("[data-finance-retry]")?.addEventListener("click", () => {
      if (current()) loadFinancials(days);
    });
  }
}
