/** Экран «Аналитика».
 *
 * Вынесено из монолитного app.js (P1-05); поведение не менялось.
 */
import { api, beginRead, date, esc, metric, money, number, pageHeader, showError, state, statusName, timestamp, view } from "../core.js?v=144";
import { enhancePeriodSelect } from "../studio.js?v=144";
import { bindInteractiveBars, renderInteractiveBars } from "../chart.js?v=146";
import { downloadFinanceCsv } from "./operations.js?v=144";

const conversionFormat = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 });
const failedNote = "Неудачные сделки (FAILED) учитываются отдельно от возвратов. Их стоимость не входит в выручку. Если даты завершения нет, для истории используется дата обновления сделки.";

export function renderAnalytics() {
  const snapshot = state.bootstrap.dashboard.analytics_snapshot;
  const preview = snapshot ? `<section class="panel"><div class="section-note">Локальный снимок от ${esc(timestamp(snapshot.collected_at))}. Данные могут быть устаревшими.</div>
    <div class="kpi-grid">${metric("Карточек в снимке", number(snapshot.items))}${metric("Просмотры", number(snapshot.views))}${metric("Сделки", number(snapshot.deals))}</div></section>` : "";
  view.innerHTML = `
    ${pageHeader("Показатели и данные", "Аналитика", "Показатели карточек берутся из снимка каталога или ответа Playerok. Финансовые данные берутся только из локальной истории сделок.")}
    <div id="analytics-preview">${preview}</div><div id="analytics-results"><section class="panel loading-card"><div class="skeleton-stack" aria-hidden="true"><div class="skeleton skeleton-line"></div><div class="skeleton skeleton-line"></div><div class="skeleton skeleton-line short"></div></div><div class="loading-title">Анализируем магазин</div><div class="muted">Получаем счётчики и сравниваем с предыдущим замером</div></section></div>`;
  loadAnalytics();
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
    const top = rankedItems.map((item, index) => {
      const age = item.age_days == null ? "Возраст неизвестен" : `На площадке ${number(item.age_days)} дн.`;
      const dateLabel = item.published_at ? `Опубликована: ${date(item.published_at)}` : item.created_at ? `Создана: ${date(item.created_at)}` : "Дата карточки не указана";
      const viewsLabel = item.views == null ? "—" : number(item.views);
      const conversion = item.conversion_percent == null ? "Конверсия —" : `Конверсия ${conversionFormat.format(item.conversion_percent)}%`;
      const dealsLabel = item.deals == null ? "сделки —" : `${number(item.deals)} ${item.deals_source === "local_history" ? "локально найденных продаж" : "сделок"}`;
      return `<div class="metric-row"><div class="analytics-item-copy"><div class="metric-name">${String(index + 1).padStart(2, "0")} · ${esc(item.name)}</div><div class="muted">${esc(statusName(item.status))} · ${dealsLabel} · ${conversion} · ${esc(age)} · ${esc(dateLabel)} ${item.views_delta == null ? "" : `· просмотры ${item.views_delta >= 0 ? "+" : ""}${number(item.views_delta)}`}</div></div><div class="metric-value">${viewsLabel} <span class="muted">просм.</span></div></div>`;
    }).join("");
    const chartItems = rankedItems.filter((item) => item.views != null && Number.isFinite(Number(item.views)) && Number(item.views) >= 0).slice(0, 7);
    const chartRows = chartItems.map((item, index) => {
      const views = Math.max(0, Number(item.views) || 0);
      const deals = item.deals == null ? "сделки неизвестны" : `${number(item.deals)} сделок`;
      const conversion = item.conversion_percent == null ? "конверсия неизвестна" : `конверсия ${conversionFormat.format(item.conversion_percent)}%`;
      return { label: String(index + 1).padStart(2, "0"), value: views,
        detail: `${item.name || "Карточка"} · ${number(views)} просмотров · ${deals} · ${conversion}` };
    });
    const chart = renderInteractiveBars(chartRows);
    container.innerHTML = `
      <div class="section-head"><div class="section-title">Продажи и возвраты за всё время</div><div class="section-note">${historyNote}</div></div>
      <section class="panel studio-financial-hero">${data.all_time ? `<div class="kpi-grid">${metric("Выручка до возвратов", money(data.all_time.revenue), "kpi-cyan")}${metric("Подтверждено", number(data.all_time.sales_count))}${metric("Возвраты", `${number(data.all_time.refund_count)} · ${money(data.all_time.refund_amount)}`, "kpi-violet")}${metric("Неудачные сделки", `${number(data.all_time.cancellation_count)} · ${money(data.all_time.cancellation_amount)}`, "kpi-green")}</div>${data.all_time.settlement?.known_count ? `<div class="metric-row"><span class="metric-name">Комиссия Playerok (до возвратов)</span><strong>${money(data.all_time.settlement.fee)}</strong></div><div class="metric-row"><span class="metric-name">Начисления после комиссии (до возвратов)</span><strong>${money(data.all_time.settlement.net)}</strong></div>` : ""}${data.all_time.settlement?.unknown_count ? `<div class="muted">Комиссия и выручка ещё не сверены по ${number(data.all_time.settlement.unknown_count)} сделкам. Суммы могут быть неполными.</div>` : ""}<div class="metric-row"><span class="metric-name">Без цены · продажи / возвраты / неудачные сделки</span><strong>${number(data.all_time.missing_price)} / ${number(data.all_time.refund_missing_price)} / ${number(data.all_time.cancellation_missing_price)}</strong></div><div class="metric-row"><span class="metric-name">Оплачено, ожидает завершения</span><strong>${number(data.all_time.active_count)} · ${money(data.all_time.active_amount)}</strong></div>${data.all_time.net_profit == null ? "" : `<div class="metric-row"><span class="metric-name">Чистая прибыль за всё время</span><strong>${money(data.all_time.net_profit)}</strong></div>`}<div class="muted">${failedNote} ${number(data.all_time.missing_price)} продаж без цены · ${number(data.all_time.missing_cost || 0)} продаж без себестоимости. Без даты: ${number(data.all_time.sales_unknown_date_count || 0)} продаж, ${number(data.all_time.refund_unknown_date_count || 0)} возвратов, ${number(data.all_time.cancellation_unknown_date_count || 0)} неудачных сделок. Они учитываются в общем количестве, но не распределяются по периодам. Если цена отсутствовала в сохранённой сделке, она указана в счётчике «без цены» и не входит в денежную сумму. Данные из сохранённой истории сделок.</div>` : `<div class="empty-state">Финансовая сводка недоступна или скрыта в настройках статистики.</div>`}</section>
      <div class="section-head"><div class="section-title">Каталог</div></div>
      <div class="kpi-grid">${metric("Карточек", number(data.items_count))}${metric("Просмотры", data.views_total == null ? "Нет данных" : number(data.views_total), "kpi-cyan")}${metric("Сделки по карточкам", data.deals_total == null ? (Number(data.local_deals_total) > 0 ? `${number(data.local_deals_total)}*` : "Нет данных") : number(data.deals_total), "kpi-violet")}${metric("Истёкшие карточки", number(data.expired_count), "kpi-green")}</div>
      <div class="muted">Счётчики Playerok: просмотры ${number(data.views_known_count || 0)} из ${number(data.items_count || 0)} карточек, сделки ${number(data.deals_known_count || 0)}. Общая сумма показывается только при наличии данных по всем карточкам. Дополнительно локальная история содержит ${number(data.local_deals_total || 0)} подтверждённых продаж по ${number(data.local_deals_items_count || 0)} карточкам; они отмечены отдельно и не подменяют счётчик Playerok.${freshness}</div>

      <div class="section-head"><div class="section-title">Конверсия карточек</div><div class="section-note">Сделки / просмотры</div></div>
      <section class="panel"><div class="kpi-value">${data.conversion_percent != null
        ? `${conversionFormat.format(data.conversion_percent)}%`
        : data.conversion_sample
          ? `${conversionFormat.format(data.conversion_sample.percent)}% <span class="muted">по ${number(data.conversion_sample.count)} из ${number(data.items_count)} карточек с обоими счётчиками</span>`
          : "Нет данных для расчёта"}</div><div class="muted">${data.high_views_no_deals_count == null ? "Нельзя определить: Playerok не вернул оба счётчика просмотров и сделок." : `У ${number(data.high_views_no_deals_count)} карточек не менее 30 просмотров и пока нет сделок (учтены только карточки с обоими счётчиками).`}</div></section>
      <div class="section-head"><div class="section-title">Рекомендации и прогноз</div><div class="section-note">Локальная аналитика</div></div>
      <section class="panel"><div id="seller-intelligence"><div class="loader"></div><div class="muted">Анализируем синхронизированные данные</div></div></section>
      <div class="section-head"><div class="section-title">Активность карточек</div><div class="section-note">Просмотры · топ ${chartItems.length}</div></div>
      <section class="panel" id="card-activity-chart">${chart ? chart : `<div class="empty-state">Пока нет данных для графика.</div>`}</section>
      <div class="section-head"><div class="section-title">Рейтинг карточек</div><div class="section-note">По просмотрам</div></div>
      <section class="panel">${top || `<div class="empty-state">Нет карточек для анализа.</div>`}</section>
      <div class="section-head"><div class="section-title">Финансы за период</div><select id="finance-period" class="field select-field" style="max-width:130px"><option value="7">7 дней</option><option value="30" selected>30 дней</option><option value="90">90 дней</option></select></div>
      <section class="panel"><div id="finance-content"><div class="muted">Загружаем финансовую сводку…</div></div></section>
      <div class="section-head"><div class="section-title">Сводка по всем подключениям</div><select id="accounts-analytics-period" class="field select-field" style="max-width:130px"><option value="7">7 дней</option><option value="30" selected>30 дней</option><option value="90">90 дней</option></select></div>
      <section class="panel"><div id="accounts-analytics-content"><div class="muted">Загружаем сводку аккаунтов…</div></div></section>
      <div class="muted" style="margin:12px 3px">Данные формируются из локальной истории сделок. Прибыль включает только продажи с учтённой себестоимостью. Выручка не равна прибыли; синхронизированные данные могут быть неполными.</div>
      <div class="button-row" style="display:flex;gap:8px;margin-top:12px"><button id="refresh-analytics" class="btn">↻ Обновить аналитику</button><button id="export-finance" class="btn btn-quiet">↓ Скачать CSV</button></div>`;
    bindInteractiveBars(document.getElementById("card-activity-chart"), chartRows);
    document.getElementById("refresh-analytics").addEventListener("click", loadAnalytics);
    document.getElementById("export-finance").addEventListener("click", downloadFinanceCsv);
    const periodSelect = document.getElementById("finance-period");
    periodSelect.addEventListener("change", () => loadFinancials(Number(periodSelect.value)));
    enhancePeriodSelect(periodSelect, "Период финансов");
    loadFinancials(30);
    loadAccountsAnalytics(30);
    const accountPeriod = document.getElementById("accounts-analytics-period");
    accountPeriod.addEventListener("change", (event) => loadAccountsAnalytics(Number(event.target.value)));
    enhancePeriodSelect(accountPeriod, "Период по подключениям");
    loadSellerIntelligence();
  } catch (error) { if (current()) showError(container, error.message); }
}

