/** Экран «Обзор»: краткая сводка магазина, воронка каталога и лента событий.
 *
 * Общая выручка и распределение по дням относятся к разным периодам.
 * Сводка из dashboard; распределение продаж из существующего read-only heatmap.
 * Ни одного нового серверного API или торговой операции.
 */
import { api, bindQuickNav, connectionStatus, esc, money, number, runAppAction, state, timestamp, view } from "../core.js?v=266";
import { enhancePeriodSelect, studioIcon } from "../studio.js?v=266";

const conversionFormat = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 });

function homeStatusTone(value) {
  if (value === "active") return "success";
  if (value === "auth_failed" || value === "error") return "danger";
  return "warn";
}

function homeConnectionEvent(data) {
  const status = String(data.active_connection_status || "not_connected");
  if (status === "not_available") {
    return { tone: "info", title: "Подключения скрыты", meta: "Аккаунты Playerok доступны владельцу и оператору." };
  }
  const connections = Array.isArray(data.connections) ? data.connections : [];
  const active = connections.find((row) => row && row.active) || null;
  if (status === "auth_failed") {
    return { tone: "danger", title: "Нужно переподключить Playerok", meta: "Откройте аккаунт и обновите подключение — без него продажи и каталог не обновляются.", target: "account", action: "Аккаунт" };
  }
  if (status === "error") {
    return { tone: "danger", title: "Ошибка подключения Playerok", meta: "Проверьте аккаунт и повторите подключение.", target: "account", action: "Аккаунт" };
  }
  if (active) {
    const updated = active.updated_at ? ` · ${timestamp(active.updated_at)}` : "";
    return { tone: homeStatusTone(active.status), title: `Playerok · ${connectionStatus(active.status)}`, meta: `${active.label || "Аккаунт продавца"}${updated}`, target: "account", action: "Аккаунт" };
  }
  return { tone: "warn", title: "Playerok не подключён", meta: "Подключите аккаунт, чтобы видеть продажи, каталог и баланс.", target: "account", action: "Подключить" };
}

function buildHomeEvents(data, sales, snapshot) {
  const events = [homeConnectionEvent(data)];
  if (sales && Number(sales.waiting_count) > 0) {
    events.unshift({ tone: "warn", title: "Сделки ждут подтверждения", meta: `${number(sales.waiting_count)} · ${money(sales.waiting_total)}`, target: "tools", action: "К заказам" });
  }
  if (data.stats_visible === false) {
    events.push({ tone: "warn", title: "Статистика продаж скрыта", meta: "Показ статистики выключен в настройках аккаунта.", target: "account", action: "Настройки" });
  } else if (sales) {
    if (data.sales_sync_state === "partial") {
      events.push({ tone: "warn", title: "История сделок загружена частично", meta: "Накопительные показатели могут быть неполными.", target: "analytics", action: "Аналитика" });
    } else if (data.sales_sync_state && data.sales_sync_state !== "done" && data.sales_sync_state !== "not_available") {
      events.push({ tone: "info", title: "История сделок ещё загружается", meta: "Показатели могут быть неполными, пока синхронизация не завершена.", target: "analytics", action: "Аналитика" });
    }
    if (sales.balance_at) {
      events.push({ tone: "info", title: "Снимок баланса обновлён", meta: timestamp(sales.balance_at) });
    } else if (sales.frozen_balance == null) {
      events.push({ tone: "info", title: "Снимок баланса ещё не получен", meta: "Сумма в заморозке не подменяется расчётом по активным сделкам.", target: "analytics", action: "Аналитика" });
    }
  }
  if (snapshot) {
    const collected = snapshot.collected_at ? ` · ${timestamp(snapshot.collected_at)}` : "";
    events.push({ tone: "info", title: "Каталог обновлён", meta: `${number(snapshot.items)} карточек${collected}`, target: "analytics", action: "Аналитика" });
  } else if (data.active_connection_status === "active") {
    events.push({ tone: "info", title: "Снимок каталога ещё не готов", meta: "Он появится после синхронизации каталога.", target: "analytics", action: "Аналитика" });
  }
  if (data.trial_available) {
    events.push({ tone: "info", title: "Доступен пробный период", meta: "Откройте тариф, чтобы проверить возможности.", target: "account", action: "Тариф" });
  }
  return events;
}

