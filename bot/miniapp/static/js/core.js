/** Общие примитивы Mini App: состояние экрана, API-клиент, форматирование, тосты и навигация.
 *
 * Вынесено из монолитного app.js (P1-05); поведение не менялось.
 */
export const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;

export const initData = tg && typeof tg.initData === "string" ? tg.initData : "";

export const view = document.getElementById("view");

export const toastEl = document.getElementById("toast");

export const PROVIDER_DEFAULT_USD_RUB = 82.7937;

export function readProviderComparePrefs() {
  const defaults = { rate: PROVIDER_DEFAULT_USD_RUB, fees: { resell: 0, fox: 0, yupay: 0, g2bulk: 0 }, fixed: { resell: 0, fox: 0, yupay: 0, g2bulk: 0 } };
  try {
    const stored = JSON.parse(window.localStorage.getItem("pa.providerComparePrefs") || "{}");
    return { rate: Number(stored.rate) > 0 ? Number(stored.rate) : defaults.rate,
      g2bulkCurrency: ["USD", "RUB"].includes(String(stored.g2bulkCurrency || "").toUpperCase()) ? String(stored.g2bulkCurrency).toUpperCase() : "",
      fees: { ...defaults.fees, ...(stored.fees || {}) }, fixed: { ...defaults.fixed, ...(stored.fixed || {}) } };
  } catch (_) { return defaults; }
}

export const providerComparePrefs = readProviderComparePrefs();

function initialWorkspaceState() { return { active: "home", moreOpen: false, bootstrap: null, items: [], itemPage: 1, itemStatus: "ALL", itemQuery: "", itemFolders: [], itemFavoritesOnly: false, itemFolderFilter: "", analytics: null, loading: false, relistPreview: null, recreatePreview: "", selectedItemIds: new Set(), crmTab: "buyers", buyerSearch: "", buyerSegmentFilter: "all", buyerSort: "spent", buyers: [], buyerHasMore: false, buyersTotal: 0, chats: [], chatCursor: null, chatHasNext: false, selectedChat: "", sellerReviews: [], sellerReviewsCursor: null, sellerReviewsHasNext: false, sellerTransactions: [], sellerTransactionsCursor: null, sellerTransactionsHasNext: false, sellerTransactionsTotal: null, sellerTransactionsInvalidCount: 0, sellerTransactionsFilter: "all", sellerTransactionsLoading: false, sellerTransactionsLoaded: false, sellerTransactionsError: "", sellerTransactionsErrorCode: "", sellerTransactionsFailedAppend: false, sellerTransactionsStale: false, sellerTransactionsWarning: "", kosellOfflineBuyers: [], kosellOfflineBuyerCursor: null, kosellOfflineGuardKeys: new Map(), kosellCatalog: null, kosellCatalogPage: 1, kosellCategory: "", yupayCatalog: null, yupayGame: "", yupayProduct: "", foxreloadCatalog: null, foxreloadCategories: [], foxreloadCategory: null, foxreloadLoadedProducts: [], resellcodesCatalog: null, resellcodesCategories: [], resellcodesOffers: null, resellcodesCategory: null, resellcodesLoadedOffers: [], g2bulkCatalog: null, providerPages: {}, providerComparisonData: null, providerComparisonRequest: 0,
  providerComparisonPage: 1, providerComparisonSearch: "", providerComparisonStatus: "all",
  providerComparisonType: "all", providerComparisonDelivery: "all", providerComparisonRegion: "all",
  providerComparisonGroupBy: "type_region_delivery", resellcodesOffersSearch: "" }; }
export const state = initialWorkspaceState();
let workspaceRevision = 0;
let switchingConnection = false;
let pendingWrites = 0;
const readRevisions = new WeakMap();

// Scope every response to the view and account that initiated it.
export function beginRead(container) {
  if (!container) return () => false;
  const stamp = {};
  const revision = workspaceRevision;
  readRevisions.set(container, stamp);
  return () => container.isConnected !== false && workspaceRevision === revision && readRevisions.get(container) === stamp;
}

function resetWorkspace() {
  const active = state.active;
  workspaceRevision++;
  for (const key of Object.keys(state)) delete state[key];
  Object.assign(state, initialWorkspaceState(), { active });
}

