/** Экран «CRM»: покупатели, чаты и сообщения.
 *
 * Вынесено из монолитного app.js (P1-05); поведение не менялось.
 */
import { api, beginRead, apiUpload, makeRequestId, date, esc, isTransientHttpError, money, number, pageHeader, pollJob, showError, state, toast, view } from "../core.js?v=266";
import { bindMultiStoreInbox, multiStoreInboxCard } from "../multi-store-inbox.js?v=266";

export function renderCrm() {
  const features = new Set(state.bootstrap.dashboard.features || []);
  const canBuyers = features.has("new_sales");
  const canChats = features.has("new_messages");
  const canAutoReply = features.has("autoreply");
  const availableTabs = {chats: canChats, buyers: canBuyers, autoreply: canAutoReply};
  if (!availableTabs[state.crmTab]) {
    state.crmTab = canChats ? "chats" : canBuyers ? "buyers" : canAutoReply ? "autoreply" : "chats";
  }
  view.innerHTML = `
    ${pageHeader("Покупатели", "Клиенты и чаты", "Покупатели, диалоги и автоответы.")}
    <div class="crm-tabs" role="group" aria-label="Работа с покупателями"><button id="crm-chats-tab" class="btn crm-tab ${state.crmTab === "chats" ? "" : "btn-quiet"}" aria-pressed="${state.crmTab === "chats"}" ${!canChats ? "disabled" : ""}>Чаты</button><button id="crm-buyers-tab" class="btn crm-tab ${state.crmTab === "buyers" ? "" : "btn-quiet"}" aria-pressed="${state.crmTab === "buyers"}" ${!canBuyers ? "disabled" : ""}>Покупатели</button><button id="crm-autoreply-tab" class="btn crm-tab ${state.crmTab === "autoreply" ? "" : "btn-quiet"}" aria-pressed="${state.crmTab === "autoreply"}" ${!canAutoReply ? "disabled" : ""}>Автоответы</button></div>
    <div id="crm-content"><section class="panel loading-card"><div class="skeleton-stack" aria-hidden="true"><div class="skeleton skeleton-line"></div><div class="skeleton skeleton-line"></div><div class="skeleton skeleton-line short"></div></div><div class="loading-title">Загружаем клиентов</div></section></div>
    ${state.crmTab === "chats" && canChats ? multiStoreInboxCard(state.bootstrap.dashboard) : ""}
`;
  for (const tab of Object.keys(availableTabs)) {
    const id = `crm-${tab}-tab`;
    document.getElementById(id).addEventListener("click", () => {
      state.crmTab = tab;
      renderCrm();
      document.getElementById(id)?.focus?.({ preventScroll: true });
    });
  }
  if (state.crmTab === "chats" && canChats) bindMultiStoreInbox(state.bootstrap.dashboard);
  if (state.crmTab === "buyers" && canBuyers) loadBuyerCRM();
  else if (state.crmTab === "chats" && canChats) loadChatInbox();
  else if (state.crmTab === "autoreply" && canAutoReply) loadAutoReplies();
  else document.getElementById("crm-content").innerHTML = `<div class="empty-state">Раздел недоступен в текущей подписке.</div>`;
}

const SEGMENT_LABELS = {regular: "Обычный", vip: "VIP", watch: "Внимание", blocked: "Чёрный список"};
const SEGMENT_BADGES = {regular: "", vip: "good", watch: "warn", blocked: "bad"};

function buyerSearchMatches(buyer, query) {
  if (!query) return true;
  if (!buyer) return false;
  const username = typeof buyer.buyer_username === "string" ? buyer.buyer_username.trim().replace(/^@/, "") : "";
  // Search known fields, never the card's shared form options, action labels
  // or an expanded private conversation rendered inside the same element.
  const fields = [buyer.buyer_display_name, username, username ? "@" + username : "",
    buyer.buyer_id, buyer.note, SEGMENT_LABELS[buyer.segment],
    buyer.repeat_buyer === true ? "Повторный покупатель" : "",
    ...(Array.isArray(buyer.tags) ? buyer.tags : [])];
  return fields.some(value => typeof value === "string" && value.toLocaleLowerCase("ru-RU").includes(query));
}

export function applyBuyerProfileUpdate(buyers, buyerId, updated, card) {
  const index = buyers.findIndex((row) => row.buyer_id === buyerId);
  if (index < 0) return false;
  if (updated && updated.buyer_id) buyers[index] = { ...buyers[index], ...updated };
  const buyer = buyers[index];
  if (card) {
    const select = card.querySelector("[data-buyer-segment]");
    if (select) select.value = buyer.segment;
    const tags = card.querySelector("[data-buyer-tags]");
    if (tags) tags.value = (buyer.tags || []).join(", ");
    const note = card.querySelector("[data-buyer-note]");
    if (note) note.value = buyer.note || "";
    const badge = card.querySelector(".crm-head .tag");
    if (badge) {
      badge.textContent = SEGMENT_LABELS[buyer.segment] || buyer.segment;
      badge.className = `tag ${SEGMENT_BADGES[buyer.segment] || ""}`.trim();
      badge.hidden = buyer.segment === "regular";
    }
  }
  return true;
}

const cohortWindows = [7, 30, 60, 90];
const cohortCount = value => Number.isSafeInteger(value) && value >= 0 ? String(value) : "";
const cohortDecimal = value => Number.isFinite(value) && value >= 0 ? String(value) : "";
const cohortMoney = value => typeof value === "string" && /^[0-9]{1,315}\.[0-9]{2}$/.test(value) ? value : "";

export function buyerCohortCsv(data) {
  if (data?.status !== "observed" || !data.summary) return null;
  const headings = ["coverage","cohort_utc","observed_buyers","repeat_buyers","median_repeat_days",
    ...cohortWindows.flatMap(days => [`mature_${days}d`,`repeat_${days}d`,`repeat_pct_${days}d`]),
    "sample_sales","known_credit_rows","unknown_credit_rows","known_credit_rub",
    "complete_credit_buyers","median_complete_buyer_credit_rub","older_cohorts_omitted"];
  const rows = [];
  const build = (name, entry, total) => {
    const money = data.monetary || {};
    return ["partial",name,cohortCount(entry.buyers),cohortCount(entry.observed_repeat_buyers),cohortDecimal(entry.median_repeat_days),
      ...cohortWindows.flatMap(days => {
        const value = Array.isArray(entry.windows) ? entry.windows.find(w => w.days === days) : null;
        return [cohortCount(value?.mature_buyers),cohortCount(value?.repeat_buyers),cohortDecimal(value?.repeat_percent)];
      }),
      ...(total ? [cohortCount(data.sample_sales),cohortCount(money.known_credit_rows),cohortCount(money.unknown_credit_rows),
        money.currency === "RUB" ? cohortMoney(money.known_credit_total) : "",
        cohortCount(money.complete_credit_buyers),
        money.currency === "RUB" ? cohortMoney(money.median_complete_buyer_credit) : "",
        cohortCount(data.older_cohorts_omitted)] : Array(7).fill(""))].join(";");
  };
  rows.push(build("total", data.summary, true));
  for (const entry of Array.isArray(data.cohorts) ? data.cohorts.slice(0,12) : []) {
    if (typeof entry?.month === "string" && /^[0-9]{4}-(0[1-9]|1[0-2])$/.test(entry.month))
      rows.push(build(entry.month, entry, false));
  }
  // Every nonliteral field is a validated month or nonnegative number.
  return "\ufeff" + [headings.join(";"), ...rows].join("\r\n") + "\r\n";
}