function renderEvent(event) {
  const value = event.value ? `<strong>${esc(event.value)}</strong>` : "";
  const action = event.target
    ? `<button class="event-link" type="button" data-go="${esc(event.target)}">${esc(event.action || "Открыть")}</button>`
    : "";
  return `<div class="event-row event-${event.tone || "info"}">
    <span class="event-symbol" aria-hidden="true">${studioIcon(event.tone === "danger" ? "warning" : event.tone === "warn" ? "clock" : "right")}</span>
    <div class="event-copy"><strong>${esc(event.title)}</strong><span>${esc(event.meta)}</span></div>
    <div class="event-side">${value}${action}</div>
  </div>`;
}

// These are dated observations, not a guarantee of the latest upstream state.
export function renderDataCoverage(rows) {
  if (!Array.isArray(rows) || !rows.length) return "";
  const domains = { sales: "Сделки", catalog: "Каталог", wallet: "Движение средств", reviews: "Отзывы", buyers: "Покупатели" };
  const statuses = { fresh: "Недавний обход", stale: "Данные могут устареть", partial: "Частичные данные", blocked: "Обновление недоступно", unknown: "Полнота не подтверждена", never: "Нет сохранённой отметки" };
  const bases = { history_scan: "История сделок", last_full_catalog_scan: "Последний полный обход", first_wallet_page: "Только первая страница", last_review_scan: "История отзывов", buyer_enrichment_attempt: "Ограниченная проверка профилей" };
  const errors = { auth: "Нужна повторная авторизация", forbidden: "Доступ отклонён", rate_limited: "Лимит запросов", transient: "Временная ошибка", disabled: "Аккаунт отключён", not_connected: "Нет подключения", connection: "Ошибка подключения", unknown: "Причина не подтверждена" };
  const valid = rows.filter(row => row && Object.prototype.hasOwnProperty.call(domains, row.domain) && Object.prototype.hasOwnProperty.call(statuses, row.status));
  if (!valid.length) return "";
  return `<details class="panel studio-other-actions"><summary class="section-title">Актуальность данных</summary><div class="event-feed">${valid.map(row => {
    const time = row.last_success ? ` · ${timestamp(row.last_success)}` : row.last_attempt ? ` · попытка ${timestamp(row.last_attempt)}` : "";
    const detail = Object.prototype.hasOwnProperty.call(bases, row.basis) ? bases[row.basis] : "";
    const reason = Object.prototype.hasOwnProperty.call(errors, row.error) ? ` · ${errors[row.error]}` : "";
    return renderEvent({ tone: row.status === "blocked" ? "danger" : row.status === "fresh" ? "info" : "warn", title: `${domains[row.domain]} · ${statuses[row.status]}`, meta: `${detail}${time}${reason}` });
  }).join("")}</div><div class="section-note">Отметки отражают сохранённые наблюдения, а не текущее состояние Playerok.</div></details>`;
}