export function applyBootstrap(data) {
  const activeId = dashboard => (dashboard?.connections || []).find(row => row.active)?.id ?? null;
  if (state.bootstrap && activeId(state.bootstrap.dashboard) !== activeId(data.dashboard)) resetWorkspace();
  state.bootstrap = data;
}
if (tg) {
  try {
    tg.ready();
    tg.expand();
    tg.setHeaderColor("#080b14");
    tg.setBackgroundColor("#080b14");
    if (typeof tg.setBottomBarColor === "function") tg.setBottomBarColor("#080b14");
  } catch (_) { /* Older Telegram clients may not expose every cosmetic method. */ }
}

export const esc = (value) => String(value == null ? "" : value).replace(/[&<>"']/g, (char) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
})[char]);

export const number = (value) => {
  if (value == null || !Number.isFinite(Number(value))) return "—";
  return new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 0 }).format(Number(value));
};

export const money = (value) => {
  if (value == null || !Number.isFinite(Number(value))) return "—";
  return `${new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 }).format(Number(value))} ₽`;
};

export const date = (value) => {
  if (!value) return "нет данных";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? esc(value) : parsed.toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit", year: "numeric" });
};

export const timestamp = (value) => {
  if (!value) return "нет данных";
  const parsed = new Date(value);
  return Number.isNaN(parsed.getTime()) ? esc(value) : parsed.toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" });
};

export const statusClass = (value) => value === "APPROVED" ? "good" : value === "EXPIRED" || value === "PENDING_APPROVAL" || value === "PENDING_MODERATION" ? "warn" : value === "BLOCKED" || value === "DECLINED" ? "bad" : "";

export const makeRequestId = () => {
  if (window.crypto && typeof window.crypto.randomUUID === "function") return window.crypto.randomUUID();
  const bytes = new Uint8Array(16);
  if (window.crypto && typeof window.crypto.getRandomValues === "function") window.crypto.getRandomValues(bytes);
  else for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256);
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (value) => value.toString(16).padStart(2, "0")).join("");
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
};

export const statusName = (value) => ({ APPROVED: "Активен", DRAFT: "Черновик", EXPIRED: "Истёк", SOLD: "Продан", PENDING_APPROVAL: "Ожидает проверки", PENDING_MODERATION: "На модерации", DECLINED: "Отклонён", BLOCKED: "Заблокирован" })[value] || value || "Неизвестно";

export const connectionStatus = (value) => ({ active: "Подключён", pending: "Ожидает проверки", auth_failed: "Нужно переподключить", error: "Ошибка подключения", disabled: "Отключён" })[value] || "Неизвестно";

export const featureName = (value) => ({ items_list: "Каталог товаров", relist_expired: "Автоподнятие истёкших карточек (повторная публикация)", sales_stats: "Статистика продаж", new_sales: "Уведомления о продажах", new_messages: "Уведомления о сообщениях", autoreply: "Автоответы", excel_export: "Экспорт Excel", excel_import_listing: "Выставление из Excel", edit_items: "Редактирование товаров", reconcile: "Сверка товаров", profit: "Учёт прибыли", auto_confirm: "Проверка статуса сделок (автоподтверждение приостановлено)", bulk_manage: "Массовое управление", automation_repeat: "Повторные автоматизации", auto_delivery: "Автовыдача", recreate_items: "Пересоздание карточек", competitor_prices: "Мониторинг конкурентов", operations_health: "Состояние операций", plugins: "Внешние плагины" })[value] || value;

export const isTransientHttpError = (error) => [502, 503, 504].includes(Number(error && error.status))
  || /HTTP\s*(502|503|504)|upstream_error/i.test(String(error && error.message || ""));

function trackRequest(method, path) {
  const write = !["GET", "HEAD"].includes(method);
  if (write && switchingConnection && path !== "/api/accounts/active") {
    throw new Error("Подождите переключения аккаунта.");
  }
  if (write) pendingWrites++;
  const revision = workspaceRevision;
  const done = () => { if (write) pendingWrites--; };
  const check = () => {
    if (!write && revision !== workspaceRevision) throw new Error("Аккаунт переключён. Обновите раздел.");
  };
  return { done, check, write };
}