function downloadBuyerCohorts(data) {
  const csv = buyerCohortCsv(data);
  if (csv === null) return;
  let url;
  try {
    url = URL.createObjectURL(new Blob([csv], {type:"text/csv;charset=utf-8"}));
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = "buyer-cohorts-observed.csv";
    document.body.appendChild(anchor);
    try { anchor.click(); } finally { anchor.remove(); }
  } catch (_) { toast("В этом клиенте не удалось сохранить CSV."); }
  finally { if (url) URL.revokeObjectURL(url); }
}

export function buyerCohortCard(data) {
  if (data?.status === "history_too_large") return '<p class="muted">История превышает предел расчёта; неполную выборку не выдаём за результат.</p>';
  if (data?.status !== "observed" || !data.summary) return '<p class="muted">Расчёт недоступен.</p>';
  const count = value => Number.isSafeInteger(value) && value >= 0 ? esc(number(value)) : "—";
  const decimal = value => esc(new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 1 }).format(value));
  const metric = row => Number.isFinite(row?.repeat_percent) && row.repeat_percent >= 0 && row.repeat_percent <= 100
    ? `${decimal(row.repeat_percent)}%` : "—";
  const row = (label, entry) => `<tr><td>${esc(label)}</td><td>${count(entry.buyers)}</td>${[7,30,60,90].map(days => {
      const value = entry.windows?.find(w => w.days === days);
      return `<td>${metric(value)}<br><small class="muted">n=${count(value?.mature_buyers)}</small></td>`;
    }).join("")}</tr>`;
  const median = Number.isFinite(data.summary.median_repeat_days) && data.summary.median_repeat_days >= 0
    ? `${decimal(data.summary.median_repeat_days)} дн.` : "—";
  return `<p class="muted">Только наблюдаемые подтверждённые сделки с доказанной датой оплаты. Первая дата в выборке не означает первую покупку за всё время. История может быть неполной; проценты относятся только к выборке.</p>
    <p>Сделок: ${count(data.confirmed_count)} · Без покупателя: ${count(data.missing_buyer_count)} · Без подтверждённой даты оплаты: ${count(data.missing_paid_count)} · Покупателей исключено из-за недатированных сделок: ${count(data.excluded_undated_buyers)}</p>
    <p>В выборке ${count(data.sample_sales)} покупок, ${count(data.sample_buyers)} покупателей; повторных — ${count(data.summary.observed_repeat_buyers)}. Медиана до второй покупки: ${median}.</p>
    ${data.cadence ? `<p>Медиана с последней наблюдаемой покупки: ${Number.isFinite(data.cadence.median_recency_days) ? decimal(data.cadence.median_recency_days) + " дн." : "—"} · Покупок на покупателя (медиана): ${Number.isFinite(data.cadence.median_observed_purchases) ? decimal(data.cadence.median_observed_purchases) : "—"}.</p>
      <p class="muted">${Number.isSafeInteger(data.cadence.review_after_days) ? `Среди ${count(data.cadence.repeat_buyer_sample)} наблюдаемых повторных покупателей у ${count(data.cadence.repeat_buyers_without_observed_purchase)} нет следующей наблюдаемой покупки ≥ ${count(data.cadence.review_after_days)} дн. Порог — 2× типичный интервал повторных покупок, минимум 7 дней. Это ориентир для ручной оценки, не факт оттока.` : "Для оценки паузы повторных покупок пока недостаточно данных."}</p>` : ""}
    ${data.monetary?.currency === "RUB" ? `<p>Известные поступления продавцу: ${cohortMoney(data.monetary.known_credit_total) ? esc(data.monetary.known_credit_total) + " ₽" : "—"} · С известным поступлением: ${count(data.monetary.known_credit_rows)} · Неизвестно: ${count(data.monetary.unknown_credit_rows)}.</p>
    <p class="muted">Медиана поступлений по покупателю: ${cohortMoney(data.monetary.median_complete_buyer_credit) ? esc(data.monetary.median_complete_buyer_credit) + " ₽" : "—"}; покупателей со всеми известными суммами: ${count(data.monetary.complete_credit_buyers)}. Только сумма после комиссии в валюте учёта, не расходы покупателя, прибыль или остаток кошелька.</p>` : ""}
    <p class="muted">n — число покупателей, у которых уже прошло соответствующее число дней с первой наблюдаемой оплаты. Для n &lt; ${count(data.min_sample)} процент скрыт.</p>
    <div class="table-wrap"><table><thead><tr><th>Когорта (UTC)</th><th>Покупатели</th><th>7д</th><th>30д</th><th>60д</th><th>90д</th></tr></thead><tbody>${row("Всего", data.summary)}${(Array.isArray(data.cohorts) ? data.cohorts : []).map(entry => row(entry.month, entry)).join("")}</tbody></table></div>
    ${data.older_cohorts_omitted ? `<p class="muted">Более ранние когорты: ${count(data.older_cohorts_omitted)}. В строке «Всего» они учтены.</p>` : ""}<button type="button" id="buyer-cohorts-export" class="btn btn-quiet">Скачать CSV (без данных покупателей)</button>`;
}

async function loadBuyerCohorts(connectionId, node, button) {
  if (!Number.isSafeInteger(connectionId) || connectionId <= 0 || !node) return;
  const current = beginRead(node);
  if (button) button.disabled = true;
  node.textContent = "Считаем по локальной истории…";
  try {
    const data = await api(`/api/buyers/cohorts?connection_id=${connectionId}`);
    if (!current() || state.buyerConnection !== connectionId || data.connection_id !== connectionId) return;
    node.innerHTML = buyerCohortCard(data);
    node.querySelector("#buyer-cohorts-export")?.addEventListener("click", () => {
      if (current() && state.buyerConnection === connectionId) downloadBuyerCohorts(data);
    });
  } catch (_error) {
    if (current() && state.buyerConnection === connectionId) node.textContent = "Не удалось получить расчёт. Проверьте выбранный магазин.";
  } finally {
    if (current() && button) button.disabled = false;
  }
}