// The listing counter and the separate history do not cover the same population
// or period. Never turn the latter into a numerator for a views-based ratio.
export function renderFunnel(snapshot, sales = null, syncState = null) {
  const valid = value => Number.isSafeInteger(value) && value >= 0;
  const local = valid(sales?.confirmed_count)
    ? `<div class="metric-row"><div><strong>Подтверждённые продажи · история</strong><div class="muted">За всё время по локальным записям, включая позднее возвращённые сделки.${syncState !== "done" ? " История может быть неполной." : ""}</div></div><strong>${number(sales.confirmed_count)}</strong></div><p class="muted">Это отдельный показатель, не счётчик сделок карточек и не основание для конверсии.</p>` : "";
  if (!snapshot) {
    return `<div class="empty-state"><strong>Снимок каталога ещё не готов</strong><span>Он появится после подключения Playerok и синхронизации каталога.</span></div>${local}`;
  }
  // Old snapshots and new coverage fields coexist. Unknown remains unknown.
  const views = valid(snapshot.views) ? snapshot.views : null;
  const deals = valid(snapshot.deals) ? snapshot.deals : null;
  const items = snapshot.items;
  const partial = (known, subtotal) =>
    valid(items) && items > 0 && valid(known) && known > 0 && known < items && valid(subtotal)
      ? `Известно по ${number(known)} из ${number(items)} карточек: ${number(subtotal)}. Итог неизвестен.`
      : "";
  const dealPartial = partial(snapshot.deals_known_count, snapshot.deals_observed_sum);
  const viewsPartial = partial(snapshot.views_known_count, snapshot.views_observed_sum);
  // A partial ratio is meaningful only for the exact same rows containing
  // both counters. Never divide separate partial totals or local sales.
  const paired = valid(items) && valid(snapshot.paired_known_count)
    && snapshot.paired_known_count > 0 && snapshot.paired_known_count < items
    && valid(snapshot.paired_views_sum) && valid(snapshot.paired_deals_sum)
    ? `<p class="muted">По ${number(snapshot.paired_known_count)} из ${number(items)} карточек с обоими счётчиками: ${number(snapshot.paired_views_sum)} просмотров · ${number(snapshot.paired_deals_sum)} сделок. ${snapshot.paired_views_sum > 0 ? "Сделок/100 просмотров в этой выборке: " + conversionFormat.format(snapshot.paired_deals_sum / snapshot.paired_views_sum * 100) + "." : "Отношение не рассчитано (0 просмотров)."} Это не итог каталога и не уникальная конверсия.</p>` : "";
  if (views === null) {
    return `<div class="empty-state"><strong>Просмотры пока не получены полностью</strong><span>${esc(viewsPartial || "Playerok не вернул счётчики для полного снимка каталога.")}</span></div>
      <div class="metric-row"><span>Сделки по счётчикам карточек</span><strong>${deals === null ? "Нет полного итога" : number(deals)}</strong></div>
      ${dealPartial ? `<p class="muted">${esc(dealPartial)}</p>` : ""}${paired}${local}`;
  }
  if (views === 0 && deals === 0) {
    return `<div class="empty-state"><strong>Пока нет просмотров</strong><span>В последнем снимке счётчики просмотров и сделок равны нулю.</span></div>`;
  }
  const max = Math.max(1, views, deals ?? 0);
  const conversion = deals !== null && views > 0 ? conversionFormat.format(deals / views * 100) : null;
  const conversionText = conversion == null ? "Отношение счётчиков не рассчитано" : `Сделок/100 просмотров: ${conversion}`;
  const collected = snapshot.collected_at ? ` · снимок от ${timestamp(snapshot.collected_at)}` : "";
  const aria = `Воронка каталога: просмотры ${number(views)}, сделки по карточкам ${deals === null ? "нет полного итога" : number(deals)}`;
  return `<div class="funnel" role="img" aria-label="${esc(aria)}">
    <div class="funnel-row">
      <div class="funnel-head"><span>Просмотры</span><strong>${number(views)}</strong></div>
      <div class="funnel-track"><div class="funnel-fill" style="width:${views / max * 100}%"></div></div>
    </div>
    <div class="funnel-row">
      <div class="funnel-head"><span>Сделки по карточкам</span><strong>${deals === null ? "Нет полного итога" : number(deals)}</strong></div>
      ${deals === null ? `<p class="muted">${esc(dealPartial || "Playerok не вернул счётчики сделок для полного снимка.")}</p>` : `<div class="funnel-track"><div class="funnel-fill funnel-fill-deals" style="width:${deals / max * 100}%"></div></div>`}
    </div>
  </div>
  <div class="funnel-note">${esc(conversionText)}${esc(collected)} · наблюдаемые счётчики, не уникальная конверсия</div>${deals === null ? paired + local : ""}`;
}