async function readJsonResponse(response, write) {
  let data;
  try { data = await response.json(); }
  catch (_) {
    if (response.ok) {
      throw new Error(write
        ? "Ответ сервера повреждён. Исход операции неизвестен; проверьте состояние перед повтором."
        : "Сервер вернул некорректные данные. Обновите раздел.");
    }
    data = {};
  }
  if (!response.ok) {
    const message = data?.message || `Сервер вернул HTTP ${response.status}.`;
    const error = new Error(write && response.status >= 500
      ? `${message} Исход операции неизвестен; проверьте состояние перед повтором.`
      : message);
    error.status = response.status;
    error.code = data?.error || "";
    throw error;
  }
  if (data === null || typeof data !== "object") {
    throw new Error(write
      ? "Исход операции неизвестен: получен некорректный результат. Проверьте состояние перед повтором."
      : "Сервер вернул некорректные данные. Обновите раздел.");
  }
  return data;
}

export async function api(path, options = {}) {
  if (!initData) throw new Error("Откройте панель через кнопку в Telegram-боте.");
  const method = String(options.method || "GET").toUpperCase();
  const tracked = trackRequest(method, path);
  const headers = { "Authorization": `tma ${initData}`, "Accept": "application/json" };
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  const controller = new AbortController();
  const timeoutMs = Math.min(60000, Math.max(5000, Number(options.timeoutMs) || 30000));
  const timeout = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    let response;
    try {
      response = await fetch(path, {
        method, cache: "no-store", credentials: "omit", redirect: "error", headers,
        body: options.body === undefined ? undefined : JSON.stringify(options.body),
        signal: controller.signal
      });
    } catch (error) {
      if (tracked.write) throw new Error("Сервер не подтвердил операцию. Исход неизвестен; проверьте состояние перед повтором.");
      if (error?.name === "AbortError") throw new Error("Сервер не ответил вовремя. Проверьте подключение и повторите запрос.");
      throw new Error("Не удалось связаться с сервером Mini App. Проверьте интернет или доступность сервера.");
    }
    // Deadline covers the response body, not only receipt of headers.
    const data = await readJsonResponse(response, tracked.write);
    tracked.check();
    return data;
  } finally {
    window.clearTimeout(timeout);
    tracked.done();
  }
}

export async function apiUpload(path, formData) {
  if (!initData) throw new Error("Откройте панель через кнопку в Telegram-боте.");
  const tracked = trackRequest("POST", path);
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), 60000);
  try {
    let response;
    try {
      response = await fetch(path, { method: "POST", cache: "no-store", credentials: "omit",
        headers: { "Authorization": `tma ${initData}`, "Accept": "application/json" }, body: formData, signal: controller.signal });
    } catch (_) {
      throw new Error("Загрузка не подтверждена сервером. Исход неизвестен; проверьте состояние перед повтором.");
    }
    return await readJsonResponse(response, true);
  } finally {
    window.clearTimeout(timeout);
    tracked.done();
  }
}

