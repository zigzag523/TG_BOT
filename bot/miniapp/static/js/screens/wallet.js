/** Экран «Кошелёк»: транзакции, отзывы, дедлайны и премиум-калькуляторы.
 *
 * Вынесено из монолитного app.js (P1-05); поведение не менялось.
 */
import { bindInteractiveBars, renderInteractiveBars } from "../chart.js?v=266";
import { api, beginRead, bindQuickNav, date, esc, isTransientHttpError, metric, money, number, pageHeader, state, timestamp, toast, view } from "../core.js?v=266";

import { isLowData } from "../display-prefs.js?v=266";
import { bindCashPlan, cashPlanCard } from "../cash-plan.js?v=266";

import { mountBalance } from "../procurement-balance.js?v=273";
import { mountCredit } from "../procurement-credit.js?v=273";
import { mountProcurementOrders } from "../procurement-orders.js?v=331";
import { mountOperatorFunding } from "../procurement-operator.js?v=292";

const MAX_WALLET_PAGES = 10;
const periods = [[7, "7 дней"], [30, "30 дней"], [90, "90 дней"], [0, "Всё время"]];

export function walletSnapshot(dashboard) {
  // The dashboard only exposes frozen funds. History may be partial and is never a balance.
  const sales = dashboard?.stats_visible === false ? null : dashboard?.sales;
  const raw = sales?.frozen_balance;
  const amount = typeof raw === "string" || typeof raw === "number" ? walletAmount(raw) : null;
  if (amount == null || amount < 0) return "";
  return `<section class="wallet-snapshot" aria-label="Снимок баланса Playerok">
    <div>В заморозке на Playerok</div>
    <strong>${money(amount)}</strong>
    <small>${sales.balance_at ? "Снимок от " + timestamp(sales.balance_at) : "Время снимка неизвестно"}</small>
  </section>`;
}

export function renderWallet() {
  const available = state.bootstrap?.dashboard?.wallet_history_available === true;
  const header = `${pageHeader("Финансы магазина", "Кошелёк", "Счёт закупок TG_BOT и отдельная история средств Playerok.")}
    <section id="rub-account" class="panel rub-panel" aria-label="Счёт закупок TG_BOT" hidden></section>
    <details id="rub-admin" class="panel rub-panel" hidden></details>
    <details id="yupay-operator-admin" class="panel rub-panel" hidden></details>
    <details id="yupay-seller-orders" class="panel rub-panel" hidden></details>
    <details id="yupay-owner-orders" class="panel rub-panel" hidden></details>`;
  if (!available) {
    view.innerHTML = `${header}<div class="empty-state"><div class="empty-icon">₽</div><strong>История Playerok недоступна</strong><div>История кошелька доступна владельцу магазина и оператору при включённой функции статистики продаж.</div></div>`;
    mountBalance();
    mountCredit();
    mountOperatorFunding();
    mountProcurementOrders();
    return;
  }
  view.innerHTML = `${header}
    ${walletSnapshot(state.bootstrap.dashboard)}
    <section class="panel wallet-panel"><div class="section-head wallet-heading"><div class="section-title">Движение средств Playerok</div><button id="seller-transactions-refresh" class="btn btn-quiet">Обновить</button></div><p class="section-note wallet-source-note">Итоги по загруженным подтверждённым операциям</p><div id="seller-transactions-content" aria-live="polite"><div class="loading-inline"><div class="skeleton-stack" aria-hidden="true"><div class="skeleton skeleton-line"></div><div class="skeleton skeleton-line"></div><div class="skeleton skeleton-line short"></div></div><div class="muted">Подключаемся к истории кошелька Playerok…</div></div></div></section>
    <button type="button" class="btn btn-quiet" data-go="account">Баланс и состояние аккаунта Playerok</button>
    ${cashPlanCard()}`;
  mountBalance();
  mountCredit();
  mountOperatorFunding();
    mountProcurementOrders();
  state.sellerTransactionsLoading = false;
  state.sellerTransactions = [];
  state.sellerTransactionsCursor = null;
  state.sellerTransactionsHasNext = false;
  state.sellerTransactionsLoaded = false;
  state.sellerTransactionsStale = false;
  state.sellerTransactionsFilter = "all";
  state.walletDays = 0;
  state.walletCursors = new Set();
  state.walletPartial = false;
  state.walletAutoLoading = false;
  state.sellerTransactionsTotal = null;
  const refresh = document.getElementById("seller-transactions-refresh");
  refresh.addEventListener("click", () => loadWalletHistory());
  bindQuickNav();
  bindCashPlan();
  loadWalletHistory();
}