export async function loadBuyerCRM(append = false) {
  const box = document.getElementById("crm-content");
  if (!box) return;
  const current = beginRead(box);
  if (append) {
    const warning = document.getElementById("buyer-load-warning");
    if (warning) warning.textContent = "";
  }
  try {
    const offset = append ? state.buyers.length : 0;
    const data = await api(`/api/buyers?limit=50&offset=${offset}&sort=${encodeURIComponent(state.buyerSort)}`);
    if (!current()) return;
    if (box.isConnected === false) return;
    if (append && state.buyerConnection !== data.connection_id) return loadBuyerCRM(false);
    state.buyerConnection = data.connection_id;
    const incoming = Array.isArray(data.items) ? data.items : [];
    state.buyers = append ? state.buyers.concat(incoming) : incoming;
    state.buyerHasMore = Boolean(data.has_more && incoming.length);
    state.buyersTotal = Number(data.total) || state.buyers.length;
    const cards = state.buyers.map((buyer) => {
      const buyerTitle = buyer.buyer_display_name || (buyer.buyer_username ? `@${buyer.buyer_username}` : "Покупатель Playerok");
      const buyerHandle = buyer.buyer_username && buyer.buyer_display_name ? `@${buyer.buyer_username}` : "";
      return `
      <article class="crm-card" data-buyer-card="${esc(buyer.buyer_id)}" data-sales="${Number(buyer.purchase_count ?? buyer.sales_count) || 0}" data-spent="${Number(buyer.spent_total) || 0}" data-last="${esc(buyer.last_seen_at || "")}">
        <div class="crm-head studio-person-head"><span class="studio-contact-avatar" aria-hidden="true">${esc(String(buyerTitle).replace(/^@/, "").slice(0, 2).toLocaleUpperCase("ru-RU"))}</span><div><div class="crm-id">${esc(buyerTitle)}</div><div class="muted">${esc(buyerHandle || (buyer.buyer_username ? "@" + buyer.buyer_username : "Покупатель Playerok"))}</div></div><span ${buyer.segment === "regular" ? "hidden" : ""} class="tag ${buyer.segment === "vip" ? "good" : buyer.segment === "blocked" ? "bad" : buyer.segment === "watch" ? "warn" : ""}">${esc(({regular:"Обычный",vip:"VIP",watch:"Внимание",blocked:"Чёрный список"})[buyer.segment] || buyer.segment)}</span></div>
        <div class="crm-stats studio-crm-head-metrics"><div class="crm-stat"><strong>${number(buyer.purchase_count ?? buyer.sales_count)}</strong><span>Покупок</span></div><div class="crm-stat"><strong>${money(buyer.spent_total)}</strong><span>Сумма покупок</span></div></div>
        ${buyer.repeat_buyer ? `<span class="tag good">Повторный покупатель</span>` : ""}<details class="studio-card-details"><summary>Детали покупателя · заметки и группы</summary><p class="muted">Необязательно: отметьте постоянных покупателей или добавьте личное напоминание. Группы и теги видны только вам.</p><div class="muted">Первая покупка: ${date(buyer.first_seen_at)} · Последняя активность: ${date(buyer.last_seen_at)}</div><div class="crm-stats"><div class="crm-stat"><strong>${money(buyer.average_order_value)}</strong><span>Средний чек</span></div><div class="crm-stat"><strong>${number(buyer.refunds_count)}</strong><span>Возвратов</span></div></div><div class="muted">Playerok ID: ${esc(buyer.buyer_id)}</div>
        <div class="muted">Рекомендованный сегмент: <strong>${esc(({regular:"Обычный",vip:"VIP",watch:"Внимание"})[buyer.suggested_segment] || buyer.suggested_segment)}</strong> · ${esc(buyer.segment_reason || "")}</div>
        ${buyer.suggested_segment && buyer.suggested_segment !== buyer.segment ? `<button class="btn btn-quiet" data-buyer-apply-suggestion="${esc(buyer.buyer_id)}" data-segment="${esc(buyer.suggested_segment)}">Применить рекомендацию</button>` : ""}
        <div class="bulk-form"><select class="field select-field" data-buyer-segment><option value="regular" ${buyer.segment === "regular" ? "selected" : ""}>Обычный</option><option value="vip" ${buyer.segment === "vip" ? "selected" : ""}>VIP</option><option value="watch" ${buyer.segment === "watch" ? "selected" : ""}>Внимание</option><option value="blocked" ${buyer.segment === "blocked" ? "selected" : ""}>Чёрный список (метка)</option></select><input class="field" data-buyer-tags value="${esc((buyer.tags || []).join(", "))}" placeholder="Метки (необязательно, через запятую)" maxlength="320"></div>
        <textarea class="field" data-buyer-note rows="2" maxlength="500" placeholder="Заметка о покупателе">${esc(buyer.note || "")}</textarea>
        <div class="action-row"><button class="btn" data-buyer-save="${esc(buyer.buyer_id)}">Сохранить карточку</button></div></details>
        ${state.bootstrap.dashboard.features.includes("new_messages") ? `<div class="action-row"><button class="btn btn-quiet" data-open-buyer-chat="${esc(buyer.buyer_id)}">История и ответ</button></div>` : ""}
        <div data-conversation></div>
        ${state.bootstrap.dashboard.features.includes("autoreply") ? `<div class="action-row"><button class="btn btn-quiet" data-open-buyer-paid-reply>Автоответ после оплаты</button></div><div data-buyer-paid-reply></div>` : ""}
      </article>`;
    }).join("");
    box.innerHTML = `<section class="panel"><div class="section-title">База покупателей</div><details class="studio-card-details"><summary>Как считаются данные и сегменты</summary><p class="muted">Список собирается из покупателей в сделках текущего аккаунта. VIP, «Обычный» и «Внимание» — ваши группы для сортировки, теги и заметка видны только вам, а «Чёрный список» — личная метка, которая не блокирует покупателя на Playerok. Загружено ${number(state.buyers.length)} из ${number(state.buyersTotal)}; кнопка «Показать ещё 50» добавит следующую страницу. Рекомендация — подсказка по локальной истории.</p><div class="muted">Уникальных покупателей: ${number(state.buyers.length)} из ${number(state.buyersTotal)} · Сделок в истории: ${number(data.coverage?.deals_total)} · С найденным покупателем: ${number(data.coverage?.with_buyer)} · Без ID покупателя: ${number(data.coverage?.without_buyer)} · восстановлено ID за этот запрос: ${number(data.backfilled)}</div></details><div class="toolbar studio-crm-toolbar" style="margin-top:12px"><input id="buyer-search" class="field" type="search" maxlength="100" aria-label="Имя, ник, ID, заметка или метка покупателя" placeholder="${state.buyersTotal > state.buyers.length ? `Поиск по загруженным (${state.buyers.length} из ${state.buyersTotal})` : "Поиск покупателя"}" value="${esc(state.buyerSearch)}"><select id="buyer-segment-filter" class="field select-field"><option value="all">Все сегменты</option><option value="vip">VIP</option><option value="regular">Обычные</option><option value="watch">Внимание</option><option value="blocked">Чёрный список</option></select><select id="buyer-sort" class="field select-field"><option value="spent">Сумма покупок</option><option value="sales">Количество покупок</option><option value="recent">Последняя активность</option><option value="average">Средний чек</option></select></div>${state.buyersTotal > state.buyers.length ? `<div class="muted" style="margin-top:8px">Поиск и фильтры применяются к загруженным ${state.buyers.length} из ${state.buyersTotal} покупателей. Нажмите «Показать ещё 50», чтобы загрузить следующую страницу.</div>` : ""}<div class="muted" id="buyer-filter-count"></div></section><div class="muted" id="buyer-load-warning" role="status" aria-live="polite"></div><div id="buyer-cards">${cards || `<div class="empty-state">Покупатели отображаются по уникальному Playerok ID. Старые сделки без ID учитываются отдельно в покрытии базы. Приватные контакты сюда не попадают.</div>`}</div>${state.buyerHasMore ? `<button id="buyers-more" class="btn btn-quiet">Показать ещё 50 покупателей</button>` : ""}<button id="buyers-refresh" class="btn btn-quiet">↻ Обновить покупателей</button>${Number.isSafeInteger(data.connection_id) && data.connection_id > 0 ? `<details class="panel studio-card-details"><summary class="section-title">Повторные покупки</summary><p class="muted">Расчёт по датам оплаты в локальной истории текущего магазина.</p><button id="buyer-cohorts-load" class="btn btn-quiet">Рассчитать когорты</button><div id="buyer-cohorts-result" role="status" aria-live="polite"></div></details>` : ""}`;
    const cohortButton = document.getElementById("buyer-cohorts-load");
    if (cohortButton) cohortButton.addEventListener("click", () =>
      loadBuyerCohorts(data.connection_id, document.getElementById("buyer-cohorts-result"), cohortButton));
    const searchInput = document.getElementById("buyer-search");
    const segmentSelect = document.getElementById("buyer-segment-filter");
    const sortSelect = document.getElementById("buyer-sort");
    segmentSelect.value = state.buyerSegmentFilter;
    sortSelect.value = state.buyerSort;
    const filterBuyerCards = () => {
      state.buyerSearch = searchInput.value;
      state.buyerSegmentFilter = segmentSelect.value;
      state.buyerSort = sortSelect.value;
      const query = state.buyerSearch.trim().toLocaleLowerCase("ru-RU");
      const cardsBox = document.getElementById("buyer-cards");
      const cards = Array.from(cardsBox.querySelectorAll("[data-buyer-card]"));
      const buyersById = new Map(state.buyers.map(row => [String(row.buyer_id),row]));
      const matched = cards.filter((card) => {
        const buyer = buyersById.get(card.dataset.buyerCard);
        const segmentOk = state.buyerSegmentFilter === "all" || (buyer && buyer.segment === state.buyerSegmentFilter);
        const queryOk = buyerSearchMatches(buyer,query);
        card.hidden = !(segmentOk && queryOk);
        return segmentOk && queryOk;
      });
      const count = document.getElementById("buyer-filter-count");
      if (count) count.textContent = `Показано ${matched.length} из ${cards.length} загруженных${state.buyersTotal > state.buyers.length ? ` из ${state.buyersTotal}` : ""}`;
    };
    searchInput.addEventListener("input", filterBuyerCards);
    segmentSelect.addEventListener("change", filterBuyerCards);
    sortSelect.addEventListener("change", () => {
      state.buyerSearch = searchInput.value;
      state.buyerSegmentFilter = segmentSelect.value;
      state.buyerSort = sortSelect.value;
      loadBuyerCRM(false);
    });
    filterBuyerCards();
    box.querySelectorAll("[data-buyer-save]").forEach((button) => button.addEventListener("click", async () => {
      const card = button.closest("[data-buyer-card]");
      const body = {
        segment: card.querySelector("[data-buyer-segment]").value,
        tags: card.querySelector("[data-buyer-tags]").value.split(",").map((tag) => tag.trim()).filter(Boolean).slice(0, 10),
        note: card.querySelector("[data-buyer-note]").value,
      };
      button.disabled = true;
      try {
        const updated = await api(`/api/buyers/${encodeURIComponent(button.dataset.buyerSave)}`, { method: "PATCH", body });
        const merged = updated && updated.buyer_id ? updated : { ...body, buyer_id: button.dataset.buyerSave };
        applyBuyerProfileUpdate(state.buyers, button.dataset.buyerSave, merged, card);
        filterBuyerCards();
        toast("Профиль покупателя сохранён.");
      } catch (error) { toast(error.message); }
      finally { button.disabled = false; }
    }));
    box.querySelectorAll("[data-buyer-apply-suggestion]").forEach((button) => button.addEventListener("click", async () => {
      if (!window.confirm("Применить рекомендованный сегмент? Сохранённая метка будет изменена.")) return;
      const card = button.closest("[data-buyer-card]");
      const select = card?.querySelector("[data-buyer-segment]"); if (!select) return;
      select.value = button.dataset.segment;
      card.querySelector(`[data-buyer-save="${CSS.escape(button.dataset.buyerApplySuggestion)}"]`)?.click();
    }));
    box.querySelectorAll("[data-open-buyer-chat]").forEach((button) => button.addEventListener("click", () => {
      const panel = button.closest("[data-buyer-card]").querySelector("[data-conversation]");
      if (panel.querySelector("textarea")) { panel.querySelector("textarea").focus(); return; }
      button.disabled = true;
      openBuyerConversation(panel, button.dataset.openBuyerChat, data.connection_id)
        .finally(() => { button.disabled = false; });
    }));
    document.getElementById("buyers-refresh").addEventListener("click", () => loadBuyerCRM(false));
    box.querySelectorAll("[data-open-buyer-paid-reply]").forEach((button) => button.addEventListener("click", async () => {
      const card = button.closest("[data-buyer-card]");
      const panel = card.querySelector("[data-buyer-paid-reply]");
      const field = panel.querySelector("textarea");
      if (field) { field.focus(); return; }
      button.disabled = true;
      try {
        await openBuyerPaidReply(panel, card.dataset.buyerCard, data.connection_id);
      } finally {
        button.disabled = false;
      }
    }));
    document.getElementById("buyers-more")?.addEventListener("click", (event) => { event.currentTarget.disabled = true; loadBuyerCRM(true); });
  } catch (error) {
    if (!current()) return;
    if (error.status === 401 || error.status === 403) {
      state.buyers = [];
      state.buyersTotal = 0;
      state.buyerConnection = null;
      state.buyerHasMore = false;
    } else if (append && state.buyers.length && (error.status === 429 || !error.status || isTransientHttpError(error))) {
      const warning = document.getElementById("buyer-load-warning");
      if (warning) warning.textContent = "Не удалось загрузить следующую страницу. Ранее загруженные покупатели сохранены. " +
        (error.status === 429 ? "Достигнут лимит запросов, повторите позже." : "Повторите загрузку.");
      const more = document.getElementById("buyers-more");
      if (more) more.disabled = false;
      return;
    }
    showError(box, error.message);
  }
}