export async function downloadListingTemplate(mode, optionIds = [], dataFields = {}, isCurrent = () => true) {
  if (!initData) { toast("Откройте панель через кнопку в Telegram-боте."); return; }
  const button = document.getElementById("listing-template");
  const resultBox = document.getElementById("listing-upload-result");
  if (!button || !resultBox) return;
  const latest = beginRead(resultBox);
  button.disabled = true;
  try {
    const gameId = document.getElementById("listing-game")?.value || "";
    const categoryId = document.getElementById("listing-category")?.value || "";
    const obtainingId = document.getElementById("listing-obtaining")?.value || "";
    if (!gameId || !categoryId || !obtainingId) {
      toast("Сначала выберите игру, категорию и способ получения по названиям.");
      return;
    }
    resultBox.innerHTML = '<div class="muted">Готовим шаблон Excel…</div>';
    const ticket = await api("/api/listings/template-ticket", { method: "POST", body: {
      mode, game_id: gameId, category_id: categoryId, obtaining_id: obtainingId, option_ids: optionIds,
      data_fields: dataFields
    } });
    if (!latest()) return;
    if (!isCurrent()) { resultBox.textContent = "Выбор изменился. Подготовьте шаблон заново."; return; }
    if (!/^\/download\/listings\/template\/[A-Za-z0-9_-]{43}$/.test(ticket.url)) {
      throw new Error("Не удалось получить ссылку на шаблон. Подготовьте его заново.");
    }
    const url = new URL(ticket.url, window.location.origin);
    const fileName = ticket.filename;
    const canDownloadInTelegram = url.protocol === "https:" && typeof tg?.downloadFile === "function"
      && tg.isVersionAtLeast?.("8.0");
    const canOpenInBrowser = typeof tg?.openLink === "function";
    resultBox.innerHTML = `<div class="success-panel">Шаблон Excel готов.</div>
      <div class="action-row">
        ${canDownloadInTelegram ? '<button type="button" id="listing-download-native" class="btn">Скачать в Telegram</button>' : ""}
        ${canOpenInBrowser
          ? '<button type="button" id="listing-download-browser" class="btn btn-quiet">Скачать в браузере</button>'
          : `<a class="btn" href="${esc(url.href)}" download="${esc(fileName)}" rel="noreferrer">Скачать в браузере</a>`}
      </div>
      <p class="muted">Ссылка действует 2 минуты. После скачивания заполните лист «Импорт» и загрузите файл сюда.</p>`;
    // Telegram Android requires a fresh tap, including after a slow template request.
    resultBox.querySelector("#listing-download-native")?.addEventListener("click", () => {
      try { tg.downloadFile({ url: url.href, file_name: fileName }); }
      catch (_) { toast("Не удалось открыть загрузку в Telegram. Скачайте файл в браузере."); }
    });
    resultBox.querySelector("#listing-download-browser")?.addEventListener("click", () => {
      try { tg.openLink(url.href); }
      catch (_) { toast("Не удалось открыть браузер. Обновите Telegram и повторите попытку."); }
    });
    resultBox.scrollIntoView({ block: "nearest" });
  } catch (error) {
    if (latest()) resultBox.innerHTML = `<div class="error-panel">${esc(error.message || "Не удалось подготовить шаблон.")}</div>`;
  } finally { if (latest()) button.disabled = false; }
}

export async function uploadListingWorkbook() {
  const fileInput = document.getElementById("listing-workbook");
  const file = fileInput?.files?.[0];
  const mode = document.getElementById("listing-upload-mode")?.value || "create";
  const box = document.getElementById("listing-upload-result");
  if (!file || !box) { toast("Выберите файл .xlsx."); return; }
  const current = beginRead(box);
  if (!file.name.toLowerCase().endsWith(".xlsx") || file.size > 5 * 1024 * 1024) { toast("Нужен обычный .xlsx до 5 МБ."); return; }
  const button = document.getElementById("listing-upload"); button.disabled = true;
  box.innerHTML = `<div class="muted">Проверяем файл и карточки…</div>`;
  try {
    const form = new FormData(); form.append("mode", mode); form.append("file", file, file.name);
    const result = await apiUpload("/api/listings/upload", form);
    if (!current()) return;
    const rows = (result.preview || []).map((row) => `<div class="metric-row"><span>${esc(row.name || `Строка ${row.row}`)} ${row.old_item_id ? `· старый ID ${esc(row.old_item_id)}` : ""}</span><strong>${row.price == null ? "Цена из файла" : money(row.price)}</strong></div>`).join("");
    box.innerHTML = `<div class="success-panel">${esc(result.message)}<br>Позиций: ${number(result.count)}</div>${rows}<div class="action-row"><button id="listing-upload-confirm" class="btn">Подтвердить операцию</button><button id="listing-upload-cancel" class="btn btn-quiet">Отмена</button></div><div class="muted">Токен одноразовый: данные хранятся в зашифрованном виде и действуют 15 минут.</div>`;
    document.getElementById("listing-upload-confirm").addEventListener("click", async () => {
      const confirmButton = document.getElementById("listing-upload-confirm"); confirmButton.disabled = true;
      try {
        const job = await api("/api/listings/confirm", { method: "POST", body: { confirmation_token: result.confirmation_token } });
        await pollJob(job.job_id, box, mode === "recreate" ? "Пересоздание из Excel" : "Создание черновиков из Excel");
        if (fileInput?.isConnected !== false && fileInput?.files?.[0] === file) fileInput.value = "";
      } catch (error) { confirmButton.disabled = false; toast(error.message); }
    });
    document.getElementById("listing-upload-cancel").addEventListener("click", async (event) => {
      event.currentTarget.disabled = true;
      try { const cancelled = await api("/api/listings/cancel", { method: "POST", body: { confirmation_token: result.confirmation_token } }); box.innerHTML = `<div class="muted">${esc(cancelled.message)}</div>`; }
      catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
    });
  } catch (error) { if (current()) box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  finally { button.disabled = false; }
}

let toastTimer = 0;

export function toast(text) {
  toastEl.textContent = text;
  toastEl.classList.add("show");
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => toastEl.classList.remove("show"), 2600);
}

