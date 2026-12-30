/** Экран «Кошелёк»: транзакции, отзывы, дедлайны и премиум-калькуляторы.
 *
 * Вынесено из монолитного app.js (P1-05); поведение не менялось.
 */
import { bindInteractiveBars, renderInteractiveBars } from "../chart.js?v=146";
import { api, beginRead, date, esc, isTransientHttpError, metric, money, number, pageHeader, state, timestamp, toast, view } from "../core.js?v=144";

export function renderWallet() {
  const available = state.bootstrap?.dashboard?.wallet_history_available === true;
  if (!available) {
    view.innerHTML = `${pageHeader("Финансы", "Кошелёк", "История пополнений, продаж, списаний и комиссий Playerok.")}<div class="empty-state"><div class="empty-icon">₽</div><strong>Раздел недоступен</strong><div>История кошелька доступна владельцу магазина и оператору при включённой функции статистики продаж.</div></div>`;
    return;
  }
  view.innerHTML = `${pageHeader("Финансы магазина", "Кошелёк", "Все движения средств в одном месте: поступления, списания, комиссии и статус каждой операции.")}
    <section class="wallet-intro panel"><div class="wallet-intro-icon" aria-hidden="true">₽</div><div><strong>История операций Playerok</strong><p>Это режим просмотра. Панель не отправляет платежи, не выводит деньги и не меняет баланс.</p></div></section>
    <section class="panel wallet-panel"><div class="section-head wallet-heading"><div><div class="section-title">Движение средств</div><div class="section-note">История загружается напрямую из подключённого аккаунта</div></div><button id="seller-transactions-refresh" class="btn btn-quiet">Обновить</button></div><div id="seller-transactions-content" aria-live="polite"><div class="loading-inline"><div class="skeleton-stack" aria-hidden="true"><div class="skeleton skeleton-line"></div><div class="skeleton skeleton-line"></div><div class="skeleton skeleton-line short"></div></div><div class="muted">Подключаемся к истории кошелька Playerok…</div></div></div></section>`;
  state.sellerTransactionsLoading = false;
  state.sellerTransactions = [];
  state.sellerTransactionsCursor = null;
  state.sellerTransactionsHasNext = false;
  state.sellerTransactionsLoaded = false;
  state.sellerTransactionsStale = false;
  state.sellerTransactionsFilter = "all";
  const refresh = document.getElementById("seller-transactions-refresh");
  refresh.addEventListener("click", () => loadSellerTransactions(false));
  loadSellerTransactions(false);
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
    if (amount == null) summary.invalid += 1;
    else if (direction === "in") summary.inflow += Math.abs(amount);
    else if (direction === "out") summary.outflow += Math.abs(amount);
    if (transaction.fee != null && String(transaction.fee).trim() !== "" && fee == null) summary.invalid += 1;
    else if (fee != null) summary.fees += Math.abs(fee);
  });
  return summary;
}