export function walletAmount(raw) {
  if (raw == null || String(raw).trim() === "") return null;
  const parsed = Number(String(raw).trim().replace(/\s+/g, "").replace(",", "."));
  return Number.isFinite(parsed) ? parsed : null;
}

export function walletDirection(transaction) {
  const direction = String(transaction.direction || "").trim().toUpperCase();
  if (["OUT", "OUTGOING"].includes(direction)) return "out";
  if (["IN", "INCOMING"].includes(direction)) return "in";
  return "unknown";
}

export function walletOperationLabel(operation) {
  const labels = {
    DEPOSIT: "Пополнение", BUY: "Покупка", SELL: "Продажа",
    ITEM_DEFAULT_PRIORITY: "Бесплатное поднятие", ITEM_PREMIUM_PRIORITY: "Платное поднятие",
    WITHDRAW: "Вывод средств", MANUAL_BALANCE_INCREASE: "Начисление",
    MANUAL_BALANCE_DECREASE: "Списание", REFERRAL_BONUS: "Реферальный бонус",
    STEAM_DEPOSIT: "Пополнение Steam"
  };
  const key = String(operation || "").trim().toUpperCase();
  return labels[key] || (key ? key.replaceAll("_", " ").toLocaleLowerCase("ru-RU") : "Операция");
}

export function walletStatusLabel(status) {
  const labels = {
    PENDING: "Ожидает обработки", PROCESSING: "В обработке", CONFIRMED: "Подтверждена",
    ROLLED_BACK: "Возвращена", FAILED: "Не выполнена", COMPLETED: "Завершена",
    SUCCESS: "Успешна", CANCELLED: "Отменена"
  };
  const key = String(status || "").trim().toUpperCase();
  return labels[key] || (key ? key.replaceAll("_", " ").toLocaleLowerCase("ru-RU") : "Статус не указан");
}

export function walletSummary(rows) {
  const summary = { inflow: 0, outflow: 0, fees: 0, invalid: 0 };
  rows.forEach((transaction) => {
    if (transaction.status !== "CONFIRMED") return;
    const amount = walletAmount(transaction.value);
    const fee = walletAmount(transaction.fee);
    const direction = walletDirection(transaction);
    if (amount == null || direction === "unknown") summary.invalid += 1;
    else if (direction === "in") summary.inflow += Math.abs(amount);
    else if (direction === "out") summary.outflow += Math.abs(amount);
    if (transaction.invalid_fee || (transaction.fee != null && String(transaction.fee).trim() !== "" && fee == null)) summary.invalid += 1;
    else if (fee != null) summary.fees += Math.abs(fee);
  });
  return summary;
}

export function walletPeriod(rows, days, now = new Date()) {
  if (!days) return rows;
  const start = new Date(now);
  start.setDate(start.getDate() - days + 1);
  start.setHours(0, 0, 0, 0);
  return rows.filter(({ created_at }) => {
    const time = Date.parse(created_at);
    return time >= start.getTime() && time <= now.getTime();
  });
}