export function closeMoreMenu() {
  const wasOpen = state.moreOpen;
  state.moreOpen = false;
  const menu = document.getElementById("more-menu");
  const backdrop = document.getElementById("more-backdrop");
  const button = document.querySelector("[data-more-toggle]");
  if (menu) { menu.classList.remove("open"); menu.setAttribute("aria-hidden", "true"); }
  if (backdrop) { backdrop.classList.remove("open"); backdrop.setAttribute("aria-hidden", "true"); }
  if (button) button.setAttribute("aria-expanded", "false");
  document.body.classList.remove("menu-open");
  if (wasOpen && button && window.matchMedia && window.matchMedia("(max-width: 760px)").matches) button.focus();
}

export function setActiveNav(name) {
  state.active = name;
  const primary = ["home", "items", "crm", "analytics"];
  document.querySelectorAll("[data-view]").forEach((button) => {
    const active = button.dataset.view === name;
    button.classList.toggle("active", active);
    if (button.classList.contains("nav-item")) {
      if (active) button.setAttribute("aria-current", "page");
      else button.removeAttribute("aria-current");
    }
    if (button.classList.contains("sidebar-link")) {
      if (active) button.setAttribute("aria-current", "page");
      else button.removeAttribute("aria-current");
    }
  });
  const moreButton = document.querySelector("[data-more-toggle]");
  if (moreButton) {
    const moreActive = !primary.includes(name);
    moreButton.classList.toggle("active", moreActive);
    if (moreActive) moreButton.setAttribute("aria-current", "page");
    else moreButton.removeAttribute("aria-current");
  }
  closeMoreMenu();
  updateWorkspaceChrome();
}

export function toggleMoreMenu(force) {
  const menu = document.getElementById("more-menu");
  const button = document.querySelector("[data-more-toggle]");
  const backdrop = document.getElementById("more-backdrop");
  if (!menu || !button) return;
  state.moreOpen = typeof force === "boolean" ? force : !state.moreOpen;
  menu.classList.toggle("open", state.moreOpen);
  menu.setAttribute("aria-hidden", state.moreOpen ? "false" : "true");
  if (backdrop) { backdrop.classList.toggle("open", state.moreOpen); backdrop.setAttribute("aria-hidden", state.moreOpen ? "false" : "true"); }
  button.setAttribute("aria-expanded", state.moreOpen ? "true" : "false");
  document.body.classList.toggle("menu-open", state.moreOpen);
}

export function pageHeader(kicker, title, description) {
  return `<header class="page-header"><p class="eyebrow">${esc(kicker)}</p><h1 class="page-heading">${esc(title)}</h1><p class="page-description">${esc(description)}</p></header>`;
}