export function renderWalletTransactions() {
  const box = document.getElementById("seller-transactions-content");
  if (!box) return;
  const rows = state.sellerTransactions || [];
  const summary = walletSummary(rows);
  summary.invalid = state.sellerTransactionsInvalidCount;
  const filtered = rows.filter((transaction) => state.sellerTransactionsFilter === "all" ||
    walletDirection(transaction) === state.sellerTransactionsFilter);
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
    return `<article class="wallet-transaction"><div class="wallet-transaction-mark ${amountClass}" aria-hidden="true">${direction === "in" ? "↙" : direction === "out" ? "↗" : "•"}</div><div class="wallet-transaction-main"><div class="wallet-transaction-title">${esc(walletOperationLabel(transaction.operation))}</div><div class="wallet-transaction-meta"><time>${esc(timestamp(transaction.created_at))}</time>${transaction.provider ? `<span>${esc(transaction.provider)}</span>` : ""}</div><div class="wallet-transaction-badges"><span class="tag ${statusClassName}">${esc(walletStatusLabel(status))}</span>${transaction.is_suspicious ? `<span class="tag warn">Требует внимания</span>` : ""}</div>${transaction.status_description ? `<div class="wallet-transaction-description">${esc(transaction.status_description)}</div>` : ""}</div><div class="wallet-transaction-value"><strong class="${amountClass}">${amount == null ? "—" : `${sign}${money(Math.abs(amount))}`}</strong><span>Комиссия: ${fee == null ? "—" : money(Math.abs(fee))}</span></div></article>`;
  }).join("");
  const countText = state.sellerTransactionsTotal == null
    ? `Загружено операций: ${number(rows.length)}`
    : `Показано ${number(rows.length)} из ${number(state.sellerTransactionsTotal)} операций`;
  const loading = state.sellerTransactionsLoading && !state.sellerTransactionsLoaded;
  const errorHtml = state.sellerTransactionsError
    ? `<div class="error-panel wallet-error">${esc(state.sellerTransactionsError)}${rows.length ? " Ранее загруженные операции оставлены на экране." : ""}<button type="button" class="btn btn-quiet" id="seller-transactions-retry">Повторить</button></div>` : "";
  const warningHtml = state.sellerTransactionsStale
    ? `<div class="wallet-warning">${esc(state.sellerTransactionsWarning || "Playerok временно недоступен. Показана последняя сохранённая история.")}</div>` : "";
  const emptyHtml = loading ? `<div class="loading-inline"><div class="loader"></div><div class="muted">Загружаем историю операций…</div></div>`
    : `<div class="empty-state"><div class="empty-icon">↔</div><strong>${state.sellerTransactionsError ? "История пока недоступна" : "Операций пока нет"}</strong><div>${state.sellerTransactionsErrorCode === "playerok_wallet_history_forbidden" ? "Playerok запрещает чтение полного журнала операций для этого аккаунта. Доступный и замороженный баланс запрашиваются отдельно и не заменяют историю." : state.sellerTransactionsError ? "Проверьте подключение Playerok и повторите загрузку." : "Когда в кошельке появятся пополнения, продажи или списания, они отобразятся здесь."}</div></div>`;
  box.innerHTML = `${warningHtml}${errorHtml}${rows.length ? `<div class="kpi-grid wallet-summary-grid">${metric("Поступило · загружено", money(summary.inflow), "kpi-green")}${metric("Списано · загружено", money(summary.outflow), "kpi-violet")}${metric("Комиссии · загружено", money(summary.fees), "kpi-cyan")}</div><div class="wallet-list-toolbar"><span>${countText}</span><div class="wallet-filters" role="group" aria-label="Фильтр операций"><button type="button" data-wallet-filter="all" aria-pressed="${state.sellerTransactionsFilter === "all"}">Все</button><button type="button" data-wallet-filter="in" aria-pressed="${state.sellerTransactionsFilter === "in"}">Поступления</button><button type="button" data-wallet-filter="out" aria-pressed="${state.sellerTransactionsFilter === "out"}">Списания</button></div></div>${transactionRows || `<div class="empty-state wallet-filter-empty">В этой категории пока нет загруженных операций.</div>`}` : emptyHtml}${summary.invalid ? `<div class="muted wallet-note">Не удалось распознать сумму или комиссию в ${number(summary.invalid)} полях. Такие значения не включены в итоги.</div>` : ""}${state.sellerTransactionsHasNext ? `<div class="wallet-more-row"><button type="button" id="seller-transactions-more" class="btn" ${state.sellerTransactionsLoading ? "disabled" : ""}>${state.sellerTransactionsLoading ? "Загружаем…" : "Показать ещё операции"}</button></div>` : ""}<div class="muted wallet-note">В итогах только подтверждённые операции из загруженных страниц. Данные только для просмотра. Платёжные реквизиты и конфиденциальные данные не отображаются.</div>`;
  box.querySelectorAll("[data-wallet-filter]").forEach((button) => button.addEventListener("click", () => {
    state.sellerTransactionsFilter = button.dataset.walletFilter || "all";
    renderWalletTransactions();
  }));
  document.getElementById("seller-transactions-more")?.addEventListener("click", () => loadSellerTransactions(true));
  document.getElementById("seller-transactions-retry")?.addEventListener("click", () => {
    const append = state.sellerTransactionsFailedAppend;
    loadSellerTransactions(append);
  });
}