export function renderWalletTransactions() {
  const box = document.getElementById("seller-transactions-content");
  if (!box) return;
  const loaded = state.sellerTransactions || [];
  const days = state.walletDays || 0;
  const rows = walletPeriod(loaded, days);
  const undated = loaded.filter(row => !Number.isFinite(Date.parse(row.created_at))).length;
  const filtered = rows.filter((transaction) => state.sellerTransactionsFilter === "all" ||
    walletDirection(transaction) === state.sellerTransactionsFilter);
  const summary = walletSummary(filtered);
  const confirmed = filtered.filter(row => row.status === "CONFIRMED");
  const hasFees = confirmed.some(row => walletAmount(row.fee) != null);
  const hasValue = direction => confirmed.some(row =>
    walletDirection(row) === direction && walletAmount(row.value) != null);
  const transactionRows = filtered.map((transaction) => {
    const direction = walletDirection(transaction);
    const amount = walletAmount(transaction.value);
    const sign = direction === "out" ? "−" : direction === "in" ? "+" : "";
    const amountClass = direction === "out" ? "out" : direction === "in" ? "in" : "unknown";
    const status = String(transaction.status || "").toUpperCase();
    const statusClassName = ["CONFIRMED", "COMPLETED", "SUCCESS"].includes(status) ? "good"
      : ["PENDING", "PROCESSING"].includes(status) ? "warn"
      : ["FAILED", "ROLLED_BACK", "CANCELLED"].includes(status) ? "bad" : "";
    const fee = walletAmount(transaction.fee);
    return `<article class="wallet-transaction"><div class="wallet-transaction-mark ${amountClass}" aria-hidden="true">${direction === "unknown" ? "•" : '<svg viewBox="0 0 24 24"><path d="M5 19 19 5M7 5h12v12"/></svg>'}</div><div class="wallet-transaction-main"><div class="wallet-transaction-title">${esc(walletOperationLabel(transaction.operation))}</div><div class="wallet-transaction-meta"><time>${esc(timestamp(transaction.created_at))}</time>${transaction.provider ? `<span>${esc(transaction.provider)}</span>` : ""}</div><div class="wallet-transaction-badges"><span class="tag ${statusClassName}">${esc(walletStatusLabel(status))}</span>${transaction.is_suspicious ? `<span class="tag warn">Требует внимания</span>` : ""}</div>${transaction.status_description ? `<div class="wallet-transaction-description">${esc(transaction.status_description)}</div>` : ""}</div><div class="wallet-transaction-value"><strong class="${amountClass}">${amount == null ? "—" : `${sign}${money(Math.abs(amount))}`}</strong><span>Комиссия: ${fee == null ? "—" : money(Math.abs(fee))}</span></div></article>`;
  }).join("");
  const countText = `Показано ${number(filtered.length)} · загружено ${number(loaded.length)}`;
  const partial = state.walletPartial || state.sellerTransactionsHasNext || state.sellerTransactionsStale ||
    state.sellerTransactionsError || (days && undated) || state.sellerTransactionsTotal > loaded.length;
  const controls = `<div class="wallet-filters" style="grid-template-columns:repeat(4,minmax(0,1fr))" role="group" aria-label="Период">
    ${periods.map(([value, label]) => `<button type="button" data-wallet-days="${value}" aria-pressed="${days === value}">${label}</button>`).join("")}
    </div><div class="muted wallet-note">По дате создания, время устройства. ${days ? "Сегодня входит в период." : ""}
    ${days && undated ? `Без даты пропущено операций: ${number(undated)}.` : ""}</div>`;
  const coverage = state.sellerTransactionsLoaded && partial
    ? `<div class="wallet-warning">История неполная. ${state.walletAutoLoading && !isLowData() ? "Загружаем следующие страницы автоматически…" : state.sellerTransactionsHasNext ? "Можно продолжить загрузку." : "Учтены только доступные записи."}</div>` : "";
  const loading = state.sellerTransactionsLoading && !state.sellerTransactionsLoaded;
  const errorHtml = state.sellerTransactionsError
    ? `<div class="error-panel wallet-error">${esc(state.sellerTransactionsError)}${rows.length ? " Ранее загруженные операции оставлены на экране." : ""}<button type="button" class="btn btn-quiet" id="seller-transactions-retry">Повторить</button></div>` : "";
  const warningHtml = state.sellerTransactionsStale
    ? `<div class="wallet-warning">${esc(state.sellerTransactionsWarning || "Playerok временно недоступен. Показана последняя сохранённая история.")}</div>` : "";
  const emptyHtml = loading ? `<div class="loading-inline"><div class="loader"></div><div class="muted">Загружаем историю операций…</div></div>`
    : `<div class="empty-state"><div class="empty-icon">↔</div><strong>${state.sellerTransactionsError ? "История пока недоступна" : "Нет загруженных операций"}</strong><div>${state.sellerTransactionsErrorCode === "playerok_wallet_history_forbidden" ? "Playerok запрещает чтение полного журнала операций для этого аккаунта. Доступный и замороженный баланс запрашиваются отдельно и не заменяют историю." : state.sellerTransactionsError ? "Проверьте подключение Playerok и повторите загрузку." : "Операции отобразятся здесь, когда Playerok вернёт историю."}</div></div>`;
  const summaryHtml = !confirmed.length ? "" : `<div class="kpi-grid wallet-summary-grid">
    ${metric("Поступило", hasValue("in") ? money(summary.inflow) : "—", "kpi-green")}
    ${metric("Списано", hasValue("out") ? money(summary.outflow) : "—", "kpi-violet")}
    ${metric("Комиссии", hasFees ? money(summary.fees) : "—", "kpi-cyan wallet-fees-kpi")}
  </div>`;
  const listHtml = !loaded.length ? emptyHtml : `
    <div class="wallet-list-toolbar"><span>${countText}</span>
      <div class="wallet-filters" role="group" aria-label="Фильтр операций">
        <button type="button" data-wallet-filter="all" aria-pressed="${state.sellerTransactionsFilter === "all"}">Все</button>
        <button type="button" data-wallet-filter="in" aria-pressed="${state.sellerTransactionsFilter === "in"}">Поступления</button>
        <button type="button" data-wallet-filter="out" aria-pressed="${state.sellerTransactionsFilter === "out"}">Списания</button>
      </div>
    </div>
    ${transactionRows || `<div class="empty-state wallet-filter-empty">Среди загруженных операций нет подходящих под фильтры.</div>`}`;
  // Preserve only the focused control, including during background pagination.
  const active = document.activeElement;
  const focus = active && box.contains(active) ? active.dataset : null;
  box.innerHTML = `${controls}${warningHtml}${errorHtml}${coverage}${summaryHtml}${listHtml}
    ${summary.invalid ? `<div class="muted wallet-note">Не распознаны сумма, направление или комиссия. Пропущено значений: ${number(summary.invalid)}. Такие значения не включены в итоги.</div>` : ""}
    ${state.sellerTransactionsHasNext ? `<div class="wallet-more-row"><button type="button" id="seller-transactions-more" class="btn" ${state.sellerTransactionsLoading || state.walletAutoLoading ? "disabled" : ""}>${state.sellerTransactionsLoading || state.walletAutoLoading ? "Загружаем…" : "Продолжить загрузку истории"}</button></div>` : ""}
    <div class="muted wallet-note">Итоги по подтверждённым операциям с учётом фильтров. Комиссии только по известным значениям. За один просмотр доступно до ${MAX_WALLET_PAGES} страниц. Данные только для просмотра. Платёжные реквизиты и конфиденциальные данные не отображаются.</div>`;
  box.querySelectorAll("[data-wallet-days]").forEach(button => button.addEventListener("click", () => {
    state.walletDays = Number(button.dataset.walletDays);
    renderWalletTransactions();
  }));
  box.querySelectorAll("[data-wallet-filter]").forEach((button) => button.addEventListener("click", () => {
    state.sellerTransactionsFilter = button.dataset.walletFilter || "all";
    renderWalletTransactions();
  }));
  if (focus?.walletDays || focus?.walletFilter) {
    const key = focus.walletDays ? "walletDays" : "walletFilter";
    const buttons = box.querySelectorAll("[data-wallet-days], [data-wallet-filter]");
    Array.from(buttons).find(button => button.dataset[key] === focus[key])?.focus({ preventScroll: true });
  }
  document.getElementById("seller-transactions-more")?.addEventListener("click", () => loadWalletHistory(true));
  document.getElementById("seller-transactions-retry")?.addEventListener("click", () => {
    const append = state.sellerTransactionsFailedAppend;
    loadWalletHistory(append);
  });
}