export function updateWorkspaceChrome() {
  const labels = {
    home: "Обзор", items: "Мои товары", operations: "Автоматизации", analytics: "Аналитика",
    crm: "Клиенты и чаты", delivery: "Автовыдача", tools: "Помощники продавца", wallet: "Кошелёк",
    competitors: "Конкуренты", plugins: "Поставщики и плагины", account: "Аккаунт и настройки"
  };
  const current = document.getElementById("topbar-current-view");
  if (current) current.textContent = labels[state.active] || "Рабочее пространство";
  const dashboard = state.bootstrap && state.bootstrap.dashboard ? state.bootstrap.dashboard : {};
  const walletAvailable = dashboard.wallet_history_available === true;
  document.querySelectorAll("[data-wallet-link]").forEach((element) => {
    element.hidden = !walletAvailable;
    element.style.display = walletAvailable ? "" : "none";
  });
  const connections = Array.isArray(dashboard.connections) ? dashboard.connections : [];
  const active = connections.find((row) => row && row.active);
  const status = String(dashboard.active_connection_status || (active && active.status) || "not_connected");
  const indicator = document.getElementById("topbar-connection-indicator");
  const label = document.getElementById("topbar-connection-label");
  if (indicator) indicator.dataset.state = status === "active" ? "connected" : status === "auth_failed" || status === "error" ? "error" : "disconnected";
  if (label) {
    label.textContent = active ? `${active.label || "Аккаунт Playerok"} · ${connectionStatus(active.status)}`
      : status === "auth_failed" ? "Нужно переподключить Playerok"
      : status === "error" ? "Ошибка подключения Playerok"
      : "Playerok не подключён";
  }
}

export function metric(label, value, modifier = "") {
  return `<article class="kpi ${modifier}"><div class="kpi-icon" aria-hidden="true">✦</div><div class="kpi-value">${esc(value)}</div><div class="kpi-label">${esc(label)}</div></article>`;
}

export function connectionRows(connections, interactive = false) {
  if (!connections || !connections.length) return `<div class="empty-state"><div class="empty-icon" aria-hidden="true">⌁</div><strong>Аккаунт Playerok ещё не подключён</strong><br>Подключите его через Telegram-бота — каталог и сделки появятся здесь.</div>`;
  return connections.map((connection) => `
    <div class="connection-row">
      <div><div class="connection-name">${esc(connection.label)} ${connection.active ? "· активный" : ""}</div><div class="connection-state">${esc(connectionStatus(connection.status))}</div></div>
      ${interactive && !connection.active && connection.status !== "disabled"
        ? `<button class="btn btn-quiet" data-connection-switch="${Number(connection.id)}">Сделать активным</button>`
        : `<span class="status-chip ${connection.status === "active" ? "success" : connection.status === "auth_failed" || connection.status === "error" ? "danger" : ""}">${connection.active ? "Активен" : connection.status === "active" ? "Подключён" : "Проверить"}</span>`}
    </div>`).join("");
}

// Действия точки входа (перезагрузка данных, навигация) регистрируются в app.js:
// ядро не импортирует экраны и точку входа, поэтому циклов импорта нет.
const appActions = new Map();
export function registerAppAction(name, fn) { appActions.set(name, fn); }
export function runAppAction(name, ...args) {
  const action = appActions.get(name);
  return action ? action(...args) : undefined;
}

export function bindConnectionSwitch() {
  document.querySelectorAll("[data-connection-switch]").forEach((button) => button.addEventListener("click", async () => {
    const connectionId = Number(button.dataset.connectionSwitch);
    if (!Number.isSafeInteger(connectionId) || connectionId <= 0 || switchingConnection) return;
    if (pendingWrites > 0) { toast("Дождитесь ответа на текущую операцию перед сменой аккаунта."); return; }
    switchingConnection = true;
    button.disabled = true;
    // Reset even if the switch times out: the server may already have switched.
    // No old previews, buyer selections, or active account forms remain actionable.
    resetWorkspace();
    if (view) {
      view.setAttribute("aria-busy", "true");
      view.innerHTML = '<section class="panel loading-card"><div class="loading-title">Проверяем активный аккаунт…</div></section>';
    }
    try {
      const result = await api("/api/accounts/active", { method: "POST", body: { connection_id: connectionId } });
      toast(result.message || "Аккаунт переключён.");
    } catch (error) {
      toast(error.message);
    } finally {
      try { await runAppAction("bootstrap"); }
      finally { switchingConnection = false; button.disabled = false; }
    }
  }));
}