export async function loadSellerTransactions(append) {
  const box = document.getElementById("seller-transactions-content");
  if (!box || state.sellerTransactionsLoading) return;
  if (append && (!state.sellerTransactionsHasNext || !state.sellerTransactionsCursor)) return;
  const cursor = append ? state.sellerTransactionsCursor : null;
  state.sellerTransactionsLoading = true;
  state.sellerTransactionsError = "";
  state.sellerTransactionsErrorCode = "";
  state.sellerTransactionsFailedAppend = append;
  renderWalletTransactions();
  try {
    const data = await api(`/api/seller/transactions${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ""}`);
    if (box !== document.getElementById("seller-transactions-content")) return;
    const incoming = Array.isArray(data.items) ? data.items : [];
    const combined = append ? state.sellerTransactions.concat(incoming) : incoming;
    const seen = new Set();
    state.sellerTransactions = combined.filter((transaction, index) => {
      const id = String(transaction.id || "").trim();
      if (!id) return true;
      if (seen.has(id)) return false;
      seen.add(id);
      return true;
    });
    state.sellerTransactionsCursor = data.end_cursor || null;
    state.sellerTransactionsHasNext = Boolean(data.has_next && data.end_cursor && data.end_cursor !== cursor);
    state.sellerTransactionsTotal = data.total != null && Number.isFinite(Number(data.total)) ? Number(data.total) : null;
    const pageInvalid = Number.isFinite(Number(data.invalid_amount_count)) ? Math.max(0, Number(data.invalid_amount_count)) : 0;
    state.sellerTransactionsInvalidCount = append ? state.sellerTransactionsInvalidCount + pageInvalid : pageInvalid;
    state.sellerTransactionsStale = data.stale === true;
    state.sellerTransactionsWarning = data.warning || "";
    state.sellerTransactionsErrorCode = "";
    state.sellerTransactionsLoaded = true;
  } catch (error) {
    if (box !== document.getElementById("seller-transactions-content")) return;
    if (error.status === 401 || error.status === 403) {
      state.sellerTransactions = [];
      state.sellerTransactionsHasNext = false;
      state.sellerTransactionsFailedAppend = false;
      state.sellerTransactionsStale = false;
    }
    state.sellerTransactionsError = error.message || "Не удалось загрузить историю кошелька.";
    state.sellerTransactionsErrorCode = error.code || "";
  } finally {
    if (box === document.getElementById("seller-transactions-content")) {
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
    const rows = (data.items || []).map((item) => `<div class="metric-row"><div><strong>${esc(item.item_name || "Заказ")}</strong><div class="muted">ID ${esc(item.deal_id)} · срок ${date(item.due_at)}</div><div class="muted">${item.seconds_remaining < 0 ? "Просрочен" : `Осталось ${number(Math.ceil(item.seconds_remaining / 3600))} ч`}</div></div><span class="tag ${item.urgency === "critical" ? "bad" : item.urgency === "high" ? "warn" : "good"}">${esc(({paid: "Оплачен", confirmed: "Подтверждён", shipped: "Отправлен", delivered: "Доставлен", pending: "Ожидает"})[item.stage] || item.stage)}</span></div>`).join("");
    box.innerHTML = `<div class="kpi-grid">${metric("Оплачено и не отправлено", number(data.active_paid))}${metric("Время подтверждено", number(data.verified), "kpi-cyan")}${metric("Срочные", number(data.urgent), "kpi-violet")}${metric("Просрочено", number(data.overdue), "kpi-green")}</div>${rows || `<div class="empty-state">Нет активных оплаченных заказов с подтверждённым временем оплаты.</div>`}${data.unverified_timestamp ? `<div class="muted">У ${number(data.unverified_timestamp)} старых заказов нет подтверждённого времени оплаты; срок для них не рассчитывается.</div>` : ""}<div class="muted">${esc(data.note)}</div>`;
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

export async function loadSellerReviews(append) {
  const box = document.getElementById("seller-reviews-content"); if (!box) return;
  const current = beginRead(box);
  if (!append) { state.sellerReviews = []; state.sellerReviewsCursor = null; }
  box.innerHTML = `<div class="muted">Загружаем отзывы Playerok…</div>`;
  try {
    const cursor = append ? state.sellerReviewsCursor : null;
    const data = await api(`/api/seller/reviews${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ""}`);
    if (!current()) return;
    if (box !== document.getElementById("seller-reviews-content")) return;
    const unique = new Map((append ? state.sellerReviews : []).map(row => [row.id, row]));
    for (const row of data.items || []) if (row.id) unique.set(row.id, row);
    state.sellerReviews = Array.from(unique.values());
    state.sellerReviewsCursor = data.end_cursor; state.sellerReviewsHasNext = Boolean(data.has_next && data.end_cursor && data.end_cursor !== cursor);
    const rows = state.sellerReviews.map((review) => `<article class="chat-message"><div class="metric-row"><strong>${review.rating == null ? "Без оценки" : esc(String(review.rating)) + " / 5 ★"}</strong><span class="muted">${esc(date(review.created_at))}</span></div><div>${esc(review.text || "Отзыв без текста")}</div><div class="muted">${esc(review.item_name || "Товар не указан")} · ${esc(review.buyer_username || "Покупатель")}</div></article>`).join("");
    box.innerHTML = `${data.stale ? `<div class="muted">${esc(data.warning || "Показаны сохранённые отзывы; обновление API временно недоступно.")}</div>` : ""}${data.sync_status?.synced_at ? `<div class="muted">Последняя локальная синхронизация: ${esc(timestamp(data.sync_status.synced_at))}</div>` : ""}<div class="kpi-grid">${metric("Загружено опубликованных", number(state.sellerReviews.length))}${metric("Средняя оценка страницы", data.average_rating_page == null ? "—" : `${data.average_rating_page} / 5`)}</div>${data.invalid_rating_count ? `<div class="muted">В ${number(data.invalid_rating_count)} отзывах рейтинг не распознан; они не включены в среднюю оценку.</div>` : ""}${rows || `<div class="empty-state">Отзывы пока не вернулись из Playerok.</div>`}${state.sellerReviewsHasNext ? `<button id="seller-reviews-more" class="btn btn-quiet">Загрузить ещё</button>` : ""}`;
    document.getElementById("seller-reviews-more")?.addEventListener("click", () => loadSellerReviews(true));
   } catch (error) {
    if (!current()) return;
    box.innerHTML = `<div class="error-panel">${esc(error.message)}${isTransientHttpError(error) ? " Повторите запрос позже." : ""}</div><button id="seller-reviews-retry" class="btn btn-quiet">Повторить загрузку отзывов</button>`;
    document.getElementById("seller-reviews-retry")?.addEventListener("click", () => loadSellerReviews(false));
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