// Progressive, bounded wallet history: no click for every individual page.
// Keep the first page visible immediately, reuse loaded rows when changing
// period, and stop on permission/rate failures, repeated cursors or view exit.
export async function loadWalletHistory(append = false) {
  const box = document.getElementById("seller-transactions-content");
  if (!box || state.walletAutoLoading || state.sellerTransactionsLoading) return;
  const bootstrap = state.bootstrap;
  const mounted = () => box === document.getElementById("seller-transactions-content") &&
    box.isConnected !== false && state.bootstrap === bootstrap;
  state.walletAutoLoading = true;
  try {
    await loadSellerTransactions(append);
    for (let n=1; n<MAX_WALLET_PAGES && !isLowData() && mounted() && state.sellerTransactionsHasNext &&
         !state.sellerTransactionsError && !state.sellerTransactionsStale; n++) {
      await loadSellerTransactions(true);
    }
  } finally {
    if (mounted()) {
      state.walletAutoLoading = false;
      renderWalletTransactions();
    }
  }
}

export async function loadSellerTransactions(append) {
  const box = document.getElementById("seller-transactions-content");
  if (!box || state.sellerTransactionsLoading) return;
  if (append && (!state.sellerTransactionsHasNext || !state.sellerTransactionsCursor)) return;
  const current = beginRead(box);
  const cursor = append ? state.sellerTransactionsCursor : null;
  state.sellerTransactionsLoading = true;
  state.sellerTransactionsError = "";
  state.sellerTransactionsErrorCode = "";
  state.sellerTransactionsFailedAppend = append;
  renderWalletTransactions();
  try {
    const data = await api(`/api/seller/transactions${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ""}`);
    if (!current() || box !== document.getElementById("seller-transactions-content")) return;
    const incoming = Array.isArray(data.items) ? data.items : [];
    if (!append) {
      state.walletCursors = new Set();
      state.walletPartial = false;
      state.sellerTransactions = [];
    }
    const seen = new Set(state.sellerTransactions.map(row => String(row.id).trim()));
    const before = seen.size;
    for (const row of incoming) {
      const id = String(row?.id || "").trim();
      if (!id) { state.walletPartial = true; continue; }
      if (seen.has(id)) continue;
      seen.add(id);
      state.sellerTransactions.push(row);
    }
    const next = data.end_cursor;
    const more = data.has_next === true && !data.stale && seen.size > before &&
      typeof next === "string" && next.trim().length > 0 && next.length <= 512 &&
      !state.walletCursors.has(next) && state.walletCursors.size < MAX_WALLET_PAGES - 1;
    if (more) state.walletCursors.add(next);
    state.walletPartial ||= data.incomplete === true || (data.has_next && !more) || typeof data.has_next !== "boolean" || !Array.isArray(data.items);
    state.sellerTransactionsCursor = more ? next : null;
    state.sellerTransactionsHasNext = more;
    if (data.total != null && Number.isFinite(Number(data.total))) state.sellerTransactionsTotal = Number(data.total);
    else if (!append) state.sellerTransactionsTotal = null;
    state.sellerTransactionsStale = data.stale === true;
    state.sellerTransactionsWarning = data.warning || "";
    state.sellerTransactionsErrorCode = "";
    state.sellerTransactionsLoaded = true;
  } catch (error) {
    if (!current() || box !== document.getElementById("seller-transactions-content")) return;
    if (error.status === 429) {
      state.sellerTransactionsHasNext = false;
      state.sellerTransactionsFailedAppend = false;
      state.walletPartial = true;
    }
    if (error.status === 401 || error.status === 403) {
      state.sellerTransactionsLoaded = false;
      state.sellerTransactions = [];
      state.sellerTransactionsHasNext = false;
      state.sellerTransactionsFailedAppend = false;
      state.sellerTransactionsStale = false;
    }
    state.sellerTransactionsError = error.message || "Не удалось загрузить историю кошелька.";
    state.sellerTransactionsErrorCode = error.code || "";
  } finally {
    if (current() && box === document.getElementById("seller-transactions-content")) {
      state.sellerTransactionsLoading = false;
      renderWalletTransactions();
    }
  }
}