export async function loadAccountsAnalytics(days) {
  const box = document.getElementById("accounts-analytics-content"); if (!box) return;
  const current = beginRead(box);
  try {
    const data = await api(`/api/analytics/accounts?days=${days}`);
    if (!current()) return;
    const total = data.aggregate || {};
    const rows = (data.accounts || []).map((row) => `<div class="metric-row"><div><strong>${esc(row.label)}</strong><div class="muted">${row.visible ? `${number(row.sales_count)} продаж · возвратов ${number(row.refund_count)}` : "Статистика скрыта настройкой аккаунта"}</div></div><div class="metric-value">${row.visible ? money(row.revenue) : "—"}</div></div>`).join("");
    box.innerHTML = `<div class="kpi-grid">${metric("Продаж", number(total.sales_count))}${metric("Выручка до возвратов", money(total.revenue), "kpi-cyan")}${metric("Возвраты", money(total.refund_amount), "kpi-violet")}${metric("Чистая прибыль", money(total.profit), "kpi-green")}</div>${rows || `<div class="empty-state">Нет подключённых аккаунтов с историей.</div>`}<div class="muted">${esc(data.note)}</div>`;
  } catch (error) { if (!current()) return; box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

export async function loadSellerIntelligence() {
  const box = document.getElementById("seller-intelligence");
  if (!box) return;
  const current = beginRead(box);
  try {
    const data = await api("/api/seller-intelligence");
    if (!current()) return;
    const forecast = data.forecast || {};
    const confidence = ({ high: "Высокая", medium: "Средняя", low: "Низкая" })[forecast.confidence] || "—";
    const forecastHtml = forecast.available
      ? `<div class="kpi-grid">${metric("Продаж за 7 дней · прогноз", number(forecast.sales_next_7_days), "kpi-cyan")}${metric("Выручка · прогноз", money(forecast.revenue_next_7_days), "kpi-violet")}</div><div class="muted">Последние 7 дней: ${number(forecast.last_7_sales)} · предыдущие: ${number(forecast.previous_7_sales)} · изменение: ${forecast.change_percent == null ? "недостаточно данных" : `${forecast.change_percent > 0 ? "+" : ""}${number(forecast.change_percent)}%`} · уверенность: ${confidence}</div><p class="muted">${esc(forecast.disclaimer || "Оценка по истории подтверждённых сделок.")}</p>`
      : `<div class="empty-state">${esc(forecast.reason || "Недостаточно данных для прогноза.")}</div>`;
    const cards = (data.insights || []).map((insight) => `<div class="crm-card"><div class="crm-head"><strong>${esc(insight.title)}</strong><span class="tag ${insight.severity === "warning" ? "warn" : insight.severity === "success" ? "good" : ""}">${insight.severity === "warning" ? "Внимание" : insight.severity === "success" ? "Хороший знак" : "Наблюдение"}</span></div><p class="muted">${esc(insight.message)}</p><div class="muted">Основание: ${esc(insight.evidence)}</div></div>`).join("");
    const metrics = data.analytics || {};
    const metricsAge = Number.isFinite(Number(metrics.metrics_age_seconds)) ? Number(metrics.metrics_age_seconds) : null;
    const metricsNote = metrics.metrics_collected_at
      ? `<div class="muted">Контрольная точка метрик: ${timestamp(metrics.metrics_collected_at)}${metricsAge == null ? "" : ` · ${metricsAge < 3600 ? `${Math.max(1, Math.round(metricsAge / 60))} мин назад` : `${Math.round(metricsAge / 3600)} ч назад`}`}${metrics.metrics_stale ? " · данных давно не обновляли, рекомендации могут быть неактуальны" : ""}.</div>`
      : `<div class="muted">Контрольная точка метрик ещё не собрана — рекомендации появятся после синхронизации каталога.</div>`;
    box.innerHTML = `${forecastHtml}<div class="section-title" style="margin-top:14px">Рекомендации продавцу</div>${cards || `<div class="empty-state">Пока нет рекомендаций.</div>`}${metricsNote}<div class="muted">Источник рекомендаций: локальные правила (${esc(data.engine || "rules")}). Внешняя генеративная модель не используется; каждую рекомендацию можно проверить по указанным метрикам.</div>`;
  } catch (error) { if (!current()) return; box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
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
    const salesHtml = sales ? `
      <div class="section-title">Сделки</div>
      <div class="kpi-grid" style="margin-top:10px">
        ${metric("Подтверждено", number(sales.confirmed_count))}
        ${metric("Выручка до возвратов", money(sales.revenue), "kpi-cyan")}
        ${metric("Текущие ожидания", number(sales.waiting_count), "kpi-violet")}
        ${metric("В ожидании", money(sales.waiting_total), "kpi-green")}
      </div>
      <div class="metric-row"><div class="metric-name">Возвраты</div><div class="metric-value">${number(data.refunds?.count)} · ${money(data.refunds?.amount)}</div></div>
      <div class="metric-row"><div class="metric-name">Неудачные сделки</div><div class="metric-value">${number(data.cancellations?.count)} · ${money(data.cancellations?.amount)}</div></div>
      <div class="muted">${failedNote}</div>
      ${(data.refunds?.unknown_date_count || data.cancellations?.unknown_date_count) ? `<div class="muted">В истории есть события без даты Playerok: возвратов ${number(data.refunds?.unknown_date_count)} · неудачных сделок ${number(data.cancellations?.unknown_date_count)}. Они включены в общие итоги, но не могут быть отнесены к выбранному периоду.</div>` : ""}
      ${sales.missing_price_count ? `<div class="muted">Продаж без цены: ${number(sales.missing_price_count)}</div>` : ""}
    ` : `<div class="muted">Статистика сделок недоступна.</div>`;
    const profitHtml = profit ? `
      <div class="section-title" style="margin-top:18px">Прибыль</div>
      <div class="kpi-value">${money(profit.gross_profit)}</div>
      <div class="metric-row"><div class="metric-name">Учтённая себестоимость</div><div class="metric-value">${money(profit.recorded_cost)}</div></div>
      <div class="metric-row"><div class="metric-name">Продаж с себестоимостью</div><div class="metric-value">${number(profit.costed_count)}</div></div>
      <div class="metric-row"><div class="metric-name">Не учтено себестоимости</div><div class="metric-value">${number(profit.missing_cost)}</div></div>
      ${profit.net_count ? `<div class="metric-row"><div class="metric-name">Комиссия Playerok</div><div class="metric-value">${money(profit.commission)}</div></div><div class="metric-row"><div class="metric-name">Чистая прибыль по учтённым сделкам</div><div class="metric-value">${money(profit.net_profit)}</div></div>` : ""}
      ${profit.no_commission ? `<div class="muted">Не настроена комиссия для ${number(profit.no_commission)} сделок. Чистая прибыль по ним не рассчитана.</div>` : ""}
    ` : `<div class="muted" style="margin-top:12px">Расчёт прибыли доступен с функцией «Учёт прибыли».</div>`;
    container.innerHTML = `${salesHtml}${profitHtml}<div class="muted" style="margin-top:12px">Период: ${date(data.start_at)} — ${date(data.end_at)} · часовой пояс ${esc(data.timezone || "UTC")}<br>Возвраты показаны отдельно и автоматически не вычитаются из прибыли. Для чистой прибыли нужны себестоимость и комиссия товара/по умолчанию.</div>`;
  } catch (error) { if (!current()) return; container.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}