async function openBuyerPaidReply(box, buyer, connection) {
  const url = `/api/buyers/${encodeURIComponent(buyer)}/paid-reply`;
  box.textContent = "Загружаем автоответ…";
  try {
    const rule = await api(`${url}?connection_id=${encodeURIComponent(connection)}`);
    box.innerHTML = `
      <p class="muted">Только для этого покупателя в текущем аккаунте. После новой оплаты личный текст заменит общий автоответ. Если выключить личный ответ, снова действуют общие настройки.</p>
      <label class="item-select"><input type="checkbox"> Включить личный автоответ</label>
      <textarea class="field" aria-label="Текст личного автоответа" rows="3" maxlength="1500" placeholder="Текст сообщения после оплаты"></textarea>
      <div class="action-row"><button class="btn btn-quiet" data-preview>Предпросмотр</button><button class="btn" data-save>Сохранить автоответ</button></div>
      <div data-preview-text class="preview-copy" style="white-space:pre-wrap" aria-live="polite" hidden></div>
      <p data-status class="muted" role="status"></p>`;
    const field = box.querySelector("textarea");
    const enabled = box.querySelector("input");
    const preview = box.querySelector("[data-preview-text]");
    const status = box.querySelector("[data-status]");
    const save = box.querySelector("[data-save]");
    field.value = rule.text;
    enabled.checked = rule.enabled;
    const showSaved = () => {
      status.textContent = enabled.checked ? "Личный автоответ включён." : "Действуют общие настройки автоответа.";
    };
    showSaved();
    const edit = () => {
      preview.hidden = true;
      status.textContent = "Есть несохранённые изменения.";
    };
    field.addEventListener("input", edit);
    enabled.addEventListener("change", edit);
    box.querySelector("[data-preview]").addEventListener("click", () => {
      preview.textContent = field.value.trim() || "Введите текст автоответа.";
      preview.hidden = false;
    });
    save.addEventListener("click", async () => {
      save.disabled = enabled.disabled = field.disabled = true;
      try {
        const saved = await api(url, {
          method: "PATCH",
          body: { connection_id: connection, text: field.value.trim(), enabled: enabled.checked },
        });
        field.value = saved.text;
        enabled.checked = saved.enabled;
        preview.hidden = true;
        showSaved();
      } catch (error) {
        status.textContent = error.message;
      } finally {
        save.disabled = enabled.disabled = field.disabled = false;
      }
    });
  } catch (error) {
    box.textContent = error.message;
  }
}