function renderQuickActions(data, primary = true) {
  const daily = [
    { view: "tools", icon: "clock", title: "Заказы", note: "Сроки и очередь" },
    { view: "plugins", icon: "layers", title: "Поставщики и плагины", note: "Интеграции" },
    { view: "analytics", icon: "chart", title: "Аналитика", note: "Продажи и прибыль" },
  ];
  // Wallet remains permission/capability-gated; no new access is granted.
  const other = [
    { view: "operations", icon: "settings", title: "Автоматизации", note: "Состояние и правила" },
    ...(data.wallet_history_available ? [{ view: "wallet", icon: "wallet", title: "Кошелёк", note: "Движение средств" }] : []),
    { view: "competitors", icon: "target", title: "Конкуренты", note: "Мониторинг цен" },
    { view: "account", icon: "settings", title: "Аккаунт и настройки", note: "Подключения и тариф" },
  ];
  return (primary ? daily : other).map((action) => `<button class="quick-action studio-shortcut" type="button" data-go="${action.view}"><span class="symbol" aria-hidden="true">${studioIcon(action.icon)}</span><span class="studio-shortcut-label"><strong>${esc(action.title)}</strong><small>${esc(action.note)}</small></span></button>`).join("");
}

function homeMetric(label, value, tone = "") {
  return `<div class="studio-summary-metric ${tone}"><strong class="${String(value).length > 8 ? "long-amount" : ""}">${esc(value)}</strong><span>${esc(label)}</span></div>`;
}

// Pure rendering from the existing heatmap API. Weekday counts are NOT revenue
// or a chronological series. Unknown event dates are never invented.
export function renderHomeWeekdays(data) {
  if (data?.available === false) return `<div class="studio-chart-empty">${esc(data.note || "Статистика недоступна.")}</div>`;
  const labels = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];
  const rows = data?.weekdays;
  if (!Array.isArray(rows) || rows.length !== 7 || rows.some((row, i) =>
    row?.day !== labels[i] || !Number.isInteger(row.sales) || row.sales < 0)) {
    return '<div class="studio-chart-empty">Данные графика недоступны.</div>';
  }
  const total = rows.reduce((sum, row) => sum + row.sales, 0);
  if (total === 0) return '<div class="studio-chart-empty">Нет подтверждений с известной датой за этот период.</div>';
  const max = Math.max(...rows.map((row) => row.sales));
  const fullDays = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"];
  return `<div class="studio-plot-summary">Подтверждений с датой: <strong>${number(total)}</strong></div>
    <div class="studio-plot" role="group" aria-label="Подтверждения по дням недели">
      ${rows.map(({ sales }, i) => `<button type="button" class="studio-plot-point" data-peak="${sales === max}" data-plot-index="${i}" data-plot-value="${sales}" data-plot-label="${fullDays[i]}" aria-label="${labels[i]}: ${number(sales)} подтверждений" aria-pressed="false">
        <span class="weekday-count" aria-hidden="true">${number(sales)}</span>
        <span class="weekday-track" aria-hidden="true"><span class="weekday-bar" style="height:${100 * sales / max}%"></span></span>
        <span class="studio-plot-day">${labels[i]}</span></button>`).join("")}
    </div>
    <div class="studio-plot-detail" data-plot-caption aria-live="polite">Выберите столбец, чтобы выделить день.</div><p class="studio-plot-note">Сделки без даты не входят в график.</p>`;
}

export function bindHomeWeekdays(container) {
  const points = Array.from(container.querySelectorAll("[data-plot-index]"));
  const caption = container.querySelector("[data-plot-caption]");
  points.forEach((point) => point.addEventListener("click", () => {
    points.forEach((other) => other.setAttribute("aria-pressed", String(other === point)));
    if (caption) caption.textContent = `${point.dataset.plotLabel} · ${number(point.dataset.plotValue)} подтверждённых продаж`;
  }));
}