export async function pollJob(jobId, container, label) {
  const current = beginRead(container);
  if (!current()) return;
  container.innerHTML = `<div class="job-status"><div class="loader"></div><div><strong>${esc(label)} выполняется</strong><div class="muted">Можно переключать разделы или закрыть Mini App. Статус операции сохранится на время работы сервера.</div></div></div>`;
  const start = Date.now();
  while (Date.now() - start < 45 * 60 * 1000) {
    await new Promise((resolve) => window.setTimeout(resolve, 1800));
    if (!current()) return;
    try {
      const job = await api(`/api/jobs/${encodeURIComponent(jobId)}`);
      if (!current()) return;
      if (job.status === "running") continue;
      const result = job.result || {};
      const message = result.message || (job.status === "succeeded" ? formatJobResult(result) : "Операция не завершена.");
      container.innerHTML = `<div class="${job.status === "succeeded" ? "success-panel" : "error-panel"}">${esc(message).replace(/\n/g, "<br>")}</div><button class="btn btn-quiet" data-refresh-operations>Обновить данные</button>`;
      container.querySelector("[data-refresh-operations]").addEventListener("click", () => { const refresh = retryHandlers.get("operations"); if (refresh) refresh(); });
      if (job.status !== "succeeded") toast("Проверьте карточку в Playerok перед повтором.");
      return;
    } catch (error) {
      if (!current()) return;
      container.innerHTML = `<div class="error-panel">Не удалось получить статус: ${esc(error.message)}. Не запускайте действие повторно, пока не проверите Playerok.</div>`;
      return;
    }
  }
  if (!current()) return;
  container.innerHTML = `<div class="error-panel">Превышено время ожидания панели. Проверьте статус товара в Playerok и журнал операций. Не повторяйте операцию вслепую.</div>`;
}

export function formatJobResult(result) {
  if (Array.isArray(result.verified)) return `Подтверждено: ${result.verified.length}. Не завершено: ${(result.failed || []).length}.`;
  return result.success ? "Операция выполнена." : "Операция завершена. Проверьте результат в Playerok.";
}

export function providerPage(rows, key, pageSize = 30) {
  const pages = Math.max(1, Math.ceil(rows.length / pageSize));
  const page = Math.min(pages, Math.max(1, Number(state.providerPages[key] || 1)));
  state.providerPages[key] = page;
  const start = (page - 1) * pageSize;
  return {
    items: rows.slice(start, start + pageSize), pages, page,
    footer: rows.length > pageSize ? `<div class="provider-pagination"><button class="btn btn-quiet" data-provider-page="${page - 1}" ${page <= 1 ? "disabled" : ""}>Назад</button><span class="muted">Страница ${page} из ${pages} · всего ${number(rows.length)}</span><button class="btn btn-quiet" data-provider-page="${page + 1}" ${page >= pages ? "disabled" : ""}>Далее</button></div>` : ""
  };
}

export function bindProviderPager(box, key, page, rerender) {
  box.querySelectorAll("[data-provider-page]").forEach(button => button.addEventListener("click", () => {
    state.providerPages[key] = Math.max(1, Number(button.dataset.providerPage || 1));
    rerender();
  }));
}
// Повторитель ошибки регистрируется экраном (см. registerRetry): так showError не тянет
// за собой модули экранов и остаётся в ядре.
const retryHandlers = new Map();

export function registerRetry(viewName, handler) { retryHandlers.set(viewName, handler); }

export function showError(container, message) {
  if (!container || container.isConnected === false) return;
  if (container) {
    container.setAttribute("aria-busy", "false");
    container.innerHTML = `<div class="error-panel" role="alert">${esc(message)}<div class="error-actions"><button class="btn btn-quiet" id="retry" type="button">Повторить</button></div></div>`;
  }
  const retry = container.querySelector("#retry");
  if (retry) retry.addEventListener("click", () => {
    const handler = retryHandlers.get(state.active) || retryHandlers.get("*");
    if (handler) handler();
  });
}

export function bindQuickNav() {
  document.querySelectorAll("[data-go]").forEach((button) => button.addEventListener("click", () => runAppAction("navigate", button.dataset.go)));
}