// Local drafts only: no buyer identifiers, promises or automatic sends.
const buyerDraftKinds = Object.freeze({
  clarify: "Уточнить вопрос",
  status: "Уточнить состояние заказа",
  instructions: "Помочь с инструкцией",
  problem: "Разобрать проблему",
  receipt: "Проверить получение",
});

function safeDraftItem(value) {
  if (typeof value !== "string") return "";
  const name = value.trim();
  // A marketplace title can itself contain a link, token, credential or phone.
  // Never put those into a suggested message; keep a neutral generic draft.
  if (!name || name.length > 100 || !/^[\p{L}\p{N} .,+()«»_–-]+$/u.test(name)
      || /(?:www\.|\b(?:https?|t\.me)\b|[A-Za-z0-9_-]{24,}|\d[\d .()+-]{8,}\d)/i.test(name)) return "";
  return name;
}

export function makeBuyerDraft(kind, order = null) {
  const label = safeDraftItem(order?.item_name);
  const subject = label ? ` по товару «${label}»` : " по вашей покупке";
  switch (kind) {
    case "clarify": return `Здравствуйте! Подскажите, пожалуйста, какой вопрос${subject} нужно уточнить?`;
    case "status": return `Здравствуйте! Уточню состояние заказа${subject} и напишу вам здесь.`;
    case "instructions": return `Здравствуйте! На каком шаге${subject} возник вопрос? Подскажу, что делать дальше.`;
    case "problem": return `Здравствуйте! Опишите, пожалуйста, что именно не получилось${subject}. Не отправляйте пароли или другие конфиденциальные данные.`;
    case "receipt":
      if (!["SENT", "CONFIRMED"].includes(String(order?.status || "").toUpperCase())) return null;
      return `Здравствуйте! Подскажите, пожалуйста, всё ли получилось${subject}?`;
    default: return null;
  }
}

export async function openBuyerConversation(box, buyer, connection) {
  const current = beginRead(box);
  box.textContent = "Проверяем переписку…";
  try {
    const data = await api(`/api/buyers/${encodeURIComponent(buyer)}/conversation?connection_id=${connection}`);
    if (!current()) return;
    const orders = Array.isArray(data.history) ? data.history.slice(0, 20) : [];
    const history = orders.map(row =>
      `<div>${esc(date(row.occurred_at))} · ${esc(row.item_name)} · ${esc(row.status)}</div>`).join("");
    const messages = (data.messages || []).map(row =>
      `<p><strong>${row.buyer ? "Покупатель" : "Вы"}</strong> · ${esc(row.text)}</p>`).join("");
    box.innerHTML = `<strong>Последние сделки</strong>${history}<strong>Переписка</strong>${messages}`;
    if (!data.chat_id || !data.texting_allowed) {
      box.innerHTML += `<p class="muted">${data.chat_id ? "Нет подтверждённого разрешения на ответ." : "Личный чат не подтверждён. Проверьте переписку в Playerok."}</p>`;
      return;
    }
    box.innerHTML += `<details class="panel studio-other-actions"><summary class="section-title">Быстрый ответ</summary>
      <p class="muted">Выберите ситуацию и, если нужно, одну из сделок этого покупателя. Шаблон только заполняет черновик.</p>
      <label class="muted">Ситуация<select class="field select-field" data-draft-kind>${Object.entries(buyerDraftKinds).map(([key, title]) => `<option value="${key}">${esc(title)}</option>`).join("")}</select></label>
      <label class="muted">Сделка<select class="field select-field" data-draft-order><option value="">Без указания товара</option>${orders.map((row, index) => `<option value="${index}">${esc(safeDraftItem(row.item_name) || "Товар без названия")} · ${esc(date(row.occurred_at))}</option>`).join("")}</select></label>
      <button type="button" class="btn btn-quiet" data-insert-draft>Вставить черновик</button><div data-draft-note aria-live="polite" class="muted"></div>
      </details>
      <textarea class="field" maxlength="2000" placeholder="Ответ покупателю"></textarea>
      <button class="btn btn-quiet" data-preview>Предпросмотр</button>
      <div data-result aria-live="polite"></div><button class="btn" data-confirm hidden>Подтвердить отправку</button>`;
    const field = box.querySelector("textarea");
    const preview = box.querySelector("[data-preview]");
    const confirm = box.querySelector("[data-confirm]");
    const result = box.querySelector("[data-result]");
    let text = "", requestId = "";
    function invalidatePreview() {
      confirm.hidden = true;
      result.textContent = "";
    }
    field.addEventListener("input", invalidatePreview);
    const chooseDraft = box.querySelector("[data-insert-draft]");
    chooseDraft?.addEventListener("click", () => {
      if (!current() || field.disabled) return;
      const note = box.querySelector("[data-draft-note]");
      // Do not overwrite a seller's existing text or an uncertain send.
      if (field.value.trim()) {
        note.textContent = "Сначала сохраните или очистите текущий черновик.";
        return;
      }
      const kind = box.querySelector("[data-draft-kind]").value;
      const index = box.querySelector("[data-draft-order]").value;
      const order = /^\d+$/.test(index) ? orders[Number(index)] || null : null;
      const draft = makeBuyerDraft(kind, order);
      if (!draft) {
        note.textContent = "Выберите сделку с подтверждённой выдачей или другую ситуацию.";
        return;
      }
      field.value = draft;
      invalidatePreview();
      note.textContent = "Черновик вставлен. Проверьте текст перед предпросмотром.";
      field.focus();
    });
    preview.addEventListener("click", () => {
      if (!current()) return;
      const draft = field.value.trim();
      if (!draft) { result.textContent = "Введите сообщение."; return; }
      if (draft !== text) requestId = makeRequestId();
      text = draft;
      result.textContent = `Покупатель ${buyer} · аккаунт №${connection} · сообщение: ${text}`;
      confirm.hidden = false;
    });
    confirm.addEventListener("click", async () => {
      if (!current() || confirm.hidden || confirm.disabled || !text || field.value.trim() !== text) return;
      confirm.disabled = preview.disabled = field.disabled = true;
      try {
        const reply = await api(`/api/chats/${encodeURIComponent(data.chat_id)}/messages`, {
          method: "POST", body: { text, request_id: requestId, buyer_id: buyer, connection_id: connection, confirm: true }
        });
        if (reply.status === "sent") {
          field.value = text = "";
          result.textContent = "Сообщение отправлено.";
        } else result.textContent = "Проверьте переписку в Playerok перед повтором.";
      } catch (error) {
        result.textContent = error && error.status === 403
          ? `Playerok запретил отправку: ${error.message}`
          : "Отправка не подтверждена. Проверьте чат в Playerok. Черновик сохранён в форме.";
      } finally {
        confirm.hidden = true;
        confirm.disabled = preview.disabled = field.disabled = false;
      }
    });
  } catch {
    if (current()) box.textContent = "Не удалось проверить чат. Обновите список покупателей и повторите проверку.";
  }
}