async function loadHomeWeekdays(container, select) {
  if (!container?.isConnected || !select?.isConnected) return;
  const period = select.value;
  if (!["7", "30", "90", "all"].includes(period)) return;
  // A detached view or a newer period must never paint old account data.
  const bootstrap = state.bootstrap;
  const request = String((Number(container.dataset.request) || 0) + 1);
  container.dataset.request = request;
  container.innerHTML = '<div class="studio-chart-empty"><div class="skeleton skeleton-line"></div>Загружаем распределение продаж…</div>';
  container.setAttribute("aria-busy", "true");
  try {
    const result = await api(`/api/seller-tools/heatmap?days=${encodeURIComponent(period)}`, { timeoutMs: 10000 });
    if (!container.isConnected || state.bootstrap !== bootstrap || container.dataset.request !== request) return;
    container.innerHTML = renderHomeWeekdays(result);
    bindHomeWeekdays(container);
  } catch (error) {
    if (!container.isConnected || state.bootstrap !== bootstrap || container.dataset.request !== request) return;
    container.innerHTML = `<div class="studio-chart-empty"><span>${esc(error.message)}</span><button type="button" class="btn btn-quiet" data-plot-retry>Повторить</button></div>`;
    container.querySelector("[data-plot-retry]")?.addEventListener("click", () => loadHomeWeekdays(container, select));
  } finally {
    if (container.isConnected && container.dataset.request === request) container.setAttribute("aria-busy", "false");
  }
}

const compactHome = window.matchMedia?.("(max-width: 1000px)");

function placeHomeAttention() {
  const attention = document.getElementById("home-attention");
  if (!attention?.parentElement) return;
  const mobile = compactHome?.matches;
  const anchor = document.getElementById(mobile ? "home-chart-details" : "daily-shortcuts");
  if (mobile && !anchor) {
    document.querySelector(".studio-home-main")?.append(attention);
    return;
  }
  if (anchor && (mobile ? anchor.previousElementSibling : anchor.nextElementSibling) !== attention) {
    anchor.insertAdjacentElement(mobile ? "beforebegin" : "afterend", attention);
  }
}

if (compactHome?.addEventListener) compactHome.addEventListener("change", placeHomeAttention);
else compactHome?.addListener?.(placeHomeAttention);