export async function loadDealDeadlines() {
  const box = document.getElementById("deadlines-content"); if (!box) return;
  const current = beginRead(box);
  try {
    const data = await api("/api/seller-tools/deadlines");
    if (!current()) return;
    const rows = (data.items || []).map((item) => `<div class="metric-row deadline-line" data-urgent="${item.urgency === "critical" || item.urgency === "high"}"><div><strong>${esc(item.item_name || "Заказ")}</strong><div class="muted">ID ${esc(item.deal_id)} · срок ${date(item.due_at)}</div><div class="muted">${item.seconds_remaining < 0 ? "Просрочен" : `Осталось ${number(Math.ceil(item.seconds_remaining / 3600))} ч`}</div></div><span class="tag ${item.urgency === "critical" ? "bad" : item.urgency === "high" ? "warn" : "good"}">${esc(({paid: "Оплачен", confirmed: "Подтверждён", shipped: "Отправлен", delivered: "Доставлен", pending: "Ожидает"})[item.stage] || item.stage)}</span></div>`).join("");
    box.innerHTML = `<div class="kpi-grid">${metric("Оплачено и не отправлено", number(data.active_paid))}${metric("Время подтверждено", number(data.verified), "kpi-cyan")}${metric("Срочные", number(data.urgent), "kpi-violet")}${metric("Просрочено", number(data.overdue), data.overdue > 0 ? "deadline-late" : "")}</div>${rows || `<div class="empty-state">Нет активных оплаченных заказов с подтверждённым временем оплаты.</div>`}${data.unverified_timestamp ? `<div class="muted">У ${number(data.unverified_timestamp)} старых заказов нет подтверждённого времени оплаты; срок для них не рассчитывается.</div>` : ""}<div class="muted">${esc(data.note)}</div>`;
  } catch (error) { if (!current()) return; box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

export async function loadSalesHeatmap(period) {
  const box = document.getElementById("heatmap-content"); if (!box) return;
  const current = beginRead(box);
  const selectedPeriod = String(period || "30");
  const periodLabel = selectedPeriod === "all" ? "всё время" : `${number(selectedPeriod)} дней`;
  try {
    const data = await api(`/api/seller-tools/heatmap?days=${encodeURIComponent(selectedPeriod)}`);
    if (!current()) return;
    if (data.available === false) { box.innerHTML = `<div class="empty-state">${esc(data.note || "Статистика недоступна.")}</div>`; return; }
    const hours = (Array.isArray(data.hours) ? data.hours : []).filter(row =>
      Number.isInteger(row.hour) && row.hour >= 0 && row.hour < 24 &&
      Number.isInteger(row.sales) && row.sales >= 0).map(row => ({
        label: String(row.hour).padStart(2, "0"), value: row.sales,
        detail: `${String(row.hour).padStart(2, "0")}:00 · ${number(row.sales)} подтверждённых продаж`,
      }));
    const bars = renderInteractiveBars(hours, true);
    const weekdays = (data.weekdays || []).map((row) => `<div class="metric-row"><span class="metric-name">${esc(row.day)}</span><strong>${number(row.sales)} продаж</strong></div>`).join("");
    box.innerHTML = `<div class="kpi-value">${number(data.sales_count)} подтверждённых продаж</div><div class="muted">Период ${periodLabel} · ${esc(data.timezone)} · локальное время продавца</div>${bars || `<div class="empty-state">Нет данных по часам.</div>`}<div class="section-title" style="margin-top:14px">По дням недели</div>${weekdays}<div class="muted">${esc(data.note)}</div>`;
    bindInteractiveBars(box, hours);
  } catch (error) { if (!current()) return; box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

// One pagination session per mounted review panel; at most 3 automatic
// extra pages per refresh, with visible manual continuation and no replay.
const reviewSessions = new WeakMap();
const validReviewRating = value => typeof value === "number" && Number.isFinite(value) && value >= 1 && value <= 5;
const reviewRatingFormat = new Intl.NumberFormat("ru-RU", {maximumFractionDigits: 2});

export function reviewPageProgress(session, page, cursor) {
  const unique = new Map(session.items.map(row => [row.id, row]));
  for (const row of Array.isArray(page.items) ? page.items : []) {
    if (row?.id && (row.status == null || row.status === "APPROVED")) unique.set(row.id,row);
  }
  session.items = Array.from(unique.values());
  const next = typeof page.end_cursor === "string" && page.end_cursor.trim() && page.end_cursor.length <= 512
    ? page.end_cursor : null;
  if (cursor) session.seen.add(cursor);
  // A saved first page may contain an obsolete upstream cursor. Only explicit
  // local-cache offsets are safe to continue from a stale response.
  const stale = Boolean(session.stale || page.stale);
  const safeCursor = next && (!stale || (/^local-cache:[0-9]{1,7}$/.test(next) && Number(next.slice(12)) <= 1_000_000));
  session.hasNext = page.has_next === true && Boolean(safeCursor && !session.seen.has(next));
  session.cursor = session.hasNext ? next : null;
  session.stalled = (page.has_next === true && !session.hasNext) || typeof page.has_next !== "boolean";
  session.total = Number.isInteger(page.total) && page.total >= 0 ? page.total : session.total;
  session.stale ||= Boolean(page.stale);
  if (page.warning) session.warning = page.warning;
  if (page.sync_status) session.syncStatus = page.sync_status;
  const ratings = session.items.map(row => row.rating).filter(validReviewRating);
  session.ratingCount = ratings.length;
  session.average = ratings.length ? Math.round(ratings.reduce((sum,value)=>sum+value,0)/ratings.length*100)/100 : null;
}

function paintSellerReviews(box, session, error = null) {
  const rows = session.items.map(review => `<article class="chat-message"><div class="metric-row"><strong>${validReviewRating(review.rating) ? reviewRatingFormat.format(review.rating) + " / 5 ★" : "Без оценки"}</strong><span class="muted">${esc(date(review.created_at))}</span></div><div>${esc(review.text || "Отзыв без текста")}</div><div class="muted">${esc(review.item_name || "Товар не указан")} · ${esc(review.buyer_username || "Покупатель")}</div></article>`).join("");
  const more = session.hasNext;
  box.innerHTML = `${session.stale ? `<div class="muted">${esc(session.warning || "Показаны сохранённые отзывы; обновление API временно недоступно.")}</div>` : ""}
    ${session.syncStatus?.synced_at ? `<div class="muted">Последняя локальная синхронизация: ${esc(timestamp(session.syncStatus.synced_at))}</div>` : ""}
    ${session.accessDenied ? "" : `<div class="kpi-grid">${metric("Загружено опубликованных", number(session.items.length))}${metric("Средняя оценка загруженных", session.average == null ? "—" : `${reviewRatingFormat.format(session.average)} / 5`)}</div><div class="muted">Оценок: ${number(session.ratingCount ?? 0)} из ${number(session.items.length)} загруженных отзывов.</div>`}
    ${session.total != null ? `<div class="muted">Playerok сообщает записей: ${number(session.total)}. Показываем только опубликованные отзывы.</div>` : ""}
    ${more || session.stalled ? `<div class="muted">История отзывов неполная. ${more ? "Можно продолжить загрузку." : "Учтены только доступные записи."}</div>` : ""}
    ${rows || `<div class="empty-state">${session.accessDenied ? "Отзывы недоступны." : error ? "Не удалось загрузить отзывы." : more || session.stalled ? "В загруженных записях нет опубликованных отзывов." : "Нет доступных опубликованных отзывов."}</div>`}
    ${error ? `<div class="error-panel">${esc(error.message)}${isTransientHttpError(error) ? " Повторите запрос позже." : ""}</div>` : ""}
    ${session.stalled ? '<div class="muted">Playerok не продвинул историю отзывов. Показаны доступные записи.</div>' : ""}
    ${more ? `<button id="seller-reviews-more" class="btn btn-quiet" ${session.loading ? "disabled" : ""}>${session.loading ? "Загружаем ещё…" : "Загрузить ещё"}</button>` : ""}
    ${error && !more && !session.accessDenied ? '<button id="seller-reviews-retry" class="btn btn-quiet">Повторить загрузку</button>' : ""}`;
  box.querySelector("#seller-reviews-more")?.addEventListener("click", () => loadSellerReviews(true));
  box.querySelector("#seller-reviews-retry")?.addEventListener("click", () => loadSellerReviews(false));
}

export async function loadSellerReviews(append = false) {
  const box = document.getElementById("seller-reviews-content");
  if (!box) return;
  let session = reviewSessions.get(box);
  if (append && (!session || session.loading || !session.hasNext)) return;
  session?.observer?.disconnect();
  if (!append) {
    session = {items:[], seen:new Set(), cursor:null, hasNext:false, total:null, average:null,
      stale:false, stalled:false, autoRemaining:3, loading:false};
    reviewSessions.set(box,session);
    state.sellerReviews = []; state.sellerReviewsCursor = null; state.sellerReviewsHasNext = false;
    box.innerHTML = '<div class="muted">Загружаем отзывы Playerok…</div>';
  }
  const current = beginRead(box);
  session.loading = true;
  if (append) paintSellerReviews(box,session);
  let failed = null;
  try {
    // Preload at most one extra page on initial open. Subsequent automatic
    // loads begin only near the continuation control, within the same budget.
    const maximum = append || isLowData() ? 1 : 2;
    for (let n=0; n<maximum; n++) {
      if (n > 0) { if (!session.hasNext || isLowData()) break; session.autoRemaining--; }
      const cursor = session.cursor;
      const data = await api(`/api/seller/reviews${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ""}`);
      if (!current() || reviewSessions.get(box) !== session) return;
      reviewPageProgress(session,data,cursor);
      state.sellerReviews = session.items;
      state.sellerReviewsCursor = session.cursor;
      state.sellerReviewsHasNext = session.hasNext;
      if (n === 0 && !append && session.hasNext) paintSellerReviews(box,session);
    }
  } catch (error) {
    if (!current() || reviewSessions.get(box) !== session) return;
    failed = error;
    if ([401, 403, 429].includes(error.status)) {
      session.hasNext = false;
      session.cursor = null;
      session.autoRemaining = 0;
      state.sellerReviewsCursor = null;
      state.sellerReviewsHasNext = false;
      if (error.status === 401 || error.status === 403) {
        // As in Wallet, a permission failure invalidates previously shown data.
        session.accessDenied = true;
        session.items = [];
        session.average = null;
        session.ratingCount = 0;
        session.total = null;
        session.stale = false;
        session.warning = null;
        session.syncStatus = null;
        session.stalled = false;
        state.sellerReviews = [];
      } else {
        session.stalled = true;
      }
    }
  } finally {
    session.loading = false;
  }
  if (!current() || reviewSessions.get(box) !== session) return;
  paintSellerReviews(box,session,failed);
  const more = box.querySelector("#seller-reviews-more");
  if (!isLowData() && !failed && more && session.autoRemaining > 0 && typeof IntersectionObserver !== "undefined") {
    session.observer = new IntersectionObserver(entries => {
      if (isLowData() || !box.isConnected || reviewSessions.get(box) !== session) { session.observer.disconnect(); return; }
      if (!entries.some(entry=>entry.isIntersecting) || session.loading) return;
      session.observer.disconnect();
      session.autoRemaining--;
      loadSellerReviews(true);
    },{rootMargin:"180px"});
    session.observer.observe(more);
  }
}

export async function calculatePremium() {
  const button = document.getElementById("premium-calculate"); const box = document.getElementById("premium-result");
  if (!button || !box) return;
  const intValue = (id) => Number(document.getElementById(id).value);
  const payload = { price: intValue("premium-price"), commission_percent: intValue("premium-fee"), cost_price: intValue("premium-cost"), withdrawal_fee_percent: Number(document.getElementById("premium-withdrawal").value), premium_enabled: document.getElementById("premium-enabled").value === "true", keep_in_sale_sales: intValue("premium-sales"), boost_count: intValue("premium-boosts") };
  button.disabled = true; box.textContent = "Рассчитываем…";
  try {
    const data = await api("/api/premium/estimate", { method: "POST", body: payload });
    if (!data.available) { box.innerHTML = `<div class="muted">${esc(data.message)}</div>`; return; }
    box.innerHTML = `<div class="kpi-grid">${metric("Стоимость Premium", money(data.premium_total))}${metric("Поднятия", money(data.boost_total), "kpi-cyan")}${metric("Всего расходов", money(data.estimated_cost), "kpi-violet")}${metric("Чистый вклад с продажи", money(data.net_per_sale), "kpi-green")}</div><div class="metric-row"><span class="metric-name">Продаж для покрытия продвижения</span><strong>${data.break_even_sales == null ? "Не окупается при текущих параметрах" : number(data.break_even_sales)}</strong></div><div class="muted">${esc(data.disclaimer)}</div>`;
  } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  finally { button.disabled = false; }
}

export async function checkComplianceText() {
  const button = document.getElementById("compliance-check"); const box = document.getElementById("compliance-result");
  const text = document.getElementById("compliance-text")?.value || ""; const kind = document.getElementById("compliance-kind")?.value || "listing";
  if (!text.trim()) { toast("Вставьте текст для проверки."); return; }
  button.disabled = true;
  try {
    const data = await api("/api/compliance/review", { method: "POST", body: { kind, text } });
    const rows = (data.findings || []).map((item) => `<div class="metric-row"><div><strong>${esc(item.title)}</strong><div class="muted">${esc(item.message)}</div></div><span class="tag ${item.blocking ? "bad" : "warn"}">${item.blocking ? "Блокирует" : "Проверьте"}</span></div>`).join("");
    box.innerHTML = `<div class="kpi-value">Оценка: ${number(data.score)} / 100</div><div class="tag ${data.blocking ? "bad" : "good"}">${data.blocking ? "Есть блокирующие признаки" : "Блокирующих признаков не обнаружено"}</div>${rows || `<div class="success-panel">Известных нарушающих шаблонов не найдено.</div>`}<div class="muted">${esc(data.disclaimer)}</div>`;
  } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  finally { button.disabled = false; }
}