export async function loadAutoReplies() {
  const box = document.getElementById("crm-content");
  if (!box) return;
  const current = beginRead(box);
  try {
    const data = await api("/api/auto-replies");
    if (!current()) return;
    const ruleSource = Array.isArray(data.rules) ? data.rules : [];
    const rules = ruleSource.map((rule) => `<article class="crm-card"><div class="crm-head"><strong>${esc(rule.contains)}</strong><span class="tag ${rule.enabled ? "good" : "warn"}">${rule.enabled ? "Включено" : "Пауза"}</span></div><div class="muted">Условие: ${esc(({contains:"содержит",equals:"точно равно",starts_with:"начинается с"})[rule.match_type] || rule.match_type)}</div><div class="preview-copy">${esc(rule.reply)}</div><div class="delivery-template-actions"><button class="btn btn-quiet" data-auto-rule-toggle="${rule.index}" data-enabled="${rule.enabled ? "1" : "0"}">${rule.enabled ? "Пауза" : "Включить"}</button><button class="btn btn-danger" data-auto-rule-remove="${rule.index}">Удалить</button></div></article>`).join("");
    const eventReplyConfig = data.event_replies && typeof data.event_replies === "object" ? data.event_replies : {};
    const eventReplyLabels = { sent: "Товар передан покупателю", confirmed: "Покупатель подтвердил получение", refund: "Оформлен возврат", failed: "Сделка завершилась неуспешно", review_1: "После отзыва ★☆☆☆☆", review_2: "После отзыва ★★☆☆☆", review_3: "После отзыва ★★★☆☆", review_4: "После отзыва ★★★★☆", review_5: "После отзыва ★★★★★" };
    const eventReplyMarkup = Object.entries(eventReplyLabels).map(([key, label]) => {
      const config = eventReplyConfig[key] || {};
      return `<div class="crm-card"><strong>${esc(label)}</strong><label class="item-select"><input type="checkbox" data-event-reply-enabled="${key}" ${config.enabled ? "checked" : ""}> Отправлять ответ</label><textarea class="field" data-event-reply-text="${key}" rows="2" maxlength="1500" placeholder="Текст сообщения покупателю">${esc(config.text || "")}</textarea></div>`;
    }).join("");
    box.innerHTML = `<section class="panel"><div class="section-head"><div class="section-title">Автоответы</div><span class="tag ${data.enabled ? "good" : "warn"}">${data.enabled ? "Включены" : "Выключены"}</span></div><label class="item-select"><input id="auto-reply-enabled" type="checkbox" ${data.enabled ? "checked" : ""}> Включить правила автоответов</label><p class="muted">Условия: содержит, точное совпадение, начинается с. Переменные: {buyer_name} — имя покупателя, {buyer_username} — ник, {buyer_id} — ID в Playerok. Одно правило срабатывает один раз на событие.</p></section><section class="panel"><div class="section-title">Правила (${number(rules.length)})</div>${rules || `<div class="empty-state">Правил пока нет.</div>`}</section><details class="panel studio-card-details"><summary class="section-title">Новое правило автоответа</summary><p class="muted">Когда покупатель отправит сообщение, бот проверит условие ниже и при совпадении отправит заданный текст. «Содержит» подходит для фразы внутри сообщения, «Точное совпадение» — только для полного текста, «Начинается с» — для первых слов. Одно правило срабатывает не более одного раза на одно событие; перед включением проверьте текст ответа.</p><input id="auto-reply-match" class="field" maxlength="120" placeholder="Текст входящего сообщения / слово"><select id="auto-reply-type" class="field select-field"><option value="contains">Содержит текст</option><option value="equals">Точное совпадение</option><option value="starts_with">Начинается с</option></select><textarea id="auto-reply-text" class="field" maxlength="1500" rows="3" placeholder="Текст ответа. Можно использовать {buyer_name}, {buyer_username} и {buyer_id}."></textarea><button id="auto-reply-add" class="btn">Добавить правило</button></details><section class="panel"><div class="section-title">Ответ после оплаты</div><textarea id="paid-reply-text" class="field" maxlength="1500" rows="3" placeholder="Сообщение после подтверждённой оплаты">${esc(data.paid_reply_text || "")}</textarea><label class="item-select"><input id="paid-reply-enabled" type="checkbox" ${data.paid_reply_enabled ? "checked" : ""}> Включить ответ после оплаты</label><button id="paid-reply-save" class="btn">Сохранить ответ после оплаты</button></section><details class="panel studio-card-details"><summary class="section-title">Ответы на другие события сделки</summary><p class="muted">Сообщение отправляется один раз на событие после повторной проверки статуса Playerok. {buyer_name} подставляет имя покупателя, {buyer_username} — ник, {buyer_id} — ID. Чат ID не показывается и используется только внутри бота.</p>${eventReplyMarkup}<p class="muted">Ответы на отзывы отправляются, когда Playerok передаёт отзыв в обновлении сделки. Если площадка не прислала событие/обновление, бот не отправит повторный запрос по таймеру.</p><button id="deal-event-replies-save" class="btn">Сохранить ответы на события</button></details><details class="panel studio-card-details"><summary class="section-title">Напоминание молчащему покупателю · ${data.buyer_reminder_enabled ? "включено" : "выключено"}</summary><p class="muted">Если товар передан (SENT), покупатель не написал после этого и не подтвердил заказ, бот один раз напомнит ему через заданный интервал. При ответе покупателя или смене статуса сообщение не отправляется.</p><label class="item-select"><input id="buyer-reminder-enabled" type="checkbox" ${data.buyer_reminder_enabled ? "checked" : ""}> Включить напоминание</label><label class="field-label" for="buyer-reminder-hours">Интервал ожидания, часов</label><input id="buyer-reminder-hours" class="field" type="number" min="1" max="168" step="1" value="${Math.max(1, Math.min(168, Math.round(Number(data.buyer_reminder_interval_minutes || 1440) / 60)))}"><label class="field-label" for="buyer-reminder-text">Текст напоминания</label><textarea id="buyer-reminder-text" class="field" rows="3" maxlength="1500" placeholder="Здравствуйте! Всё ли получилось с получением товара?">${esc(data.buyer_reminder_text || "")}</textarea><p class="muted">Переменная: {item_name}. Отправляется не чаще одного раза на сделку.</p><button id="buyer-reminder-save" class="btn">Сохранить напоминание</button></details>`;
    document.getElementById("auto-reply-enabled").addEventListener("change", async (event) => { try { await api("/api/auto-replies/toggle", { method: "POST", body: { enabled: event.target.checked } }); toast("Настройка обновлена."); } catch (error) { event.target.checked = !event.target.checked; toast(error.message); } });
    document.getElementById("auto-reply-add").addEventListener("click", async () => { const button = document.getElementById("auto-reply-add"); button.disabled = true; try { await api("/api/auto-replies", { method: "POST", body: { contains: document.getElementById("auto-reply-match").value, match_type: document.getElementById("auto-reply-type").value, reply: document.getElementById("auto-reply-text").value } }); toast("Правило добавлено."); loadAutoReplies(); } catch (error) { toast(error.message); } finally { button.disabled = false; } });
    box.querySelectorAll("[data-auto-rule-toggle]").forEach((button) => button.addEventListener("click", async () => { try { await api(`/api/auto-replies/${button.dataset.autoRuleToggle}`, { method: "PATCH", body: { enabled: button.dataset.enabled !== "1" } }); loadAutoReplies(); } catch (error) { toast(error.message); } }));
    box.querySelectorAll("[data-auto-rule-remove]").forEach((button) => button.addEventListener("click", async () => { if (!window.confirm("Удалить правило?")) return; try { await api(`/api/auto-replies/${button.dataset.autoRuleRemove}`, { method: "DELETE", body: {} }); loadAutoReplies(); } catch (error) { toast(error.message); } }));
    document.getElementById("paid-reply-save").addEventListener("click", async () => { const text = document.getElementById("paid-reply-text").value; const enabled = document.getElementById("paid-reply-enabled").checked; try { await api("/api/auto-replies/settings", { method: "POST", body: { paid_reply_text: text, paid_reply_enabled: enabled } }); toast("Ответ после оплаты сохранён."); } catch (error) { toast(error.message); } });
    document.getElementById("deal-event-replies-save").addEventListener("click", async () => {
      const event_replies = {};
      box.querySelectorAll("[data-event-reply-enabled]").forEach((toggle) => {
        const key = toggle.dataset.eventReplyEnabled;
        const field = box.querySelector(`[data-event-reply-text="${key}"]`);
        event_replies[key] = { enabled: toggle.checked, text: field?.value || "" };
      });
      try { await api("/api/auto-replies/settings", { method: "POST", body: { event_replies } }); toast("Ответы на события сохранены."); }
      catch (error) { toast(error.message); }
    });
    document.getElementById("buyer-reminder-save").addEventListener("click", async () => {
      const hours = Number(document.getElementById("buyer-reminder-hours").value);
      if (!Number.isInteger(hours) || hours < 1 || hours > 168) { toast("Укажите интервал от 1 до 168 часов."); return; }
      const payload = { buyer_reminder_enabled: document.getElementById("buyer-reminder-enabled").checked,
        buyer_reminder_interval_minutes: hours * 60,
        buyer_reminder_text: document.getElementById("buyer-reminder-text").value };
      try { await api("/api/auto-replies/settings", { method: "POST", body: payload }); toast("Напоминание сохранено."); }
      catch (error) { toast(error.message); }
    });
  } catch (error) { if (!current()) return; showError(box, error.message); }
}