export function renderHome() {
  const data = state.bootstrap.dashboard;
  const sales = data.stats_visible === false ? null : data.sales;
  const snapshot = data.analytics_snapshot || null;
  const plan = data.plan || (data.active_connection_status === "not_available" ? "Команда" : "Без подписки");
  const events = buildHomeEvents(data, sales, snapshot);
  const attention = events.filter(event => event.tone === "warn" || event.tone === "danger");
  const informational = events.filter(event => !attention.includes(event));
  const unavailable = data.stats_visible === false ? "Отключено" : "Недоступно";
  const revenue = sales?.revenue != null && String(sales.revenue).trim() && Number.isFinite(Number(sales.revenue)) ? money(sales.revenue) : unavailable;
  const chartAllowed = Boolean(sales && data.features?.includes("sales_stats"));
  const incomplete = sales && (data.sales_sync_state !== "done" || Number(sales.missing_price_count) > 0);
  view.innerHTML = `
    <header class="page-header home-head">
      <div class="home-head-row">
        <div><h1 class="page-heading">Обзор магазина</h1><span class="studio-home-meta">${esc(plan)}${data.active_connection_status === "active" ? "" : data.active_connection_status === "not_available" ? " · Доступ команды" : " · Проверьте подключение"}</span></div>
        <button type="button" class="studio-icon-button" id="studio-home-refresh" aria-label="Обновить обзор" title="Обновить обзор">${studioIcon("refresh")}</button>
      </div>
    </header>
    <div class="studio-home-stage">
      <div class="studio-home-main">
        <section class="panel studio-hero">
          <div class="studio-hero-label">Выручка за всё время · до возвратов</div>
          <div class="studio-hero-amount${revenue.length > 14 ? " long-amount" : ""}">${esc(revenue)}</div>
          <div class="studio-hero-note">${sales ? (incomplete ? "По сохранённой истории · возможны неполные данные" : "По подтверждённым продажам") : data.stats_visible === false ? "Показ статистики отключён в настройках" : "Статистика недоступна для текущего аккаунта"}</div>
          <button class="btn btn-quiet btn-small" type="button" data-go="analytics">Продажи и прибыль ${studioIcon("right")}</button>
        </section>
        ${sales ? `<div class="studio-summary${money(sales.frozen_balance).length > 11 ? " wide-balance" : ""}">
          ${homeMetric("Продажи", sales.confirmed_count != null ? number(sales.confirmed_count) : unavailable)}
          ${homeMetric("В ожидании", sales.waiting_count != null ? number(sales.waiting_count) : unavailable)}
          ${homeMetric("В заморозке", sales.frozen_balance != null ? money(sales.frozen_balance) : unavailable, "frozen")}
        </div>` : ""}
        ${chartAllowed ? `<details class="panel studio-other-actions" id="home-chart-details" open><summary class="section-title">Продажи по дням недели</summary><div class="studio-plot-head"><select id="studio-home-period" class="field select-field" aria-label="Период продаж"><option value="7">7 дней</option><option value="30" selected>30 дней</option><option value="90">90 дней</option><option value="all">Всё время</option></select></div><div id="studio-home-chart" class="studio-chart" aria-busy="false"><div class="studio-chart-empty">Загружаем график…</div></div></details>` : ""}
      </div>
      <aside class="studio-home-aside" aria-label="Действия и события">
        <div class="quick-grid home-quick studio-shortcuts" id="daily-shortcuts">${renderQuickActions(data)}</div>
        ${attention.length ? `<section class="panel home-events-panel studio-events" id="home-attention">
          <div class="home-panel-head${attention.length === 1 ? " single-event" : ""}"><div class="section-title">Требует внимания <span class="studio-count">${attention.length}</span></div></div>
          <div class="event-feed">${attention.map(renderEvent).join("")}</div>
        </section>` : ""}
        <details class="panel studio-other-actions"><summary class="section-title">Другие инструменты</summary><div class="quick-grid studio-shortcuts">${renderQuickActions(data, false)}</div></details>
        ${informational.length ? `<details class="panel studio-other-actions"><summary class="section-title">События и состояние магазина</summary><div class="event-feed">${informational.map(renderEvent).join("")}</div></details>` : ""}
        ${renderDataCoverage(data.data_coverage)}
        <details class="panel studio-other-actions"${snapshot ? " open" : ""}><summary class="section-title">Воронка каталога</summary>
          <div class="section-note">Просмотры и сделки по снимку</div>
          ${renderFunnel(snapshot, sales, data.sales_sync_state)}
        </details>
        ${sales?.balance_at ? `<div class="studio-balance-at">Баланс: снимок от ${esc(timestamp(sales.balance_at))}</div>` : ""}
      </aside>
    </div>`;
  placeHomeAttention();
  bindQuickNav();
  const refresh = document.getElementById("studio-home-refresh");
  refresh?.addEventListener("click", () => {
    if (refresh.disabled) return;
    refresh.disabled = true;
    Promise.resolve(runAppAction("bootstrap")).finally(() => { refresh.disabled = false; });
  });
  if (chartAllowed) {
    const select = document.getElementById("studio-home-period");
    const chart = document.getElementById("studio-home-chart");
    const details = document.getElementById("home-chart-details");
    let loaded = Boolean(details?.open);
    if (loaded) loadHomeWeekdays(chart, select);
    details?.addEventListener("toggle", () => {
      if (details.open && !loaded) {
        loaded = true;
        loadHomeWeekdays(chart, select);
      }
    });
    select?.addEventListener("change", () => { if (details?.open) loadHomeWeekdays(chart, select); });
    enhancePeriodSelect(select, "Период продаж");
  }
}