// The platform's explicit dialogue kind takes precedence over CRM labels.
export function chatDisplayTitle(chat) {
  if (chat.chat_type === "NOTIFICATIONS") return "Уведомления Playerok";
  if (chat.chat_type === "SUPPORT") return "Поддержка Playerok";
  const names = (chat.participants || []).map(person => person.label).filter(Boolean);
  return names.join(", ") || "Собеседник не определён";
}

export function chatSenderTitle(message, participantsById) {
  if (message.system_message === true) return "Системное сообщение Playerok";
  return participantsById.get(String(message.sender_id || "")) || "Отправитель не определён";
}

export async function loadChatInbox(cursor = null, append = false) {
  const box = document.getElementById("crm-content");
  if (!box) return;
  const current = beginRead(box);
  try {
    const data = await api(`/api/chats${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ""}`);
    if (!current()) return;
    const incoming = Array.isArray(data.items) ? data.items : [];
    const unique = new Map((append ? state.chats : []).filter(row => row?.id).map(row => [String(row.id), row]));
    for (const row of incoming) if (row?.id) unique.set(String(row.id), row);
    state.chats = Array.from(unique.values());
    state.chatCursor = data.end_cursor || null;
    state.chatHasNext = Boolean(data.has_next && state.chatCursor && state.chatCursor !== cursor);
    const rows = state.chats.map((chat) => {
      const participantText = chatDisplayTitle(chat);
      const dealCount = (chat.deal_ids || []).length;
      return `<div class="chat-row" data-unread="${Number(chat.unread) > 0}"><span class="studio-contact-avatar" aria-hidden="true">${esc(Array.from(participantText)[0] || "·")}</span><div><div class="crm-id">${esc(participantText)}</div><div class="muted">Диалог · Сделок: ${number(dealCount)}</div></div><div class="chat-actions">${chat.unread ? `<span class="studio-count"><span class="sr-only">Непрочитано: </span>${number(chat.unread)}</span>` : ""}<button class="btn btn-quiet" aria-label="Открыть чат · ${esc(participantText)}" data-chat-open="${esc(chat.id)}">Открыть</button></div></div>`;
    }).join("");
    box.innerHTML = `<div class="chat-layout"><section class="panel"><div class="section-head"><div><div class="section-title">Входящие чаты</div><div class="section-note">Непрочитанных чатов: ${number(data.unread_chats)}</div></div><button id="chat-refresh" class="btn btn-quiet" type="button" aria-label="Обновить список чатов">↻</button></div>${data.unread_chats !== 0 ? `<button id="chat-mark-all-read" class="btn btn-quiet">Отметить все прочитанными</button>` : ""}${rows || `<div class="empty-state">Playerok не вернул чаты для текущего аккаунта.</div>`}${state.chatHasNext ? `<button id="chat-more" class="btn btn-quiet">Загрузить ещё</button>` : ""}</section><section class="panel" id="chat-detail-panel" aria-label="Переписка"><div id="chat-back-row" hidden><button id="chat-back" class="btn btn-quiet" type="button" style="margin-bottom:10px">К списку чатов</button></div><div id="chat-detail"><div class="empty-state">Выберите чат в списке, чтобы открыть переписку.</div></div></section></div>`;
    document.getElementById("chat-refresh").addEventListener("click", () => { state.selectedChat = ""; loadChatInbox(); });
    const markAll = document.getElementById("chat-mark-all-read");
    if (markAll) markAll.addEventListener("click", async () => {
      if (!window.confirm("Отметить прочитанными до 100 непрочитанных чатов текущего аккаунта Playerok?")) return;
      markAll.disabled = true;
      try { const result = await api("/api/chats/read-all", { method: "POST", body: { confirm: true } }); toast(`Отмечено: ${number(result.marked)} · ошибки: ${number(result.failed)} · осталось: ${result.unread_left < 0 ? "—" : number(result.unread_left)}`); await loadChatInbox(); }
      catch (error) { toast(error.message); markAll.disabled = false; }
    });
    const more = document.getElementById("chat-more"); if (more) more.addEventListener("click", () => { more.disabled = true; loadChatInbox(state.chatCursor, true); });
    document.getElementById("chat-back")?.addEventListener("click", () => {
      const selected = Array.from(box.querySelectorAll("[data-chat-open]"))
        .find(button => button.dataset.chatOpen === state.selectedChat);
      const target = selected || document.getElementById("chat-refresh");
      target?.focus?.({preventScroll: true});
      target?.scrollIntoView?.({block: "center", behavior: "auto"});
    });
    box.querySelectorAll("[data-chat-open]").forEach((button) => button.addEventListener("click", () => openChat(button.dataset.chatOpen, {navigate: true})));
    if (state.selectedChat) openChat(state.selectedChat);
  } catch (error) { if (!current()) return; showError(box, error.message); }
}

// Scroll only on an explicit chat selection on narrow screens. Re-rendering an
// existing chat (refresh/pagination) must never steal focus or jump the page.
export function revealChatDetail(navigate = false) {
  const back = document.getElementById("chat-back");
  const row = document.getElementById("chat-back-row");
  if (row) row.hidden = false;
  if (!navigate || !window.matchMedia?.("(max-width: 760px)")?.matches) return;
  back?.focus?.({preventScroll: true});
  const panel = document.getElementById("chat-detail-panel");
  if (panel?.style) panel.style.scrollMarginTop = `${(document.querySelector?.(".topbar")?.offsetHeight || 64) + 12}px`;
  panel?.scrollIntoView?.({block: "start", behavior: "auto"});
}

export async function openChat(chatId, {navigate = false} = {}) {
  state.selectedChat = chatId;
  const detail = document.getElementById("chat-detail");
  if (!detail) return;
  const current = beginRead(detail);
  detail.innerHTML = `<div class="muted">Проверяем чат в Playerok…</div>`;
  revealChatDetail(navigate);
  try {
    const chat = await api(`/api/chats/${encodeURIComponent(chatId)}`);
    if (!current()) return;
    const participants = Array.isArray(chat.participants) ? chat.participants : [];
    const participantsById = new Map(participants.map((person) => [String(person.id), person.label]));
    const participantTitle = chatDisplayTitle(chat);
    const messages = (chat.messages || []).map((message) => `<article class="chat-message"><div class="muted">${esc(chatSenderTitle(message, participantsById))} · ${esc(date(message.created_at))}</div><div>${esc(message.text)}</div></article>`).join("");
    const dealIds = (chat.deal_ids || []).filter((id) => id && String(id).length <= 128);
    const dealTools = dealIds.length ? `<div class="action-row" style="margin:10px 0">${dealIds.map((id, index) => `<button class="btn btn-quiet" data-deal-problem="${esc(id)}">Обращение по сделке #${index + 1}</button>`).join("")}</div><div id="deal-problem-area"></div>` : "";
    detail.innerHTML = `<div class="section-title">${esc(participantTitle)}</div><div class="muted">Диалог · Сделок: ${number(dealIds.length)}</div>${dealTools}${chat.messages_available ? `<div class="chat-messages">${messages || `<div class="empty-state">Сообщений в доступной истории нет.</div>`}</div>` : `<div class="empty-state">Текущая версия Playerok SDK не предоставила историю сообщений в ответе get_chat. Для просмотра истории откройте чат в Playerok.</div>`}<div class="chat-compose"><textarea id="chat-message-text" class="field" maxlength="2000" placeholder="Напишите сообщение…"></textarea><label class="muted" style="display:block;margin-top:8px">Изображение (JPEG / PNG / WEBP, до 4 МБ)<input id="chat-image-file" class="field" style="margin-top:5px" type="file" accept="image/jpeg,image/png,image/webp"></label><div class="action-row"><button id="chat-send" class="btn">Отправить текст</button><button id="chat-send-image" class="btn btn-quiet">Отправить изображение</button><button id="chat-mark-read" class="btn btn-quiet">Отметить прочитанным</button></div><div id="chat-send-result" class="muted"></div></div>`;
    if (chat.texting_allowed === false) {
      for (const id of ["chat-send", "chat-send-image", "chat-message-text", "chat-image-file"]) {
        document.getElementById(id).disabled = true;
      }
      document.getElementById("chat-send-result").textContent = "Playerok запретил отправку сообщений в этот чат.";
    }
    document.getElementById("chat-send").addEventListener("click", () => sendChatMessage(chatId));
    document.getElementById("chat-send-image").addEventListener("click", () => sendChatImage(chatId));
    document.getElementById("chat-mark-read").addEventListener("click", async () => {
      try { const result = await api(`/api/chats/${encodeURIComponent(chatId)}/read`, { method: "POST", body: {} }); toast(result.message); }
      catch (error) { toast(error.message); }
    });
    detail.querySelectorAll("[data-deal-problem]").forEach((button) => button.addEventListener("click", () => openDealProblem(button.dataset.dealProblem)));
  } catch (error) { if (!current()) return; detail.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

export async function openDealProblem(dealId) {
  const area = document.getElementById("deal-problem-area");
  if (!area) return;
  const current = beginRead(area);
  area.innerHTML = `<div class="muted">Загружаем типы обращений для сделки…</div>`;
  try {
    const data = await api(`/api/deals/${encodeURIComponent(dealId)}/problem-templates`);
    if (!current()) return;
    const rows = (data.items || []).filter((row) => row.id);
    if (!rows.length) { area.innerHTML = `<div class="empty-state">Для этой сделки Playerok не вернул доступных типов обращения.</div>`; return; }
    area.innerHTML = `<section class="panel"><div class="section-title">Обращение по сделке ${esc(dealId)}</div><div class="muted">Статус: ${esc(data.deal_status || "—")} · ${data.template_group === "finished" ? "завершённая сделка" : "активная сделка"}</div><select id="deal-problem-type" class="field select-field">${rows.map((row) => `<option value="${esc(row.id)}">${esc(row.title || row.text || row.id)}</option>`).join("")}</select><textarea id="deal-problem-description" class="field" maxlength="2000" rows="4" placeholder="Опишите проблему подробно (10–2000 символов)"></textarea><button id="deal-problem-submit" class="btn">Отправить обращение</button><div id="deal-problem-result" class="operation-result"></div></section>`;
    const submit = document.getElementById("deal-problem-submit");
    submit.addEventListener("click", async () => {
      const description = document.getElementById("deal-problem-description").value.trim();
      if (description.length < 10 || description.length > 2000) { toast("Опишите проблему минимум в 10 символах."); return; }
      if (!window.confirm("Отправить обращение по этой сделке в Playerok?")) return;
      submit.disabled = true;
      const requestId = (window.crypto && typeof window.crypto.randomUUID === "function")
        ? window.crypto.randomUUID().replace(/-/g, "") : `${Date.now()}${Math.random().toString(16).slice(2)}`;
      const resultBox = document.getElementById("deal-problem-result");
      try {
        const job = await api(`/api/deals/${encodeURIComponent(dealId)}/problem`, { method: "POST", body: {
          problem_type_id: document.getElementById("deal-problem-type").value, description, request_id: requestId,
        }});
        await pollJob(job.job_id, resultBox, "Отправка обращения");
      } catch (error) { resultBox.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; submit.disabled = false; }
    });
  } catch (error) { if (!current()) return; area.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

export async function sendChatMessage(chatId) {
  const field = document.getElementById("chat-message-text");
  const resultBox = document.getElementById("chat-send-result");
  const button = document.getElementById("chat-send");
  const text = field ? field.value.trim() : "";
  if (!text || !button) { toast("Введите текст сообщения."); return; }
  button.disabled = true;
  const requestId = (window.crypto && typeof window.crypto.randomUUID === "function")
    ? window.crypto.randomUUID().replace(/-/g, "") : `${Date.now()}${Math.random().toString(16).slice(2)}`;
  try {
    const result = await api(`/api/chats/${encodeURIComponent(chatId)}/messages`, { method: "POST", body: { text, request_id: requestId } });
    if (result.status === "sent") { field.value = ""; toast("Сообщение отправлено."); }
    if (resultBox) resultBox.textContent = result.message || result.status;
    if (result.status === "unknown" || result.status === "duplicate") toast("Проверьте чат в Playerok перед повторной отправкой.");
  } catch (error) { if (resultBox) resultBox.textContent = error.message; }
  finally { button.disabled = false; }
}

export async function sendChatImage(chatId) {
  const file = document.getElementById("chat-image-file")?.files?.[0];
  const text = document.getElementById("chat-message-text")?.value.trim() || "";
  const button = document.getElementById("chat-send-image");
  const resultBox = document.getElementById("chat-send-result");
  if (!file || !button) { toast("Выберите изображение."); return; }
  if (!new Set(["image/jpeg", "image/png", "image/webp"]).has(file.type) || file.size < 1 || file.size > 4 * 1024 * 1024) {
    toast("Поддерживаются JPEG, PNG и WEBP до 4 МБ."); return;
  }
  const requestId = (window.crypto && typeof window.crypto.randomUUID === "function")
    ? window.crypto.randomUUID().replace(/-/g, "") : `${Date.now()}${Math.random().toString(16).slice(2)}`;
  const form = new FormData(); form.append("image", file, file.name); form.append("text", text); form.append("request_id", requestId);
  button.disabled = true;
  try {
    const result = await apiUpload(`/api/chats/${encodeURIComponent(chatId)}/images`, form);
    if (result.status === "sent") { const input = document.getElementById("chat-image-file"); if (input) input.value = ""; if (!text) { const textField = document.getElementById("chat-message-text"); if (textField) textField.value = ""; } toast("Изображение отправлено."); }
    if (resultBox) resultBox.textContent = result.message || result.status;
    if (result.status === "unknown" || result.status === "duplicate") toast("Проверьте чат в Playerok перед повторной отправкой.");
  } catch (error) { if (resultBox) resultBox.textContent = error.message; }
  finally { button.disabled = false; }
}
