(() => {
  "use strict";

  const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
  const initData = tg && typeof tg.initData === "string" ? tg.initData : "";
  const view = document.getElementById("view");
  const toastEl = document.getElementById("toast");
  const PROVIDER_DEFAULT_USD_RUB = 82.7937; // Bank of Russia official rate for 2026-12-12; editable in the UI.
  function readProviderComparePrefs() {
    const defaults = { rate: PROVIDER_DEFAULT_USD_RUB, fees: { resell: 0, fox: 0, yupay: 0, g2bulk: 0 }, fixed: { resell: 0, fox: 0, yupay: 0, g2bulk: 0 } };
    try {
      const stored = JSON.parse(window.localStorage.getItem("pa.providerComparePrefs") || "{}");
      return { rate: Number(stored.rate) > 0 ? Number(stored.rate) : defaults.rate,
        g2bulkCurrency: ["USD", "RUB"].includes(String(stored.g2bulkCurrency || "").toUpperCase()) ? String(stored.g2bulkCurrency).toUpperCase() : "",
        fees: { ...defaults.fees, ...(stored.fees || {}) }, fixed: { ...defaults.fixed, ...(stored.fixed || {}) } };
    } catch (_) { return defaults; }
  }
  const providerComparePrefs = readProviderComparePrefs();
  const state = { active: "home", moreOpen: false, bootstrap: null, items: [], itemPage: 1, itemStatus: "ALL", itemQuery: "", itemFolders: [], itemFavoritesOnly: false, itemFolderFilter: "", analytics: null, loading: false, relistPreview: null, recreatePreview: "", selectedItemIds: new Set(), crmTab: "buyers", buyerSearch: "", buyerSegmentFilter: "all", buyerSort: "spent", buyers: [], buyerHasMore: false, buyersTotal: 0, chats: [], chatCursor: null, chatHasNext: false, selectedChat: "", sellerReviews: [], sellerReviewsCursor: null, sellerReviewsHasNext: false, sellerTransactions: [], sellerTransactionsCursor: null, sellerTransactionsHasNext: false, sellerTransactionsTotal: null, sellerTransactionsInvalidCount: 0, sellerTransactionsFilter: "all", sellerTransactionsLoading: false, sellerTransactionsLoaded: false, sellerTransactionsError: "", sellerTransactionsErrorCode: "", sellerTransactionsFailedAppend: false, sellerTransactionsStale: false, sellerTransactionsWarning: "", kosellOfflineBuyers: [], kosellOfflineBuyerCursor: null, kosellOfflineGuardKeys: new Map(), kosellCatalog: null, kosellCatalogPage: 1, kosellCategory: "", yupayCatalog: null, yupayGame: "", yupayProduct: "", foxreloadCatalog: null, foxreloadCategories: [], foxreloadCategory: null, foxreloadLoadedProducts: [], resellcodesCatalog: null, resellcodesCategories: [], resellcodesOffers: null, resellcodesCategory: null, resellcodesLoadedOffers: [], g2bulkCatalog: null, providerPages: {}, providerComparisonData: null, providerComparisonRequest: 0,
    providerComparisonPage: 1, providerComparisonSearch: "", providerComparisonStatus: "all",
    providerComparisonType: "all", providerComparisonDelivery: "all", providerComparisonRegion: "all",
    providerComparisonGroupBy: "type_region_delivery", resellcodesOffersSearch: "" };

  if (tg) {
    try {
      tg.ready();
      tg.expand();
      tg.setHeaderColor("#080b14");
      tg.setBackgroundColor("#080b14");
      if (typeof tg.setBottomBarColor === "function") tg.setBottomBarColor("#080b14");
    } catch (_) { /* Older Telegram clients may not expose every cosmetic method. */ }
  }

  const esc = (value) => String(value == null ? "" : value).replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  })[char]);
  const number = (value) => {
    if (value == null || !Number.isFinite(Number(value))) return "—";
    return new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 0 }).format(Number(value));
  };
  const money = (value) => {
    if (value == null || !Number.isFinite(Number(value))) return "—";
    return `${new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 }).format(Number(value))} ₽`;
  };
  const date = (value) => {
    if (!value) return "нет данных";
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? esc(value) : parsed.toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit", year: "numeric" });
  };
  const timestamp = (value) => {
    if (!value) return "нет данных";
    const parsed = new Date(value);
    return Number.isNaN(parsed.getTime()) ? esc(value) : parsed.toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit" });
  };
  const statusClass = (value) => value === "APPROVED" ? "good" : value === "EXPIRED" || value === "PENDING_APPROVAL" || value === "PENDING_MODERATION" ? "warn" : value === "BLOCKED" || value === "DECLINED" ? "bad" : "";
  const makeRequestId = () => {
    if (window.crypto && typeof window.crypto.randomUUID === "function") return window.crypto.randomUUID();
    const bytes = new Uint8Array(16);
    if (window.crypto && typeof window.crypto.getRandomValues === "function") window.crypto.getRandomValues(bytes);
    else for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256);
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.from(bytes, (value) => value.toString(16).padStart(2, "0")).join("");
    return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
  };
  const statusName = (value) => ({ APPROVED: "Активен", DRAFT: "Черновик", EXPIRED: "Истёк", SOLD: "Продан", PENDING_APPROVAL: "Ожидает проверки", PENDING_MODERATION: "На модерации", DECLINED: "Отклонён", BLOCKED: "Заблокирован" })[value] || value || "Неизвестно";
  const connectionStatus = (value) => ({ active: "Подключён", pending: "Ожидает проверки", auth_failed: "Нужно переподключить", error: "Ошибка подключения", disabled: "Отключён" })[value] || "Неизвестно";
  const featureName = (value) => ({ items_list: "Каталог товаров", relist_expired: "Автоподнятие EXPIRED (повторная публикация)", sales_stats: "Статистика продаж", new_sales: "Уведомления о продажах", new_messages: "Уведомления о сообщениях", autoreply: "Автоответы", excel_export: "Экспорт Excel", excel_import_listing: "Выставление из Excel", edit_items: "Редактирование товаров", reconcile: "Сверка товаров", profit: "Учёт прибыли", auto_confirm: "Автоподтверждение", bulk_manage: "Массовое управление", automation_repeat: "Повторные автоматизации", auto_delivery: "Автовыдача", recreate_items: "Пересоздание карточек", competitor_prices: "Мониторинг конкурентов", operations_health: "Состояние операций", plugins: "Внешние плагины" })[value] || value;

  const isTransientHttpError = (error) => [502, 503, 504].includes(Number(error && error.status))
    || /HTTP\s*(502|503|504)|upstream_error/i.test(String(error && error.message || ""));

  async function api(path, options = {}) {
    if (!initData) throw new Error("Откройте панель через кнопку в Telegram-боте.");
    const method = options.method || "GET";
    const headers = { "Authorization": `tma ${initData}`, "Accept": "application/json" };
    if (options.body !== undefined) headers["Content-Type"] = "application/json";
    let response;
    const controller = new AbortController();
    const timeoutMs = Math.min(60000, Math.max(5000, Number(options.timeoutMs) || 30000));
    const timeout = window.setTimeout(() => controller.abort(), timeoutMs);
    try {
      response = await fetch(path, {
        method, cache: "no-store", credentials: "omit", headers,
        body: options.body === undefined ? undefined : JSON.stringify(options.body),
        signal: controller.signal
      });
    } catch (error) {
      if (error && error.name === "AbortError") {
        throw new Error("Сервер не ответил вовремя. Проверьте подключение и повторите запрос.");
      }
      throw new Error("Не удалось связаться с сервером Mini App. Проверьте интернет или доступность сервера.");
    } finally {
      window.clearTimeout(timeout);
    }
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error(data.message || `Сервер вернул HTTP ${response.status}.`);
      error.status = response.status;
      error.code = data.error || "";
      throw error;
    }
    return data;
  }

  async function apiUpload(path, formData) {
    if (!initData) throw new Error("Откройте панель через кнопку в Telegram-боте.");
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 60000);
    try {
      const response = await fetch(path, { method: "POST", cache: "no-store", credentials: "omit",
        headers: { "Authorization": `tma ${initData}`, "Accept": "application/json" }, body: formData, signal: controller.signal });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.message || `Сервер вернул HTTP ${response.status}.`);
      return data;
    } catch (error) {
      if (error && error.name === "AbortError") throw new Error("Загрузка заняла слишком много времени. Проверьте файл и повторите попытку.");
      if (error instanceof TypeError) throw new Error("Не удалось загрузить файл: проверьте интернет и доступность сервера.");
      throw error;
    } finally { window.clearTimeout(timeout); }
  }

  async function downloadListingTemplate(mode, optionIds = [], dataFields = {}) {
    if (!initData) { toast("Откройте панель через кнопку в Telegram-боте."); return; }
    const button = document.getElementById("listing-template");
    if (button) button.disabled = true;
    try {
      const gameId = document.getElementById("listing-game")?.value || "";
      const categoryId = document.getElementById("listing-category")?.value || "";
      const obtainingId = document.getElementById("listing-obtaining")?.value || "";
      if (!gameId || !categoryId || !obtainingId) {
        toast("Сначала выберите игру, категорию и способ получения по названиям.");
        return;
      }
      const ticket = await api("/api/listings/template-ticket", { method: "POST", body: {
        mode, game_id: gameId, category_id: categoryId, obtaining_id: obtainingId, option_ids: optionIds,
        data_fields: dataFields
      } });
      const url = `${window.location.origin}${ticket.url}`;
      const fileName = ticket.filename || (mode === "recreate" ? "playerok_recreate_template.xlsx" : "playerok_create_template.xlsx");
      const resultBox = document.getElementById("listing-upload-result");
      if (resultBox) resultBox.innerHTML = `<div class="success-panel">Шаблон подготовлен. Нажмите ссылку ниже — файл будет скачан в формате Excel.</div><a class="btn" href="${esc(url)}" download="${esc(fileName)}" rel="noopener">⬇ Скачать Excel-шаблон</a><div class="muted">Ссылка действует 15 минут и используется один раз. После скачивания заполните лист «Импорт» и выберите файл в этом разделе. Сам файл после скачивания не ограничен по сроку.</div>`;
      toast("Шаблон готов. Нажмите появившуюся ссылку «Скачать Excel-шаблон».");
    } catch (error) { toast(error.message || "Не удалось подготовить шаблон."); }
    finally { if (button) button.disabled = false; }
  }

  async function uploadListingWorkbook() {
    const file = document.getElementById("listing-workbook")?.files?.[0];
    const mode = document.getElementById("listing-upload-mode")?.value || "create";
    const box = document.getElementById("listing-upload-result");
    if (!file || !box) { toast("Выберите файл .xlsx."); return; }
    if (!file.name.toLowerCase().endsWith(".xlsx") || file.size > 5 * 1024 * 1024) { toast("Нужен обычный .xlsx до 5 МБ."); return; }
    const button = document.getElementById("listing-upload"); button.disabled = true;
    box.innerHTML = `<div class="muted">Проверяем файл и карточки…</div>`;
    try {
      const form = new FormData(); form.append("mode", mode); form.append("file", file, file.name);
      const result = await apiUpload("/api/listings/upload", form);
      const rows = (result.preview || []).map((row) => `<div class="metric-row"><span>${esc(row.name || `Строка ${row.row}`)} ${row.old_item_id ? `· старый ID ${esc(row.old_item_id)}` : ""}</span><strong>${row.price == null ? "Цена из файла" : money(row.price)}</strong></div>`).join("");
      box.innerHTML = `<div class="success-panel">${esc(result.message)}<br>Позиций: ${number(result.count)}</div>${rows}<div class="action-row"><button id="listing-upload-confirm" class="btn">Подтвердить операцию</button><button id="listing-upload-cancel" class="btn btn-quiet">Отмена</button></div><div class="muted">Токен одноразовый, payload хранится зашифрованно и истечёт через 15 минут.</div>`;
      document.getElementById("listing-upload-confirm").addEventListener("click", async () => {
        const confirmButton = document.getElementById("listing-upload-confirm"); confirmButton.disabled = true;
        try {
          const job = await api("/api/listings/confirm", { method: "POST", body: { confirmation_token: result.confirmation_token } });
          await pollJob(job.job_id, box, mode === "recreate" ? "Пересоздание из Excel" : "Создание черновиков из Excel");
          const input = document.getElementById("listing-workbook"); if (input) input.value = "";
        } catch (error) { confirmButton.disabled = false; toast(error.message); }
      });
      document.getElementById("listing-upload-cancel").addEventListener("click", async (event) => {
        event.currentTarget.disabled = true;
        try { const cancelled = await api("/api/listings/cancel", { method: "POST", body: { confirmation_token: result.confirmation_token } }); box.innerHTML = `<div class="muted">${esc(cancelled.message)}</div>`; }
        catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
      });
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
    finally { button.disabled = false; }
  }

  function toast(text) {
    toastEl.textContent = text;
    toastEl.classList.add("show");
    window.setTimeout(() => toastEl.classList.remove("show"), 2400);
  }

  function closeMoreMenu() {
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

  function setActiveNav(name) {
    state.active = name;
    const primary = ["home", "items", "operations", "analytics", "crm"];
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

  function toggleMoreMenu(force) {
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

  function pageHeader(kicker, title, description) {
    return `<header class="page-header"><div class="eyebrow">${esc(kicker)}</div><h1 class="page-heading">${esc(title)}</h1><p class="page-description">${esc(description)}</p></header>`;
  }

  function updateWorkspaceChrome() {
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

  function metric(label, value, modifier = "") {
    return `<article class="kpi ${modifier}"><div class="kpi-icon">✦</div><div class="kpi-value">${esc(value)}</div><div class="kpi-label">${esc(label)}</div></article>`;
  }

  function connectionRows(connections, interactive = false) {
    if (!connections || !connections.length) return `<div class="empty-state"><div class="empty-icon">⌁</div>Аккаунт Playerok ещё не подключён.<br>Подключите его через Telegram-бота.</div>`;
    return connections.map((connection) => `
      <div class="connection-row">
        <div><div class="connection-name">${esc(connection.label)} ${connection.active ? "· активный" : ""}</div><div class="connection-state">${esc(connectionStatus(connection.status))}</div></div>
        ${interactive && !connection.active && connection.status !== "disabled"
          ? `<button class="btn btn-quiet" data-connection-switch="${Number(connection.id)}">Сделать активным</button>`
          : `<span class="status-chip ${connection.status === "active" ? "success" : connection.status === "auth_failed" || connection.status === "error" ? "danger" : ""}">${connection.active ? "АКТИВЕН" : connection.status === "active" ? "ПОДКЛЮЧЁН" : "ПРОВЕРИТЬ"}</span>`}
      </div>`).join("");
  }

  function bindConnectionSwitch() {
    document.querySelectorAll("[data-connection-switch]").forEach((button) => button.addEventListener("click", async () => {
      const connectionId = Number(button.dataset.connectionSwitch);
      if (!Number.isSafeInteger(connectionId) || connectionId <= 0) return;
      button.disabled = true;
      try {
        const result = await api("/api/accounts/active", { method: "POST", body: { connection_id: connectionId } });
        toast(result.message || "Аккаунт переключён.");
        await bootstrap();
      } catch (error) { toast(error.message); button.disabled = false; }
    }));
  }

  function renderHome() {
    const data = state.bootstrap.dashboard;
    const user = state.bootstrap.user;
    const sales = data.sales;
    const plan = data.plan || "БЕЗ ПОДПИСКИ";
    const name = user.first_name || "продавец";
    view.innerHTML = `
      ${pageHeader("ОБЗОР МАГАЗИНА", "Панель управления", "Ваш магазин Playerok — под контролем. Данные поступают из подключённого аккаунта.")}
      <section class="panel hero-panel">
        <div class="hero-row"><div><div class="eyebrow">ВАШ МАГАЗИН</div><div class="hero-greeting">Привет, ${esc(name)}.</div><div class="hero-copy">Все основные инструменты продавца собраны в одном рабочем пространстве.</div></div><span class="plan-chip">${esc(plan)}</span></div>
      </section>
      <div class="section-head"><div class="section-title">Показатели магазина</div><div class="section-note">За всё время · по данным синхронизации</div></div>
      <div class="kpi-grid">
        ${metric("Подтверждённые продажи", sales ? number(sales.confirmed_count) : (data.stats_visible ? "Недоступно" : "Отключено"), "")}
        ${metric("Выручка", sales ? money(sales.revenue) : (data.stats_visible ? "Недоступно" : "Отключено"), "kpi-cyan")}
        ${metric("Ожидают подтверждения", sales ? number(sales.waiting_count) : (data.stats_visible ? "Недоступно" : "Отключено"), "kpi-violet")}
        ${metric("В заморозке", sales && sales.frozen_balance != null ? money(sales.frozen_balance) : (data.stats_visible ? "Недоступно" : "Отключено"), "kpi-green")}
      </div>
      ${sales && data.sales_sync_state !== "done" ? `<div class="section-note" style="margin:9px 3px 0">История сделок ещё загружается. Накопительные показатели могут быть неполными.</div>` : ""}
      ${sales?.balance_at ? `<div class="section-note" style="margin:6px 3px 0">Баланс обновлён: ${esc(timestamp(sales.balance_at))}. Если Playerok временно недоступен, показывается последний сохранённый снимок.</div>` : sales && sales.frozen_balance == null ? `<div class="section-note" style="margin:6px 3px 0">Снимок баланса ещё не получен. Сумма не подменяется расчётом по активным сделкам.</div>` : ""}
      <div class="home-grid">
        <div>
          <div class="section-head"><div class="section-title">Быстрый доступ</div><div class="section-note">Частые действия</div></div>
          <div class="quick-grid">
            <button class="quick-action" data-go="items"><span class="symbol">▦</span><span><strong>Мои товары</strong><small>Каталог и статусы</small></span></button>
            <button class="quick-action" data-go="operations"><span class="symbol">⚙</span><span><strong>Автоматизации</strong><small>Цены, правила и очередь задач</small></span></button>
            <button class="quick-action" data-go="delivery"><span class="symbol">⇧</span><span><strong>Автовыдача</strong><small>Шаблоны и лимиты</small></span></button>
            <button class="quick-action" data-go="analytics"><span class="symbol">⌁</span><span><strong>Аналитика</strong><small>Просмотры и сделки</small></span></button>
            <button class="quick-action" data-go="competitors"><span class="symbol">↗</span><span><strong>Конкуренты</strong><small>Цены и рекомендации</small></span></button>
            <button class="quick-action" data-go="account"><span class="symbol">◉</span><span><strong>Аккаунт</strong><small>Подключение и настройки</small></span></button>
            <button class="quick-action" data-go="plugins"><span class="symbol">⌬</span><span><strong>Поставщики</strong><small>Каталоги и сравнение цен</small></span></button>
            ${data.wallet_history_available ? `<button class="quick-action wallet-quick-action" data-go="wallet"><span class="symbol">₽</span><span><strong>Кошелёк</strong><small>Пополнения и списания</small></span></button>` : ""}
          </div>
        </div>
        <div>
          <div class="section-head"><div class="section-title">Подключение</div><div class="section-note">Состояние аккаунтов</div></div>
          <section class="panel">${connectionRows(data.connections)}</section>
        </div>
      </div>`;
    bindQuickNav();
  }

  function renderItems() {
    const features = new Set(state.bootstrap.dashboard.features || []);
    const listingModes = `${features.has("excel_import_listing") ? `<option value="create">Создать черновики из Excel</option>` : ""}${features.has("recreate_items") ? `<option value="recreate">Пересоздать товары из Excel</option>` : ""}`;
    view.innerHTML = `
      ${pageHeader("КАТАЛОГ", "Мои товары", "Каталог, локальный анализ карточек, пакетный импорт и безопасное редактирование.")}
      <div class="toolbar"><input id="item-search" class="field" type="search" placeholder="Поиск на текущей странице…" value="${esc(state.itemQuery)}" aria-label="Поиск по карточкам"><select id="item-status" class="field select-field" aria-label="Фильтр статуса"><option value="ALL">Все статусы</option><option value="APPROVED">Активные</option><option value="DRAFT">Черновики</option><option value="EXPIRED">Истёкшие</option><option value="SOLD">Проданные</option><option value="PENDING_APPROVAL">На проверке</option><option value="PENDING_MODERATION">Модерация</option><option value="DECLINED">Отклонённые</option><option value="BLOCKED">Заблокированные</option></select><select id="item-folder-filter" class="field select-field" aria-label="Фильтр папки"><option value="">Все папки</option></select><label class="muted" style="display:flex;align-items:center;gap:7px;white-space:nowrap"><input id="item-favorites-only" type="checkbox" ${state.itemFavoritesOnly ? "checked" : ""}> ⭐ Избранное</label></div>
      ${listingModes ? `<section class="panel section-spaced"><div class="section-title">📄 Создание / безопасное пересоздание из Excel (.xlsx)</div><p class="muted"><strong>Выберите, в какую игру и категорию создавать товары:</strong> найдите игру, затем категорию и способ получения по понятным названиям. Их технические ID бот подставит в шаблон сам — вручную искать и копировать ID не нужно.</p><div class="bulk-form"><label>Поиск игры Playerok<input id="listing-game-search" class="field" maxlength="100" placeholder="Например, PUBG Mobile"></label><button id="listing-game-search-btn" class="btn btn-quiet">Найти игру</button></div><div class="bulk-form"><label>Игра<select id="listing-game" class="field select-field" disabled><option value="">Сначала найдите игру</option></select></label><label>Категория<select id="listing-category" class="field select-field" disabled><option value="">Сначала выберите игру</option></select></label><label>Способ получения<select id="listing-obtaining" class="field select-field" disabled><option value="">Сначала выберите категорию</option></select></label></div><div id="listing-option-fields"></div><div id="listing-data-fields"></div><p class="muted"><strong>Что делать с файлом:</strong> скачайте его → откройте лист «Импорт» → одна строка = один товар → заполните название, цену и описание → загрузите файл обратно. Категория, способ получения, параметры и введённые обязательные поля сохраняются в шаблоне; ID спрятаны в служебной вкладке. Если потребуется, значения в столбце «Данные товара» можно изменить отдельно для каждой строки. Листы «Инструкция», «Пример строки» и «Примеры JSON» только для пояснения.</p><div class="toolbar"><select id="listing-upload-mode" class="field select-field">${listingModes}</select><input id="listing-workbook" class="field" type="file" accept=".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"></div><div class="action-row"><button id="listing-template" class="btn btn-quiet" disabled>Скачать готовый шаблон</button><button id="listing-upload" class="btn">Проверить заполненный файл</button></div><p class="muted">Загрузка сначала показывает предпросмотр. Создание черновиков или пересоздание старых карточек начинается только после отдельного подтверждения.</p><div id="listing-upload-result" class="operation-result"></div></section>` : ""}
      <div id="items-results"><section class="panel loading-card"><div class="loader"></div><div class="loading-title">Загружаем каталог</div></section></div>`;
    const select = document.getElementById("item-status");
    select.value = state.itemStatus;
    select.addEventListener("change", () => { state.itemStatus = select.value; state.itemPage = 1; loadItems(); });
    const search = document.getElementById("item-search");
    search.addEventListener("input", () => { state.itemQuery = search.value; paintItems(); });
    document.getElementById("item-favorites-only").addEventListener("change", (event) => {
      state.itemFavoritesOnly = event.currentTarget.checked; paintItems();
    });
    document.getElementById("item-folder-filter").addEventListener("change", (event) => {
      state.itemFolderFilter = event.currentTarget.value; paintItems();
    });
    const listingMode = document.getElementById("listing-upload-mode");
    if (listingMode) {
      const gameSearch = document.getElementById("listing-game-search");
      const gameSelect = document.getElementById("listing-game");
      const categorySelect = document.getElementById("listing-category");
      const obtainingSelect = document.getElementById("listing-obtaining");
      const optionFields = document.getElementById("listing-option-fields");
      const dataFieldsBox = document.getElementById("listing-data-fields");
      const templateButton = document.getElementById("listing-template");
      let availableListingOptions = [];
      let availableListingDataFields = [];
      let listingDataFieldsLoaded = false;
      const optionGroups = () => {
        const groups = new Map();
        availableListingOptions.forEach((option) => {
          const key = option.field || option.group || option.id;
          if (!groups.has(key)) groups.set(key, []);
          groups.get(key).push(option);
        });
        return groups;
      };
      const selectedOptionIds = () => {
        const ids = Array.from(optionFields.querySelectorAll("[data-listing-option-id]:checked"))
          .map((input) => input.dataset.listingOptionId);
        optionFields.querySelectorAll("select[data-listing-option-group]").forEach((select) => {
          if (select.value) ids.push(select.value);
        });
        return [...new Set(ids)];
      };
      const selectedListingDataValues = () => {
        const values = {};
        dataFieldsBox.querySelectorAll("[data-listing-data-field-id]").forEach((control) => {
          const value = String(control.value || "");
          if (value.trim()) values[control.dataset.listingDataFieldId] = value;
        });
        return values;
      };
      const updateTemplateAvailability = () => {
        const selected = new Set(selectedOptionIds());
        const requiredGroupsSelected = Array.from(optionGroups().entries()).every(([group, rows]) => {
          if ((rows[0]?.type || "").toUpperCase() !== "SELECTOR") return true;
          return rows.some((row) => selected.has(row.id));
        });
        const values = selectedListingDataValues();
        const requiredDataFieldsFilled = listingDataFieldsLoaded && availableListingDataFields.every(
          (field) => !field.required || String(values[field.id] || "").trim()
        );
        templateButton.disabled = !(gameSelect.value && categorySelect.value && obtainingSelect.value
          && requiredGroupsSelected && requiredDataFieldsFilled);
      };
      const resetOptionFields = (message = "") => {
        availableListingOptions = [];
        optionFields.innerHTML = message ? `<div class="muted">${esc(message)}</div>` : "";
      };
      const resetDataFields = (message = "") => {
        availableListingDataFields = [];
        listingDataFieldsLoaded = false;
        dataFieldsBox.innerHTML = message ? `<div class="muted">${esc(message)}</div>` : "";
      };
      const renderDataFields = (rows) => {
        availableListingDataFields = Array.isArray(rows) ? rows.filter(
          (row) => row && row.id && row.label && ["INPUT", "TEXTAREA"].includes(String(row.input_type || "INPUT").toUpperCase())
        ) : [];
        listingDataFieldsLoaded = true;
        if (!availableListingDataFields.length) {
          dataFieldsBox.innerHTML = `<div class="muted">Для выбранного способа получения дополнительных данных товара не требуется.</div>`;
          updateTemplateAvailability();
          return;
        }
        dataFieldsBox.innerHTML = `<div class="section-title" style="margin:12px 0 8px">Данные аккаунта / обязательные поля</div>` +
          availableListingDataFields.map((field) => {
            const required = Boolean(field.required);
            const input = String(field.input_type || "INPUT").toUpperCase() === "TEXTAREA"
              ? `<textarea class="field" rows="3" maxlength="10000" data-listing-data-field-id="${esc(field.id)}" placeholder="${required ? "Обязательное поле" : "Необязательно"}"></textarea>`
              : `<input class="field" type="text" maxlength="10000" data-listing-data-field-id="${esc(field.id)}" placeholder="${required ? "Обязательное поле" : "Необязательно"}">`;
            return `<label class="field-label">${esc(field.label)}${required ? " <span aria-hidden=\"true\">*</span>" : ""}${input}</label>`;
          }).join("") +
          `<p class="muted">Поля со звёздочкой обязательны. Введённые значения будут записаны в Excel-шаблон и применены к строкам, где столбец «Данные товара» оставлен пустым.</p>`;
        dataFieldsBox.querySelectorAll("input, textarea").forEach((control) => control.addEventListener("input", updateTemplateAvailability));
        updateTemplateAvailability();
      };
      const renderOptionFields = (rows) => {
        availableListingOptions = Array.isArray(rows) ? rows.filter((row) => row && row.id && row.label) : [];
        const groups = optionGroups();
        if (!groups.size) {
          optionFields.innerHTML = `<div class="muted">Для этой категории дополнительные параметры не требуются.</div>`;
          updateTemplateAvailability();
          return;
        }
        optionFields.innerHTML = `<div class="section-title" style="margin:12px 0 8px">Параметры категории</div>` +
          Array.from(groups.entries()).map(([_field, items], index) => {
            const group = items[0]?.group || "Дополнительные параметры";
            const type = (items[0]?.type || "").toUpperCase();
            const multiple = Boolean(items[0]?.multiple);
            if (type === "SELECTOR" && items.length === 1) {
              return `<input type="checkbox" hidden checked data-listing-option-id="${esc(items[0].id)}">`;
            }
            if (type === "SWITCH" || (type === "SELECTOR" && multiple)) {
              return `<div class="workflow-step"><strong>${esc(group)}</strong><div class="stack-list">${items.map((item) =>
                `<label class="field-label"><input type="checkbox" data-listing-option-id="${esc(item.id)}"> ${esc(item.label)}</label>`).join("")}</div></div>`;
            }
            return `<label class="field-label">${esc(group)}<select class="field select-field" data-listing-option-group="${index}"><option value="">Выберите ${esc(group.toLowerCase())}</option>${items.map((item) =>
              `<option value="${esc(item.id)}">${esc(item.label)}</option>`).join("")}</select></label>`;
          }).join("") + `<p class="muted">Выбранные параметры (например, плейс, количество или регион) будут сохранены в Excel-шаблоне.</p>`;
        optionFields.querySelectorAll("input, select").forEach((control) => control.addEventListener("change", updateTemplateAvailability));
        updateTemplateAvailability();
      };
      const resetCatalogSelect = (select, label) => {
        select.innerHTML = `<option value="">${label}</option>`;
        select.disabled = true;
      };
      const searchCatalogGames = async () => {
        const query = gameSearch.value.trim();
        if (query.length < 2) { toast("Введите хотя бы 2 символа названия игры."); return; }
        const searchButton = document.getElementById("listing-game-search-btn");
        searchButton.disabled = true;
        gameSelect.innerHTML = `<option value="">Ищем игры…</option>`;
        gameSelect.disabled = true;
        resetCatalogSelect(categorySelect, "Сначала выберите игру");
        resetCatalogSelect(obtainingSelect, "Сначала выберите категорию");
        resetOptionFields();
        resetDataFields();
        updateTemplateAvailability();
        try {
          const data = await api(`/api/listing-catalog/games?q=${encodeURIComponent(query)}&mode=${encodeURIComponent(listingMode.value)}`);
          const rows = data.items || [];
          gameSelect.innerHTML = `<option value="">${rows.length ? "Выберите игру из найденных" : "Игры не найдены"}</option>` + rows.map((game) =>
            `<option value="${esc(game.id)}">${esc(game.name)}</option>`).join("");
          gameSelect.disabled = !rows.length;
          if (!rows.length) toast("Игры не найдены. Попробуйте другое название.");
          else toast(`Найдено игр: ${rows.length}.`);
        } catch (error) {
          gameSelect.innerHTML = `<option value="">Не удалось выполнить поиск</option>`;
          toast(error.message || "Не удалось загрузить список игр.");
        } finally { searchButton.disabled = false; }
      };
      document.getElementById("listing-game-search-btn").addEventListener("click", searchCatalogGames);
      gameSearch.addEventListener("keydown", (event) => {
        if (event.key === "Enter") { event.preventDefault(); searchCatalogGames(); }
      });
      gameSelect.addEventListener("change", async () => {
        resetCatalogSelect(categorySelect, "Загружаем категории…");
        resetCatalogSelect(obtainingSelect, "Сначала выберите категорию");
        resetOptionFields();
        resetDataFields();
        updateTemplateAvailability();
        if (!gameSelect.value) return;
        try {
          const data = await api(`/api/listing-catalog/games/${encodeURIComponent(gameSelect.value)}/categories?mode=${encodeURIComponent(listingMode.value)}`);
          const rows = data.items || [];
          categorySelect.innerHTML = `<option value="">Выберите категорию</option>` + rows.map((row) =>
            `<option value="${esc(row.id)}">${esc(row.label || row.name)}</option>`).join("");
          categorySelect.disabled = !rows.length;
          if (!rows.length) toast("Для этой игры Playerok не вернул категории.");
        } catch (error) { resetCatalogSelect(categorySelect, "Не удалось загрузить категории"); toast(error.message); }
      });
      categorySelect.addEventListener("change", async () => {
        resetCatalogSelect(obtainingSelect, "Загружаем способы получения…");
        resetOptionFields("Загружаем параметры категории…");
        resetDataFields("Выберите способ получения — загрузим обязательные поля товара.");
        updateTemplateAvailability();
        if (!categorySelect.value) return;
        try {
          const categoryId = encodeURIComponent(categorySelect.value);
          const mode = encodeURIComponent(listingMode.value);
          const [obtainingData, optionsData] = await Promise.all([
            api(`/api/listing-catalog/categories/${categoryId}/obtaining?mode=${mode}`),
            api(`/api/listing-catalog/categories/${categoryId}/options?mode=${mode}`),
          ]);
          const rows = obtainingData.items || [];
          obtainingSelect.innerHTML = `<option value="">Выберите способ получения</option>` + rows.map((row) =>
            `<option value="${esc(row.id)}">${esc(row.name)}</option>`).join("");
          obtainingSelect.disabled = !rows.length;
          renderOptionFields(optionsData.items || []);
          if (!rows.length) toast("Для категории не найден способ получения.");
        } catch (error) {
          resetCatalogSelect(obtainingSelect, "Не удалось загрузить способы получения");
          resetOptionFields(`Не удалось загрузить параметры: ${error.message || "ошибка каталога"}`);
          toast(error.message);
        }
        updateTemplateAvailability();
      });
      obtainingSelect.addEventListener("change", async () => {
        resetDataFields(obtainingSelect.value ? "Загружаем обязательные поля товара…" : "");
        updateTemplateAvailability();
        if (!obtainingSelect.value || !categorySelect.value) return;
        try {
          const categoryId = encodeURIComponent(categorySelect.value);
          const obtainingId = encodeURIComponent(obtainingSelect.value);
          const mode = encodeURIComponent(listingMode.value);
          const data = await api(`/api/listing-catalog/categories/${categoryId}/data-fields?obtaining_id=${obtainingId}&mode=${mode}`);
          renderDataFields(data.items || []);
        } catch (error) {
          resetDataFields(`Не удалось загрузить обязательные поля: ${error.message || "ошибка каталога"}`);
          updateTemplateAvailability();
          toast(error.message || "Не удалось загрузить обязательные поля товара.");
        }
      });
      listingMode.addEventListener("change", () => {
        resetCatalogSelect(gameSelect, "Найдите игру заново для выбранного режима");
        resetCatalogSelect(categorySelect, "Сначала выберите игру");
        resetCatalogSelect(obtainingSelect, "Сначала выберите категорию");
        resetOptionFields();
        resetDataFields();
        updateTemplateAvailability();
      });
      templateButton.addEventListener("click", () => downloadListingTemplate(
        listingMode.value, selectedOptionIds(), selectedListingDataValues()
      ));
      document.getElementById("listing-upload").addEventListener("click", uploadListingWorkbook);
    }
    loadItems();
  }

  function paintItems() {
    const container = document.getElementById("items-results");
    if (!container) return;
    const needle = state.itemQuery.trim().toLocaleLowerCase("ru-RU");
    const items = state.items.filter((item) => (!state.itemFavoritesOnly || item.favorite)
      && (!state.itemFolderFilter || (item.folder || "") === state.itemFolderFilter)
      && (!needle || item.name.toLocaleLowerCase("ru-RU").includes(needle)
        || item.id.toLocaleLowerCase().includes(needle)
        || (item.folder || "").toLocaleLowerCase("ru-RU").includes(needle)
        || (item.note || "").toLocaleLowerCase("ru-RU").includes(needle)
        || (item.tags || []).some((tag) => String(tag).toLocaleLowerCase("ru-RU").includes(needle))));
    const totalText = state.itemsMeta && state.itemsMeta.total != null ? ` · Всего ${number(state.itemsMeta.total)}` : "";
    const canEditPrice = state.bootstrap.dashboard.features.includes("edit_items");
    const canBulk = state.bootstrap.dashboard.features.includes("bulk_manage");
    const canPromote = state.bootstrap.dashboard.features.includes("edit_items");
    const canSelect = canBulk || canPromote;
    const cards = items.map((item) => `
      <article class="product-card">
        ${canSelect ? `<label class="item-select"><input type="checkbox" data-select-item="${esc(item.id)}" ${state.selectedItemIds.has(item.id) ? "checked" : ""} ${!state.selectedItemIds.has(item.id) && state.selectedItemIds.size >= 50 ? "disabled" : ""}> Выбрать для массового действия</label>` : ""}
        <div class="product-title-row"><div class="product-title">${esc(item.name)}</div><div class="product-price">${money(item.price)}</div></div>
        <div class="product-meta"><span class="tag ${statusClass(item.status)}">${esc(statusName(item.status))}</span><span>◉ ${item.views == null ? "Просмотры: нет данных" : `${number(item.views)} просмотров`}</span><span>↗ ${item.deals == null ? "Сделки: нет данных" : `${number(item.deals)} сделок`}</span>${item.favorite ? "<span class='tag good'>Избранное</span>" : ""}</div>
        <div class="product-foot"><span>ID: ${esc(item.id)}</span><span>Создан: ${date(item.created_at)}</span></div>
        <div class="product-foot"><span>Опубликован: ${date(item.published_at)}</span><span>📁 ${esc(item.folder || "Без папки")}</span></div>
        ${item.tags?.length ? `<div class="product-foot">${item.tags.map((tag) => `<span class="tag">${esc(tag)}</span>`).join(" ")}</div>` : ""}
        <details class="item-organizer"><summary>Мои метки товара · папка, теги, заметка</summary><p class="muted">Это ваши внутренние метки только в Mini App. Они не меняют объявление Playerok и не видны покупателям. Папка — одна группа (например, «Аккаунты»). Теги — несколько коротких признаков через запятую (например, «PUBG, UC, готов к выдаче»); по ним можно найти товар поиском. Заметка — личное напоминание.</p>
          <div class="bulk-form"><input class="field" data-org-folder list="item-folder-suggestions" maxlength="40" value="${esc(item.folder || "")}" placeholder="Папка, например Аккаунты">
          <input class="field" data-org-tags maxlength="384" value="${esc((item.tags || []).join(", "))}" placeholder="Например: PUBG, UC, готов к выдаче (до 12)"></div>
          <textarea class="field" data-org-note rows="2" maxlength="300" placeholder="Личная заметка">${esc(item.note || "")}</textarea>
          <label class="muted" style="display:flex;align-items:center;gap:8px;margin:8px 0"><input type="checkbox" data-org-favorite ${item.favorite ? "checked" : ""}> ⭐ В избранном</label>
          <button class="btn btn-quiet" data-org-save="${esc(item.id)}">Сохранить организацию</button>
        </details>
        ${canEditPrice && item.price != null ? `<div class="price-editor"><input class="field price-input" id="price-${esc(item.id)}" type="number" min="1" max="1000000000" step="1" value="${esc(item.price)}" aria-label="Новая цена"><button class="btn" data-price-save="${esc(item.id)}">Поставить цену</button></div>` : ""}
        ${state.bootstrap.dashboard.features.includes("profit") ? `<div class="price-editor"><input class="field" data-item-cost="${esc(item.id)}" type="number" min="0" max="1000000000000" step="0.01" value="${item.cost_price == null ? "" : esc(item.cost_price)}" placeholder="СЕБЕСТОИМОСТЬ ЗАКУПКИ, ₽"><button class="btn btn-quiet" data-cost-save="${esc(item.id)}">Сохранить себестоимость</button></div><div class="muted">СЮДА укажите, сколько вам обошёлся именно этот товар (закупка/создание), а не цену продажи. Значение сохраняется отдельно для карточки и используется для расчёта прибыли. Пустое поле и сохранение удалят себестоимость.</div>` : ""}
        <div class="action-row"><button class="btn btn-quiet" data-item-stats="${esc(item.id)}">Отзывы и рейтинг товара</button><button class="btn btn-quiet" data-card-review="${esc(item.id)}">Анализ текста карточки</button>${item.status === "APPROVED" ? `<button class="btn btn-quiet" data-promotion-options="${esc(item.id)}">Тарифы продвижения</button>` : ""}</div><div class="operation-result" data-item-stats-box="${esc(item.id)}"></div><div class="operation-result" data-card-review-box="${esc(item.id)}"></div><div class="operation-result" data-promotion-box="${esc(item.id)}"></div>
      </article>`).join("");
    container.innerHTML = `
      <div class="section-head" style="margin-top:0"><div class="section-title">Каталог <span class="section-note">${state.items.length} загружено${totalText}</span></div><button id="refresh-items" class="btn btn-quiet">Обновить</button></div>
      ${canBulk ? `<section class="panel bulk-toolbar"><div class="section-title">🧰 Массовое управление</div><div class="muted">Можно выбрать до 50 своих карточек за один пакет. Переключайте страницы — выбранные товары остаются отмеченными. Сначала бот покажет, что именно изменится; запись начнётся только после подтверждения, каждый товар перепроверяется.</div><div class="muted" style="margin-top:7px">Выбрано: <strong>${state.selectedItemIds.size} / 50</strong></div><div class="bulk-form"><select id="bulk-field" class="field select-field"><option value="price">Цена</option><option value="name">Название</option><option value="description">Описание</option></select><input id="bulk-value" class="field" type="text" maxlength="10000" placeholder="Новое значение"><button id="bulk-preview" class="btn" ${state.selectedItemIds.size === 0 ? "disabled" : ""}>Предпросмотр изменений</button></div><div id="bulk-preview-box" class="operation-result"></div></section>` : ""}
      ${canPromote ? `<section class="panel bulk-toolbar"><div class="section-title">🚀 Массовое продвижение карточек</div><p class="muted">Выберите до 50 активных карточек выше. Бот найдёт общий тариф, покажет стоимость по каждой карточке и общую сумму. До отдельного подтверждения списаний нет. Это разовый запуск; автоматическое повторное платное продвижение не включается.</p><div class="muted">Выбрано: <strong>${state.selectedItemIds.size} / 50</strong></div><button id="bulk-promotion-preview" class="btn" ${state.selectedItemIds.size === 0 ? "disabled" : ""}>Проверить тарифы и сумму</button><div id="bulk-promotion-box" class="operation-result"></div></section>` : ""}
      <datalist id="item-folder-suggestions">${state.itemFolders.map((folder) => `<option value="${esc(folder)}"></option>`).join("")}</datalist>
      ${cards ? `<div class="product-list">${cards}</div>` : `<div class="empty-state"><div class="empty-icon">▦</div>${needle ? "На текущей странице совпадений нет. Переключите страницу или очистите поиск." : "На этой странице карточек нет."}</div>`}
      <div class="pager"><button id="prev-page" class="btn btn-quiet" ${!state.itemsMeta || !state.itemsMeta.has_previous ? "disabled" : ""}>← Назад</button><span class="muted">Страница ${state.itemsMeta ? state.itemsMeta.page : state.itemPage}</span><button id="next-page" class="btn" ${!state.itemsMeta || !state.itemsMeta.has_next ? "disabled" : ""}>Далее →</button></div>
      <div class="muted" style="margin:10px 3px 0">Зачем очередь цен: она выполняет изменения по одному и защищает от конфликтов. Перед записью бот перечитывает цену на Playerok; если вы уже поменяли её вручную, устаревший запрос отменится, а не затрёт новое значение. Это не платная услуга и не комиссия. Статус — «Управление → Смены цен».</div>`;
    document.getElementById("prev-page").addEventListener("click", () => { state.itemPage = Math.max(1, state.itemPage - 1); loadItems(); });
    document.getElementById("next-page").addEventListener("click", () => { state.itemPage += 1; loadItems(); });
    document.getElementById("refresh-items").addEventListener("click", () => loadItems());
    container.querySelectorAll("[data-select-item]").forEach((checkbox) => checkbox.addEventListener("change", () => {
      if (checkbox.checked) {
        if (state.selectedItemIds.size >= 50) { checkbox.checked = false; toast("Можно выбрать не более 50 товаров."); return; }
        state.selectedItemIds.add(checkbox.dataset.selectItem);
      } else state.selectedItemIds.delete(checkbox.dataset.selectItem);
      paintItems();
    }));
    container.querySelectorAll("[data-org-save]").forEach((button) => button.addEventListener("click", async () => {
      const card = button.closest(".product-card");
      const item = state.items.find((row) => row.id === button.dataset.orgSave);
      if (!card || !item) return;
      const tags = (card.querySelector("[data-org-tags]")?.value || "").split(",").map((tag) => tag.trim()).filter(Boolean).slice(0, 12);
      if (tags.some((tag) => tag.length > 32)) { toast("Каждый тег — максимум 32 символа."); return; }
      const payload = {
        name: item.name,
        folder: card.querySelector("[data-org-folder]")?.value || "",
        tags,
        note: card.querySelector("[data-org-note]")?.value || "",
        favorite: Boolean(card.querySelector("[data-org-favorite]")?.checked),
      };
      button.disabled = true;
      try {
        const saved = await api(`/api/items/${encodeURIComponent(item.id)}/organization`, { method: "PATCH", body: payload });
        Object.assign(item, saved.item || {});
        const organization = await api("/api/items/organization").catch(() => null);
        if (organization && Array.isArray(organization.folders)) {
          state.itemFolders = organization.folders.map((row) => row.folder).filter(Boolean);
        }
        const folderSelect = document.getElementById("item-folder-filter");
        if (folderSelect) {
          folderSelect.innerHTML = `<option value="">Все папки</option>${state.itemFolders.map((folder) => `<option value="${esc(folder)}">${esc(folder)}</option>`).join("")}`;
          folderSelect.value = state.itemFolderFilter;
          if (folderSelect.value !== state.itemFolderFilter) state.itemFolderFilter = "";
        }
        toast(saved.message || "Карточка обновлена.");
        paintItems();
      } catch (error) { toast(error.message); button.disabled = false; }
    }));
    container.querySelectorAll("[data-cost-save]").forEach((button) => button.addEventListener("click", async () => {
      const card = button.closest(".product-card");
      const field = card?.querySelector(`[data-item-cost="${CSS.escape(button.dataset.costSave)}"]`);
      if (!field) return;
      const raw = field.value.trim();
      const cost = raw === "" ? null : Number(raw);
      if (cost !== null && (!Number.isFinite(cost) || cost < 0)) { toast("Введите себестоимость в рублях — неотрицательное число."); return; }
      button.disabled = true;
      try {
        const saved = await api(`/api/items/${encodeURIComponent(button.dataset.costSave)}/cost`, { method: "PATCH", body: { cost_price: cost } });
        const item = state.items.find((row) => row.id === button.dataset.costSave);
        if (item) item.cost_price = saved.cost_price;
        toast(saved.message || "Себестоимость сохранена.");
      } catch (error) { toast(error.message); }
      finally { button.disabled = false; }
    }));
    const bulkPreview = document.getElementById("bulk-preview");
    if (bulkPreview) bulkPreview.addEventListener("click", createBulkPreview);
    const bulkPromotionPreview = document.getElementById("bulk-promotion-preview");
    if (bulkPromotionPreview) bulkPromotionPreview.addEventListener("click", createBulkPromotionPreview);
    container.querySelectorAll("[data-item-stats]").forEach((button) => button.addEventListener("click", async () => {
      const box = container.querySelector(`[data-item-stats-box="${CSS.escape(button.dataset.itemStats)}"]`);
      if (!box) return;
      button.disabled = true; box.innerHTML = `<div class="muted">Загружаем отзывы и оценку товара из Playerok…</div>`;
      try {
        const stats = await api(`/api/items/${encodeURIComponent(button.dataset.itemStats)}/testimonial-stats`);
        box.innerHTML = `<div class="kpi-grid">${metric("Отзывов по товару", stats.reviews_count == null ? "Нет данных" : number(stats.reviews_count))}${metric("Рейтинг товара", stats.rating == null ? "Нет оценок" : `${Number(stats.rating).toFixed(2)} / 5`)}</div>`;
      } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
      finally { button.disabled = false; }
    }));
    container.querySelectorAll("[data-card-review]").forEach((button) => button.addEventListener("click", async () => {
      const box = container.querySelector(`[data-card-review-box="${CSS.escape(button.dataset.cardReview)}"]`);
      if (!box) return;
      button.disabled = true; box.innerHTML = `<div class="muted">Проверяем структуру карточки…</div>`;
      try {
        const result = await api(`/api/items/${encodeURIComponent(button.dataset.cardReview)}/review`);
        const issues = (result.issues || []).map((issue) => `<div class="metric-row"><div><strong>${esc(issue.title)}</strong><div class="muted">${esc(issue.suggestion)}</div></div><span class="tag ${issue.severity === "warning" ? "warn" : ""}">${esc(issue.severity)}</span></div>`).join("");
        const canEdit = state.bootstrap.dashboard.features.includes("edit_items");
        const coverageLabels = { contents: "Состав", delivery: "Получение", requirements: "Условия", support_terms: "Поддержка и правила" };
        const factLabels = { included_content: "Комплектация", numeric_details: "Числовые параметры", transfer_method: "Способ передачи", platform_or_region: "Платформа или регион", usage_conditions: "Условия использования", support_conditions: "Условия поддержки" };
        const coverage = (result.content_coverage || []).map((key) => coverageLabels[key] || key).join(" · ") || "Не обнаружены";
        const facts = (result.fact_signals || []).map((key) => factLabels[key] || key).join(" · ") || "Не обнаружены";
        box.innerHTML = `<div class="muted">Проверка ищет проверяемые сведения (комплектация, параметры, передача, регион и ограничения), отличает их от рекламных обещаний и проверяет связь описания с названием. Это локальные текстовые признаки, а не гарантия модерации Playerok.</div><div class="kpi-grid">${metric("Оценка содержания", `${number(result.score)} / 100`)}${metric("Конкретные факты", `${number(result.fact_signal_count)} / 6`)}${metric("Смысловые блоки", `${number(result.content_coverage_count)} / ${number(result.content_coverage_total)}`)}${metric("Рекламные фразы", number(result.generic_phrase_count))}</div><div class="muted" style="margin:8px 0 12px">Фактические признаки: ${esc(facts)}.<br>Смысловые блоки: ${esc(coverage)}.</div>${issues}<div class="muted">${esc(result.disclaimer)}</div>${canEdit ? `<div class="section-title" style="margin-top:12px">Черновик описания (не публикуется автоматически)</div><p class="muted">Введите только проверенные факты о товаре. На их основе будет собран текст-предложение; он не отправится в Playerok, пока вы отдельно не нажмёте «Записать описание».</p><textarea class="field" rows="3" maxlength="3000" data-card-facts placeholder="Например: что входит в покупку, срок/способ передачи, ограничения и совместимость. Не добавляйте того, чего нет в товаре…"></textarea><button class="btn" data-card-draft="${esc(button.dataset.cardReview)}">Собрать предпросмотр</button><div data-card-draft-preview></div>` : ""}`;
        const draftButton = box.querySelector("[data-card-draft]");
        if (draftButton) draftButton.addEventListener("click", async () => {
          const facts = box.querySelector("[data-card-facts]")?.value || "";
          draftButton.disabled = true;
          try {
            const preview = await api(`/api/items/${encodeURIComponent(button.dataset.cardReview)}/draft-preview`, { method: "POST", body: { seller_facts: facts } });
            const previewBox = box.querySelector("[data-card-draft-preview]");
            previewBox.innerHTML = `<pre class="preview-copy">${esc(preview.draft)}</pre><div class="muted">${esc(preview.note)}</div><div class="action-row"><button class="btn" data-card-draft-confirm>Записать описание</button><button class="btn btn-quiet" data-card-draft-cancel>Отмена</button></div>`;
            previewBox.querySelector("[data-card-draft-confirm]").addEventListener("click", async (confirmButton) => {
              confirmButton.disabled = true;
              try { const saved = await api("/api/items/draft-confirm", { method: "POST", body: { confirmation_token: preview.confirmation_token } }); toast(saved.message || saved.status); previewBox.innerHTML = `<div class="success-panel">${esc(saved.message || saved.status)}</div>`; }
              catch (error) { toast(error.message); confirmButton.disabled = false; }
            });
            previewBox.querySelector("[data-card-draft-cancel]").addEventListener("click", () => { previewBox.innerHTML = `<div class="muted">Предпросмотр закрыт.</div>`; });
          } catch (error) { toast(error.message); }
          finally { draftButton.disabled = false; }
        });
      } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
      finally { button.disabled = false; }
    }));
    container.querySelectorAll("[data-promotion-options]").forEach((button) => button.addEventListener("click", async () => {
      const itemId = button.dataset.promotionOptions;
      const box = container.querySelector(`[data-promotion-box="${CSS.escape(itemId)}"]`);
      if (!box) return;
      button.disabled = true; box.innerHTML = `<div class="muted">Запрашиваем актуальные тарифы продвижения…</div>`;
      try {
        const data = await api(`/api/items/${encodeURIComponent(itemId)}/promotion-options`);
        const rows = (data.options || []).map((option) => `<div class="metric-row"><div><strong>${esc(option.name || option.type || "Статус")}</strong><div class="muted">${esc(option.type || "—")} · ${option.period_days == null ? "срок не указан" : `${number(option.period_days)} дн.`}</div>${option.min_item_price != null ? `<div class="muted">Цена товара: ${money(option.min_item_price)}–${money(option.max_item_price)}</div>` : ""}</div><div style="text-align:right"><strong>${option.is_free ? "Бесплатно" : money(option.price)}</strong>${data.purchase_available && !option.is_free && Number(option.price) > 0 ? `<button class="btn btn-quiet" data-promotion-buy="${esc(itemId)}" data-status-id="${esc(option.id)}" data-price="${esc(option.price)}">Купить</button>` : ""}</div></div>`).join("");
        box.innerHTML = `<div class="success-panel">Актуальные варианты для «${esc(data.item_name || itemId)}» · цена товара ${money(data.item_price)}</div>${rows || `<div class="empty-state">Для этой карточки Playerok не вернул варианты.</div>`}<div class="muted">${esc(data.note || "Информация справочная.")}</div>`;
        box.querySelectorAll("[data-promotion-buy]").forEach((buyButton) => buyButton.addEventListener("click", async () => {
          const price = Number(buyButton.dataset.price);
          if (!Number.isFinite(price) || price <= 0 || !window.confirm(`Купить продвижение за ${money(price)}? Средства будут списаны с кошелька Playerok.`)) return;
          buyButton.disabled = true;
          const requestId = (window.crypto && typeof window.crypto.randomUUID === "function")
            ? window.crypto.randomUUID().replace(/-/g, "") : `${Date.now()}${Math.random().toString(16).slice(2)}`;
          try {
            const job = await api(`/api/items/${encodeURIComponent(itemId)}/promotion/purchase`, {
              method: "POST", body: { priority_status_id: buyButton.dataset.statusId, request_id: requestId }
            });
            await pollJob(job.job_id, box, "Покупка продвижения");
            await loadItems();
          } catch (error) { toast(error.message); buyButton.disabled = false; }
        }));
      } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
      finally { button.disabled = false; }
    }));
    container.querySelectorAll("[data-price-save]").forEach((button) => button.addEventListener("click", async () => {
      const itemId = button.dataset.priceSave;
      const field = document.getElementById(`price-${itemId}`);
      const value = field ? field.value.trim() : "";
      if (!/^\d{1,10}$/.test(value) || Number(value) <= 0) { toast("Введите положительную целую цену."); return; }
      button.disabled = true;
      try {
        const result = await api("/api/actions/price", { method: "POST", body: { item_id: itemId, price: Number(value) } });
        toast(`Изменение №${result.change_id} добавлено в очередь.`);
      } catch (error) { toast(error.message); }
      finally { button.disabled = false; }
    }));
  }

  async function createBulkPreview() {
    const box = document.getElementById("bulk-preview-box");
    const field = document.getElementById("bulk-field")?.value || "price";
    const value = document.getElementById("bulk-value")?.value ?? "";
    if (!state.selectedItemIds.size || !String(value).trim()) { toast("Выберите товары и укажите новое значение."); return; }
    if (box) box.innerHTML = `<div class="muted">Проверяем выбранные карточки…</div>`;
    try {
      const result = await api("/api/bulk/preview", { method: "POST", body: { item_ids: Array.from(state.selectedItemIds), field, value } });
      if (!result.ready) { if (box) box.innerHTML = `<div class="error-panel">${esc(result.message)}</div>`; return; }
      if (box) {
        box.innerHTML = `<div class="preview-copy">${esc(result.preview).replace(/\n/g, "<br>")}</div><div class="action-row"><button id="bulk-confirm" class="btn">Подтвердить изменения</button><button id="bulk-cancel" class="btn btn-quiet">Закрыть</button></div>`;
        document.getElementById("bulk-confirm").addEventListener("click", () => runBulkConfirm(result.confirmation_token, box));
        document.getElementById("bulk-cancel").addEventListener("click", () => { box.innerHTML = `<div class="muted">Предпросмотр закрыт. Товары не изменены.</div>`; });
      }
    } catch (error) { if (box) box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  async function createBulkPromotionPreview() {
    const box = document.getElementById("bulk-promotion-box");
    if (!box || !state.selectedItemIds.size) return;
    box.innerHTML = `<div class="muted">Проверяем активные карточки, тарифы и баланс…</div>`;
    try {
      const data = await api("/api/items/promotion/bulk/preview", {
        method: "POST", body: { item_ids: Array.from(state.selectedItemIds) },
      });
      if (!data.ready || !data.confirmation_token || !Array.isArray(data.options) || !data.options.length) {
        box.innerHTML = `<div class="error-panel">Общий тариф для выбранных карточек не найден.</div>`;
        return;
      }
      const options = data.options;
      const optionRows = options.map((option) => `<option value="${esc(option.id)}">${esc(option.name)}${option.period_days ? ` · ${number(option.period_days)} дн.` : ""} · всего ${money(option.total_price)}</option>`).join("");
      box.innerHTML = `<div class="success-panel">Предпросмотр готов: ${number(data.count)} активных карточек. Доступно в кошельке: ${money(data.available_balance)}. ${esc(data.note || "")}</div><label class="field-label">Общий тариф для всех выбранных карточек<select id="bulk-promotion-option" class="field select-field">${optionRows}</select></label><div id="bulk-promotion-details" class="preview-copy"></div><div class="action-row"><button id="bulk-promotion-confirm" class="btn">Подтвердить платное продвижение</button><button id="bulk-promotion-cancel" class="btn btn-quiet">Отмена</button></div>`;
      const select = document.getElementById("bulk-promotion-option");
      const details = document.getElementById("bulk-promotion-details");
      const confirm = document.getElementById("bulk-promotion-confirm");
      const renderDetails = () => {
        const option = options.find((row) => row.id === select.value);
        if (!option) return;
        details.innerHTML = `<strong>Итого к списанию: ${money(option.total_price)}</strong>\n${option.items.map((row) => `${esc(row.name)} — ${money(row.price)}`).join("\n")}`;
        confirm.textContent = `Подтвердить списание ${money(option.total_price)} за ${number(data.count)} карточек`;
        confirm.disabled = Number(option.total_price) > Number(data.available_balance);
      };
      select.addEventListener("change", renderDetails);
      renderDetails();
      confirm.addEventListener("click", async () => {
        const option = options.find((row) => row.id === select.value);
        if (!option) return;
        if (!window.confirm(`Playerok спишет до ${money(option.total_price)} за продвижение ${number(data.count)} карточек. Продолжить?`)) return;
        confirm.disabled = true;
        try {
          const job = await api("/api/items/promotion/bulk/confirm", {
            method: "POST", body: { confirmation_token: data.confirmation_token,
              priority_status_id: option.id, request_id: makeRequestId() },
          });
          await pollJob(job.job_id, box, "Массовое продвижение");
          state.selectedItemIds.clear();
          await loadItems();
        } catch (error) {
          box.innerHTML = `<div class="error-panel">${esc(error.message)}. Проверьте карточки и кошелёк Playerok перед повтором.</div>`;
        }
      });
      document.getElementById("bulk-promotion-cancel").addEventListener("click", () => {
        box.innerHTML = `<div class="muted">Предпросмотр отменён. Деньги не списаны.</div>`;
      });
    } catch (error) {
      box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`;
    }
  }

  async function runBulkConfirm(token, box) {
    if (!token || !box) return;
    box.innerHTML = `<div class="muted">Создаём задание…</div>`;
    try {
      const job = await api("/api/bulk/confirm", { method: "POST", body: { confirmation_token: token } });
      await pollJob(job.job_id, box, "Массовое изменение");
      state.selectedItemIds.clear();
      await loadItems();
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  async function loadItems() {
    const container = document.getElementById("items-results");
    if (container) container.innerHTML = `<section class="panel loading-card"><div class="loader"></div><div class="loading-title">Синхронизируем каталог</div><div class="muted">Запрашиваем данные Playerok</div></section>`;
    try {
      const [data, organization] = await Promise.all([
        api(`/api/items?status=${encodeURIComponent(state.itemStatus)}&page=${state.itemPage}`),
        api("/api/items/organization").catch(() => ({ folders: [] })),
      ]);
      state.items = Array.isArray(data.items) ? data.items : [];
      state.itemsMeta = data;
      state.itemFolders = Array.isArray(organization.folders) ? organization.folders.map((row) => row.folder).filter(Boolean) : [];
      const folderSelect = document.getElementById("item-folder-filter");
      if (folderSelect) {
        folderSelect.innerHTML = `<option value="">Все папки</option>${state.itemFolders.map((folder) => `<option value="${esc(folder)}">${esc(folder)}</option>`).join("")}`;
        folderSelect.value = state.itemFolderFilter;
        if (folderSelect.value !== state.itemFolderFilter) state.itemFolderFilter = "";
      }
      paintItems();
    } catch (error) { showError(container, error.message); }
  }

  function renderCrm() {
    const features = new Set(state.bootstrap.dashboard.features || []);
    const canBuyers = features.has("new_sales");
    const canChats = features.has("new_messages");
    const canAutoReply = features.has("autoreply");
    view.innerHTML = `
      ${pageHeader("КЛИЕНТЫ И КОММУНИКАЦИИ", "Покупатели и чаты", "CRM, переписка и правила автоматических ответов.")}
      <div class="crm-tabs"><button id="crm-buyers-tab" class="btn crm-tab ${state.crmTab === "buyers" ? "" : "btn-quiet"}" ${!canBuyers ? "disabled" : ""}>Покупатели</button><button id="crm-chats-tab" class="btn crm-tab ${state.crmTab === "chats" ? "" : "btn-quiet"}" ${!canChats ? "disabled" : ""}>Чаты</button><button id="crm-autoreply-tab" class="btn crm-tab ${state.crmTab === "autoreply" ? "" : "btn-quiet"}" ${!canAutoReply ? "disabled" : ""}>Автоответы</button></div>
      <div id="crm-content"><section class="panel loading-card"><div class="loader"></div><div class="loading-title">Загружаем CRM</div></section></div>`;
    document.getElementById("crm-buyers-tab").addEventListener("click", () => { state.crmTab = "buyers"; renderCrm(); });
    document.getElementById("crm-chats-tab").addEventListener("click", () => { state.crmTab = "chats"; renderCrm(); });
    document.getElementById("crm-autoreply-tab").addEventListener("click", () => { state.crmTab = "autoreply"; renderCrm(); });
    if (state.crmTab === "buyers" && canBuyers) loadBuyerCRM();
    else if (state.crmTab === "chats" && canChats) loadChatInbox();
    else if (state.crmTab === "autoreply" && canAutoReply) loadAutoReplies();
    else document.getElementById("crm-content").innerHTML = `<div class="empty-state">Раздел недоступен в текущей подписке.</div>`;
  }

  async function loadBuyerCRM(append = false) {
    const box = document.getElementById("crm-content");
    try {
      const offset = append ? state.buyers.length : 0;
      const data = await api(`/api/buyers?limit=50&offset=${offset}&sort=${encodeURIComponent(state.buyerSort)}`);
      state.buyers = append ? state.buyers.concat(Array.isArray(data.items) ? data.items : []) : (Array.isArray(data.items) ? data.items : []);
      state.buyerHasMore = Boolean(data.has_more);
      state.buyersTotal = Number(data.total) || state.buyers.length;
      const cards = state.buyers.map((buyer) => {
        const buyerTitle = buyer.buyer_display_name || (buyer.buyer_username ? `@${buyer.buyer_username}` : "Покупатель Playerok");
        const buyerHandle = buyer.buyer_username && buyer.buyer_display_name ? `@${buyer.buyer_username} · ` : "";
        return `
        <article class="crm-card" data-buyer-card="${esc(buyer.buyer_id)}" data-sales="${Number(buyer.purchase_count ?? buyer.sales_count) || 0}" data-spent="${Number(buyer.spent_total) || 0}" data-last="${esc(buyer.last_seen_at || "")}">
          <div class="crm-head"><div><div class="crm-id">${esc(buyerTitle)}</div><div class="muted">${esc(buyerHandle)}Первая покупка: ${date(buyer.first_seen_at)} · Последняя активность: ${date(buyer.last_seen_at)}</div></div><span class="tag ${buyer.segment === "vip" ? "good" : buyer.segment === "blocked" ? "bad" : buyer.segment === "watch" ? "warn" : ""}">${esc(({regular:"Обычный",vip:"VIP",watch:"Внимание",blocked:"Чёрный список"})[buyer.segment] || buyer.segment)}</span></div>
          <div class="crm-stats"><div class="crm-stat"><strong>${number(buyer.purchase_count ?? buyer.sales_count)}</strong><span>Покупок</span></div><div class="crm-stat"><strong>${money(buyer.spent_total)}</strong><span>Сумма покупок</span></div><div class="crm-stat"><strong>${money(buyer.average_order_value)}</strong><span>Средний чек</span></div><div class="crm-stat"><strong>${number(buyer.refunds_count)}</strong><span>Возвратов</span></div></div>
          ${buyer.repeat_buyer ? `<span class="tag good">Повторный покупатель</span>` : ""}<div class="muted">Playerok ID: ${esc(buyer.buyer_id)}</div>
          <div class="muted">Рекомендованный сегмент: <strong>${esc(({regular:"Обычный",vip:"VIP",watch:"Внимание"})[buyer.suggested_segment] || buyer.suggested_segment)}</strong> · ${esc(buyer.segment_reason || "")}</div>
          ${buyer.suggested_segment && buyer.suggested_segment !== buyer.segment ? `<button class="btn btn-quiet" data-buyer-apply-suggestion="${esc(buyer.buyer_id)}" data-segment="${esc(buyer.suggested_segment)}">Применить рекомендацию</button>` : ""}
          <div class="bulk-form"><select class="field select-field" data-buyer-segment><option value="regular" ${buyer.segment === "regular" ? "selected" : ""}>Обычный</option><option value="vip" ${buyer.segment === "vip" ? "selected" : ""}>VIP</option><option value="watch" ${buyer.segment === "watch" ? "selected" : ""}>Внимание</option><option value="blocked" ${buyer.segment === "blocked" ? "selected" : ""}>Чёрный список (метка)</option></select><input class="field" data-buyer-tags value="${esc((buyer.tags || []).join(", "))}" placeholder="Теги через запятую" maxlength="320"></div>
          <textarea class="field" data-buyer-note rows="2" maxlength="500" placeholder="Заметка о покупателе">${esc(buyer.note || "")}</textarea>
          <div class="action-row"><button class="btn" data-buyer-save="${esc(buyer.buyer_id)}">Сохранить CRM</button><button class="btn btn-quiet" data-open-buyer-chat="${esc(buyer.buyer_id)}">Найти чат</button></div>
        </article>`;
      }).join("");
      box.innerHTML = `<section class="panel"><div class="section-title">Покупатели · ваша внутренняя CRM</div><p class="muted">Список собирается из покупателей в сделках текущего аккаунта, а не из всех пользователей Playerok. Ниже загружено ${number(state.buyers.length)} из ${number(state.buyersTotal)}; кнопка «Показать ещё 50» подгружает следующую страницу. VIP/Обычный/Внимание — ваши группы для сортировки. Теги и заметка видны только вам. «Чёрный список» здесь лишь личная метка: она не блокирует покупателя на Playerok. Рекомендация — подсказка по локальной истории, а не автоматическое решение.</p><div class="muted">Уникальных покупателей: ${number(state.buyers.length)} из ${number(state.buyersTotal)} · Сделок в истории: ${number(data.coverage?.deals_total)} · С найденным покупателем: ${number(data.coverage?.with_buyer)} · Без ID покупателя: ${number(data.coverage?.without_buyer)} · восстановлено ID за этот запрос: ${number(data.backfilled)}</div><div class="toolbar" style="margin-top:12px"><input id="buyer-search" class="field" type="search" maxlength="100" placeholder="Поиск по имени, нику, ID или заметке" value="${esc(state.buyerSearch)}"><select id="buyer-segment-filter" class="field select-field"><option value="all">Все сегменты</option><option value="vip">VIP</option><option value="regular">Обычные</option><option value="watch">Внимание</option><option value="blocked">Чёрный список</option></select><select id="buyer-sort" class="field select-field"><option value="spent">Сумма покупок</option><option value="sales">Количество покупок</option><option value="recent">Последняя активность</option><option value="average">Средний чек</option></select></div><div class="muted" id="buyer-filter-count"></div></section><div id="buyer-cards">${cards || `<div class="empty-state">Покупатели отображаются по уникальному Playerok ID. Старые сделки без ID учитываются отдельно в покрытии CRM. Приватные контакты CRM не получает.</div>`}</div>${state.buyerHasMore ? `<button id="buyers-more" class="btn btn-quiet">Показать ещё 50 покупателей</button>` : ""}<button id="buyers-refresh" class="btn btn-quiet">↻ Обновить покупателей</button>`;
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
        const matched = cards.filter((card) => {
          const buyer = state.buyers.find((row) => row.buyer_id === card.dataset.buyerCard);
          const segmentOk = state.buyerSegmentFilter === "all" || (buyer && buyer.segment === state.buyerSegmentFilter);
          const searchable = [card.textContent, buyer?.buyer_display_name, buyer?.buyer_username,
            buyer?.buyer_id, buyer?.note, ...(buyer?.tags || [])].filter(Boolean).join(" ").toLocaleLowerCase("ru-RU");
          const queryOk = !query || searchable.includes(query);
          card.hidden = !(segmentOk && queryOk);
          return segmentOk && queryOk;
        });
        const count = document.getElementById("buyer-filter-count");
        if (count) count.textContent = `Показано ${matched.length} из ${cards.length}`;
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
        try { await api(`/api/buyers/${encodeURIComponent(button.dataset.buyerSave)}`, { method: "PATCH", body }); toast("Профиль покупателя сохранён."); }
        catch (error) { toast(error.message); }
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
        state.crmTab = "chats"; state.buyerSearchId = button.dataset.openBuyerChat; renderCrm();
      }));
      document.getElementById("buyers-refresh").addEventListener("click", () => loadBuyerCRM(false));
      document.getElementById("buyers-more")?.addEventListener("click", (event) => { event.currentTarget.disabled = true; loadBuyerCRM(true); });
    } catch (error) { showError(box, error.message); }
  }

  async function loadAutoReplies() {
    const box = document.getElementById("crm-content");
    if (!box) return;
    try {
      const data = await api("/api/auto-replies");
      const ruleSource = Array.isArray(data.rules) ? data.rules : [];
      const rules = ruleSource.map((rule) => `<article class="crm-card"><div class="crm-head"><strong>${esc(rule.contains)}</strong><span class="tag ${rule.enabled ? "good" : "warn"}">${rule.enabled ? "Включено" : "Пауза"}</span></div><div class="muted">Условие: ${esc(({contains:"содержит",equals:"точно равно",starts_with:"начинается с"})[rule.match_type] || rule.match_type)}</div><div class="preview-copy">${esc(rule.reply)}</div><div class="delivery-template-actions"><button class="btn btn-quiet" data-auto-rule-toggle="${rule.index}" data-enabled="${rule.enabled ? "1" : "0"}">${rule.enabled ? "Пауза" : "Включить"}</button><button class="btn btn-danger" data-auto-rule-remove="${rule.index}">Удалить</button></div></article>`).join("");
      const eventReplyConfig = data.event_replies && typeof data.event_replies === "object" ? data.event_replies : {};
      const eventReplyLabels = { sent: "Товар передан покупателю", confirmed: "Покупатель подтвердил получение", refund: "Оформлен возврат", failed: "Сделка завершилась неуспешно", review_1: "После отзыва ★☆☆☆☆", review_2: "После отзыва ★★☆☆☆", review_3: "После отзыва ★★★☆☆", review_4: "После отзыва ★★★★☆", review_5: "После отзыва ★★★★★" };
      const eventReplyMarkup = Object.entries(eventReplyLabels).map(([key, label]) => {
        const config = eventReplyConfig[key] || {};
        return `<div class="crm-card"><strong>${esc(label)}</strong><label class="item-select"><input type="checkbox" data-event-reply-enabled="${key}" ${config.enabled ? "checked" : ""}> Отправлять ответ</label><textarea class="field" data-event-reply-text="${key}" rows="2" maxlength="1500" placeholder="Текст сообщения покупателю">${esc(config.text || "")}</textarea></div>`;
      }).join("");
      box.innerHTML = `<section class="panel"><div class="section-head"><div class="section-title">Автоответы</div><span class="tag ${data.enabled ? "good" : "warn"}">${data.enabled ? "Включены" : "Выключены"}</span></div><label class="item-select"><input id="auto-reply-enabled" type="checkbox" ${data.enabled ? "checked" : ""}> Включить правила автоответов</label><p class="muted">Поддерживаются условия: содержит, точное совпадение, начинается с. Переменные: {buyer_name} — имя покупателя, {buyer_username} — ник, {buyer_id} — технический ID. chat_id используется ботом внутри и в тексте не нужен. Правило не отправляется повторно для одного события.</p></section><section class="panel"><div class="section-title">Новое правило автоответа</div><p class="muted">Когда покупатель отправит сообщение, бот проверит условие ниже и при совпадении отправит заданный текст. «Содержит» подходит для фразы внутри сообщения, «Точное совпадение» — только для полного текста, «Начинается с» — для первых слов. Одно правило срабатывает не более одного раза на одно событие; перед включением проверьте текст ответа.</p><input id="auto-reply-match" class="field" maxlength="120" placeholder="Текст входящего сообщения / слово"><select id="auto-reply-type" class="field select-field"><option value="contains">Содержит текст</option><option value="equals">Точное совпадение</option><option value="starts_with">Начинается с</option></select><textarea id="auto-reply-text" class="field" maxlength="1500" rows="3" placeholder="Текст ответа. Можно использовать {buyer_name}, {buyer_username} и {buyer_id}."></textarea><button id="auto-reply-add" class="btn">Добавить правило</button></section><section class="panel"><div class="section-title">Правила (${number(rules.length)})</div>${rules || `<div class="empty-state">Правил пока нет.</div>`}</section><section class="panel"><div class="section-title">Ответ после оплаты</div><textarea id="paid-reply-text" class="field" maxlength="1500" rows="3" placeholder="Сообщение после подтверждённой оплаты">${esc(data.paid_reply_text || "")}</textarea><label class="item-select"><input id="paid-reply-enabled" type="checkbox" ${data.paid_reply_enabled ? "checked" : ""}> Включить ответ после оплаты</label><button id="paid-reply-save" class="btn">Сохранить ответ после оплаты</button></section><section class="panel"><div class="section-title">Ответы на другие события сделки</div><p class="muted">Сообщение отправляется один раз на событие после повторной проверки статуса Playerok. {buyer_name} подставляет имя покупателя, {buyer_username} — ник, {buyer_id} — ID. Чат ID не показывается и используется только внутри бота.</p>${eventReplyMarkup}<p class="muted">Ответы на отзывы отправляются, когда Playerok передаёт отзыв в обновлении сделки. Если площадка не прислала событие/обновление, бот не отправит повторный запрос по таймеру.</p><button id="deal-event-replies-save" class="btn">Сохранить ответы на события</button></section><section class="panel"><div class="section-title">Напоминание молчащему покупателю</div><p class="muted">Если товар передан (SENT), покупатель не написал после этого и не подтвердил заказ, бот один раз напомнит ему через заданный интервал. При ответе покупателя или смене статуса сообщение не отправляется.</p><label class="item-select"><input id="buyer-reminder-enabled" type="checkbox" ${data.buyer_reminder_enabled ? "checked" : ""}> Включить напоминание</label><label class="field-label" for="buyer-reminder-hours">Интервал ожидания, часов</label><input id="buyer-reminder-hours" class="field" type="number" min="1" max="168" step="1" value="${Math.max(1, Math.min(168, Math.round(Number(data.buyer_reminder_interval_minutes || 1440) / 60)))}"><label class="field-label" for="buyer-reminder-text">Текст напоминания</label><textarea id="buyer-reminder-text" class="field" rows="3" maxlength="1500" placeholder="Здравствуйте! Всё ли получилось с получением товара?">${esc(data.buyer_reminder_text || "")}</textarea><p class="muted">Переменная: {item_name}. Отправляется не чаще одного раза на сделку.</p><button id="buyer-reminder-save" class="btn">Сохранить напоминание</button></section>`;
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
    } catch (error) { showError(box, error.message); }
  }

  async function loadChatInbox(cursor = null, append = false) {
    const box = document.getElementById("crm-content");
    try {
      const data = await api(`/api/chats${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ""}`);
      state.chats = append ? state.chats.concat(data.items || []) : (data.items || []);
      state.chatCursor = data.end_cursor || null; state.chatHasNext = Boolean(data.has_next);
      const rows = state.chats.map((chat) => {
        const names = (chat.participants || []).map((person) => person.label).filter(Boolean);
        const participantText = names.length ? names.join(", ") : "Покупатель не определён";
        const dealCount = (chat.deal_ids || []).length;
        return `<div class="chat-row"><div><div class="crm-id">${esc(participantText)}</div><div class="muted">Диалог · Сделок: ${number(dealCount)}</div></div><div style="display:grid;gap:6px;justify-items:end"><span class="tag ${chat.unread ? "warn" : ""}">Непрочитано: ${number(chat.unread)}</span><button class="btn btn-quiet" data-chat-open="${esc(chat.id)}">Открыть</button></div></div>`;
      }).join("");
      box.innerHTML = `<div class="chat-layout"><section class="panel"><div class="section-head"><div><div class="section-title">Входящие чаты</div><div class="section-note">Непрочитанных чатов: ${number(data.unread_chats)}</div></div><button id="chat-refresh" class="btn btn-quiet">↻</button></div>${data.unread_chats ? `<button id="chat-mark-all-read" class="btn btn-quiet">Отметить все прочитанными</button>` : ""}${rows || `<div class="empty-state">Playerok не вернул чаты для текущего аккаунта.</div>`}${state.chatHasNext ? `<button id="chat-more" class="btn btn-quiet">Загрузить ещё</button>` : ""}</section><section class="panel"><div id="chat-detail"><div class="empty-state">Выберите чат слева, чтобы открыть переписку.</div></div></section></div>`;
      document.getElementById("chat-refresh").addEventListener("click", () => { state.selectedChat = ""; loadChatInbox(); });
      const markAll = document.getElementById("chat-mark-all-read");
      if (markAll) markAll.addEventListener("click", async () => {
        if (!window.confirm("Отметить прочитанными до 100 непрочитанных чатов текущего аккаунта Playerok?")) return;
        markAll.disabled = true;
        try { const result = await api("/api/chats/read-all", { method: "POST", body: { confirm: true } }); toast(`Отмечено: ${number(result.marked)} · ошибки: ${number(result.failed)} · осталось: ${number(result.unread_left)}`); await loadChatInbox(); }
        catch (error) { toast(error.message); markAll.disabled = false; }
      });
      const more = document.getElementById("chat-more"); if (more) more.addEventListener("click", () => loadChatInbox(state.chatCursor, true));
      box.querySelectorAll("[data-chat-open]").forEach((button) => button.addEventListener("click", () => openChat(button.dataset.chatOpen)));
      if (state.selectedChat) openChat(state.selectedChat);
      else if (state.buyerSearchId) {
        const found = state.chats.find((chat) => (chat.user_ids || []).includes(state.buyerSearchId));
        if (found) { state.selectedChat = found.id; openChat(found.id); }
        else document.getElementById("chat-detail").innerHTML = `<div class="muted">Для покупателя не найден однозначный чат в загруженной странице.</div>`;
        state.buyerSearchId = "";
      }
    } catch (error) { showError(box, error.message); }
  }

  async function openChat(chatId) {
    state.selectedChat = chatId;
    const detail = document.getElementById("chat-detail");
    if (!detail) return;
    detail.innerHTML = `<div class="muted">Проверяем чат в Playerok…</div>`;
    try {
      const chat = await api(`/api/chats/${encodeURIComponent(chatId)}`);
      const participants = Array.isArray(chat.participants) ? chat.participants : [];
      const participantsById = new Map(participants.map((person) => [String(person.id), person.label]));
      const participantTitle = participants.map((person) => person.label).filter(Boolean).join(", ") || "Покупатель не определён";
      const messages = (chat.messages || []).map((message) => `<article class="chat-message"><div class="muted">${esc(participantsById.get(String(message.sender_id || "")) || "Участник")} · ${esc(date(message.created_at))}</div><div>${esc(message.text)}</div></article>`).join("");
      const dealIds = (chat.deal_ids || []).filter((id) => id && String(id).length <= 128);
      const dealTools = dealIds.length ? `<div class="action-row" style="margin:10px 0">${dealIds.map((id, index) => `<button class="btn btn-quiet" data-deal-problem="${esc(id)}">Обращение по сделке #${index + 1}</button>`).join("")}</div><div id="deal-problem-area"></div>` : "";
      detail.innerHTML = `<div class="section-title">${esc(participantTitle)}</div><div class="muted">Диалог · Сделок: ${number(dealIds.length)}</div>${dealTools}${chat.messages_available ? `<div class="chat-messages">${messages || `<div class="empty-state">Сообщений в доступной истории нет.</div>`}</div>` : `<div class="empty-state">Текущая версия Playerok SDK не предоставила историю сообщений в ответе get_chat. Отправка сообщения доступна; для просмотра истории откройте чат в Playerok.</div>`}<div class="chat-compose"><textarea id="chat-message-text" class="field" maxlength="2000" placeholder="Напишите покупателю…"></textarea><label class="muted" style="display:block;margin-top:8px">Изображение (JPEG / PNG / WEBP, до 4 МБ)<input id="chat-image-file" class="field" style="margin-top:5px" type="file" accept="image/jpeg,image/png,image/webp"></label><div class="action-row"><button id="chat-send" class="btn">Отправить текст</button><button id="chat-send-image" class="btn btn-quiet">Отправить изображение</button><button id="chat-mark-read" class="btn btn-quiet">Отметить прочитанным</button></div><div id="chat-send-result" class="muted"></div></div>`;
      document.getElementById("chat-send").addEventListener("click", () => sendChatMessage(chatId));
      document.getElementById("chat-send-image").addEventListener("click", () => sendChatImage(chatId));
      document.getElementById("chat-mark-read").addEventListener("click", async () => {
        try { const result = await api(`/api/chats/${encodeURIComponent(chatId)}/read`, { method: "POST", body: {} }); toast(result.message); }
        catch (error) { toast(error.message); }
      });
      detail.querySelectorAll("[data-deal-problem]").forEach((button) => button.addEventListener("click", () => openDealProblem(button.dataset.dealProblem)));
    } catch (error) { detail.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  async function openDealProblem(dealId) {
    const area = document.getElementById("deal-problem-area");
    if (!area) return;
    area.innerHTML = `<div class="muted">Загружаем типы обращений для сделки…</div>`;
    try {
      const data = await api(`/api/deals/${encodeURIComponent(dealId)}/problem-templates`);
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
    } catch (error) { area.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  async function sendChatMessage(chatId) {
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

  async function sendChatImage(chatId) {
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

  function renderOperations() {
    const features = new Set(state.bootstrap.dashboard.features || []);
    const canRelist = features.has("relist_expired");
    const canRecreate = features.has("recreate_items");
    const canAutomation = features.has("automation_repeat");
    const canEdit = features.has("edit_items");
    const canListingRules = features.has("excel_import_listing");
    view.innerHTML = `
      ${pageHeader("УПРАВЛЕНИЕ МАГАЗИНОМ", "Управление", "Единый центр состояния, диагностики и управления операциями магазина.")}
      <section class="panel section-spaced"><div class="section-head"><div><div class="section-title">🛡 Control Center</div><div class="section-note">Очереди, фоновые задания, Seller Radar и журнал событий</div></div><button id="control-refresh" class="btn btn-quiet">Обновить</button></div><div id="control-center-state" class="operation-result"><div class="loader"></div><div class="muted">Собираем локальный снимок операций…</div></div></section>
      ${canRelist ? `<section class="panel section-spaced"><div class="section-title">♻️ Массовое автоподнятие просроченных карточек (EXPIRED)</div><p class="muted">Автоподнятие здесь означает повторную публикацию только товаров со статусом EXPIRED, а не покупку платного продвижения. Можно выбрать до 20 карточек за запуск (для первого пробного запуска — 1); перед каждой операцией проверяется статус и доступность бесплатного тарифа. Для регулярного запуска создайте автоматизацию ниже.</p><button id="relist-preview" class="btn">Проверить EXPIRED</button><div id="relist-box" class="operation-result"></div></section>` : ""}
      ${canRecreate ? `<section class="panel section-spaced"><div class="section-title">🔄 Пересоздание карточки</div><p class="muted">Копия и исходная карточка проверяются существующим сценарием подтверждения. Необратимая операция.</p><button id="recreate-preview" class="btn">Подготовить предпросмотр</button><div id="recreate-box" class="operation-result"></div></section>` : ""}
      ${canAutomation ? `<section class="panel section-spaced"><div class="section-title">⚙️ Автоматизации</div><div class="muted">Управление задачами, которые уже поддерживаются планировщиком.</div><div id="automation-list" class="operation-result"><div class="loader"></div></div>
        <div id="automation-create-area" class="automation-create"></div><div class="section-head"><div class="section-title">История сценариев</div><button id="workflow-history-refresh" class="btn btn-quiet">Обновить</button></div><div id="workflow-history" class="operation-result"><div class="loader"></div></div></section>` : `<section class="panel section-spaced"><div class="muted">Повторные автоматизации недоступны на текущем тарифе или выключены владельцем.</div></section>`}
      ${canListingRules ? `<section class="panel section-spaced"><div class="section-title">🧩 Конструктор расписания создания товаров</div><p class="muted">Это не редактор существующей карточки. Здесь один раз задаёте шаблон имени, игру, категорию, цену и количество; бот затем создаёт новые карточки по расписанию. Выберите «Черновики», чтобы сначала проверить их вручную, или «Публиковать» — только если готовы размещать их автоматически. Для изменения уже сохранённого расписания используйте ту же метку правила.</p>
        <div class="builder-flow"><span>1 · Расписание</span><span class="builder-arrow">→</span><span>2 · Создать товары</span><span class="builder-arrow">→</span><span>3 · Черновик / публикация</span></div>
        <div id="listing-rule-list" class="operation-result"><div class="loader"></div></div>
        <div id="listing-rule-builder" class="automation-create"></div></section>` : ""}
      ${canEdit ? `<section class="panel section-spaced"><div class="section-title">💰 Смены цен · защита от конфликтов</div><p class="muted">Это список запросов на изменение цены, а не дополнительная комиссия. Бот выполняет их по очереди, перед записью заново читает цену на Playerok и отменяет устаревшее изменение, если цена уже была изменена вручную. Здесь видны ожидание, результат и ошибки.</p><div id="price-queue" class="operation-result"><div class="loader"></div></div></section>` : ""}`;

    const controlRefresh = document.getElementById("control-refresh");
    if (controlRefresh) controlRefresh.addEventListener("click", loadControlCenter);
    loadControlCenter();
    if (canRelist) document.getElementById("relist-preview").addEventListener("click", loadRelistPreview);
    if (canRecreate) document.getElementById("recreate-preview").addEventListener("click", loadRecreatePreview);
    if (canAutomation) {
      loadAutomations(features); loadAutomationHistory();
      document.getElementById("workflow-history-refresh")?.addEventListener("click", loadAutomationHistory);
    }
    if (canListingRules) loadListingRules();
    if (canEdit) loadPriceQueue();
  }

  async function loadControlCenter() {
    const box = document.getElementById("control-center-state");
    const refresh = document.getElementById("control-refresh");
    if (!box) return;
    if (refresh) refresh.disabled = true;
    box.innerHTML = `<div class="loader"></div><div class="muted">Обновляем состояние очередей и диагностику…</div>`;
    try {
      const data = await api("/api/operations");
      renderControlCenter(box, data);
    } catch (error) {
      box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`;
    } finally {
      if (refresh) refresh.disabled = false;
    }
  }

  function renderControlCenter(box, data) {
    const s = data.snapshot || {};
    const incidents = Array.isArray(data.incidents) ? data.incidents : [];
    const activeIncidents = incidents.filter((item) => item.status === "active");
    const history = Array.isArray(data.history) ? data.history : [];
    const jobs = Array.isArray(data.jobs) ? data.jobs : [];
    const warnings = Array.isArray(data.warnings) ? data.warnings : [];
    const runningJobs = jobs.filter((job) => job.status === "running");
    const attention = Number(s.relist_attention || 0) + Number(s.recreate_attention || 0)
      + Number(s.delivery_attention || 0) + Number(s.listing_attention || 0)
      + Number(s.recovery_failed || 0) + Number(s.recovery_unknown || 0)
      + Number(s.recovery_interrupted || 0);
    const connected = String(s.connection_status || "").startsWith("🟢");
    const health = !connected || attention > 0 || Number(s.price_failed || 0) > 0 || Number(s.task_errors || 0) > 0
      ? "Требует внимания" : "Без известных проблем";
    const severity = (value) => ({ critical: "Критично", high: "Важно", medium: "Проверить", info: "Информация" })[value] || "Проблема";
    const statusText = (value) => ({ active: "Активна", resolved: "Устранена" })[value] || value || "—";
    const resultText = (value) => ({ ok: "Выполнено", fail: "Ошибка", denied: "Доступ отклонён" })[value] || value || "—";
    const incidentMarkup = incidents.slice(0, 12).map((item, index) => `
      <div class="automation-row"><div class="automation-main"><strong>${esc(item.title)}</strong>
        <div class="muted">${esc(severity(item.severity))} · ${esc(statusText(item.status))} · элементов: ${number(item.item_count)}</div>
        <div class="muted">Обнаружено: ${timestamp(item.first_seen_at)} · последнее наблюдение: ${timestamp(item.last_seen_at)}</div>
        <div class="incident-detail" id="incident-detail-${index}" hidden>${esc(item.description)}<div class="muted" style="margin-top:7px">Диагностика основана на локальной базе. Перед повтором публикации или выдачи сверьте результат на Playerok.</div></div>
      </div><div class="automation-actions"><button class="btn btn-quiet" data-incident-toggle="${index}">Подробнее</button></div></div>`).join("");
    const historyMarkup = history.slice(0, 15).map((row) => `
      <div class="metric-row"><div><div class="metric-name">${esc(row.operation || "operation")}</div><div class="muted">${timestamp(row.created_at)}</div></div><div class="metric-value">${esc(resultText(row.result))}</div></div>`).join("");
    const failureBreakdown = Array.isArray(s.failure_breakdown) ? s.failure_breakdown : [];
    const failureMarkup = failureBreakdown.map((row) => `<div class="metric-row"><span class="metric-name">${esc(row[0] || "operation")}</span><span class="metric-value">${number(row[1] || 0)}</span></div>`).join("");
    const jobMarkup = jobs.slice(0, 8).map((job) => `
      <div class="metric-row"><div><div class="metric-name">${esc(job.action || "operation")} · ${esc(String(job.job_id || "").slice(0, 8))}</div><div class="muted">${timestamp(Number(job.created_at) * 1000)}</div></div><div class="metric-value">${esc(job.status)}</div></div>`).join("");
    box.innerHTML = `
      <div class="status-chip ${health === "Без известных проблем" ? "success" : "danger"}">${esc(health)}</div>
      ${warnings.length ? `<div class="muted" style="margin-top:8px">${warnings.map(esc).join(" ")}</div>` : ""}
      <div class="kpi-grid" style="margin-top:12px">
        ${metric("Подключение", s.connection_status || "Не подключён")}
        ${metric("Активные задачи", number(s.enabled_tasks || 0), "kpi-cyan")}
        ${metric("Ожидают цену", number(s.price_pending || 0), "kpi-violet")}
        ${metric("Неуспешные записи в журнале · 24 ч", number(s.failures_24h || 0), "kpi-violet")}
      </div>
      ${failureMarkup ? `<div class="section-head"><div class="section-title">Из чего складывается счётчик</div><div class="section-note">По типу операции</div></div>${failureMarkup}` : ""}
      <div class="section-head"><div class="section-title">Состояние очередей</div><div class="section-note">${esc(s.connection_label || "Аккаунт не подключён")}</div></div>
      <div class="metric-row"><span class="metric-name">Задачи · на паузе / с ошибками</span><span class="metric-value">${number(s.paused_tasks || 0)} / ${number(s.task_errors || 0)}</span></div>
      <div class="metric-row"><span class="metric-name">Цены · ожидают / ошибки</span><span class="metric-value">${number(s.price_pending || 0)} / ${number(s.price_failed || 0)}</span></div>
      <div class="metric-row"><span class="metric-name">EXPIRED · требуют проверки</span><span class="metric-value">${number(s.relist_attention || 0)}</span></div>
      <div class="metric-row"><span class="metric-name">Пересоздание · требуют проверки</span><span class="metric-value">${number(s.recreate_attention || 0)}</span></div>
      <div class="metric-row"><span class="metric-name">Автовыдача · требуют проверки</span><span class="metric-value">${number(s.delivery_attention || 0)}</span></div>
      <div class="metric-row"><span class="metric-name">Публикация · неизвестный результат</span><span class="metric-value">${number(s.listing_attention || 0)}</span></div>
      <div class="metric-row"><span class="metric-name">Мониторинг конкурентов</span><span class="metric-value">${number(s.competitor_watches || 0)}</span></div>
      <div class="metric-row"><span class="metric-name">Recovery · failed / unknown / interrupted</span><span class="metric-value">${number(s.recovery_failed || 0)} / ${number(s.recovery_unknown || 0)} / ${number(s.recovery_interrupted || 0)}</span></div>
      <div class="section-head"><div class="section-title">📡 Seller Radar</div><div class="section-note">Активных проблем: ${number(activeIncidents.length)}</div></div>
      ${incidentMarkup || `<div class="empty-state">Активных инцидентов не обнаружено.</div>`}
      <div class="section-head"><div class="section-title">⏳ Фоновые задания</div><div class="section-note">Активно: ${number(runningJobs.length)}</div></div>
      ${jobMarkup || `<div class="empty-state">Заданий Mini App в текущем процессе нет.</div>`}
      <div class="section-head"><div class="section-title">📜 Последние события</div><div class="section-note">Без технических деталей и секретов</div></div>
      ${historyMarkup || `<div class="empty-state">Событий пока нет.</div>`}
      <p class="muted">Обновлено: ${timestamp(data.generated_at)}. ${esc(data.note || "")} Счётчик неуспешных записей включает, например, отклонённые попытки входа и ошибки синхронизации каталогов; это не число активных поломок. Активные проблемы показаны отдельными очередями выше. Фоновые задания отображаются только пока работает текущий процесс; постоянный журнал операций хранится отдельно.</p>`;
    box.querySelectorAll("[data-incident-toggle]").forEach((button) => button.addEventListener("click", () => {
      const detail = box.querySelector(`#incident-detail-${Number(button.dataset.incidentToggle)}`);
      if (!detail) return;
      detail.hidden = !detail.hidden;
      button.textContent = detail.hidden ? "Подробнее" : "Скрыть";
    }));
  }

  async function loadListingRules() {
    const list = document.getElementById("listing-rule-list");
    const builder = document.getElementById("listing-rule-builder");
    if (!list || !builder) return;
    try {
      const data = await api("/api/listing-rules");
      const rows = (data.items || []).map((rule) => `
        <div class="automation-row"><div class="automation-main"><strong>${esc(rule.key)} · ${esc(rule.name)}</strong>
          <div class="muted">${number(rule.per_run)} шт. · ${money(rule.price)} · ${rule.publish ? "Публикация" : "Черновики"}${rule.interval_minutes ? ` · каждые ${number(rule.interval_minutes)} мин` : " · один запуск"}</div>
          <div class="muted">${esc(rule.state_label || rule.state)}${rule.next_run_at ? ` · следующий запуск: ${date(rule.next_run_at)}` : ""}${rule.runs_completed ? ` · запусков: ${number(rule.runs_completed)}` : ""}</div>
          ${rule.last_error ? `<div class="muted">${esc(rule.last_error)}</div>` : ""}</div>
          <div class="automation-actions"><button class="btn btn-quiet" data-listing-toggle="${rule.id}" data-enabled="${rule.enabled ? "1" : "0"}" ${!rule.enabled && !rule.repeat_allowed ? "disabled" : ""}>${rule.enabled ? "Пауза" : rule.repeat_allowed ? "Возобновить" : "Нет доступа"}</button><button class="btn btn-danger" data-listing-delete="${rule.id}">Удалить</button></div></div>`).join("");
      list.innerHTML = rows || `<div class="empty-state">Правил пока нет. Создайте первое ниже.</div>`;
      list.querySelectorAll("[data-listing-toggle]").forEach((button) => button.addEventListener("click", async () => {
        button.disabled = true;
        const action = button.dataset.enabled === "1" ? "pause" : "resume";
        try { const result = await api(`/api/listing-rules/${button.dataset.listingToggle}`, { method: "PATCH", body: { action } }); toast(result.message || "Правило обновлено."); await loadListingRules(); }
        catch (error) { toast(error.message); button.disabled = false; }
      }));
      list.querySelectorAll("[data-listing-delete]").forEach((button) => button.addEventListener("click", async () => {
        if (!window.confirm("Удалить правило и его защищённый шаблон?")) return;
        button.disabled = true;
        try { const result = await api(`/api/listing-rules/${button.dataset.listingDelete}`, { method: "DELETE" }); toast(result.message || "Правило удалено."); await loadListingRules(); }
        catch (error) { toast(error.message); button.disabled = false; }
      }));
      renderListingRuleBuilder(builder);
    } catch (error) { list.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  function renderListingRuleBuilder(container) {
    container.innerHTML = `
      <div class="section-title" style="margin:15px 0 9px">Новое правило создания карточек</div>
      <p class="muted">Правило — это сохранённый план, по которому бот может создавать новые карточки один раз или повторно. Метка — короткий уникальный ключ (например, pubg-daily); повторное сохранение с той же меткой обновит этот план. В названии используйте {n:03} для номера товара, {total} для общего числа, {run} для номера запуска. Пример: «UC пакет {n:03}».</p>
      <div class="toolbar"><input id="rule-key" class="field" maxlength="32" placeholder="Метка правила, например keys-30" aria-label="Метка правила"><input id="rule-name" class="field" maxlength="200" placeholder="Название, например Ключ {n:03}" aria-label="Шаблон названия"></div>
      <div class="bulk-form"><label>Найти игру Playerok<input id="rule-game-search" class="field" maxlength="100" placeholder="Начните вводить название игры"></label><button id="rule-game-search-btn" class="btn btn-quiet">Найти игру</button><select id="rule-game" class="field select-field"><option value="">Сначала найдите и выберите игру</option></select></div>
      <div class="bulk-form"><label>Категория<select id="rule-category" class="field select-field" disabled><option value="">Сначала выберите игру</option></select></label><label>Способ получения<select id="rule-obtaining" class="field select-field" disabled><option value="">Сначала выберите категорию</option></select></label></div>
      <div id="rule-catalog-hint" class="muted">Выбор по названиям. Служебные ID подставляются автоматически и не требуют ручного ввода.</div>
      <div class="toolbar"><input id="rule-price" class="field" type="number" min="1" max="1000000000000" step="1" placeholder="Цена, ₽" aria-label="Цена"><input id="rule-quantity" class="field" type="number" min="1" max="50" step="1" value="1" aria-label="Количество за запуск"></div>
      <textarea id="rule-description" class="field" rows="3" maxlength="5000" placeholder="Описание. Подстановки: {n}, {total}, {run}, {date}, {time}." aria-label="Описание"></textarea>
      <div class="toolbar"><select id="rule-cadence" class="field"><option value="once">Один запуск</option><option value="repeat">Повторять по интервалу</option></select><input id="rule-interval" class="field" type="number" min="15" max="10080" step="1" value="60" aria-label="Интервал в минутах"></div>
      <div class="toolbar"><input id="rule-max-runs" class="field" type="number" min="1" max="1000" step="1" placeholder="Макс. запусков (необязательно)" aria-label="Максимум запусков"><select id="rule-publish" class="field"><option value="draft">Создавать черновики</option><option value="publish">Публиковать карточки</option></select></div>
      <button id="rule-preview" class="btn">Проверить правило</button><div id="rule-preview-result" class="operation-result"></div>
      <p class="muted">Черновик — карточка будет создана, но не опубликована. Публикация размещает товар на Playerok и расходует доступный лимит. «Повторять» создаёт новые карточки с заданным интервалом; ограничьте число запусков, чтобы случайно не наполнить каталог дублями. Перед записью всегда показывается пример названий.</p>`;
    const gameSearch = container.querySelector("#rule-game-search");
    const gameSelect = container.querySelector("#rule-game");
    const categorySelect = container.querySelector("#rule-category");
    const obtainingSelect = container.querySelector("#rule-obtaining");
    const catalogHint = container.querySelector("#rule-catalog-hint");
    const searchGames = async () => {
      const query = gameSearch.value.trim();
      if (query.length < 2) { toast("Введите минимум 2 символа названия игры."); return; }
      catalogHint.textContent = "Загружаем игры из каталога Playerok…";
      gameSelect.innerHTML = `<option value="">Ищем игры…</option>`; gameSelect.disabled = true;
      categorySelect.innerHTML = `<option value="">Сначала выберите игру</option>`; categorySelect.disabled = true;
      obtainingSelect.innerHTML = `<option value="">Сначала выберите категорию</option>`; obtainingSelect.disabled = true;
      try {
        const data = await api(`/api/listing-catalog/games?q=${encodeURIComponent(query)}`);
        const rows = data.items || [];
        gameSelect.innerHTML = `<option value="">${rows.length ? "Выберите игру" : "Игры не найдены"}</option>${rows.map((row) => `<option value="${esc(row.id)}">${esc(row.name)}</option>`).join("")}`;
        gameSelect.disabled = !rows.length;
        catalogHint.textContent = rows.length ? `Найдено игр: ${rows.length}. Выберите нужную.` : "Игры по запросу не найдены.";
      } catch (error) {
        gameSelect.innerHTML = `<option value="">Не удалось выполнить поиск</option>`;
        catalogHint.textContent = error.message;
      }
    };
    container.querySelector("#rule-game-search-btn").addEventListener("click", searchGames);
    gameSearch.addEventListener("keydown", (event) => { if (event.key === "Enter") { event.preventDefault(); searchGames(); } });
    gameSelect.addEventListener("change", async () => {
      categorySelect.innerHTML = `<option value="">Загружаем категории…</option>`; categorySelect.disabled = true;
      obtainingSelect.innerHTML = `<option value="">Сначала выберите категорию</option>`; obtainingSelect.disabled = true;
      if (!gameSelect.value) return;
      try {
        const data = await api(`/api/listing-catalog/games/${encodeURIComponent(gameSelect.value)}/categories`);
        categorySelect.innerHTML = `<option value="">Выберите категорию</option>${(data.items || []).map((row) => `<option value="${esc(row.id)}">${esc(row.label || row.name)}</option>`).join("")}`;
        categorySelect.disabled = !(data.items || []).length;
        catalogHint.textContent = (data.items || []).length ? `Категорий: ${(data.items || []).length}. Выберите категорию.` : "Для этой игры не вернулись категории.";
      } catch (error) { categorySelect.innerHTML = `<option value="">Не удалось загрузить</option>`; catalogHint.textContent = error.message; }
    });
    categorySelect.addEventListener("change", async () => {
      obtainingSelect.innerHTML = `<option value="">Загружаем способы…</option>`; obtainingSelect.disabled = true;
      if (!categorySelect.value) return;
      try {
        const data = await api(`/api/listing-catalog/categories/${encodeURIComponent(categorySelect.value)}/obtaining`);
        obtainingSelect.innerHTML = `<option value="">Выберите способ получения</option>${(data.items || []).map((row) => `<option value="${esc(row.id)}">${esc(row.name)}</option>`).join("")}`;
        obtainingSelect.disabled = !(data.items || []).length;
        catalogHint.textContent = (data.items || []).length ? `Способов получения: ${(data.items || []).length}. ID выбраны автоматически.` : "Для этой категории Playerok не вернул способы получения.";
      } catch (error) { obtainingSelect.innerHTML = `<option value="">Не удалось загрузить</option>`; catalogHint.textContent = error.message; }
    });
    const cadence = container.querySelector("#rule-cadence");
    const interval = container.querySelector("#rule-interval");
    const maxRuns = container.querySelector("#rule-max-runs");
    const updateCadence = () => { const repeat = cadence.value === "repeat"; interval.disabled = !repeat; maxRuns.disabled = !repeat; };
    cadence.addEventListener("change", updateCadence); updateCadence();
    container.querySelector("#rule-preview").addEventListener("click", async (event) => {
      const button = event.currentTarget; const resultBox = container.querySelector("#rule-preview-result");
      const value = (id) => container.querySelector(`#${id}`).value.trim();
      const repeated = cadence.value === "repeat";
      const payload = {
        key: value("rule-key"), name: value("rule-name"), category_id: value("rule-category"),
        obtaining_id: value("rule-obtaining"), price: Number(value("rule-price")),
        quantity: Number(value("rule-quantity")), description: value("rule-description"),
        publish: value("rule-publish") === "publish",
        interval_minutes: repeated ? Number(value("rule-interval")) : null,
        max_runs: repeated && value("rule-max-runs") ? Number(value("rule-max-runs")) : null
      };
      if (!Number.isSafeInteger(payload.price) || !Number.isSafeInteger(payload.quantity)
          || (repeated && (!Number.isSafeInteger(payload.interval_minutes) || payload.interval_minutes < 15))) {
        toast("Проверьте цену, количество и интервал."); return;
      }
      button.disabled = true; resultBox.innerHTML = `<div class="muted">Проверяем параметры и права доступа…</div>`;
      try {
        const preview = await api("/api/listing-rules/preview", { method: "POST", body: payload });
        state.listingRulePreview = preview.confirmation_token;
        const samples = (preview.sample_names || []).map((name) => `<div class="metric-row"><span class="metric-name">${esc(name)}</span></div>`).join("");
        resultBox.innerHTML = `<div class="success-panel"><strong>Правило проверено</strong><div>${esc(preview.schedule)} · ${number(preview.quantity)} шт. · ${money(preview.price)}</div><div>${esc(preview.message)}</div></div>${samples}<button id="rule-confirm" class="btn">${preview.will_update_existing ? "Подтвердить обновление" : "Подтвердить и сохранить"}</button><button id="rule-cancel-preview" class="btn btn-quiet">Отмена</button>`;
        resultBox.querySelector("#rule-confirm").addEventListener("click", async (confirmButton) => {
          confirmButton.currentTarget.disabled = true;
          const confirmationToken = state.listingRulePreview;
          state.listingRulePreview = null; // Never reuse a token after sending the confirmation request.
          try {
            const saved = await api("/api/listing-rules/confirm", { method: "POST", body: { confirmation_token: confirmationToken } });
            resultBox.innerHTML = `<div class="success-panel">${esc(saved.message || "Правило сохранено.")}</div>`;
            toast("Правило сохранено."); await loadListingRules();
          } catch (error) {
            resultBox.innerHTML = `<div class="error-panel">${esc(error.message)} Проверьте список правил перед повторной отправкой.</div>`;
          }
        });
        resultBox.querySelector("#rule-cancel-preview").addEventListener("click", () => { state.listingRulePreview = null; resultBox.innerHTML = ""; });
      } catch (error) { resultBox.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
      finally { button.disabled = false; }
    });
  }

  async function loadRelistPreview() {
    const box = document.getElementById("relist-box");
    if (!box) return;
    box.innerHTML = `<div class="muted">Проверяем список EXPIRED…</div>`;
    try {
      const data = await api("/api/actions/relist/preview", { method: "POST", body: {} });
      state.relistPreview = data;
      const rows = (data.items || []).map((item) => `<div class="metric-row"><span class="metric-name">${esc(item.name)}</span><span class="metric-value">${money(item.price)}</span></div>`).join("");
      box.innerHTML = `<div class="muted" style="margin:10px 0">Найдено EXPIRED: ${number(data.found)} · Лимит: ${number(data.limit)}${data.truncated ? " · список неполный" : ""}</div>${rows || `<div class="empty-state">Просроченных карточек нет.</div>`}<p class="muted">${esc(data.message)}</p>${data.found ? `<button id="relist-confirm" class="btn">Подтвердить перевыставление</button>` : ""}`;
      const confirm = document.getElementById("relist-confirm");
      if (confirm) confirm.addEventListener("click", runRelist);
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  async function runRelist() {
    const preview = state.relistPreview;
    const box = document.getElementById("relist-box");
    if (!preview || !preview.confirmation_token || !box) return;
    box.innerHTML = `<div class="muted">Создаём задание…</div>`;
    try {
      const job = await api("/api/actions/relist/run", { method: "POST", body: { confirmation_token: preview.confirmation_token } });
      state.relistPreview = null;
      await pollJob(job.job_id, box, "Перевыставление");
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  async function loadRecreatePreview() {
    const box = document.getElementById("recreate-box");
    if (!box) return;
    box.innerHTML = `<div class="muted">Подбираем карточку и проверяем ограничения…</div>`;
    try {
      const data = await api("/api/actions/recreate/preview", { method: "POST", body: {} });
      state.recreatePreview = data.can_confirm ? String(data.confirmation_token || "") : "";
      box.innerHTML = `<div class="preview-copy">${esc(data.message).replace(/\n/g, "<br>")}</div>${data.can_confirm ? `<div class="action-row"><button id="recreate-confirm" class="btn">Подтверждаю пересоздание</button><button id="recreate-cancel" class="btn btn-quiet">Отмена</button></div>` : ""}`;
      const confirm = document.getElementById("recreate-confirm");
      const cancel = document.getElementById("recreate-cancel");
      if (confirm) confirm.addEventListener("click", runRecreate);
      if (cancel) cancel.addEventListener("click", async () => {
        try { const result = await api("/api/actions/recreate/cancel", { method: "POST", body: {} }); box.innerHTML = `<div class="muted">${esc(result.message)}</div>`; state.recreatePreview = ""; }
        catch (error) { toast(error.message); }
      });
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  async function runRecreate() {
    const box = document.getElementById("recreate-box");
    if (!box || !state.recreatePreview) return;
    const token = state.recreatePreview;
    state.recreatePreview = "";
    box.innerHTML = `<div class="muted">Создаём задание на пересоздание…</div>`;
    try {
      const job = await api("/api/actions/recreate/confirm", { method: "POST", body: { confirmation_token: token } });
      await pollJob(job.job_id, box, "Пересоздание");
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  async function pollJob(jobId, container, label) {
    container.innerHTML = `<div class="job-status"><div class="loader"></div><div><strong>${esc(label)} выполняется</strong><div class="muted">Можно переключать разделы или закрыть Mini App. Статус операции сохранится на время работы сервера.</div></div></div>`;
    const start = Date.now();
    while (Date.now() - start < 45 * 60 * 1000) {
      await new Promise((resolve) => window.setTimeout(resolve, 1800));
      try {
        const job = await api(`/api/jobs/${encodeURIComponent(jobId)}`);
        if (job.status === "running") continue;
        const result = job.result || {};
        const message = result.message || (job.status === "succeeded" ? formatJobResult(result) : "Операция не завершена.");
        container.innerHTML = `<div class="${job.status === "succeeded" ? "success-panel" : "error-panel"}">${esc(message).replace(/\n/g, "<br>")}</div><button class="btn btn-quiet" data-refresh-operations>Обновить данные</button>`;
        container.querySelector("[data-refresh-operations]").addEventListener("click", () => renderOperations());
        if (job.status !== "succeeded") toast("Проверьте карточку в Playerok перед повтором.");
        return;
      } catch (error) {
        container.innerHTML = `<div class="error-panel">Не удалось получить статус: ${esc(error.message)}. Не запускайте действие повторно, пока не проверите Playerok.</div>`;
        return;
      }
    }
    container.innerHTML = `<div class="error-panel">Превышено время ожидания панели. Проверьте статус товара в Playerok и журнал операций. Не повторяйте операцию вслепую.</div>`;
  }

  function formatJobResult(result) {
    if (Array.isArray(result.verified)) return `Подтверждено: ${result.verified.length}. Не завершено: ${(result.failed || []).length}.`;
    return result.success ? "Операция выполнена." : "Операция завершена. Проверьте результат в Playerok.";
  }

  async function loadAutomations(features) {
    const box = document.getElementById("automation-list");
    const createArea = document.getElementById("automation-create-area");
    try {
      const data = await api("/api/automations");
      const rows = (data.items || []).map((task) => {
        const typeName = ({ relist_expired: "Автоподнятие EXPIRED (повторная публикация)", recreate_auto: "Авто-пересоздание", auto_discount: "Автоскидка", event_workflow: "Сценарий по событию" })[task.type] || task.type;
        const triggerName = ({ deal_paid: "Оплата", deal_confirmed: "Подтверждение", deal_refund: "Возврат", deal_failed: "Неуспешная сделка" })[task.trigger] || task.trigger;
        const stepsPreview = task.type === "event_workflow" ? `<details class="workflow-preview"><summary>Цепочка действий</summary>${(task.actions || []).map((step, index) => `<div class="workflow-preview-step"><span>${index + 1}. ${Number(step.delay_minutes) > 0 ? `через ${number(step.delay_minutes)} мин` : "сразу"}</span><span>${esc(step.message || "Уведомление владельцу")}</span></div>`).join("") || `<div class="muted">Старый сценарий: одно уведомление сразу.</div>`}</details>` : "";
        const details = task.type === "auto_discount"
          ? `Товар ${task.item_id} · −${number(task.percent)}% каждые ${number(task.interval_hours)} ч · нижняя граница ${money(task.min_price)}${task.min_profit ? ` · прибыль от ${money(task.min_profit)}` : ""}`
          : task.type === "event_workflow"
            ? `${triggerName}${task.item_id ? ` · карточка ${task.item_id}` : " · все карточки"}${task.buyer_id ? ` · покупатель ${task.buyer_id}` : ""}${task.min_price ? ` · от ${money(task.min_price)}` : ""}${task.max_price ? ` · до ${money(task.max_price)}` : ""} · шагов ${Math.max(1, (task.actions || []).length)}${task.pending_steps ? ` · в очереди ${number(task.pending_steps)}` : ""}`
            : `${task.interval_minutes ? `Каждые ${number(task.interval_minutes)} мин` : "Интервал не указан"}${task.limit ? ` · лимит ${number(task.limit)}` : ""}${task.per_day ? ` · в сутки ${number(task.per_day)}` : ""}`;
        return `<div class="automation-row"><div class="automation-main"><strong>${esc(typeName)} · #${number(task.id)}</strong><div class="muted">${details}</div>${stepsPreview}<div class="muted">${task.last_result ? `Последний результат: ${esc(task.last_result)} · ` : ""}${task.quarantine_until ? `Карантин до ${date(task.quarantine_until)}` : `Следующий запуск: ${date(task.next_run_at)}`}</div></div><div class="automation-actions"><button class="btn btn-quiet" data-task-toggle="${task.id}" data-enabled="${task.enabled ? "1" : "0"}">${task.enabled ? "Пауза" : "Включить"}</button><button class="btn btn-danger" data-task-delete="${task.id}">Удалить</button></div></div>`;
      }).join("");
      box.innerHTML = rows || `<div class="empty-state">Активных расписаний не найдено.</div>`;
      box.querySelectorAll("[data-task-toggle]").forEach((button) => button.addEventListener("click", async () => {
        button.disabled = true;
        try { await api(`/api/automations/${button.dataset.taskToggle}`, { method: "PATCH", body: { enabled: button.dataset.enabled !== "1" } }); toast("Состояние задачи обновлено."); loadAutomations(features); }
        catch (error) { toast(error.message); button.disabled = false; }
      }));
      box.querySelectorAll("[data-task-delete]").forEach((button) => button.addEventListener("click", async () => {
        if (!window.confirm("Удалить это расписание?")) return;
        button.disabled = true;
        try { await api(`/api/automations/${button.dataset.taskDelete}`, { method: "DELETE" }); toast("Задача удалена."); loadAutomations(features); }
        catch (error) { toast(error.message); button.disabled = false; }
      }));

      const canCreateRelist = features.has("relist_expired");
      const canCreateRecreate = features.has("recreate_items");
      const canCreateDiscount = features.has("edit_items") && features.has("automation_repeat");
      const canCreateWorkflow = features.has("automation_repeat");
      const options = `${canCreateRelist ? `<option value="relist_expired">Автоподнятие EXPIRED (повторная публикация)</option>` : ""}${canCreateRecreate ? `<option value="recreate_auto">Авто-пересоздание</option>` : ""}${canCreateDiscount ? `<option value="auto_discount">Автоскидка с защитной ценой</option>` : ""}${canCreateWorkflow ? `<option value="event_workflow">Сценарий по событию</option>` : ""}`;
      createArea.innerHTML = options ? `<div class="section-title" style="margin:15px 0 9px">Новое правило автоматизации</div><div class="toolbar"><select id="automation-type" class="field">${options}</select><div id="automation-interval-wrap"><input id="automation-interval" class="field" type="number" min="60" max="10080" step="1" value="360" aria-label="Интервал в минутах"></div></div><div class="toolbar" id="automation-extra"></div><button id="automation-create" class="btn">Создать правило</button><p id="automation-hint" class="muted"></p>` : `<div class="muted">Нет функций, для которых можно создать расписание.</div>`;
      const typeSelect = document.getElementById("automation-type");
      if (typeSelect) {
        const intervalWrap = document.getElementById("automation-interval-wrap");
        const extra = document.getElementById("automation-extra");
        const hint = document.getElementById("automation-hint");
        const updateExtra = () => {
          const type = typeSelect.value;
          if (type === "event_workflow") {
            intervalWrap.innerHTML = "";
            extra.innerHTML = `
              <div class="workflow-config">
                <div class="workflow-grid">
                  <label class="field-label">Событие<select id="workflow-trigger" class="field"><option value="deal_paid">Покупатель оплатил</option><option value="deal_confirmed">Сделка подтверждена</option><option value="deal_refund">Возврат</option><option value="deal_failed">Неуспешная сделка</option></select></label>
                  <label class="field-label">ID карточки<input id="workflow-item-id" class="field" maxlength="128" placeholder="Любая карточка"></label>
                  <label class="field-label">ID покупателя<input id="workflow-buyer-id" class="field" maxlength="128" placeholder="Любой покупатель"></label>
                  <label class="field-label">Сумма от, ₽<input id="workflow-min-price" class="field" type="number" min="0" max="1000000000" value="0"></label>
                  <label class="field-label">Сумма до, ₽<input id="workflow-max-price" class="field" type="number" min="0" max="1000000000" placeholder="Без ограничения"></label>
                </div>
                <div class="workflow-steps-head"><div><strong>Цепочка действий</strong><div class="muted">Шаги выполняются по порядку. Задержки переживают перезапуск.</div></div><button type="button" id="workflow-add-step" class="btn btn-quiet">＋ Добавить шаг</button></div>
                <div id="workflow-step-list" class="workflow-step-list"></div>
              </div>`;
            const stepList = extra.querySelector("#workflow-step-list");
            const addStep = (delay = 0, message = "") => {
              if (stepList.children.length >= 5) { toast("Максимум 5 шагов в одном сценарии."); return; }
              const index = stepList.children.length + 1;
              const step = document.createElement("div"); step.className = "workflow-step";
              step.innerHTML = `<div class="workflow-step-top"><strong>Шаг ${index}</strong><button type="button" class="btn btn-danger btn-small" data-workflow-remove>Удалить</button></div><label class="field-label">Пауза до этого шага, минут<input class="field workflow-delay" type="number" min="0" max="10080" step="1" value="${Number(delay) || 0}"></label><label class="field-label">Текст уведомления<textarea class="field workflow-message" maxlength="240" rows="2" placeholder="{item} · {price} ₽ · сделка #{deal_id}">${esc(message)}</textarea></label>`;
              step.querySelector("[data-workflow-remove]").addEventListener("click", () => { step.remove(); Array.from(stepList.children).forEach((row, i) => { const heading = row.querySelector(".workflow-step-top strong"); if (heading) heading.textContent = `Шаг ${i + 1}`; }); });
              stepList.appendChild(step);
            };
            addStep(0, "Новая сделка: {item} · {price} ₽ · #{deal_id}");
            extra.querySelector("#workflow-add-step").addEventListener("click", () => addStep(60, "Напоминание по сделке #{deal_id}"));
            hint.textContent = "Доступно до 5 уведомлений в цепочке. Паузы накопительные: каждый шаг стартует после предыдущего; до 7 дней на шаг. Очередь сохраняется и автоматически продолжается после перезапуска. Условия проверяются по событию, товару, покупателю и сумме. Пока поддерживаются только безопасные уведомления владельцу.";
          } else if (type === "auto_discount") {
            intervalWrap.innerHTML = "";
            extra.innerHTML = `<input id="discount-item-id" class="field" maxlength="128" placeholder="ID товара Playerok" aria-label="ID товара"><input id="discount-percent" class="field" type="number" min="1" max="50" value="5" aria-label="Шаг снижения в процентах"><input id="discount-interval-hours" class="field" type="number" min="1" max="2160" value="24" aria-label="Интервал в часах"><input id="discount-min-price" class="field" type="number" min="1" max="1000000000" placeholder="Минимальная цена, ₽" aria-label="Минимальная цена"><input id="discount-min-profit" class="field" type="number" min="1" max="1000000000" placeholder="Минимальная прибыль (необязательно)" aria-label="Минимальная прибыль">`;
            hint.textContent = "Скидка пропускает недавно проданные и неактивные товары. Новая цена применяется через проверяемую очередь. При заданной минимальной прибыли защитная цена рассчитывается из сохранённой себестоимости и комиссии и имеет приоритет над минимальной ценой.";
          } else {
            intervalWrap.innerHTML = `<input id="automation-interval" class="field" type="number" min="60" max="10080" step="1" value="360" aria-label="Интервал в минутах">`;
            const recreate = type === "recreate_auto";
            extra.innerHTML = recreate
              ? `<input id="automation-limit" class="field" type="number" min="1" max="30" value="1" aria-label="Количество за запуск"><input id="automation-per-day" class="field" type="number" min="1" max="200" value="3" aria-label="Количество за сутки">`
              : `<label class="field-label">Количество EXPIRED карточек за запуск<input id="automation-limit" class="field" type="number" min="1" max="20" value="20" aria-label="Количество EXPIRED карточек за запуск"></label>`;
            hint.textContent = recreate
              ? "Авто-пересоздание доступно только после успешного ручного пересоздания и проверки результата."
              : "Регулярная повторная публикация только EXPIRED карточек: до 20 за запуск. Первый пробный автоматический запуск защищён лимитом в 1 карточку; платное продвижение активных товаров здесь не покупается.";
          }
        };
        typeSelect.addEventListener("change", updateExtra);
        updateExtra();
        document.getElementById("automation-create").addEventListener("click", async () => {
          let settings;
          if (typeSelect.value === "event_workflow") {
            const val = (id) => document.getElementById(id).value.trim();
            const minimum = Number(val("workflow-min-price") || 0);
            const maximum = val("workflow-max-price") === "" ? null : Number(val("workflow-max-price"));
            if (!Number.isSafeInteger(minimum) || minimum < 0 || minimum > 1000000000
                || (maximum !== null && (!Number.isSafeInteger(maximum) || maximum < minimum || maximum > 1000000000))) {
              toast("Проверьте диапазон суммы."); return;
            }
            const actions = Array.from(document.querySelectorAll("#workflow-step-list .workflow-step")).map((row) => ({
              type: "notify_owner", delay_minutes: Number(row.querySelector(".workflow-delay").value || 0),
              message: row.querySelector(".workflow-message").value.trim()
            }));
            if (!actions.length || actions.length > 5 || actions.some((action) => !Number.isSafeInteger(action.delay_minutes)
                || action.delay_minutes < 0 || action.delay_minutes > 10080 || action.message.length > 240)) {
              toast("Проверьте шаги, текст и задержки (0–10 080 минут)."); return;
            }
            settings = { trigger: val("workflow-trigger"), item_id: val("workflow-item-id"),
              buyer_id: val("workflow-buyer-id"), min_price: minimum, max_price: maximum, actions };
          } else if (typeSelect.value === "auto_discount") {
            const val = (id) => document.getElementById(id).value.trim();
            settings = { item_id: val("discount-item-id"), percent: Number(val("discount-percent")),
              interval_hours: Number(val("discount-interval-hours")), min_price: Number(val("discount-min-price")),
              min_profit: val("discount-min-profit") ? Number(val("discount-min-profit")) : null };
            if (!settings.item_id || !Number.isSafeInteger(settings.percent) || settings.percent < 1 || settings.percent > 50
                || !Number.isSafeInteger(settings.interval_hours) || settings.interval_hours < 1 || settings.interval_hours > 2160
                || !Number.isSafeInteger(settings.min_price) || settings.min_price <= 0
                || (settings.min_profit !== null && (!Number.isSafeInteger(settings.min_profit) || settings.min_profit <= 0))) {
              toast("Проверьте ID товара, процент, интервал и защитные цены."); return;
            }
          } else {
            const interval = Number(document.getElementById("automation-interval").value);
            const limit = Number(document.getElementById("automation-limit").value);
            settings = typeSelect.value === "recreate_auto"
              ? { interval_minutes: interval, per_run: limit, per_day: Number(document.getElementById("automation-per-day").value), quarantine_hours: 24 }
              : { interval_minutes: interval, limit };
          }
          const button = document.getElementById("automation-create"); button.disabled = true;
          try { const result = await api("/api/automations", { method: "POST", body: { type: typeSelect.value, settings } }); toast(result.message || "Правило создано."); loadAutomations(features); }
          catch (error) { toast(error.message); button.disabled = false; }
        });
      }
    } catch (error) {
      if (box) box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`;
    }
  }

  async function loadAutomationHistory() {
    const box = document.getElementById("workflow-history");
    if (!box) return;
    try {
      const data = await api("/api/automations/history");
      const labels = { event_workflow_create: "Сценарий создан", event_workflow_run: "Событие обработано", event_workflow_action: "Отложенный шаг выполнен" };
      const rows = (data.items || []).map((item) => `<div class="metric-row"><div><strong class="metric-name">${esc(labels[item.operation] || item.operation)}</strong><div class="muted">${esc(date(item.created_at))}</div></div><span class="tag ${item.result === "ok" ? "good" : "warn"}">${esc(item.result || "—")}</span></div>`).join("");
      box.innerHTML = rows || `<div class="empty-state">Пока нет выполненных сценариев.</div>`;
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  async function loadPriceQueue() {
    const box = document.getElementById("price-queue");
    if (!box) return;
    try {
      const data = await api("/api/price-queue");
      const reasonLabels = { manual: "Ручное изменение", discount: "Скидка", competitor_recommendation: "Рекомендация конкурента", competitor_auto_reprice: "Автоснижение по конкуренту" };
      const rows = (data.items || []).map((row) => `<div class="metric-row"><div><div class="metric-name">#${number(row.id)} · ${esc(row.item_id)}</div><div class="muted">${esc(reasonLabels[row.reason] || row.reason || "Изменение цены")} · ${esc(row.status)}${row.error ? ` · ${esc(row.error)}` : ""}</div></div><div class="metric-value">${money(row.old_price)} → ${money(row.new_price)}</div></div>`).join("");
      box.innerHTML = rows || `<div class="empty-state">Очередь пока пуста.</div>`;
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  async function downloadFinanceCsv() {
    const days = Number(document.getElementById("finance-period")?.value || 30);
    try {
      const response = await fetch(`/api/export/finance.csv?days=${encodeURIComponent(days)}`, {
        method: "GET", cache: "no-store", credentials: "omit",
        headers: { "Authorization": `tma ${initData}`, "Accept": "text/csv" },
      });
      if (!response.ok) {
        const error = await response.json().catch(() => ({}));
        throw new Error(error.message || "Не удалось сформировать отчёт.");
      }
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement("a");
      anchor.href = url; anchor.download = `playerok-finance-${days}d.csv`;
      document.body.appendChild(anchor); anchor.click(); anchor.remove(); URL.revokeObjectURL(url);
      toast("Финансовый отчёт подготовлен.");
    } catch (error) { toast(error.message); }
  }

  function renderAnalytics() {
    view.innerHTML = `
      ${pageHeader("ПОКАЗАТЕЛИ И ДАННЫЕ", "Аналитика", "Показатели карточек формируются из текущего ответа Playerok. Финансовые данные берутся только из локальной истории сделок.")}
      <div id="analytics-results"><section class="panel loading-card"><div class="loader"></div><div class="loading-title">Анализируем магазин</div><div class="muted">Получаем счётчики и сравниваем с предыдущим замером</div></section></div>`;
    loadAnalytics();
  }

  async function waitForAnalyticsJob(jobId, container) {
    const startedAt = Date.now();
    while (Date.now() - startedAt < 45 * 60 * 1000) {
      await new Promise((resolve) => window.setTimeout(resolve, 1800));
      const job = await api(`/api/jobs/${encodeURIComponent(jobId)}`, { timeoutMs: 10000 });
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

  async function loadAnalytics() {
    const container = document.getElementById("analytics-results");
    try {
      const started = await api("/api/analytics/jobs", { method: "POST", body: {}, timeoutMs: 10000 });
      const data = await waitForAnalyticsJob(started.job_id, container);
      state.analytics = data;
      const rankedItems = Array.isArray(data.top_items) ? data.top_items : [];
      const top = rankedItems.map((item, index) => {
        const age = item.age_days == null ? "Возраст неизвестен" : `На площадке ${number(item.age_days)} дн.`;
        const dateLabel = item.published_at ? `Опубликована: ${date(item.published_at)}` : item.created_at ? `Создана: ${date(item.created_at)}` : "Дата карточки не указана";
        const viewsLabel = item.views == null ? "—" : number(item.views);
        const conversion = item.conversion_percent == null ? "Конверсия —" : `Конверсия ${number(item.conversion_percent)}%`;
        const dealsLabel = item.deals == null ? "сделки —" : `${number(item.deals)} ${item.deals_source === "local_history" ? "локально найденных продаж" : "сделок"}`;
        return `<div class="metric-row"><div class="analytics-item-copy"><div class="metric-name">${String(index + 1).padStart(2, "0")} · ${esc(item.name)}</div><div class="muted">${esc(statusName(item.status))} · ${dealsLabel} · ${conversion} · ${esc(age)} · ${esc(dateLabel)} ${item.views_delta == null ? "" : `· просмотры ${item.views_delta >= 0 ? "+" : ""}${number(item.views_delta)}`}</div></div><div class="metric-value">${viewsLabel} <span class="muted">просм.</span></div></div>`;
      }).join("");
      const chartItems = rankedItems.filter((item) => item.views != null).slice(0, 7);
      const maxViews = Math.max(1, ...chartItems.map((item) => Number(item.views) || 0));
      const chart = chartItems.map((item, index) => {
        const views = Math.max(0, Number(item.views) || 0);
        const height = Math.max(3, Math.round(views / maxViews * 100));
        return `<div class="chart-bar-wrap" title="${esc(item.name)}: ${number(views)} просмотров"><div class="chart-bar" style="height:${height}%"></div><div class="chart-label">${String(index + 1).padStart(2, "0")}</div></div>`;
      }).join("");
      container.innerHTML = `
        <div class="kpi-grid">${metric("Карточек", number(data.items_count))}${metric("Просмотры", data.views_total == null ? "Нет данных" : number(data.views_total), "kpi-cyan")}${metric("Сделки по карточкам", data.deals_total == null ? (Number(data.local_deals_total) > 0 ? `${number(data.local_deals_total)}*` : "Нет данных") : number(data.deals_total), "kpi-violet")}${metric("EXPIRED", number(data.expired_count), "kpi-green")}</div>
        <div class="muted">Счётчики Playerok: просмотры ${number(data.views_known_count || 0)} из ${number(data.items_count || 0)} карточек, сделки ${number(data.deals_known_count || 0)}. Общая сумма показывается только при наличии данных по всем карточкам. Дополнительно локальная история содержит ${number(data.local_deals_total || 0)} подтверждённых продаж по ${number(data.local_deals_items_count || 0)} карточкам; они отмечены отдельно и не подменяют счётчик Playerok.</div>
        <div class="section-head"><div class="section-title">Продажи и возвраты за всё время</div><div class="section-note">С момента первой синхронизации с ботом</div></div>
        <section class="panel">${data.all_time ? `<div class="kpi-grid">${metric("Подтверждено", number(data.all_time.sales_count))}${metric("Выручка", money(data.all_time.revenue), "kpi-cyan")}${metric("Возвраты", `${number(data.all_time.refund_count)} · ${money(data.all_time.refund_amount)}`, "kpi-violet")}${metric("Отмены", `${number(data.all_time.cancellation_count)} · ${money(data.all_time.cancellation_amount)}`, "kpi-green")}</div><div class="metric-row"><span class="metric-name">Без цены · продажи / возвраты / отмены</span><strong>${number(data.all_time.missing_price)} / ${number(data.all_time.refund_missing_price)} / ${number(data.all_time.cancellation_missing_price)}</strong></div><div class="metric-row"><span class="metric-name">Оплачено, ожидает завершения</span><strong>${number(data.all_time.active_count)} · ${money(data.all_time.active_amount)}</strong></div>${data.all_time.net_profit == null ? "" : `<div class="metric-row"><span class="metric-name">Чистая прибыль за всё время</span><strong>${money(data.all_time.net_profit)}</strong></div>`}<div class="muted">${number(data.all_time.missing_price)} продаж без цены · ${number(data.all_time.missing_cost || 0)} продаж без себестоимости. Возвратов без даты: ${number(data.all_time.refund_unknown_date_count || 0)}; отмен без даты: ${number(data.all_time.cancellation_unknown_date_count || 0)}. Они учитываются в общем количестве, но не распределяются по периодам. Если цена отсутствовала в сохранённой сделке, она указана в счётчике «без цены» и не входит в денежную сумму. Это локальная история синхронизированных сделок, а не полный отчёт Playerok за период до подключения бота.</div>` : `<div class="empty-state">Финансовая сводка недоступна или скрыта в настройках статистики.</div>`}</section>
        <div class="section-head"><div class="section-title">Конверсия карточек</div><div class="section-note">Сделки / просмотры</div></div>
        <section class="panel"><div class="kpi-value">${data.conversion_percent == null ? "Нет данных" : `${number(data.conversion_percent)}%`}</div><div class="muted">${data.high_views_no_deals_count == null ? "Нельзя определить: Playerok не вернул оба счётчика просмотров и сделок." : `У ${number(data.high_views_no_deals_count)} карточек не менее 30 просмотров и пока нет сделок (учтены только карточки с обоими счётчиками).`}</div></section>
        <div class="section-head"><div class="section-title">AI Seller · рекомендации и прогноз</div><div class="section-note">Локальная аналитика</div></div>
        <section class="panel"><div id="seller-intelligence"><div class="loader"></div><div class="muted">Анализируем синхронизированные данные</div></div></section>
        <div class="section-head"><div class="section-title">Активность карточек</div><div class="section-note">Просмотры · топ ${chartItems.length}</div></div>
        <section class="panel">${chart ? `<div class="chart-bars">${chart}</div>` : `<div class="empty-state">Пока нет данных для графика.</div>`}</section>
        <div class="section-head"><div class="section-title">Рейтинг карточек</div><div class="section-note">По просмотрам</div></div>
        <section class="panel">${top || `<div class="empty-state">Нет карточек для анализа.</div>`}</section>
        <div class="section-head"><div class="section-title">Финансы за период</div><select id="finance-period" class="field select-field" style="max-width:130px"><option value="7">7 дней</option><option value="30" selected>30 дней</option><option value="90">90 дней</option></select></div>
        <section class="panel"><div id="finance-content"><div class="muted">Загружаем финансовую сводку…</div></div></section>
        <div class="section-head"><div class="section-title">Сводка по всем подключениям</div><select id="accounts-analytics-period" class="field select-field" style="max-width:130px"><option value="7">7 дней</option><option value="30" selected>30 дней</option><option value="90">90 дней</option></select></div>
        <section class="panel"><div id="accounts-analytics-content"><div class="muted">Загружаем сводку аккаунтов…</div></div></section>
        <div class="muted" style="margin:12px 3px">Данные формируются из локальной истории сделок. Прибыль включает только продажи с учтённой себестоимостью. Выручка не равна прибыли; синхронизированные данные могут быть неполными.</div>
        <div class="button-row" style="display:flex;gap:8px;margin-top:12px"><button id="refresh-analytics" class="btn">↻ Обновить аналитику</button><button id="export-finance" class="btn btn-quiet">↓ Скачать CSV</button></div>`;
      document.getElementById("refresh-analytics").addEventListener("click", loadAnalytics);
      document.getElementById("export-finance").addEventListener("click", downloadFinanceCsv);
      const periodSelect = document.getElementById("finance-period");
      periodSelect.addEventListener("change", () => loadFinancials(Number(periodSelect.value)));
      loadFinancials(30);
      loadAccountsAnalytics(30);
      document.getElementById("accounts-analytics-period").addEventListener("change", (event) => loadAccountsAnalytics(Number(event.target.value)));
      loadSellerIntelligence();
    } catch (error) { showError(container, error.message); }
  }

  async function loadAccountsAnalytics(days) {
    const box = document.getElementById("accounts-analytics-content"); if (!box) return;
    try {
      const data = await api(`/api/analytics/accounts?days=${days}`);
      const total = data.aggregate || {};
      const rows = (data.accounts || []).map((row) => `<div class="metric-row"><div><strong>${esc(row.label)}</strong><div class="muted">${row.visible ? `${number(row.sales_count)} продаж · возвратов ${number(row.refund_count)}` : "Статистика скрыта настройкой аккаунта"}</div></div><div class="metric-value">${row.visible ? money(row.revenue) : "—"}</div></div>`).join("");
      box.innerHTML = `<div class="kpi-grid">${metric("Продаж", number(total.sales_count))}${metric("Выручка", money(total.revenue), "kpi-cyan")}${metric("Возвраты", money(total.refund_amount), "kpi-violet")}${metric("Чистая прибыль", money(total.profit), "kpi-green")}</div>${rows || `<div class="empty-state">Нет подключённых аккаунтов с историей.</div>`}<div class="muted">${esc(data.note)}</div>`;
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  async function loadSellerIntelligence() {
    const box = document.getElementById("seller-intelligence");
    if (!box) return;
    try {
      const data = await api("/api/seller-intelligence");
      const forecast = data.forecast || {};
      const confidence = ({ high: "Высокая", medium: "Средняя", low: "Низкая" })[forecast.confidence] || "—";
      const forecastHtml = forecast.available
        ? `<div class="kpi-grid">${metric("Продаж за 7 дней · прогноз", number(forecast.sales_next_7_days), "kpi-cyan")}${metric("Выручка · прогноз", money(forecast.revenue_next_7_days), "kpi-violet")}</div><div class="muted">Последние 7 дней: ${number(forecast.last_7_sales)} · предыдущие: ${number(forecast.previous_7_sales)} · изменение: ${forecast.change_percent == null ? "недостаточно данных" : `${forecast.change_percent > 0 ? "+" : ""}${number(forecast.change_percent)}%`} · уверенность: ${confidence}</div><p class="muted">${esc(forecast.disclaimer || "Оценка по истории подтверждённых сделок.")}</p>`
        : `<div class="empty-state">${esc(forecast.reason || "Недостаточно данных для прогноза.")}</div>`;
      const cards = (data.insights || []).map((insight) => `<div class="crm-card"><div class="crm-head"><strong>${esc(insight.title)}</strong><span class="tag ${insight.severity === "warning" ? "warn" : insight.severity === "success" ? "good" : ""}">${esc(insight.severity)}</span></div><p class="muted">${esc(insight.message)}</p><div class="muted">Основание: ${esc(insight.evidence)}</div></div>`).join("");
      box.innerHTML = `${forecastHtml}<div class="section-title" style="margin-top:14px">Рекомендации продавцу</div>${cards || `<div class="empty-state">Пока нет рекомендаций.</div>`}<div class="muted">Движок: ${esc(data.engine || "rules")}. Внешняя генеративная модель не используется; рекомендации можно проверить по указанным метрикам.</div>`;
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  async function loadFinancials(days) {
    const container = document.getElementById("finance-content");
    if (!container) return;
    container.innerHTML = `<div class="muted">Загружаем финансовые данные за ${number(days)} дней…</div>`;
    try {
      const data = await api(`/api/finance?days=${encodeURIComponent(days)}`);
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
          ${metric("Выручка", money(sales.revenue), "kpi-cyan")}
          ${metric("Текущие ожидания", number(sales.waiting_count), "kpi-violet")}
          ${metric("В ожидании", money(sales.waiting_total), "kpi-green")}
        </div>
        <div class="metric-row"><div class="metric-name">Возвраты</div><div class="metric-value">${number(data.refunds?.count)} · ${money(data.refunds?.amount)}</div></div>
        <div class="metric-row"><div class="metric-name">Отмены</div><div class="metric-value">${number(data.cancellations?.count)} · ${money(data.cancellations?.amount)}</div></div>
        ${(data.refunds?.unknown_date_count || data.cancellations?.unknown_date_count) ? `<div class="muted">В истории есть события без даты Playerok: возвратов ${number(data.refunds?.unknown_date_count)} · отмен ${number(data.cancellations?.unknown_date_count)}. Они включены в общие итоги, но не могут быть отнесены к выбранному периоду.</div>` : ""}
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
    } catch (error) { container.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  function renderTools() {
    view.innerHTML = `${pageHeader("ПОМОЩНИКИ ПРОДАВЦА", "Помощники продавца", "Дополнительные инструменты для ежедневной работы: сроки заказов, расчёты, продажи и проверка текста.")}
      <section class="panel"><div class="section-head"><div class="section-title">⏳ Сроки выполнения заказов</div><button id="deadlines-refresh" class="btn btn-quiet">Обновить</button></div><p class="wallet-intro-copy">Показываем оплаченные заказы, по которым ещё важно выполнить обязательства.</p><div id="deadlines-content"><div class="loader"></div><div class="muted">Загружаем активные заказы…</div></div></section>
      <section class="panel"><details><summary class="section-title">Калькулятор Premium и продвижения</summary><p class="muted">Расчёт примерный и ничего не покупает: он помогает оценить комиссию, себестоимость и расходы на продвижение до изменения карточки.</p><div class="bulk-form"><label>Цена товара<input id="premium-price" class="field" type="number" min="1" step="1" value="1000"></label><label>Комиссия<select id="premium-fee" class="field select-field"><option value="10">10%</option><option value="20" selected>20%</option></select></label><label>Себестоимость<input id="premium-cost" class="field" type="number" min="0" step="1" value="0"></label><label>Доп. комиссия вывода, %<input id="premium-withdrawal" class="field" type="number" min="0" max="50" step="0.1" value="0"></label><label>Тариф Premium<select id="premium-enabled" class="field select-field"><option value="false">Без Premium</option><option value="true">С Premium / «Оставить в продаже»</option></select></label><label>Ожидаемые продажи по «Оставить в продаже»<input id="premium-sales" class="field" type="number" min="1" max="100" step="1" value="1"></label><label>Количество поднятий<input id="premium-boosts" class="field" type="number" min="0" max="100" step="1" value="0"></label></div><button id="premium-calculate" class="btn">Рассчитать</button><div id="premium-result" class="operation-result"></div></details></section>
      <section class="panel"><div class="section-head"><div class="section-title">🕒 Когда чаще происходят продажи</div><label class="wallet-period-label" for="heatmap-days">Период<select id="heatmap-days" class="field select-field"><option value="7">7 дней</option><option value="30" selected>30 дней</option><option value="90">90 дней</option><option value="all">Всё время</option></select></label></div><div id="heatmap-content"><div class="loader"></div><div class="muted">Загружаем статистику продаж…</div></div></section>
      <section class="panel"><div class="section-title">🛡 Проверка текста перед публикацией</div><p class="muted">Проверьте описание товара или сообщение покупателю на спорные формулировки. Результат — подсказка, а не гарантия модерации.</p><label class="wallet-period-label" for="compliance-kind">Что проверяем<select id="compliance-kind" class="field select-field"><option value="listing">Описание товара</option><option value="message">Сообщение покупателю</option></select></label><textarea id="compliance-text" class="field" rows="5" maxlength="12000" placeholder="Вставьте сюда текст для проверки"></textarea><button id="compliance-check" class="btn">Проверить текст</button><div id="compliance-result" class="operation-result"></div></section>
      <section class="panel"><div class="section-head"><div class="section-title">⭐ Отзывы покупателей</div><button id="seller-reviews-refresh" class="btn btn-quiet">Обновить</button></div><p class="wallet-intro-copy">Отзывы, полученные на Playerok. Старые записи могут подгружаться несколькими страницами.</p><div id="seller-reviews-content"><div class="loader"></div></div></section>`;
    state.sellerReviews = []; state.sellerReviewsCursor = null; state.sellerReviewsHasNext = false;
    loadDealDeadlines();
    loadSalesHeatmap("30");
    loadSellerReviews(false);
    document.getElementById("seller-reviews-refresh").addEventListener("click", () => loadSellerReviews(false));
    document.getElementById("deadlines-refresh").addEventListener("click", loadDealDeadlines);
    document.getElementById("heatmap-days").addEventListener("change", (event) => loadSalesHeatmap(event.target.value));
    document.getElementById("premium-calculate").addEventListener("click", calculatePremium);
    document.getElementById("compliance-check").addEventListener("click", checkComplianceText);
  }

  function renderWallet() {
    const available = state.bootstrap?.dashboard?.wallet_history_available === true;
    if (!available) {
      view.innerHTML = `${pageHeader("ФИНАНСЫ", "Кошелёк", "История пополнений, продаж, списаний и комиссий Playerok.")}<div class="empty-state"><div class="empty-icon">₽</div><strong>Раздел недоступен</strong><div>История кошелька доступна владельцу магазина и оператору при включённой функции статистики продаж.</div></div>`;
      return;
    }
    view.innerHTML = `${pageHeader("ФИНАНСЫ МАГАЗИНА", "Кошелёк", "Все движения средств в одном месте: поступления, списания, комиссии и статус каждой операции.")}
      <section class="wallet-intro panel"><div class="wallet-intro-icon" aria-hidden="true">₽</div><div><strong>История операций Playerok</strong><p>Это режим просмотра. Панель не отправляет платежи, не выводит деньги и не меняет баланс.</p></div></section>
      <section class="panel wallet-panel"><div class="section-head wallet-heading"><div><div class="section-title">Движение средств</div><div class="section-note">История загружается напрямую из подключённого аккаунта</div></div><button id="seller-transactions-refresh" class="btn btn-quiet">Обновить</button></div><div id="seller-transactions-content" aria-live="polite"><div class="loading-inline"><div class="loader"></div><div class="muted">Подключаемся к истории кошелька Playerok…</div></div></div></section>`;
    state.sellerTransactionsFilter = "all";
    const refresh = document.getElementById("seller-transactions-refresh");
    refresh.addEventListener("click", () => loadSellerTransactions(false));
    loadSellerTransactions(false);
  }

  function walletAmount(raw) {
    if (raw == null || String(raw).trim() === "") return null;
    const parsed = Number(String(raw).trim().replace(/\s+/g, "").replace(",", "."));
    return Number.isFinite(parsed) ? parsed : null;
  }

  function walletDirection(transaction) {
    const direction = String(transaction.direction || "").trim().toUpperCase();
    if (["OUT", "OUTGOING"].includes(direction)) return "out";
    if (["IN", "INCOMING"].includes(direction)) return "in";
    return "unknown";
  }

  function walletOperationLabel(operation) {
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

  function walletStatusLabel(status) {
    const labels = {
      PENDING: "Ожидает обработки", PROCESSING: "В обработке", CONFIRMED: "Подтверждена",
      ROLLED_BACK: "Возвращена", FAILED: "Не выполнена", COMPLETED: "Завершена",
      SUCCESS: "Успешна", CANCELLED: "Отменена"
    };
    const key = String(status || "").trim().toUpperCase();
    return labels[key] || (key ? key.replaceAll("_", " ").toLocaleLowerCase("ru-RU") : "Статус не указан");
  }

  function walletSummary(rows) {
    const summary = { inflow: 0, outflow: 0, fees: 0, invalid: 0 };
    rows.forEach((transaction) => {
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

  function renderWalletTransactions() {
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
    box.innerHTML = `${warningHtml}${errorHtml}${rows.length ? `<div class="kpi-grid wallet-summary-grid">${metric("Поступило · загружено", money(summary.inflow), "kpi-green")}${metric("Списано · загружено", money(summary.outflow), "kpi-violet")}${metric("Комиссии · загружено", money(summary.fees), "kpi-cyan")}</div><div class="wallet-list-toolbar"><span>${countText}</span><div class="wallet-filters" role="group" aria-label="Фильтр операций"><button type="button" data-wallet-filter="all" aria-pressed="${state.sellerTransactionsFilter === "all"}">Все</button><button type="button" data-wallet-filter="in" aria-pressed="${state.sellerTransactionsFilter === "in"}">Поступления</button><button type="button" data-wallet-filter="out" aria-pressed="${state.sellerTransactionsFilter === "out"}">Списания</button></div></div>${transactionRows || `<div class="empty-state wallet-filter-empty">В этой категории пока нет загруженных операций.</div>`}` : emptyHtml}${summary.invalid ? `<div class="muted wallet-note">Не удалось распознать сумму или комиссию в ${number(summary.invalid)} полях. Такие значения не включены в итоги.</div>` : ""}${state.sellerTransactionsHasNext ? `<div class="wallet-more-row"><button type="button" id="seller-transactions-more" class="btn" ${state.sellerTransactionsLoading ? "disabled" : ""}>${state.sellerTransactionsLoading ? "Загружаем…" : "Показать ещё операции"}</button></div>` : ""}<div class="muted wallet-note">Данные только для просмотра. Платёжные реквизиты и конфиденциальные данные не отображаются.</div>`;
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

  async function loadSellerTransactions(append) {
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
      state.sellerTransactionsError = error.message || "Не удалось загрузить историю кошелька.";
      state.sellerTransactionsErrorCode = error.code || "";
    } finally {
      state.sellerTransactionsLoading = false;
      renderWalletTransactions();
    }
  }

  async function loadDealDeadlines() {
    const box = document.getElementById("deadlines-content"); if (!box) return;
    try {
      const data = await api("/api/seller-tools/deadlines");
      const rows = (data.items || []).map((item) => `<div class="metric-row"><div><strong>${esc(item.item_name || "Заказ")}</strong><div class="muted">ID ${esc(item.deal_id)} · срок ${date(item.due_at)}</div><div class="muted">${item.seconds_remaining < 0 ? "Просрочен" : `Осталось ${number(Math.ceil(item.seconds_remaining / 3600))} ч`}</div></div><span class="tag ${item.urgency === "critical" ? "bad" : item.urgency === "high" ? "warn" : "good"}">${esc(item.stage)}</span></div>`).join("");
      box.innerHTML = `<div class="kpi-grid">${metric("Оплачено и не отправлено", number(data.active_paid))}${metric("Время подтверждено", number(data.verified), "kpi-cyan")}${metric("Срочные", number(data.urgent), "kpi-violet")}${metric("Просрочено", number(data.overdue), "kpi-green")}</div>${rows || `<div class="empty-state">Нет активных оплаченных заказов с подтверждённым временем оплаты.</div>`}${data.unverified_timestamp ? `<div class="muted">У ${number(data.unverified_timestamp)} старых заказов нет подтверждённого времени оплаты; SLA для них не рассчитывается.</div>` : ""}<div class="muted">${esc(data.note)}</div>`;
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  async function loadSalesHeatmap(period) {
    const box = document.getElementById("heatmap-content"); if (!box) return;
    const selectedPeriod = String(period || "30");
    const periodLabel = selectedPeriod === "all" ? "всё время" : `${number(selectedPeriod)} дней`;
    try {
      const data = await api(`/api/seller-tools/heatmap?days=${encodeURIComponent(selectedPeriod)}`);
      const maxHour = Math.max(1, ...(data.hours || []).map((row) => Number(row.sales) || 0));
      const bars = (data.hours || []).map((row) => `<div class="chart-bar-wrap" title="${row.hour}:00 — ${number(row.sales)} продаж"><div class="chart-bar" style="height:${Math.max(3, Math.round(row.sales / maxHour * 100))}%"></div><div class="chart-label">${String(row.hour).padStart(2, "0")}</div></div>`).join("");
      const weekdays = (data.weekdays || []).map((row) => `<div class="metric-row"><span class="metric-name">${esc(row.day)}</span><strong>${number(row.sales)} продаж</strong></div>`).join("");
      box.innerHTML = `<div class="kpi-value">${number(data.sales_count)} подтверждённых продаж</div><div class="muted">Период ${periodLabel} · ${esc(data.timezone)} · локальное время продавца</div><div class="chart-bars" style="margin-top:10px">${bars}</div><div class="section-title" style="margin-top:14px">По дням недели</div>${weekdays}<div class="muted">${esc(data.note)}</div>`;
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  async function loadSellerReviews(append) {
    const box = document.getElementById("seller-reviews-content"); if (!box) return;
    if (!append) { state.sellerReviews = []; state.sellerReviewsCursor = null; }
    box.innerHTML = `<div class="muted">Загружаем отзывы Playerok…</div>`;
    try {
      const cursor = append ? state.sellerReviewsCursor : null;
      const data = await api(`/api/seller/reviews${cursor ? `?cursor=${encodeURIComponent(cursor)}` : ""}`);
      state.sellerReviews = append ? state.sellerReviews.concat(data.items || []) : (data.items || []);
      state.sellerReviewsCursor = data.end_cursor; state.sellerReviewsHasNext = Boolean(data.has_next);
      const rows = state.sellerReviews.map((review) => `<article class="chat-message"><div class="metric-row"><strong>${"★".repeat(Math.max(0, Math.min(5, Number(review.rating) || 0)))}${"☆".repeat(5 - Math.max(0, Math.min(5, Number(review.rating) || 0)))}</strong><span class="muted">${esc(date(review.created_at))}</span></div><div>${esc(review.text || "Отзыв без текста")}</div><div class="muted">${esc(review.item_name || "Товар не указан")} · ${esc(review.buyer_username || "Покупатель")}</div></article>`).join("");
      box.innerHTML = `${data.stale ? `<div class="muted">${esc(data.warning || "Показаны сохранённые отзывы; обновление API временно недоступно.")}</div>` : ""}${data.sync_status?.synced_at ? `<div class="muted">Последняя локальная синхронизация: ${esc(timestamp(data.sync_status.synced_at))}</div>` : ""}<div class="kpi-grid">${metric("Отзывов в API", number(data.total ?? state.sellerReviews.length))}${metric("Средняя оценка страницы", data.average_rating_page == null ? "—" : `${data.average_rating_page} / 5`)}</div>${data.invalid_rating_count ? `<div class="muted">В ${number(data.invalid_rating_count)} отзывах рейтинг не распознан; они не включены в среднюю оценку.</div>` : ""}${rows || `<div class="empty-state">Отзывы пока не вернулись из Playerok.</div>`}${state.sellerReviewsHasNext ? `<button id="seller-reviews-more" class="btn btn-quiet">Загрузить ещё</button>` : ""}`;
      document.getElementById("seller-reviews-more")?.addEventListener("click", () => loadSellerReviews(true));
     } catch (error) {
      const transient = isTransientHttpError(error);
      box.innerHTML = `<div class="error-panel">${esc(error.message)}${transient ? " Временная ошибка Mini App или API Playerok; безопасное чтение уже повторялось автоматически. Повторите позже." : ""}</div><button id="seller-reviews-retry" class="btn btn-quiet">Повторить загрузку отзывов</button>`;
      document.getElementById("seller-reviews-retry")?.addEventListener("click", () => loadSellerReviews(false));
    }
  }


  async function calculatePremium() {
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

  async function checkComplianceText() {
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

  function renderDelivery() {
    const features = new Set(state.bootstrap.dashboard.features || []);
    view.innerHTML = `${pageHeader("ВЫПОЛНЕНИЕ ЗАКАЗОВ", "Автовыдача", "Зашифрованные шаблоны для цифровых товаров и контроль неуспешных отправок.")}
      ${features.has("auto_delivery") ? `
        <section class="panel">
          <div class="section-title">Новый шаблон выдачи</div>
          <p class="muted">Укажите ID одного товара, * для общего шаблона на все товары или name:часть названия для правила на КАЖДУЮ карточку, в названии которой встречается эта часть. Например, name:аккаунт охватит все объявления со словом «аккаунт» (в том числе новые, если название совпадёт), а не одну карточку. Это широкое правило — проверьте список совпадений перед использованием. Чтобы настроить ровно один товар — используйте его ID. Содержимое хранится в SecretStore зашифрованно и не показывается после сохранения.</p>
          <input id="delivery-item-id" class="field" maxlength="128" placeholder="ID товара, * или name:часть названия" aria-label="ID или правило товара">
          <textarea id="delivery-payload" class="field" rows="4" maxlength="8000" placeholder="Текст, инструкция, ссылка или данные для покупателя" aria-label="Содержимое шаблона" style="margin-top:9px"></textarea>
          <button id="delivery-save" class="btn" style="width:100%;margin-top:9px">Сохранить зашифрованный шаблон</button>
        </section>
        <div class="section-head"><div class="section-title">Шаблоны</div><button id="delivery-refresh" class="btn btn-quiet">Обновить</button></div>
        <section class="panel"><div id="delivery-templates"><div class="loader"></div></div></section>
        <section class="panel section-spaced">
          <div class="section-title">📦 Одноразовый склад ключей</div>
          <p class="muted">Добавьте по одной позиции на строку. Каждая позиция шифруется в SecretStore, атомарно резервируется за сделкой и выдаётся только один раз. Поддерживается общий шаблон * и отдельные товары.</p>
          <select id="delivery-pool-template" class="field select-field" aria-label="Шаблон склада"><option value="">Выберите существующий шаблон</option></select>
          <textarea id="delivery-stock-entries" class="field" rows="6" maxlength="2000000" placeholder="KEY-001
KEY-002
Логин: пароль" style="margin-top:9px" aria-label="Позиции одноразового склада"></textarea>
          <button id="delivery-stock-import" class="btn" style="width:100%;margin-top:9px">Зашифровать и добавить позиции</button>
          <div id="delivery-stock-result" class="muted" style="margin-top:8px"></div>
        </section>
        <div class="section-head"><div class="section-title">Требуют внимания</div><div class="section-note">failed / unknown / abandoned</div></div>
        <section class="panel"><div id="delivery-attention"><div class="loader"></div></div></section>
      ` : `<section class="panel"><div class="empty-state">Автовыдача недоступна для текущей подписки или отключена владельцем.</div></section>`}`;
    if (!features.has("auto_delivery")) return;
    document.getElementById("delivery-save").addEventListener("click", saveDeliveryTemplate);
    document.getElementById("delivery-refresh").addEventListener("click", loadDelivery);
    document.getElementById("delivery-stock-import").addEventListener("click", importDeliveryStock);
    loadDelivery();
  }

  async function loadDelivery() {
    const templatesBox = document.getElementById("delivery-templates");
    const attentionBox = document.getElementById("delivery-attention");
    if (!templatesBox || !attentionBox) return;
    try {
      const data = await api("/api/delivery");
      const templates = data.templates || [];
      templatesBox.innerHTML = `<label class="metric-row"><span class="metric-name">Автопауза правила автовыдачи при нулевом остатке</span><input id="delivery-auto-pause" type="checkbox" ${data.auto_pause_on_empty ? "checked" : ""}></label><p class="muted">Останавливает только шаблон выдачи в боте. Карточка Playerok остаётся опубликованной.</p>` + (templates.length ? `<div class="delivery-list">${templates.map((item) => `
        <article class="delivery-template">
          <div class="delivery-template-head"><div><div class="delivery-template-title">${esc(item.label)}</div><div class="muted">${esc(item.item_id)} · ${item.enabled ? "Включён" : "Выключен"}</div></div><span class="tag ${item.enabled ? "good" : "warn"}">${item.enabled ? "ON" : "OFF"}</span></div>
          ${item.stock_mode === "pool" ? `<div class="metric-row"><span class="metric-name">Одноразовый склад</span><span class="metric-value">${number(item.pool?.available || 0)} доступно</span></div><div class="muted">Зарезервировано: ${number(item.pool?.reserved || 0)} · выдано: ${number(item.pool?.sent || 0)} · неизвестный исход: ${number(item.pool?.unknown || 0)} · заблокировано: ${number(item.pool?.abandoned || 0)}</div>${(item.available_stock || []).length ? `<div class="pool-stock-list">${item.available_stock.map((stock) => `<div class="metric-row"><span class="metric-name">Позиция #${number(stock.id)} · ${date(stock.created_at)}</span><button class="btn btn-quiet" data-stock-remove="${number(stock.id)}">Удалить</button></div>`).join("")}</div>` : `<div class="muted">Нет доступных позиций для удаления.</div>`}<button class="btn btn-danger" data-stock-clear="${esc(item.item_id)}" ${Number(item.pool?.available || 0) === 0 ? "disabled" : ""}>Очистить неиспользованный остаток</button>` : `<div class="delivery-stock-row"><input class="field" type="number" min="0" max="100000" step="1" data-delivery-stock="${esc(item.item_id)}" value="${item.stock_left == null ? "" : Number(item.stock_left)}" placeholder="Без лимита" aria-label="Лимит выдач"><button class="btn btn-quiet" data-stock-save="${esc(item.item_id)}">Лимит</button></div>`}
          <div class="delivery-template-actions"><button class="btn btn-quiet" data-delivery-toggle="${esc(item.item_id)}" data-enabled="${item.enabled ? "1" : "0"}">${item.enabled ? "Пауза" : "Включить"}</button><button class="btn btn-danger" data-delivery-remove="${esc(item.item_id)}">Удалить</button></div>
        </article>`).join("")}</div>` : `<div class="empty-state">Шаблонов пока нет. Добавьте общий шаблон или настройте выдачу для конкретного товара.</div>`);
      document.getElementById("delivery-auto-pause")?.addEventListener("change", async (event) => {
        const checkbox = event.currentTarget; checkbox.disabled = true;
        try { const result = await api("/api/delivery/auto-pause", { method: "PATCH", body: { enabled: checkbox.checked } }); toast(result.message || "Настройка сохранена."); }
        catch (error) { checkbox.checked = !checkbox.checked; toast(error.message); }
        finally { checkbox.disabled = false; }
      });
      const poolSelect = document.getElementById("delivery-pool-template");
      if (poolSelect) {
        const previous = poolSelect.value;
        poolSelect.innerHTML = `<option value="">Выберите существующий шаблон</option>${templates.map((item) =>
          `<option value="${esc(item.item_id)}">${esc(item.label)}${item.stock_mode === "pool" ? " · склад" : ""}</option>`).join("")}`;
        if (templates.some((item) => item.item_id === previous)) poolSelect.value = previous;
      }
      templatesBox.querySelectorAll("[data-delivery-toggle]").forEach((button) => button.addEventListener("click", async () => {
        button.disabled = true;
        try { await api("/api/delivery/templates/toggle", { method: "PATCH", body: { item_id: button.dataset.deliveryToggle, enabled: button.dataset.enabled !== "1" } }); toast("Настройка выдачи обновлена."); await loadDelivery(); }
        catch (error) { toast(error.message); button.disabled = false; }
      }));
      templatesBox.querySelectorAll("[data-stock-remove]").forEach((button) => button.addEventListener("click", async () => {
        if (!window.confirm("Удалить эту неиспользованную позицию из склада?")) return;
        button.disabled = true;
        try { await api("/api/delivery/stock/remove", { method: "POST", body: { stock_id: Number(button.dataset.stockRemove) } }); toast("Позиция удалена."); await loadDelivery(); }
        catch (error) { toast(error.message); button.disabled = false; }
      }));
      templatesBox.querySelectorAll("[data-stock-clear]").forEach((button) => button.addEventListener("click", async () => {
        if (!window.confirm("Удалить все неиспользованные позиции этого шаблона? Зарезервированные и уже выданные позиции останутся.")) return;
        button.disabled = true;
        try { const result = await api("/api/delivery/stock/clear", { method: "POST", body: { item_id: button.dataset.stockClear } }); toast(result.message || "Склад очищен."); await loadDelivery(); }
        catch (error) { toast(error.message); button.disabled = false; }
      }));
      templatesBox.querySelectorAll("[data-stock-save]").forEach((button) => button.addEventListener("click", async () => {
        const itemId = button.dataset.stockSave;
        const field = templatesBox.querySelector(`[data-delivery-stock="${CSS.escape(itemId)}"]`);
        const raw = field ? field.value.trim() : "";
        const left = raw === "" ? null : Number(raw);
        if (left !== null && (!Number.isInteger(left) || left < 0 || left > 100000)) { toast("Лимит должен быть целым числом от 0 до 100000."); return; }
        button.disabled = true;
        try { await api("/api/delivery/templates/stock", { method: "PATCH", body: { item_id: itemId, left } }); toast(left === null ? "Лимит снят." : "Лимит обновлён."); await loadDelivery(); }
        catch (error) { toast(error.message); button.disabled = false; }
      }));
      templatesBox.querySelectorAll("[data-delivery-remove]").forEach((button) => button.addEventListener("click", async () => {
        if (!window.confirm("Удалить шаблон? Его зашифрованное содержимое тоже будет удалено.")) return;
        button.disabled = true;
        try { await api("/api/delivery/templates/remove", { method: "POST", body: { item_id: button.dataset.deliveryRemove } }); toast("Шаблон удалён."); await loadDelivery(); }
        catch (error) { toast(error.message); button.disabled = false; }
      }));
      const attention = data.attention || [];
      attentionBox.innerHTML = attention.length ? attention.map((row) => `
        <div class="metric-row"><div><div class="metric-name">Сделка ${esc(row.deal_id)}</div><div class="muted">Товар ${esc(row.item_id)} · ${date(row.updated_at)}</div></div><span class="tag ${row.status === "unknown" ? "bad" : "warn"}">${esc(row.status)}</span></div>`).join("") : `<div class="empty-state">Нет выдач, требующих внимания.</div>`;
      if (attention.some((row) => row.status === "unknown")) {
        attentionBox.insertAdjacentHTML("beforeend", `<p class="muted" style="margin-top:10px">Для статуса unknown сначала проверьте чат покупателя: сообщение могло уже уйти. Автоматический повтор заблокирован.</p>`);
      }
    } catch (error) {
      templatesBox.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`;
      attentionBox.innerHTML = `<div class="muted">Данные выдачи недоступны.</div>`;
    }
  }

  async function importDeliveryStock() {
    const itemId = document.getElementById("delivery-pool-template")?.value || "";
    const field = document.getElementById("delivery-stock-entries");
    const entries = field?.value || "";
    const count = entries.split(/\r?\n/).filter((line) => line.trim()).length;
    if (!itemId || !count) { toast("Выберите шаблон и добавьте позиции склада."); return; }
    if (count > 500) { toast("За один импорт можно добавить не более 500 позиций."); return; }
    const button = document.getElementById("delivery-stock-import");
    button.disabled = true;
    try {
      const result = await api("/api/delivery/stock/import", { method: "POST", body: { item_id: itemId, entries } });
      field.value = "";
      document.getElementById("delivery-stock-result").textContent = result.message || `Добавлено: ${number(result.added)}.`;
      toast("Одноразовый склад зашифрован и сохранён.");
      await loadDelivery();
    } catch (error) { toast(error.message); }
    finally { button.disabled = false; }
  }

  async function saveDeliveryTemplate() {
    const itemField = document.getElementById("delivery-item-id");
    const payloadField = document.getElementById("delivery-payload");
    const itemId = itemField ? itemField.value.trim() : "";
    const payload = payloadField ? payloadField.value : "";
    if (!itemId || !payload.trim()) { toast("Заполните правило товара и содержимое шаблона."); return; }
    if (payload.length > 8000) { toast("Максимум 8000 символов."); return; }
    const button = document.getElementById("delivery-save");
    button.disabled = true;
    try {
      await api("/api/delivery/templates", { method: "POST", body: { item_id: itemId, payload } });
      payloadField.value = "";
      toast("Шаблон зашифрованно сохранён.");
      await loadDelivery();
    } catch (error) { toast(error.message); }
    finally { button.disabled = false; }
  }

  function renderCompetitors() {
    const features = new Set(state.bootstrap.dashboard.features || []);
    if (!features.has("competitor_prices")) {
      view.innerHTML = `${pageHeader("МОНИТОРИНГ РЫНКА", "Конкуренты", "Мониторинг публичных цен и безопасные рекомендации для ваших товаров.")}<section class="panel"><div class="empty-state">Мониторинг конкурентов доступен на ULTRA или должен быть включён владельцем.</div></section>`;
      return;
    }
    view.innerHTML = `${pageHeader("МОНИТОРИНГ РЫНКА", "Конкуренты", "Свяжите публичную карточку конкурента со своим товаром. Получайте рекомендации по цене с защитой минимальной прибыли.")}
      <section class="panel"><div class="section-title">➕ Добавить публичную карточку</div><p class="muted">Укажите ссылку Playerok. Система проверит только публичную карточку и сохранит её текущую цену.</p>
        <input id="competitor-url" class="field" maxlength="500" placeholder="https://playerok.com/products/..." aria-label="Ссылка конкурента">
        <div class="field-row" style="margin-top:9px"><label class="field-label" for="competitor-threshold">Порог уведомления, %</label><input id="competitor-threshold" class="field" type="number" min="1" max="50" value="5"></div>
        <button id="competitor-add" class="btn" style="width:100%;margin-top:9px">Добавить наблюдение</button></section>
      <div class="section-head"><div class="section-title">Наблюдения и правила</div><button id="competitor-refresh" class="btn btn-quiet">Обновить</button></div>
      <div id="competitor-watch-list"><section class="panel loading-card"><div class="loader"></div><div class="loading-title">Загружаем публичные цены</div></section></div>
      <section class="panel section-spaced"><div class="section-title">💡 Рекомендации цены</div><p class="muted">Только рекомендации. Применение требует отдельного нажатия и проходит через защищённую очередь изменения цены.</p><div id="competitor-recommendations"><div class="loader"></div></div></section>`;
    document.getElementById("competitor-add").addEventListener("click", addCompetitorWatch);
    document.getElementById("competitor-refresh").addEventListener("click", loadCompetitors);
    loadCompetitors();
  }

  async function loadCompetitors() {
    const list = document.getElementById("competitor-watch-list");
    const recBox = document.getElementById("competitor-recommendations");
    if (!list || !recBox) return;
    try {
      const data = await api("/api/competitors");
      const recommendations = await api("/api/competitors/recommendations");
      const canAutoReprice = (state.bootstrap.dashboard.features || []).includes("edit_items");
      const rows = data.items || [];
      list.innerHTML = rows.length ? rows.map((item) => {
        const points = (item.history || []).map((point) => `<span class="tag">${money(point.price)} · ${esc(date(point.recorded_at))}</span>`).join(" ");
        const rule = item.rule;
        return `<article class="panel section-spaced">
          <div class="delivery-template-head"><div><div class="delivery-template-title">${esc(item.label || item.item_id)}</div><div class="muted">${esc(item.item_id)} · ${item.enabled ? "Наблюдение включено" : "На паузе"}</div></div><span class="tag ${item.enabled ? "good" : "warn"}">${item.enabled ? "LIVE" : "PAUSED"}</span></div>
          <div class="kpi-grid">${metric("Текущая цена", money(item.last_price))}${metric("Базовая цена", money(item.baseline_price))}</div>
          <div class="muted">Последняя проверка: ${esc(timestamp(item.last_checked_at))} · порог ${number(item.threshold_percent)}%</div>
          <div class="section-note" style="margin-top:10px">История изменений цены</div><div class="price-history-points">${points || "Истории изменений пока нет."}</div>
          <div class="section-title" style="margin-top:14px">${rule ? "Связанный товар и стратегия" : "Связать со своим товаром"}</div>
          <div class="automation-form-grid">
            <div class="field-row"><input class="field" data-own-search="${item.id}" maxlength="100" placeholder="Название моего товара"><button class="btn btn-quiet" type="button" data-search-own-item="${item.id}">Найти</button></div>
            <select class="field select-field" data-own-item="${item.id}"><option value="${esc(rule?.own_item_id || "")}">${esc(rule ? (rule.own_item_name || `Связанный товар · ${rule.own_item_id}`) : "Сначала найдите свой товар")}</option></select>
            <div class="muted" data-own-search-result="${item.id}">Выберите собственную карточку по названию. ID будет повторно проверен Playerok при сохранении.</div>
            <select class="field select-field" data-strategy="${item.id}"><option value="undercut" ${!rule || rule.strategy === "undercut" ? "selected" : ""}>Ниже конкурента</option><option value="match" ${rule?.strategy === "match" ? "selected" : ""}>На уровне конкурента</option></select>
            <input class="field" data-adjustment="${item.id}" type="number" min="0" max="100000" value="${Number(rule?.adjustment ?? 1)}" placeholder="Сколько ₽ ниже">
            <input class="field" data-min-price="${item.id}" type="number" min="1" max="1000000000" value="${Number(rule?.min_price ?? 1)}" placeholder="Минимальная цена ₽">
            <input class="field" data-target-profit="${item.id}" type="number" min="1" max="1000000000" value="${rule?.target_profit == null ? "" : Number(rule.target_profit)}" placeholder="Целевая прибыль ₽ (необязательно)">
          </div>
          <div class="muted">Если указана целевая прибыль, минимальная цена будет рассчитана по себестоимости и комиссии. Если данных не хватает, правило не сохранится.</div>
          <div class="section-note" style="margin-top:12px">Автоматическое снижение цены</div>
          <label class="item-select"><input type="checkbox" data-auto-apply="${item.id}" ${rule?.auto_apply ? "checked" : ""} ${canAutoReprice ? "" : "disabled"}> Снижать цену автоматически при снижении цены конкурента</label>
          <label class="field-label" for="auto-drop-${item.id}">Максимальное снижение за один шаг, %</label>
          <input id="auto-drop-${item.id}" class="field" data-max-drop="${item.id}" type="number" min="1" max="25" value="${Number(rule?.max_drop_percent ?? 10)}" ${canAutoReprice ? "" : "disabled"}>
          <label class="field-label" for="auto-daily-drop-${item.id}">Максимальное суммарное снижение за 24 часа, %</label>
          <input id="auto-daily-drop-${item.id}" class="field" data-max-daily-drop="${item.id}" type="number" min="1" max="25" value="${Number(rule?.max_daily_drop_percent ?? 10)}" ${canAutoReprice ? "" : "disabled"}>
          <label class="field-label" for="auto-cooldown-${item.id}">Пауза между автоснижениями, минут (15–1440)</label>
          <input id="auto-cooldown-${item.id}" class="field" data-cooldown="${item.id}" type="number" min="15" max="1440" value="${Number(rule?.cooldown_minutes ?? 60)}" ${canAutoReprice ? "" : "disabled"}>
          <div class="muted">По умолчанию выключено. Бот ограничивает снижение за шаг и за скользящие 24 часа, выдерживает паузу между изменениями, не пересекает защитный минимум и пропускает карточки с продажей за последние 24 часа. Изменение проходит через очередь; автоматического повышения нет.</div>
          <div class="delivery-template-actions"><button class="btn" data-save-competitor-rule="${item.id}">Сохранить стратегию</button><button class="btn btn-quiet" data-toggle-competitor="${item.id}" data-enabled="${item.enabled ? "1" : "0"}">${item.enabled ? "Пауза" : "Включить"}</button><button class="btn btn-danger" data-remove-competitor="${item.id}">Удалить наблюдение</button>${rule ? `<button class="btn btn-quiet" data-remove-competitor-rule="${item.id}">Отвязать товар</button>` : ""}</div>
        </article>`;
      }).join("") : `<section class="panel"><div class="empty-state">Пока нет наблюдений. Добавьте публичную карточку конкурента выше.</div></section>`;
      list.querySelectorAll("[data-save-competitor-rule]").forEach((button) => button.addEventListener("click", () => saveCompetitorRule(button.dataset.saveCompetitorRule)));
      list.querySelectorAll("[data-search-own-item]").forEach((button) => button.addEventListener("click", () => searchCompetitorOwnItems(button.dataset.searchOwnItem)));
      list.querySelectorAll("[data-toggle-competitor]").forEach((button) => button.addEventListener("click", async () => {
        button.disabled = true;
        try { await api(`/api/competitors/${button.dataset.toggleCompetitor}`, { method: "PATCH", body: { enabled: button.dataset.enabled !== "1" } }); await loadCompetitors(); }
        catch (error) { toast(error.message); button.disabled = false; }
      }));
      list.querySelectorAll("[data-remove-competitor]").forEach((button) => button.addEventListener("click", async () => {
        if (!window.confirm("Удалить наблюдение и связанную стратегию?")) return;
        button.disabled = true;
        try { await api(`/api/competitors/${button.dataset.removeCompetitor}`, { method: "DELETE", body: {} }); toast("Наблюдение удалено."); await loadCompetitors(); }
        catch (error) { toast(error.message); button.disabled = false; }
      }));
      list.querySelectorAll("[data-remove-competitor-rule]").forEach((button) => button.addEventListener("click", async () => {
        try { await api(`/api/competitors/${button.dataset.removeCompetitorRule}/rule`, { method: "DELETE", body: {} }); toast("Связь с товаром удалена."); await loadCompetitors(); }
        catch (error) { toast(error.message); }
      }));
      renderCompetitorRecommendations(recBox, recommendations);
    } catch (error) {
      list.innerHTML = `<section class="panel"><div class="error-panel">${esc(error.message)}</div></section>`;
      recBox.innerHTML = `<div class="muted">Рекомендации недоступны.</div>`;
    }
  }

  async function addCompetitorWatch() {
    const url = document.getElementById("competitor-url")?.value.trim() || "";
    const threshold = Number(document.getElementById("competitor-threshold")?.value || 5);
    if (!url || !Number.isFinite(threshold) || threshold < 1 || threshold > 50) { toast("Проверьте ссылку и порог 1–50%."); return; }
    const button = document.getElementById("competitor-add"); button.disabled = true;
    try {
      const result = await api("/api/competitors", { method: "POST", body: { url, threshold_percent: threshold } });
      document.getElementById("competitor-url").value = "";
      toast(result.message || "Наблюдение добавлено."); await loadCompetitors();
    } catch (error) { toast(error.message); }
    finally { button.disabled = false; }
  }

  async function searchCompetitorOwnItems(watchId) {
    const key = CSS.escape(String(watchId));
    const query = document.querySelector(`[data-own-search="${key}"]`)?.value.trim() || "";
    const select = document.querySelector(`[data-own-item="${key}"]`);
    const resultBox = document.querySelector(`[data-own-search-result="${key}"]`);
    const button = document.querySelector(`[data-search-own-item="${key}"]`);
    if (!select || !resultBox || !button) return;
    if (query.length < 2) { toast("Введите минимум 2 символа названия."); return; }
    button.disabled = true;
    resultBox.textContent = "Ищем среди ваших карточек…";
    try {
      const data = await api(`/api/competitors/own-items?q=${encodeURIComponent(query)}`);
      const items = Array.isArray(data.items) ? data.items : [];
      const previous = select.value;
      select.innerHTML = `<option value="">Выберите свой товар</option>` + items.map((item) =>
        `<option value="${esc(item.id)}">${esc(item.name || `Товар ${item.id}`)} · ID ${esc(item.id)}</option>`
      ).join("");
      if (items.some((item) => String(item.id) === previous)) select.value = previous;
      resultBox.textContent = items.length
        ? `Найдено: ${items.length}. Источник: ${data.source === "cache" ? (data.stale ? "старый кэш (Playerok недоступен)" : "кэш полного каталога") : "Playerok"}.${data.truncated ? " Показаны первые совпадения; уточните запрос для более точного поиска." : ""} Выберите нужную карточку.`
        : data.truncated
          ? "Каталог слишком большой: просмотрено не более 60 страниц. Уточните название и повторите поиск."
          : "Совпадений нет. Попробуйте другое название или проверьте, что карточка ещё принадлежит этому аккаунту.";
    } catch (error) {
      resultBox.textContent = error.message;
    } finally { button.disabled = false; }
  }

  async function saveCompetitorRule(watchId) {
    const ownItem = document.querySelector(`[data-own-item="${CSS.escape(String(watchId))}"]`)?.value.trim() || "";
    const strategy = document.querySelector(`[data-strategy="${CSS.escape(String(watchId))}"]`)?.value || "undercut";
    const adjustment = Number(document.querySelector(`[data-adjustment="${CSS.escape(String(watchId))}"]`)?.value || 0);
    const minPrice = Number(document.querySelector(`[data-min-price="${CSS.escape(String(watchId))}"]`)?.value || 0);
    const rawProfit = document.querySelector(`[data-target-profit="${CSS.escape(String(watchId))}"]`)?.value.trim() || "";
    const targetProfit = rawProfit === "" ? null : Number(rawProfit);
    const autoApply = Boolean(document.querySelector(`[data-auto-apply="${CSS.escape(String(watchId))}"]`)?.checked);
    const maxDropPercent = Number(document.querySelector(`[data-max-drop="${CSS.escape(String(watchId))}"]`)?.value || 10);
    const maxDailyDropPercent = Number(document.querySelector(`[data-max-daily-drop="${CSS.escape(String(watchId))}"]`)?.value || 10);
    const cooldownMinutes = Number(document.querySelector(`[data-cooldown="${CSS.escape(String(watchId))}"]`)?.value || 60);
    if (!ownItem || !Number.isInteger(adjustment) || adjustment < 0 || !Number.isInteger(minPrice) || minPrice < 1
        || (targetProfit !== null && (!Number.isInteger(targetProfit) || targetProfit < 1))
        || !Number.isInteger(maxDropPercent) || maxDropPercent < 1 || maxDropPercent > 25
        || !Number.isInteger(maxDailyDropPercent) || maxDailyDropPercent < 1 || maxDailyDropPercent > 25
        || !Number.isInteger(cooldownMinutes) || cooldownMinutes < 15 || cooldownMinutes > 1440) { toast("Выберите свой товар и проверьте цену, лимиты снижения 1–25% и паузу 15–1440 минут."); return; }
    if (autoApply && !window.confirm("Включить автоматическое снижение цены? Бот будет сам ставить понижение в очередь при снижении цены конкурента. Повышение цены не выполняется.")) return;
    try {
      const result = await api(`/api/competitors/${watchId}/rule`, { method: "POST", body: { own_item_id: ownItem, strategy, adjustment, min_price: minPrice, target_profit: targetProfit, auto_apply: autoApply, max_drop_percent: maxDropPercent, max_daily_drop_percent: maxDailyDropPercent, cooldown_minutes: cooldownMinutes } });
      toast(result.message || "Стратегия сохранена."); await loadCompetitors();
    } catch (error) { toast(error.message); }
  }

  function renderCompetitorRecommendations(box, data) {
    const items = data.items || [];
    const canApply = (state.bootstrap.dashboard.features || []).includes("edit_items");
    box.innerHTML = items.length ? `<div class="section-head"><div class="section-note">Выберите до 10 рекомендаций</div><button id="apply-competitor-batch" class="btn" ${!canApply ? "disabled" : ""}>Применить выбранные</button></div><div id="competitor-batch-result" class="operation-result"></div>` + items.map((item) => {
      if (item.status !== "ready" && item.status !== "no_change") return `<div class="metric-row"><div><strong>Наблюдение #${number(item.watch_id)}</strong><div class="muted">${esc(item.message)}</div></div><span class="tag warn">Нет данных</span></div>`;
      return `<article class="product-card">
        <div class="product-title-row"><div class="product-title">${esc(item.own_item_name)}</div><div class="product-price">${money(item.suggested_price)}</div></div>
        <div class="metric-row"><span class="metric-name">Цена конкурента</span><span class="metric-value">${money(item.competitor_price)}</span></div>
        <div class="metric-row"><span class="metric-name">Сейчас у вас</span><span class="metric-value">${money(item.current_price)}</span></div>
        <div class="metric-row"><span class="metric-name">Изменение</span><span class="metric-value">${item.change > 0 ? "+" : ""}${money(item.change)}</span></div>
        <div class="muted">Защитный минимум: ${money(item.floor_price)}${item.floor_limited ? " · рекомендация ограничена защитой прибыли" : ""}</div>
        <label class="item-select"><input type="checkbox" data-competitor-select="${item.watch_id}" ${!canApply || item.status === "no_change" ? "disabled" : ""}> Включить в пакет</label>
        <div class="delivery-template-actions"><button class="btn" data-apply-competitor="${item.watch_id}" ${!canApply || item.status === "no_change" ? "disabled" : ""}>Проверить цену и поставить в очередь</button></div>
      </article>`;
    }).join("") : `<div class="empty-state">Нет настроенных стратегий. Свяжите наблюдение с вашим товаром и задайте минимальную цену.</div>`;
    const batchButton = box.querySelector("#apply-competitor-batch");
    if (batchButton) batchButton.addEventListener("click", async () => {
      const watchIds = Array.from(box.querySelectorAll("[data-competitor-select]:checked")).map((node) => Number(node.dataset.competitorSelect));
      if (!watchIds.length || watchIds.length > 10) { toast("Выберите от 1 до 10 рекомендаций."); return; }
      if (!window.confirm(`Перепроверить ${watchIds.length} рекомендаций и добавить применимые цены в очередь?`)) return;
      batchButton.disabled = true;
      const resultBox = box.querySelector("#competitor-batch-result");
      try {
        const requestId = window.crypto?.randomUUID ? window.crypto.randomUUID().replace(/-/g, "") : `${Date.now()}${Math.random().toString(16).slice(2)}`;
        const job = await api("/api/competitors/apply-batch", { method: "POST", body: { watch_ids: watchIds, request_id: requestId } });
        await pollJob(job.job_id, resultBox, "Пакетная проверка конкурентов"); await loadCompetitors();
      } catch (error) { resultBox.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; batchButton.disabled = false; }
    });
    box.querySelectorAll("[data-apply-competitor]").forEach((button) => button.addEventListener("click", async () => {
      if (!window.confirm("Обновить цену конкурента, пересчитать рекомендацию и добавить её в очередь изменения цены?")) return;
      button.disabled = true;
      try { const result = await api(`/api/competitors/${button.dataset.applyCompetitor}/apply`, { method: "POST", body: {} }); toast(result.message || "Рекомендация обработана."); await loadCompetitors(); }
      catch (error) { toast(error.message); button.disabled = false; }
    }));
  }

  async function renderPlugins() {
    view.innerHTML = `${pageHeader("ПОДКЛЮЧЕНИЯ И ПОСТАВЩИКИ", "Плагины", "Внешние сервисы с отдельным подключением, защищёнными секретами и контролем платных операций.")}
      <section class="panel"><div class="section-title">🔌 Plugin Manager</div><div class="muted">Подключения изолированы по пользователю. API ключи хранятся в SecretStore, не показываются после сохранения и не попадают в историю.</div><div id="plugin-list" class="operation-result"><div class="loader"></div></div></section>
      <details id="kosell-panel" class="panel section-spaced"><summary class="section-title">KOSell Rentals / Offline · нажмите, чтобы открыть</summary><div class="muted">Внешний поставщик. Запрашивается только по вашему нажатию; каталоги не загружаются при открытии Mini App.</div><section class="panel section-spaced"><div class="section-title">KOSell Rentals</div><p class="muted">Аренда игровых аккаунтов, продление, получение доступа и Steam Guard. Платные действия выполняются только после отдельного подтверждения.</p><div id="kosell-workspace"><div class="muted">Нажмите заголовок KOSell выше, чтобы загрузить инструменты.</div></div></section><section class="panel section-spaced"><div class="section-title">KOSell Offline</div><p class="muted">Каталог офлайн-аккаунтов, подписка реселлера, библиотека и автоматическая выдача после подтверждённой оплаты Playerok.</p><div id="kosell-offline-workspace"><div class="muted">Загрузка отложена до открытия раздела KOSell.</div></div></section></details>
      <section class="panel section-spaced" id="provider-comparison-panel"><div class="section-title">Сравнение цен поставщиков</div><p class="muted">Показывает подтверждённые совпадения и предварительные пары. Неизвестный регион, способ выдачи или остаток не скрывает цену — вместо этого пара помечается для проверки. Автоматических закупок нет.</p><div class="bulk-form"><label class="field-label">Игра для сравнения<select id="provider-compare-game" class="field select-field"><option>PUBG Mobile</option><option>Mobile Legends</option><option>Free Fire</option><option>Roblox</option><option>Genshin Impact</option></select></label><label class="field-label">USD → RUB · ориентир ЦБ РФ 12.12.2026<input id="provider-usd-rub-rate" class="field" type="number" min="0.0001" step="0.0001" value="${esc(providerComparePrefs.rate)}"></label><button id="provider-compare-run" class="btn">Пересчитать сравнение по сохранённым каталогам</button></div><div class="muted">Стартовый курс 1 USD = ${esc(providerComparePrefs.rate)} RUB — официальный курс Банка России на 12 декабря 2026 года. Измени его на курс своего банка или обменника; значение сохранится на устройстве.</div><div class="section-title" style="margin-top:14px">Комиссии и дополнительные расходы</div><div class="muted">Задай процентные расходы (комиссия, пополнение, конвертация) и фиксированную сумму в RUB на один товар. Все расходы будут включены в предварительную себестоимость.</div><div class="workflow-grid provider-fee-grid"><div class="workflow-step"><strong>ReSellCodes · USD</strong><label class="field-label">Доп. расходы, %<input id="provider-resellcodes-fee" class="field" type="number" min="0" max="1000" step="0.01" value="${esc(providerComparePrefs.fees.resell)}"></label><label class="field-label">Фикс. расходы, ₽<input id="provider-resellcodes-fixed" class="field" type="number" min="0" max="100000" step="0.01" value="${esc(providerComparePrefs.fixed.resell)}"></label></div><div class="workflow-step"><strong>FoxReload · RUB</strong><label class="field-label">Доп. расходы, %<input id="provider-foxreload-fee" class="field" type="number" min="0" max="1000" step="0.01" value="${esc(providerComparePrefs.fees.fox)}"></label><label class="field-label">Фикс. расходы, ₽<input id="provider-foxreload-fixed" class="field" type="number" min="0" max="100000" step="0.01" value="${esc(providerComparePrefs.fixed.fox)}"></label></div><div class="workflow-step"><strong>YuPay · USD</strong><label class="field-label">Доп. расходы, %<input id="provider-yupay-fee" class="field" type="number" min="0" max="1000" step="0.01" value="${esc(providerComparePrefs.fees.yupay)}"></label><label class="field-label">Фикс. расходы, ₽<input id="provider-yupay-fixed" class="field" type="number" min="0" max="100000" step="0.01" value="${esc(providerComparePrefs.fixed.yupay)}"></label></div><div class="workflow-step"><strong>G2Bulk · публичная цена</strong><label class="field-label">Валюта цены, если API её не вернул<select id="provider-g2bulk-currency" class="field"><option value="" ${providerComparePrefs.g2bulkCurrency ? "" : "selected"}>Не задана</option><option value="USD" ${providerComparePrefs.g2bulkCurrency === "USD" ? "selected" : ""}>USD</option><option value="RUB" ${providerComparePrefs.g2bulkCurrency === "RUB" ? "selected" : ""}>RUB</option></select></label><div class="muted">Ручное допущение. Такие цены всегда помечаются как предварительные.</div><label class="field-label">Доп. расходы, %<input id="provider-g2bulk-fee" class="field" type="number" min="0" max="1000" step="0.01" value="${esc(providerComparePrefs.fees.g2bulk)}"></label><label class="field-label">Фикс. расходы, ₽<input id="provider-g2bulk-fixed" class="field" type="number" min="0" max="100000" step="0.01" value="${esc(providerComparePrefs.fixed.g2bulk)}"></label></div></div><div class="comparison-filterbar"><label class="field-label">Поиск по номиналу / региону / поставщику<input id="provider-comparison-filter" class="field" maxlength="100" placeholder="Например: 60 UC, GLOBAL, FoxReload"></label><label class="field-label">Тип результата<select id="provider-comparison-status" class="field"><option value="all">Все совпадения</option><option value="confirmed">Только подтверждённые</option><option value="preview">Только предварительные</option></select></label><label class="field-label">Тип товара<select id="provider-comparison-type" class="field"><option value="all">Все типы</option><option value="currency">Игровая валюта</option><option value="gift_card">Подарочные карты</option><option value="pass">Пропуски и подписки</option></select></label><label class="field-label">Регион<select id="provider-comparison-region" class="field"><option value="all">Все регионы</option><option value="GLOBAL">Глобальный</option><option value="EUROPE">Европа</option><option value="TURKEY">Турция</option><option value="USA">США</option><option value="RUSSIA">Россия</option><option value="CIS">СНГ</option><option value="ASIA">Азия</option><option value="MENA">Ближний Восток</option><option value="unknown">Не указан</option></select></label><label class="field-label">Способ выдачи<select id="provider-comparison-delivery" class="field"><option value="all">Все способы</option><option value="direct_topup">Прямое пополнение</option><option value="login_topup">По логину</option><option value="redeem_code">Код активации</option><option value="gift_card_code">Подарочная карта</option><option value="esim">eSIM-код</option><option value="banking_card">Банковская карта</option><option value="banking_card_topup">Пополнение банковской карты</option><option value="unknown">Не указан</option></select></label><label class="field-label">Разделять результаты<select id="provider-comparison-group" class="field"><option value="type_region_delivery">Тип + регион + выдача</option><option value="region_delivery">Регион + выдача</option><option value="region">Регион</option><option value="delivery">Способ выдачи</option><option value="variant">Режим Auto/Fast</option><option value="none">Без группировки</option></select></label><button id="provider-comparison-filter-apply" class="btn btn-quiet">Применить фильтр</button></div><div id="provider-comparison-result" class="operation-result"><div class="muted">Сравнение загружается из сохранённых каталогов.</div></div></section>
      <details class="panel section-spaced provider-panel" id="provider-yupay"><summary>YuPay Reseller · каталог</summary><div class="provider-panel-body"><p class="muted">Профиль и каталог оптовых цен. Только чтение, заказы отключены.</p><div id="yupay-workspace"><div class="loader"></div></div></div></details>
      <details class="panel section-spaced provider-panel" id="provider-foxreload"><summary>FoxReload REST · каталог</summary><div class="provider-panel-body"><p class="muted">Игровые категории, цены и остатки. Только чтение, заказы отключены.</p><div id="foxreload-workspace"><div class="loader"></div></div></div></details>
      <details class="panel section-spaced provider-panel" id="provider-resellcodes"><summary>ReSellCodes REST · каталог</summary><div class="provider-panel-body"><p class="muted">Сначала выбери игру, затем регион/режим выдачи и конкретный номинал. Загружаются только выбранные подкатегории, а не весь каталог сразу. Только GET-запросы.</p><div id="resellcodes-workspace"><div class="loader"></div></div></div></details>
      <details class="panel section-spaced provider-panel" id="provider-g2bulk"><summary>G2Bulk · публичный каталог</summary><div class="provider-panel-body"><p class="muted">Два независимых каталога: прямые пополнения по играм и ваучеры/коды. У ваучеров API передаёт цену и остаток; у игровых номиналов часть полей (валюта, регион, остаток) в схеме не заявлена. Неизвестные поля не подменяются догадками.</p><div id="g2bulk-workspace"><div class="loader"></div></div></div></details>`;
    const list = document.getElementById("plugin-list"); const workspace = document.getElementById("kosell-workspace");
    const kosellPanel = document.getElementById("kosell-panel");
    let kosellWorkspaceLoaded = false;
    let kosellCanAccess = false;
    let kosellIsConnected = false;
    const loadKosellWorkspaceOnce = () => {
      // Do not mark the workspace as loaded until access and connection are confirmed.
      // The user may expand this panel before /api/plugins has finished loading.
      if (kosellWorkspaceLoaded || !kosellPanel?.open || !kosellCanAccess || !kosellIsConnected) return;
      kosellWorkspaceLoaded = true;
      loadKosellCatalog();
      loadKosellMappings();
      loadKosellOfflineWorkspace();
    };
    kosellPanel?.addEventListener("toggle", loadKosellWorkspaceOnce);
    try {
      let data = { plugins: [] };
      let pluginAccessError = null;
      try { data = await api("/api/plugins"); } catch (error) { pluginAccessError = error; }
      list.innerHTML = (pluginAccessError ? `<div class="muted">Каталог подключаемых сервисов доступен на ULTRA.</div>` : (data.plugins || []).map((plugin) => `<div class="metric-row"><span><strong>${esc(plugin.title)}</strong><br><span class="muted">${esc(plugin.description)}</span></span><span class="tag ${plugin.connected ? "good" : "warn"}">${plugin.connected ? "Подключён" : "Не подключён"}</span></div>`).join(""));
      const kosell = (data.plugins || []).find((plugin) => plugin.key === "kosell_rentals");
      kosellCanAccess = !pluginAccessError;
      kosellIsConnected = Boolean(kosell && kosell.connected);
      const yupay = (data.plugins || []).find((plugin) => plugin.key === "yupay_reseller");
      const foxreload = (data.plugins || []).find((plugin) => plugin.key === "foxreload_rest");
      const resellcodes = (data.plugins || []).find((plugin) => plugin.key === "resellcodes_rest");
      const g2bulk = (data.plugins || []).find((plugin) => plugin.key === "g2bulk_public");
      const g2bulkWorkspace = document.getElementById("g2bulk-workspace");
      const foxreloadWorkspace = document.getElementById("foxreload-workspace");
      const resellcodesWorkspace = document.getElementById("resellcodes-workspace");
      const yupayWorkspace = document.getElementById("yupay-workspace");
      yupayWorkspace.innerHTML = pluginAccessError ? `<div class="muted">Внешние интеграции требуют доступа к разделу плагинов.</div>` : yupay && yupay.connected
        ? `<div class="section-head"><span class="tag good">YuPay подключён</span><button id="yupay-refresh" class="btn">Обновить каталог</button><button id="yupay-me" class="btn btn-quiet">Профиль</button><button id="yupay-disconnect" class="btn btn-quiet">Отключить</button></div><div id="yupay-profile" class="operation-result"></div><div class="toolbar"><select id="yupay-game" class="field select-field"><option value="">Все игры</option></select><select id="yupay-product" class="field select-field" disabled><option value="">Сначала выбери игру</option></select></div><label class="muted">Поиск по выбранной игре / подкатегории<input id="yupay-filter" class="field" maxlength="80" placeholder="Номинал, регион, способ выдачи…"></label><div id="yupay-catalog-box" class="operation-result"><div class="loader"></div></div>`
        : `<label class="muted">Новый API-ключ YuPay (ypk_)<input id="yupay-api-key" class="field" type="password" autocomplete="off" maxlength="512" placeholder="Вставьте API-ключ YuPay"></label><button id="yupay-connect" class="btn">Проверить и подключить</button><div id="yupay-connect-result" class="operation-result"></div>`;
      foxreloadWorkspace.innerHTML = pluginAccessError ? `<div class="muted">Внешние интеграции требуют доступа к разделу плагинов.</div>` : foxreload && foxreload.connected
        ? `<div class="section-head"><span class="tag good">FoxReload подключён · только GET</span><button id="foxreload-me" class="btn btn-quiet">Профиль</button><button id="foxreload-disconnect" class="btn btn-quiet">Отключить</button></div><div id="foxreload-profile" class="operation-result"></div><div class="toolbar"><select id="foxreload-game" class="field select-field"><option value="">Выбери игру…</option><option>PUBG Mobile</option><option>Mobile Legends</option><option>Free Fire</option><option>Roblox</option><option>Genshin Impact</option></select><select id="foxreload-category" class="field select-field" disabled><option value="">Сначала выбери игру</option></select><button id="foxreload-refresh" class="btn btn-quiet" disabled>Обновить</button></div><label class="muted">Поиск в выбранной категории<input id="foxreload-filter" class="field" maxlength="80" placeholder="Номинал, регион, способ выдачи…"></label><div id="foxreload-catalog-box" class="operation-result"><div class="muted">Выбери игру, затем категорию. Товары загружаются только для выбранной категории.</div></div>`
        : `<label class="muted">API-ключ FoxReload<input id="foxreload-api-key" class="field" type="password" autocomplete="off" maxlength="512" placeholder="Вставьте API-ключ из кабинета FoxReload"></label><button id="foxreload-connect" class="btn">Проверить и подключить</button><div id="foxreload-connect-result" class="operation-result"></div>`;
      resellcodesWorkspace.innerHTML = pluginAccessError ? `<div class="muted">Внешние интеграции требуют доступа к разделу плагинов.</div>` : resellcodes && resellcodes.connected
        ? `<div class="section-head"><span class="tag good">ReSellCodes подключён · только GET</span><button id="resellcodes-me" class="btn btn-quiet">Профиль</button><button id="resellcodes-disconnect" class="btn btn-quiet">Отключить</button></div><div id="resellcodes-profile" class="operation-result"></div><div class="toolbar"><select id="resellcodes-family" class="field select-field"><option value="topups">Игровые пополнения</option><option value="gift_cards">Подарочные карты</option></select><select id="resellcodes-game" class="field select-field"><option value="">Выбери игру…</option><option>PUBG Mobile</option><option>Mobile Legends</option><option>Free Fire</option><option>Roblox</option><option>Genshin Impact</option></select></div><div class="toolbar"><select id="resellcodes-category" class="field select-field" disabled><option value="">Сначала выбери игру</option></select><button id="resellcodes-refresh" class="btn btn-quiet" disabled>Обновить</button></div><div id="resellcodes-catalog-box" class="operation-result"><div class="muted">Выбери игру — покажу её категории и подкатегории. Номиналы загрузятся отдельно после выбора категории.</div></div>`
        : `<label class="muted">API-ключ ReSellCodes (rsc_live_)<input id="resellcodes-api-key" class="field" type="password" autocomplete="off" maxlength="64" placeholder="rsc_live_ + 48 hex-символов"></label><button id="resellcodes-connect" class="btn">Проверить и подключить</button><div class="muted">Ключ выдаётся в Dashboard → API. По документации для первого API-вызова нужно пополнить баланс минимум на $3 USDT. Не отправляй ключ в чат.</div><div id="resellcodes-connect-result" class="operation-result"></div>`;
      g2bulkWorkspace.innerHTML = pluginAccessError ? `<div class="muted">Внешние интеграции требуют доступа к разделу плагинов.</div>` : g2bulk && g2bulk.connected
        ? `<div class="section-head"><span class="tag good">Публичный каталог · без ключа</span><button id="g2bulk-refresh" class="btn">Обновить каталог</button></div><label class="muted">Фильтр по игре или номиналу<input id="g2bulk-filter" class="field" maxlength="80" placeholder="PUBG Mobile, MLBB, Free Fire…"></label><div id="g2bulk-catalog-box" class="operation-result"><div class="loader"></div></div>`
        : `<div class="muted">Публичный каталог недоступен в текущей конфигурации.</div>`;
      workspace.innerHTML = pluginAccessError ? `<div class="muted">Подключение KOSell и управление внешними плагинами требуют тарифа ULTRA.</div>` : kosell && kosell.connected ? `<div class="section-head"><span class="tag good">KOSell подключён</span><button id="kosell-balance" class="btn btn-quiet">Баланс</button><button id="kosell-rentals" class="btn btn-quiet">Мои аренды</button><button id="kosell-operations" class="btn btn-quiet">История операций</button><button id="kosell-disconnect" class="btn btn-quiet">Отключить</button></div><div id="kosell-balance-box" class="operation-result"></div><div class="toolbar"><input id="kosell-search" class="field" maxlength="100" placeholder="Поиск игры / товара в каталоге"><select id="kosell-currency" class="field select-field"><option value="RUB">RUB</option><option value="USD">USD</option></select><input id="kosell-rent-hours" class="field" type="number" min="1" max="720" value="24" aria-label="Часы аренды"><button id="kosell-catalog" class="btn">Загрузить</button><button id="kosell-catalog-refresh" class="btn btn-quiet">Обновить</button></div><div class="toolbar"><select id="kosell-category" class="field select-field"><option value="">Все категории</option></select></div><div id="kosell-catalog-box" class="operation-result"></div><div id="kosell-rentals-box" class="operation-result"></div><section class="panel section-spaced"><div class="section-title">Автовыдача KOSell по сделкам Playerok</div><p class="muted">Привяжите ID своего объявления Playerok к игре KOSell. После новой исходящей сделки PAID бот оформит аренду, дождётся готовности и отправит данные доступа покупателю. Аренда списывает ваш баланс KOSell. Сначала тестируйте на отдельном товаре.</p><div class="toolbar"><input id="kosell-mapping-item" class="field" maxlength="128" placeholder="ID объявления Playerok"><input id="kosell-mapping-product" class="field" type="number" min="1" placeholder="ID игры KOSell"><input id="kosell-mapping-hours" class="field" type="number" min="1" max="720" value="24" placeholder="Часы"><select id="kosell-mapping-currency" class="field select-field"><option value="RUB">RUB</option><option value="USD">USD</option></select><button id="kosell-mapping-save" class="btn">Сохранить mapping</button></div><div id="kosell-mappings-box" class="operation-result"></div></section>` : `<label class="muted">API ключ KOSell<input id="kosell-api-key" class="field" type="password" autocomplete="off" maxlength="512" placeholder="Вставьте ключ из профиля KOSell"></label><button id="kosell-connect" class="btn">Проверить и подключить</button><div id="kosell-connect-result" class="operation-result"></div>`;
      if (pluginAccessError) {
        const offlineBox = document.getElementById("kosell-offline-workspace");
        if (offlineBox) offlineBox.innerHTML = `<div class="muted">Offline API требует подключённого KOSell и доступа к плагинам.</div>`;
        // Offline integration controls are not mounted without plugin access.
      } else if (!(kosell && kosell.connected)) {
        const offlineBox = document.getElementById("kosell-offline-workspace");
        if (offlineBox) offlineBox.innerHTML = `<div class="muted">Сначала подключите API-ключ KOSell в блоке Rentals.</div>`;
        document.getElementById("kosell-connect").addEventListener("click", async (event) => {
          const button = event.currentTarget, field = document.getElementById("kosell-api-key"), result = document.getElementById("kosell-connect-result");
          if (!field.value.trim()) { toast("Введите API ключ KOSell."); return; }
          button.disabled = true; result.textContent = "Проверяем ключ через KOSell…";
          try { const connected = await api("/api/plugins/kosell/connect", { method: "POST", body: { api_key: field.value.trim() } }); field.value = ""; result.textContent = "KOSell подключён. Баланс получен."; await renderPlugins(); }
          catch (error) { result.textContent = error.message; }
          finally { button.disabled = false; }
        });
      } else {
        document.getElementById("kosell-balance").addEventListener("click", async () => { const box = document.getElementById("kosell-balance-box"); box.textContent = "Загружаем баланс…"; try { box.innerHTML = `<pre>${esc(JSON.stringify(await api("/api/plugins/kosell/balance"), null, 2))}</pre>`; } catch (error) { box.textContent = error.message; } });
        document.getElementById("kosell-catalog").addEventListener("click", () => loadKosellCatalog(false));
        document.getElementById("kosell-catalog-refresh")?.addEventListener("click", () => loadKosellCatalog(true));
        document.getElementById("kosell-search")?.addEventListener("input", renderKosellCatalog);
        document.getElementById("kosell-category")?.addEventListener("change", (event) => { state.kosellCategory = event.currentTarget.value; state.kosellCatalogPage = 1; renderKosellCatalog(); });
        document.getElementById("kosell-currency")?.addEventListener("change", () => loadKosellCatalog(false));
        document.getElementById("kosell-rentals").addEventListener("click", loadKosellRentals);
        document.getElementById("kosell-operations").addEventListener("click", async () => { const box = document.getElementById("kosell-rentals-box"); box.textContent = "Загружаем журнал…"; try { const data = await api("/api/plugins/operations"); box.innerHTML = `<div class="section-title">Последние операции</div>${(data.operations || []).map((row) => `<div class="metric-row"><span>${esc(row.action)}<br><span class="muted">${esc(row.created_at)}</span></span><span class="tag ${row.status === "succeeded" ? "good" : row.status === "unknown" || row.status === "started" ? "warn" : "bad"}">${esc(row.status)}</span>${row.action.startsWith("rent:") && ["unknown", "started"].includes(row.status) ? `<button class="btn btn-quiet" data-kosell-op-retry="${esc(row.operation_key)}">Сверить с KOSell</button>` : ""}</div>`).join("") || `<div class="empty-state">Операций пока нет.</div>`}`; } catch (error) { box.textContent = error.message; } });
        document.getElementById("kosell-disconnect").addEventListener("click", async (event) => { if (!confirm("Отключить KOSell? Аренды у поставщика продолжат действовать.")) return; event.currentTarget.disabled = true; try { await api("/api/plugins/kosell/disconnect", { method: "POST", body: {} }); await renderPlugins(); } catch (error) { toast(error.message); } });
        document.getElementById("kosell-mapping-save").addEventListener("click", async (event) => { const button = event.currentTarget; button.disabled = true; try { const body = { playerok_item_id: document.getElementById("kosell-mapping-item").value.trim(), kosell_product_id: Number(document.getElementById("kosell-mapping-product").value), duration_hours: Number(document.getElementById("kosell-mapping-hours").value), currency: document.getElementById("kosell-mapping-currency").value }; await api("/api/plugins/kosell/mappings", { method: "POST", body }); toast("Mapping сохранён. Автовыдача включена для новых PAID сделок."); await loadKosellMappings(); } catch (error) { toast(error.message); } finally { button.disabled = false; } });
        loadKosellWorkspaceOnce();
      }
      if (!pluginAccessError) {
        if (!(yupay && yupay.connected)) {
          document.getElementById("yupay-connect")?.addEventListener("click", async (event) => {
            const button = event.currentTarget, field = document.getElementById("yupay-api-key"), result = document.getElementById("yupay-connect-result");
            if (!field.value.trim()) { toast("Введите API-ключ YuPay."); return; }
            button.disabled = true; result.textContent = "Проверяем ключ и загружаем каталог…";
            try { const connected = await api("/api/plugins/yupay/connect", { method: "POST", body: { api_key: field.value.trim() } }); field.value = ""; result.textContent = `YuPay подключён. Брендов: ${connected.brands}; SKU: ${connected.skus}.`; await renderPlugins(); }
            catch (error) { result.textContent = error.message; }
            finally { button.disabled = false; }
          });
        } else {
          document.getElementById("yupay-refresh")?.addEventListener("click", () => loadYuPayCatalog(true));
          document.getElementById("yupay-filter")?.addEventListener("input", renderYuPayCatalog);
          document.getElementById("yupay-game")?.addEventListener("change", (event) => { state.yupayGame = event.currentTarget.value; state.yupayProduct = ""; renderYuPayCatalog(); });
          document.getElementById("yupay-product")?.addEventListener("change", (event) => { state.yupayProduct = event.currentTarget.value; renderYuPayCatalog(); });
          document.getElementById("yupay-me")?.addEventListener("click", async () => { const box = document.getElementById("yupay-profile"); box.textContent = "Загружаем профиль…"; try { box.innerHTML = `<pre>${esc(JSON.stringify(await api("/api/plugins/yupay/me"), null, 2))}</pre>`; } catch (error) { box.textContent = error.message; } });
          document.getElementById("yupay-disconnect")?.addEventListener("click", async (event) => { if (!confirm("Отключить YuPay?")) return; event.currentTarget.disabled = true; try { await api("/api/plugins/yupay/disconnect", { method: "POST", body: {} }); await renderPlugins(); } catch (error) { toast(error.message); } });
          document.getElementById("provider-yupay")?.addEventListener("toggle", (event) => {
            if (event.currentTarget.open && !state.yupayCatalog) loadYuPayCatalog();
          });
        }
        if (!(foxreload && foxreload.connected)) {
          document.getElementById("foxreload-connect")?.addEventListener("click", async (event) => {
            const button = event.currentTarget, field = document.getElementById("foxreload-api-key"), result = document.getElementById("foxreload-connect-result");
            if (!field.value.trim()) { toast("Введите API-ключ FoxReload."); return; }
            button.disabled = true; result.textContent = "Проверяем ключ FoxReload…";
            try { await api("/api/plugins/foxreload/connect", { method: "POST", body: { api_key: field.value.trim() } }); field.value = ""; result.textContent = "FoxReload подключён. Каталог можно загрузить отдельно."; await renderPlugins(); }
            catch (error) { result.textContent = error.message; }
            finally { button.disabled = false; }
          });
        } else {
          const foxGame = document.getElementById("foxreload-game");
          const foxCategory = document.getElementById("foxreload-category");
          foxGame?.addEventListener("change", () => loadFoxReloadCategories(false));
          foxCategory?.addEventListener("change", () => {
            state.foxreloadCategory = foxCategory.value || null;
            if (state.foxreloadCategory) loadFoxReloadCatalog(false);
          });
          document.getElementById("foxreload-filter")?.addEventListener("input", renderFoxReloadCatalog);
          document.getElementById("foxreload-refresh")?.addEventListener("click", () => {
            if (state.foxreloadCategory) loadFoxReloadCatalog(true);
            else loadFoxReloadCategories(true);
          });
          document.getElementById("foxreload-me")?.addEventListener("click", async () => { const box = document.getElementById("foxreload-profile"); box.textContent = "Загружаем профиль…"; try { const profile = await api("/api/plugins/foxreload/me"); box.innerHTML = `<div class="metric-row"><span>Аккаунт</span><strong>${esc(profile.name || profile.id || "FoxReload")}</strong></div><div class="metric-row"><span>Активен / верифицирован</span><strong>${profile.isActive === true ? "Да" : "Нет"} / ${profile.isVerified === true ? "Да" : "Нет"}</strong></div><div class="metric-row"><span>Тариф</span><strong>${esc(profile.wholesaleTier || "—")}</strong></div>`; } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; } });
          document.getElementById("foxreload-disconnect")?.addEventListener("click", async (event) => { if (!confirm("Отключить FoxReload?")) return; event.currentTarget.disabled = true; try { await api("/api/plugins/foxreload/disconnect", { method: "POST", body: {} }); await renderPlugins(); } catch (error) { toast(error.message); } });
          document.getElementById("provider-foxreload")?.addEventListener("toggle", (event) => {
            if (event.currentTarget.open && !document.getElementById("foxreload-game")?.value) {
              document.getElementById("foxreload-catalog-box").innerHTML = `<div class="muted">Выбери игру, затем категорию — полный каталог не загружается автоматически.</div>`;
            }
          });
        }
        if (!(resellcodes && resellcodes.connected)) {
          document.getElementById("resellcodes-connect")?.addEventListener("click", async (event) => {
            const button = event.currentTarget, field = document.getElementById("resellcodes-api-key"), result = document.getElementById("resellcodes-connect-result");
            if (!field.value.trim()) { result.textContent = "Введи API-ключ ReSellCodes."; return; }
            button.disabled = true; result.textContent = "Проверяем подключение…";
            try { await api("/api/plugins/resellcodes/connect", { method: "POST", body: { api_key: field.value.trim() } }); field.value = ""; result.textContent = "ReSellCodes подключён. Каталог можно загрузить отдельно."; await renderPlugins(); }
            catch (error) { result.textContent = error.message; }
            finally { button.disabled = false; }
          });
        } else {
          const gameSelect = document.getElementById("resellcodes-game");
          const familySelect = document.getElementById("resellcodes-family");
          const categorySelect = document.getElementById("resellcodes-category");
          const refreshButton = document.getElementById("resellcodes-refresh");
          const reloadCategories = () => loadReSellCodesCategories(false);
          gameSelect?.addEventListener("change", reloadCategories);
          familySelect?.addEventListener("change", () => {
            if (familySelect.value === "gift_cards") {
              gameSelect.value = "Roblox";
              Array.from(gameSelect.options).forEach(option => { option.disabled = option.value !== "" && option.value !== "Roblox"; });
            } else {
              Array.from(gameSelect.options).forEach(option => { option.disabled = false; });
            }
            state.resellcodesCategories = [];
            state.resellcodesOffers = null;
            categorySelect.innerHTML = `<option value="">Сначала загрузи категории</option>`;
            categorySelect.disabled = true;
            reloadCategories();
          });
          categorySelect?.addEventListener("change", () => {
            state.resellcodesCategory = categorySelect.value || null;
            state.resellcodesOffersSearch = "";
            state.providerPages["resellcodes-offers"] = 1;
            if (state.resellcodesCategory) loadReSellCodesOffers(false);
          });
          refreshButton?.addEventListener("click", () => {
            if (state.resellcodesCategory) loadReSellCodesOffers(true);
            else loadReSellCodesCategories(true);
          });
          document.getElementById("resellcodes-me")?.addEventListener("click", async () => { const box = document.getElementById("resellcodes-profile"); box.textContent = "Загружаем профиль…"; try { const profile = await api("/api/plugins/resellcodes/me"); box.innerHTML = `<div class="metric-row"><span>Аккаунт</span><strong>${esc(profile.nickname || "ReSellCodes")}</strong></div><div class="metric-row"><span>Статус</span><strong>${esc(profile.status || "—")}</strong></div><div class="metric-row"><span>Баланс USD</span><strong>${esc(profile.balance_usd ?? "—")}</strong></div>`; } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; } });
          document.getElementById("resellcodes-disconnect")?.addEventListener("click", async (event) => { if (!confirm("Отключить ReSellCodes?")) return; event.currentTarget.disabled = true; try { await api("/api/plugins/resellcodes/disconnect", { method: "POST", body: {} }); await renderPlugins(); } catch (error) { toast(error.message); } });
        }
        if (g2bulk && g2bulk.connected) {
          document.getElementById("g2bulk-refresh")?.addEventListener("click", () => loadG2BulkCatalog(true));
          document.getElementById("g2bulk-filter")?.addEventListener("input", renderG2BulkCatalog);
          document.getElementById("provider-g2bulk")?.addEventListener("toggle", (event) => {
            if (event.currentTarget.open && !state.g2bulkCatalog) loadG2BulkCatalog();
          });
        }
        document.getElementById("provider-compare-run")?.addEventListener("click", () => loadSupplierComparison(false));
        const applyComparisonFilter = () => {
          state.providerComparisonSearch = (document.getElementById("provider-comparison-filter")?.value || "").trim().toLocaleLowerCase();
          state.providerComparisonStatus = document.getElementById("provider-comparison-status")?.value || "all";
          state.providerComparisonType = document.getElementById("provider-comparison-type")?.value || "all";
          state.providerComparisonDelivery = document.getElementById("provider-comparison-delivery")?.value || "all";
          state.providerComparisonRegion = document.getElementById("provider-comparison-region")?.value || "all";
          state.providerComparisonGroupBy = document.getElementById("provider-comparison-group")?.value || "type_region_delivery";
          state.providerComparisonPage = 1;
          renderSupplierComparison();
        };
        document.getElementById("provider-comparison-filter-apply")?.addEventListener("click", applyComparisonFilter);
        document.getElementById("provider-comparison-filter")?.addEventListener("keydown", (event) => {
          if (event.key === "Enter") { event.preventDefault(); applyComparisonFilter(); }
        });
        ["provider-comparison-status", "provider-comparison-type", "provider-comparison-delivery", "provider-comparison-region", "provider-comparison-group"].forEach((id) => document.getElementById(id)?.addEventListener("change", applyComparisonFilter));
        document.getElementById("provider-g2bulk-currency")?.addEventListener("change", () => {
          saveProviderComparePrefs(); loadSupplierComparison(false);
        });
        const compareInputs = ["provider-usd-rub-rate", "provider-resellcodes-fee", "provider-foxreload-fee", "provider-yupay-fee", "provider-g2bulk-fee", "provider-resellcodes-fixed", "provider-foxreload-fixed", "provider-yupay-fixed", "provider-g2bulk-fixed"];
        compareInputs.forEach((id) => document.getElementById(id)?.addEventListener("input", () => {
          saveProviderComparePrefs(); renderSupplierComparison();
        }));
        document.getElementById("provider-compare-game")?.addEventListener("change", () => loadSupplierComparison(false));
        loadSupplierComparison(true);
      }
    } catch (error) { list.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; workspace.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  function providerPage(rows, key, pageSize = 30) {
    const pages = Math.max(1, Math.ceil(rows.length / pageSize));
    const page = Math.min(pages, Math.max(1, Number(state.providerPages[key] || 1)));
    state.providerPages[key] = page;
    const start = (page - 1) * pageSize;
    return {
      items: rows.slice(start, start + pageSize), pages, page,
      footer: rows.length > pageSize ? `<div class="provider-pagination"><button class="btn btn-quiet" data-provider-page="${page - 1}" ${page <= 1 ? "disabled" : ""}>Назад</button><span class="muted">Страница ${page} из ${pages} · всего ${number(rows.length)}</span><button class="btn btn-quiet" data-provider-page="${page + 1}" ${page >= pages ? "disabled" : ""}>Далее</button></div>` : ""
    };
  }

  function bindProviderPager(box, key, page, rerender) {
    box.querySelectorAll("[data-provider-page]").forEach(button => button.addEventListener("click", () => {
      state.providerPages[key] = Math.max(1, Number(button.dataset.providerPage || 1));
      rerender();
    }));
  }

  async function loadYuPayCatalog(forceRefresh = false) {
    const box = document.getElementById("yupay-catalog-box"); if (!box) return;
    box.innerHTML = `<div class="loader"></div><div class="muted">${forceRefresh ? "Обновляем цены YuPay…" : "Загружаем сохранённый каталог YuPay…"}</div>`;
    try {
      const data = await api(`/api/plugins/yupay/catalog${forceRefresh ? "?refresh=1" : ""}`);
      state.yupayCatalog = data;
      renderYuPayCatalog();
      loadSupplierComparison(true);
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  function renderYuPayCatalog() {
    const box = document.getElementById("yupay-catalog-box");
    const data = state.yupayCatalog;
    if (!box || !data) return;
    const sync = data.sync || {};
    const syncStatus = sync.status === "error"
      ? `<div class="error-panel">Последнее обновление не удалось (${esc(sync.last_error_code || "ошибка API")}). Показаны сохранённые цены последней успешной синхронизации.</div>`
      : `<div class="muted">${sync.last_success_at ? `Последняя успешная синхронизация: ${esc(sync.last_success_at)}` : "Каталог получен; время синхронизации не указано."}</div>`;
    const brands = Array.isArray(data.brands) ? data.brands : [];
    const gameSelect = document.getElementById("yupay-game");
    const productSelect = document.getElementById("yupay-product");
    const gameNames = [...new Set(brands.map(brand => String(brand.name || brand.slug || "").trim()).filter(Boolean))].sort((a,b) => a.localeCompare(b));
    if (gameSelect) {
      const wanted = state.yupayGame && gameNames.includes(state.yupayGame) ? state.yupayGame : "";
      state.yupayGame = wanted;
      gameSelect.innerHTML = `<option value="">Все игры</option>${gameNames.map(name => `<option value="${esc(name)}">${esc(name)}</option>`).join("")}`;
      gameSelect.value = wanted;
    }
    const selectedBrands = state.yupayGame ? brands.filter(brand => String(brand.name || brand.slug || "") === state.yupayGame) : brands;
    const products = [];
    for (const brand of selectedBrands) for (const product of (brand.products || [])) {
      products.push({ brand, product, key: `${brand.name || brand.slug}::${product.name || product.slug || ""}` });
    }
    const productNames = [...new Set(products.map(row => String(row.product.name || row.product.slug || "").trim()).filter(Boolean))].sort((a,b) => a.localeCompare(b));
    if (productSelect) {
      const wanted = state.yupayProduct && productNames.includes(state.yupayProduct) ? state.yupayProduct : "";
      state.yupayProduct = wanted;
      productSelect.disabled = !productNames.length;
      productSelect.innerHTML = `<option value="">Все подкатегории</option>${productNames.map(name => `<option value="${esc(name)}">${esc(name)}</option>`).join("")}`;
      productSelect.value = wanted;
    }
    const needle = (document.getElementById("yupay-filter")?.value || "").trim().toLocaleLowerCase();
    const rows = [];
    for (const { brand, product } of products) {
      const productName = String(product.name || product.slug || "");
      if (state.yupayProduct && productName !== state.yupayProduct) continue;
      for (const sku of (product.skus || [])) {
        const searchable = [brand.name, brand.slug, product.name, product.slug, sku.name, sku.sku_code, sku.kind].join(" ").toLocaleLowerCase();
        if (needle && !searchable.includes(needle)) continue;
        rows.push({ game: brand.name || brand.slug, product: product.name || product.slug, sku: sku.name || sku.sku_code,
          price: sku.price_usd != null ? `$${sku.price_usd}` : sku.unit_price_usd != null ? `$${sku.unit_price_usd} / ${sku.unit || "ед."}` : "—",
          stock: sku.stock == null ? "не учитывается" : String(sku.stock), kind: sku.kind || "—" });
      }
    }
    rows.sort((a,b) => a.game.localeCompare(b.game) || a.product.localeCompare(b.product) || a.sku.localeCompare(b.sku));
    const page = providerPage(rows, "yupay", 30);
    box.innerHTML = `${syncStatus}<div class="muted">Игр: ${gameNames.length} · подкатегорий: ${productNames.length} · найдено SKU: ${rows.length}. Цены USD, по твоему аккаунту YuPay.</div><div class="table-wrap"><table><thead><tr><th>Игра</th><th>Товар / подкатегория</th><th>Номинал</th><th>Цена</th><th>Остаток</th><th>Тип</th></tr></thead><tbody>${page.items.map(row => `<tr><td>${esc(row.game)}</td><td>${esc(row.product)}</td><td>${esc(row.sku)}</td><td><strong>${esc(row.price)}</strong></td><td>${esc(row.stock)}</td><td>${esc(row.kind)}</td></tr>`).join("") || `<tr><td colspan="6">Ничего не найдено.</td></tr>`}</tbody></table></div>${page.footer}`;
    bindProviderPager(box, "yupay", page, renderYuPayCatalog);
  }

  async function loadFoxReloadCategories(forceRefresh = false) {
    const box = document.getElementById("foxreload-catalog-box");
    const game = document.getElementById("foxreload-game")?.value;
    const select = document.getElementById("foxreload-category");
    const refresh = document.getElementById("foxreload-refresh");
    if (!box || !game || !select) return;
    state.foxreloadCategory = null;
    state.foxreloadCatalog = null;
    box.innerHTML = `<div class="loader"></div><div class="muted">Загружаем категории ${esc(game)}…</div>`;
    select.disabled = true;
    select.innerHTML = `<option value="">Загружаем категории…</option>`;
    if (refresh) refresh.disabled = true;
    try {
      const query = new URLSearchParams({ game });
      if (forceRefresh) query.set("refresh", "1");
      const data = await api(`/api/plugins/foxreload/catalog?${query.toString()}`);
      state.foxreloadCategories = Array.isArray(data.categories) ? data.categories : [];
      if (!state.foxreloadCategories.length) {
        select.innerHTML = `<option value="">Категории не найдены</option>`;
        box.innerHTML = `<div class="muted">FoxReload не вернул доступные категории для ${esc(game)}.</div>`;
        return;
      }
      select.innerHTML = `<option value="">Выбери подкатегорию…</option>${state.foxreloadCategories.map(category => `<option value="${esc(category.id)}">${esc(category.path || category.name)}</option>`).join("")}`;
      select.disabled = false;
      box.innerHTML = `<div class="metric-row"><span>Игра</span><strong>${esc(game)}</strong></div><div class="metric-row"><span>Категорий</span><strong>${number(state.foxreloadCategories.length)}</strong></div><div class="muted">Выбери подкатегорию, чтобы загрузить только её товары и актуальные цены.</div>`;
    } catch (error) {
      select.innerHTML = `<option value="">Ошибка загрузки</option>`;
      box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`;
    } finally {
      if (refresh) refresh.disabled = !game;
    }
  }

  async function loadFoxReloadCatalog(forceRefresh = false) {
    const box = document.getElementById("foxreload-catalog-box");
    const categoryId = state.foxreloadCategory || document.getElementById("foxreload-category")?.value;
    const refresh = document.getElementById("foxreload-refresh");
    if (!box || !categoryId) return;
    box.innerHTML = `<div class="loader"></div><div class="muted">Загружаем товары выбранной категории FoxReload…</div>`;
    if (refresh) refresh.disabled = true;
    try {
      const query = forceRefresh ? "?refresh=1" : "";
      state.foxreloadCatalog = await api(`/api/plugins/foxreload/catalog/${encodeURIComponent(categoryId)}/products${query}`);
      const rows = (state.foxreloadCatalog.products || []).map(product => ({ ...product, _pa_category_id: categoryId }));
      const seen = new Set(state.foxreloadLoadedProducts.map(row => `${row._pa_category_id}:${row.id || row.slug}`));
      for (const row of rows) if (!seen.has(`${row._pa_category_id}:${row.id || row.slug}`)) state.foxreloadLoadedProducts.push(row);
      renderFoxReloadCatalog();
      loadSupplierComparison(true);
    } catch (error) {
      box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`;
    } finally {
      if (refresh) refresh.disabled = false;
    }
  }

  function renderFoxReloadCatalog() {
    const box = document.getElementById("foxreload-catalog-box"), data = state.foxreloadCatalog;
    if (!box || !data) return;
    const sync = data.sync || {};
    const syncStatus = sync.status === "error"
      ? `<div class="error-panel">Обновление не удалось (${esc(sync.last_error_code || "ошибка API")}). Ниже может быть показан предыдущий снимок.</div>`
      : `<div class="muted">${sync.last_success_at ? `Последняя успешная синхронизация: ${esc(sync.last_success_at)}` : "Каталог получен."}</div>`;
    const needle = (document.getElementById("foxreload-filter")?.value || "").trim().toLocaleLowerCase();
    const rows = (data.products || []).filter(product => {
      const searchable = [product._pa_game, product._pa_category, product.name, product.slug, product.deliveryType,
        JSON.stringify(product.attributes || {}), product.description].join(" ").toLocaleLowerCase();
      return !needle || searchable.includes(needle);
    });
    const page = providerPage(rows, "foxreload", 30);
    const stockText = value => value == null ? "неизвестно" : String(value);
    box.innerHTML = `${syncStatus}<div class="muted">Товаров: ${rows.length} из ${esc(data.product_count ?? rows.length)} · валюта запроса RUB. Регион / режим должны быть явно указаны в категории или атрибутах.</div><div class="table-wrap"><table><thead><tr><th>Игра</th><th>Товар / подкатегория</th><th>Цена</th><th>Остаток</th><th>Выдача</th><th>Атрибуты</th></tr></thead><tbody>${page.items.map(product => {
      const attrs = product.attributes && typeof product.attributes === "object" ? JSON.stringify(product.attributes, null, 2) : "—";
      const price = product.price == null ? "—" : `${product.price} ${product.currency || "RUB"}`;
      return `<tr><td>${esc(product._pa_game || "—")}</td><td>${esc(product.name || product.slug || product.id || "—")}<br><span class="muted">${esc(product._pa_category || "")}</span></td><td><strong>${esc(price)}</strong></td><td>${esc(stockText(product.quantity))}</td><td>${esc(product.deliveryType || "—")}</td><td><details class="provider-attrs"><summary>Поля товара</summary><pre>${esc(attrs)}</pre></details></td></tr>`;
    }).join("") || `<tr><td colspan="6">Ничего не найдено. Возможно, поставщик не открыл нужные категории этому аккаунту.</td></tr>`}</tbody></table></div>${page.footer}`;
    bindProviderPager(box, "foxreload", page, renderFoxReloadCatalog);
  }

  async function loadReSellCodesCategories(forceRefresh = false) {
    const box = document.getElementById("resellcodes-catalog-box");
    const game = document.getElementById("resellcodes-game")?.value;
    const family = document.getElementById("resellcodes-family")?.value || "topups";
    const select = document.getElementById("resellcodes-category");
    const refresh = document.getElementById("resellcodes-refresh");
    if (!box || !game || !select) return;
    state.resellcodesCategory = null;
    state.resellcodesOffers = null;
    state.resellcodesCategories = [];
    box.innerHTML = `<div class="loader"></div><div class="muted">Загружаем только категории ${esc(game)}…</div>`;
    select.disabled = true;
    select.innerHTML = `<option value="">Загружаем категории…</option>`;
    if (refresh) refresh.disabled = true;
    try {
      const query = new URLSearchParams({ game, family });
      if (forceRefresh) query.set("refresh", "1");
      const data = await api(`/api/plugins/resellcodes/catalog?${query.toString()}`);
      state.resellcodesCategories = Array.isArray(data.categories) ? data.categories : [];
      state.resellcodesOffers = null;
      state.resellcodesCategory = null;
      if (!state.resellcodesCategories.length) {
        select.innerHTML = `<option value="">Категории не найдены</option>`;
        box.innerHTML = `<div class="muted">У ReSellCodes не найдено доступных категорий для ${esc(game)}. Проверь доступ к каталогу в кабинете поставщика.</div>`;
        return;
      }
      select.innerHTML = `<option value="">Выбери регион / режим выдачи…</option>${state.resellcodesCategories.map(category => {
        const label = [category.name, category.region, category.variant].filter(Boolean).join(" · ");
        return `<option value="${esc(category.category_id)}">${esc(label)}</option>`;
      }).join("")}`;
      select.disabled = false;
      box.innerHTML = `<div class="metric-row"><span>Игра</span><strong>${esc(game)}</strong></div><div class="metric-row"><span>Подкатегорий</span><strong>${number(state.resellcodesCategories.length)}</strong></div><div class="muted">Выбери подкатегорию, чтобы загрузить её номиналы и персональные цены USD. Регионы и Auto/Fast остаются раздельными.</div>`;
    } catch (error) {
      select.innerHTML = `<option value="">Ошибка загрузки категорий</option>`;
      box.innerHTML = `<div class="error-panel">${esc(error.message)}<br><span class="muted">Проверь /me (кнопка «Профиль»), баланс и лимиты API. Каталог загружается по одной выбранной игре, а не целиком.</span></div>`;
    } finally {
      if (refresh) refresh.disabled = !game;
    }
  }

  async function loadReSellCodesOffers(forceRefresh = false) {
    const box = document.getElementById("resellcodes-catalog-box");
    const categoryId = state.resellcodesCategory || document.getElementById("resellcodes-category")?.value;
    const family = document.getElementById("resellcodes-family")?.value || "topups";
    const refresh = document.getElementById("resellcodes-refresh");
    if (!box || !categoryId) return;
    box.innerHTML = `<div class="loader"></div><div class="muted">Загружаем номиналы выбранной подкатегории…</div>`;
    if (refresh) refresh.disabled = true;
    try {
      const query = new URLSearchParams({ family });
      if (forceRefresh) query.set("refresh", "1");
      state.resellcodesOffers = await api(`/api/plugins/resellcodes/catalog/${encodeURIComponent(categoryId)}/offers?${query.toString()}`);
      const category = state.resellcodesOffers.category || {};
      const offers = (state.resellcodesOffers.offers || []).map(offer => ({ ...offer, category, family }));
      const seen = new Set(state.resellcodesLoadedOffers.map(row => `${row.family}:${row.category?.category_id}:${row.offer_id}`));
      for (const offer of offers) {
        const key = `${offer.family}:${offer.category?.category_id}:${offer.offer_id}`;
        if (!seen.has(key)) state.resellcodesLoadedOffers.push(offer);
      }
      renderReSellCodesCatalog();
      loadSupplierComparison(true);
    } catch (error) {
      box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`;
    } finally {
      if (refresh) refresh.disabled = false;
    }
  }

  function renderReSellCodesCatalog() {
    const box = document.getElementById("resellcodes-catalog-box"), data = state.resellcodesOffers;
    if (!box || !data) return;
    const allRows = Array.isArray(data.offers) ? data.offers : [];
    const category = data.category || {};
    const needle = (document.getElementById("resellcodes-offers-search")?.value ?? state.resellcodesOffersSearch).trim().toLocaleLowerCase();
    state.resellcodesOffersSearch = needle;
    const rows = allRows.filter(offer => [offer.name, offer.offer_id, offer.price_usd, offer.region, offer.variant]
      .join(" ").toLocaleLowerCase().includes(needle));
    const page = providerPage(rows, "resellcodes-offers", 25);
    box.innerHTML = `<div class="metric-row"><span><strong>${esc(category.game || "Roblox")}</strong><br><span class="muted">${esc(category.name || category.category_id || "Категория")}</span></span><span class="tag good">${esc(category.region || "Регион в API не указан")} · ${esc(category.variant || category.fulfillment_type || "—")}</span></div><div class="muted">Номиналов: ${number(rows.length)} из ${number(allRows.length)} · валюта USD · способ выдачи: ${esc(category.fulfillment_type || "—")}</div>${data.stale ? `<div class="error-panel">Показан предыдущий снимок: последнее обновление завершилось ошибкой.</div>` : ""}<div class="comparison-filterbar"><label class="field-label">Поиск по номиналу или ID<input id="resellcodes-offers-search" class="field" maxlength="80" value="${esc(needle)}" placeholder="60 UC, 325 Diamonds…"></label><button class="btn btn-quiet" id="resellcodes-offers-apply">Найти</button></div><div class="provider-offer-list">${page.items.map(offer => `<article class="provider-offer-card"><div class="provider-offer-head"><strong>${esc(offer.name || "Номинал без названия")}</strong><strong class="provider-offer-price">$${esc(offer.price_usd ?? "—")}</strong></div><div class="provider-offer-meta"><span>Остаток: ${offer.stock == null ? "неизвестен" : esc(offer.stock)}</span><span>ID: ${esc(offer.offer_id || "—")}</span></div></article>`).join("") || `<div class="empty-state">По этому поиску номиналы не найдены.</div>`}</div>${page.footer}<div class="muted">Покупки не выполняются — каталог доступен только для чтения.</div>`;
    document.getElementById("resellcodes-offers-apply")?.addEventListener("click", () => {
      state.resellcodesOffersSearch = document.getElementById("resellcodes-offers-search")?.value.trim() || "";
      state.providerPages["resellcodes-offers"] = 1;
      renderReSellCodesCatalog();
    });
    document.getElementById("resellcodes-offers-search")?.addEventListener("keydown", event => {
      if (event.key === "Enter") { event.preventDefault(); document.getElementById("resellcodes-offers-apply")?.click(); }
    });
    bindProviderPager(box, "resellcodes-offers", page, renderReSellCodesCatalog);
  }

  function normalizeProviderGame(value) {
    const text = String(value || "").toLocaleLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
    if (text.includes("pubg mobile") || text === "pubgm") return "PUBG Mobile";
    if (text.includes("mobile legends") || text === "mlbb") return "Mobile Legends";
    if (text.includes("free fire") || text.includes("freefire")) return "Free Fire";
    if (text.includes("roblox")) return "Roblox";
    if (text.includes("genshin")) return "Genshin Impact";
    return "";
  }

  function parseProviderNominal(value) {
    const text = String(value || "").toLocaleLowerCase().replace(/,/g, ".");
    const match = text.match(/(\d+(?:\.\d+)?)\s*(uc|diamonds?|gems?|robux|genesis\s*crystals?|crystals?)(?![a-z])/i)
      || text.match(/(uc|diamonds?|gems?|robux|genesis\s*crystals?|crystals?)\s*(\d+(?:\.\d+)?)/i);
    if (!match) return null;
    const valuePart = /^\d/.test(match[1]) ? match[1] : match[2];
    const unitPart = /^\d/.test(match[1]) ? match[2] : match[1];
    const unit = unitPart.replace(/\s+/g, "").replace(/diamonds?/, "diamond").replace(/gems?/, "gem").replace(/crystals?/, "crystal");
    return `${String(Number(valuePart))}:${unit}`;
  }

  function detectProviderRegion(value) {
    const text = String(value || "").toLocaleLowerCase();
    const aliases = [
      ["GLOBAL", /\b(global|worldwide|global server)\b/],
      ["EUROPE", /\b(europe|european|eu)\b/],
      ["TURKEY", /\b(turkey|turkiye|tr)\b/],
      ["USA", /\b(usa|united states|us)\b/],
      ["RUSSIA", /\b(russia|russian|ru)\b/],
      ["CIS", /\b(cis|sng)\b/],
      ["ASIA", /\b(asia|sea|southeast asia)\b/],
      ["MENA", /\b(mena|middle east|uae)\b/]
    ];
    const found = aliases.filter(([, pattern]) => pattern.test(text)).map(([name]) => name);
    return found.length === 1 ? found[0] : null;
  }

  function detectProviderVariant(value) {
    const text = String(value || "").toLocaleLowerCase();
    if (/\bauto\b/.test(text)) return "auto";
    if (/\bfast\b/.test(text)) return "fast";
    return null;
  }

  function addComparisonCandidate(target, item) {
    const game = normalizeProviderGame(item.game);
    const nominal = parseProviderNominal(item.nominal);
    const region = detectProviderRegion(item.regionText);
    const fulfillment = item.fulfillment || null;
    const variant = fulfillment === "gift_card_code" ? "not_applicable" : detectProviderVariant(item.variantText);
    const price = Number(item.price);
    const currency = String(item.currency || "").toUpperCase();
    const stock = item.stock;
    const stockText = String(stock ?? "").toLocaleLowerCase();
    const stockKnown = stock !== null && stock !== undefined && stock !== "";
    const explicitlyUnavailable = stock === false || (stockKnown && Number.isFinite(Number(stock)) && Number(stock) <= 0)
      || ["out_of_stock", "unavailable", "false", "нет", "нет в наличии"].includes(stockText);
    const available = stock === true || (stockKnown && Number.isFinite(Number(stock)) && Number(stock) > 0)
      || ["in_stock", "available", "true", "есть", "в наличии"].includes(stockText);
    if (!game || !nominal || explicitlyUnavailable || !Number.isFinite(price) || price <= 0
        || !["USD", "RUB"].includes(currency)) return;
    const key = [game, nominal].join("|");
    if (!target.has(key)) target.set(key, { game, nominal, offers: [] });
    target.get(key).offers.push({ provider: item.provider, price, currency, title: item.title || item.nominal,
      region, fulfillment, variant, stockKnown, available });
  }

  function collectComparisonGroups(selectedGame) {
    const groups = new Map();
    for (const row of state.resellcodesLoadedOffers || []) {
      const category = row.category || {};
      if (category.game !== selectedGame) continue;
      addComparisonCandidate(groups, {
        provider: "ReSellCodes", game: category.game, nominal: row.name,
        regionText: `${category.region || ""} ${category.name || ""}`, variantText: category.variant,
        fulfillment: category.fulfillment_type, price: row.price_usd, currency: "USD", stock: row.stock, title: row.name
      });
    }
    for (const product of (state.foxreloadLoadedProducts || [])) {
      if (normalizeProviderGame(product._pa_game) !== selectedGame) continue;
      const attrs = product.attributes && typeof product.attributes === "object" ? JSON.stringify(product.attributes) : "";
      const meta = `${product._pa_category || ""} ${attrs}`;
      const delivery = String(product.deliveryType || "").toLocaleLowerCase();
      const fulfillment = /top.?up|direct|player.?id/.test(delivery) ? "direct_topup"
        : /gift.?card/.test(delivery) ? "gift_card_code" : null;
      addComparisonCandidate(groups, { provider: "FoxReload", game: product._pa_game,
        nominal: `${product.name || ""} ${product.description || ""} ${attrs}`,
        regionText: meta, variantText: meta, fulfillment,
        price: product.price, currency: product.currency || "RUB", stock: product.quantity, title: product.name });
    }
    const yupay = state.yupayCatalog;
    for (const brand of (yupay?.brands || [])) for (const product of (brand.products || [])) for (const sku of (product.skus || [])) {
      const gameName = brand.name || brand.slug || "";
      if (normalizeProviderGame(gameName) !== selectedGame) continue;
      const meta = [brand.region, brand.slug, product.region, product.slug, sku.region, sku.kind, sku.name].filter(Boolean).join(" ");
      const kind = String(sku.kind || "").toLocaleLowerCase();
      const fulfillment = /gift.?card/.test(kind) ? "gift_card_code" : /top.?up|direct/.test(kind) ? "direct_topup" : null;
      addComparisonCandidate(groups, { provider: "YuPay", game: gameName,
        nominal: `${sku.name || sku.sku_code || ""} ${product.name || ""}`,
        regionText: meta, variantText: meta, fulfillment,
        price: sku.price_usd ?? sku.unit_price_usd, currency: "USD", stock: sku.stock, title: sku.name || sku.sku_code });
    }
    return groups;
  }

  function saveProviderComparePrefs() {
    const read = (id, fallback, max = 100000) => {
      const value = Number(document.getElementById(id)?.value);
      return Number.isFinite(value) && value >= 0 ? Math.min(max, value) : fallback;
    };
    const prefs = { rate: read("provider-usd-rub-rate", PROVIDER_DEFAULT_USD_RUB),
      fees: { resell: read("provider-resellcodes-fee", 0, 1000), fox: read("provider-foxreload-fee", 0, 1000), yupay: read("provider-yupay-fee", 0, 1000), g2bulk: read("provider-g2bulk-fee", 0, 1000) },
      fixed: { resell: read("provider-resellcodes-fixed", 0), fox: read("provider-foxreload-fixed", 0), yupay: read("provider-yupay-fixed", 0), g2bulk: read("provider-g2bulk-fixed", 0) },
      g2bulkCurrency: ["USD", "RUB"].includes(document.getElementById("provider-g2bulk-currency")?.value) ? document.getElementById("provider-g2bulk-currency").value : "" };
    try { window.localStorage.setItem("pa.providerComparePrefs", JSON.stringify(prefs)); } catch (_) { /* Storage may be disabled in Telegram WebView. */ }
  }

  async function loadSupplierComparison(silent = false) {
    const box = document.getElementById("provider-comparison-result");
    if (!box) return;
    const game = document.getElementById("provider-compare-game")?.value || "PUBG Mobile";
    const requestId = ++state.providerComparisonRequest;
    if (!silent) box.innerHTML = `<div class="loader"></div><div class="muted">Сверяем сохранённые каталоги поставщиков…</div>`;
    try {
      const g2bulkCurrency = document.getElementById("provider-g2bulk-currency")?.value || "";
      const query = new URLSearchParams({ game });
      if (["USD", "RUB"].includes(g2bulkCurrency)) query.set("g2bulk_currency", g2bulkCurrency);
      const result = await api(`/api/plugins/comparison?${query.toString()}`);
      if (requestId !== state.providerComparisonRequest) return;
      state.providerComparisonData = result;
      renderSupplierComparison();
    } catch (error) {
      if (requestId !== state.providerComparisonRequest) return;
      if (!silent) box.innerHTML = `<div class="error-panel">Не удалось получить результаты сравнения: ${esc(error.message)}</div>`;
      else box.innerHTML = `<div class="muted">Сравнение пока недоступно: ${esc(error.message)}</div>`;
    }
  }

  function renderSupplierComparison() {
    const box = document.getElementById("provider-comparison-result");
    const data = state.providerComparisonData;
    if (!box || !data) return;
    const game = document.getElementById("provider-compare-game")?.value || data.game || "PUBG Mobile";
    const rawRate = Number(document.getElementById("provider-usd-rub-rate")?.value || PROVIDER_DEFAULT_USD_RUB);
    const rate = Number.isFinite(rawRate) && rawRate > 0 ? rawRate : null;
    const feePercent = {
      ReSellCodes: Math.max(0, Math.min(1000, Number(document.getElementById("provider-resellcodes-fee")?.value || 0))),
      FoxReload: Math.max(0, Math.min(1000, Number(document.getElementById("provider-foxreload-fee")?.value || 0))),
      YuPay: Math.max(0, Math.min(1000, Number(document.getElementById("provider-yupay-fee")?.value || 0))),
      G2Bulk: Math.max(0, Math.min(1000, Number(document.getElementById("provider-g2bulk-fee")?.value || 0)))
    };
    const fixedRub = {
      ReSellCodes: Math.max(0, Number(document.getElementById("provider-resellcodes-fixed")?.value || 0)),
      FoxReload: Math.max(0, Number(document.getElementById("provider-foxreload-fixed")?.value || 0)),
      YuPay: Math.max(0, Number(document.getElementById("provider-yupay-fixed")?.value || 0)),
      G2Bulk: Math.max(0, Number(document.getElementById("provider-g2bulk-fixed")?.value || 0))
    };
    const rub = value => `${Number(value || 0).toLocaleString("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ₽`;
    const apiPrice = offer => `${Number(offer.price).toLocaleString("ru-RU", { maximumFractionDigits: 4 })} ${offer.currency}`;
    const deliveryLabel = value => ({ direct_topup: "Прямое пополнение", login_topup: "Пополнение по логину",
      redeem_code: "Код активации", gift_card_code: "Подарочная карта", esim: "eSIM-код",
      banking_card: "Банковская карта", banking_card_topup: "Пополнение банковской карты" }[value] || value || "Не указан");
    const regionLabel = value => ({ GLOBAL: "Глобальный", EUROPE: "Европа", TURKEY: "Турция", USA: "США",
      RUSSIA: "Россия", CIS: "СНГ", ASIA: "Азия", MENA: "Ближний Восток" }[value] || value || "Не подтверждён");
    const stockLabel = offer => {
      if (offer.stock_mode === "on_demand") return "Пополнение формируется поставщиком по запросу";
      if (!offer.stock_known) return "Остаток неизвестен";
      if (!offer.available) return "Нет в наличии";
      const numeric = Number(offer.stock_value);
      return offer.stock_value && Number.isFinite(numeric) && numeric > 0
        ? `В наличии · ${numeric.toLocaleString("ru-RU")} шт.` : "В наличии";
    };

    let currencyBlocked = 0;
    let notEnoughAvailable = 0;
    const allPairs = [];
    for (const group of (data.groups || [])) {
      const offers = [];
      for (const offer of (group.offers || [])) {
        const rawPrice = Number(offer.price);
        if (!Number.isFinite(rawPrice) || rawPrice <= 0) continue;
        if (offer.currency === "USD" && !rate) { currencyBlocked += 1; continue; }
        if (!["USD", "RUB"].includes(offer.currency)) { currencyBlocked += 1; continue; }
        const priceRub = offer.currency === "USD" ? rawPrice * rate : rawPrice;
        const percentFee = feePercent[offer.provider] || 0;
        const fixedFee = fixedRub[offer.provider] || 0;
        const totalRub = priceRub * (1 + percentFee / 100) + fixedFee;
        offers.push({ ...offer, priceRub, comparablePrice: totalRub, feeRub: totalRub - priceRub });
      }
      if (offers.length < 2) continue;
      // Do not recommend an explicitly unavailable item. Unknown stock remains a preview.
      const rankable = offers.filter(offer => !(offer.stock_known && !offer.available));
      rankable.sort((a, b) => a.comparablePrice - b.comparablePrice);
      const identityConfirmed = Boolean(group.identity_confirmed ?? group.confirmed);
      if (identityConfirmed && rankable.length < 2) notEnoughAvailable += 1;
      const priceSnapshotUsable = group.prices_fresh === true;
      const best = identityConfirmed && priceSnapshotUsable ? (rankable[0] || null) : null;
      const high = identityConfirmed && priceSnapshotUsable && rankable.length >= 2 ? rankable[rankable.length - 1] : null;
      const orderedOffers = offers.slice().sort((a, b) => {
        if (!identityConfirmed) return a.provider.localeCompare(b.provider);
        const ar = rankable.indexOf(a), br = rankable.indexOf(b);
        if (ar >= 0 && br >= 0) return ar - br;
        if (ar >= 0) return -1;
        if (br >= 0) return 1;
        return a.provider.localeCompare(b.provider);
      });
      allPairs.push({ ...group, offers: orderedOffers, best, high,
        identityConfirmed,
        // Never display a cheapest supplier or savings for a nominal-only
        // candidate whose region/fulfilment (or declared Auto/Fast mode) is unknown.
        priceComparable: Boolean(identityConfirmed && priceSnapshotUsable && best && high),
        confirmed: Boolean(group.confirmed && identityConfirmed && best && high),
        savingRub: identityConfirmed && best && high ? high.comparablePrice - best.comparablePrice : 0,
        savingPercent: best && high && high.comparablePrice > 0
          ? (high.comparablePrice - best.comparablePrice) / high.comparablePrice * 100 : 0 });
    }

    const confirmedPairs = allPairs.filter(pair => pair.confirmed && pair.priceComparable);
    const previewPairs = allPairs.filter(pair => !pair.confirmed && pair.identityConfirmed && pair.priceComparable);
    const metadataIncompletePairs = allPairs.filter(pair => !pair.identityConfirmed);
    const rankedPairs = allPairs.filter(pair => pair.identityConfirmed && pair.priceComparable);
    const estimatedBasket = rankedPairs.reduce((sum, pair) => sum + pair.best.comparablePrice, 0);
    const potentialSavings = rankedPairs.reduce((sum, pair) => sum + pair.savingRub, 0);
    const winnerCounts = (rows) => rows.reduce((acc, pair) => {
      acc[pair.best.provider] = (acc[pair.best.provider] || 0) + 1;
      return acc;
    }, {});
    const confirmedWins = winnerCounts(confirmedPairs);
    const previewWins = winnerCounts(previewPairs);
    const countWinners = (counts) => Object.entries(counts).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
    const overallLeader = countWinners(confirmedWins)[0];
    const previewLeader = countWinners(previewWins)[0];

    const search = String(state.providerComparisonSearch || "").trim();
    const statusFilter = state.providerComparisonStatus || "all";
    const typeFilter = state.providerComparisonType || "all";
    const deliveryFilter = state.providerComparisonDelivery || "all";
    const regionFilter = state.providerComparisonRegion || "all";
    const visiblePairs = allPairs.filter(pair => {
      if (statusFilter === "confirmed" && !pair.confirmed) return false;
      if (statusFilter === "preview" && pair.confirmed) return false;
      if (typeFilter !== "all" && pair.product_type !== typeFilter) return false;
      if (deliveryFilter !== "all" && !(pair.offers || []).some(offer => deliveryFilter === "unknown" ? !offer.delivery : offer.delivery === deliveryFilter)) return false;
      if (regionFilter !== "all" && !(pair.offers || []).some(offer => regionFilter === "unknown" ? !offer.region : offer.region === regionFilter)) return false;
      if (!search) return true;
      const haystack = [pair.nominal, pair.game, pair.product_type, ...pair.offers.flatMap(offer => [offer.provider, offer.title,
        offer.region, offer.delivery, offer.variant, offer.source_id])].join(" ").toLocaleLowerCase();
      return haystack.includes(search);
    });
    const pageSize = 15;
    const pageCount = Math.max(1, Math.ceil(visiblePairs.length / pageSize));
    state.providerComparisonPage = Math.max(1, Math.min(state.providerComparisonPage, pageCount));
    const pageRows = visiblePairs.slice((state.providerComparisonPage - 1) * pageSize, state.providerComparisonPage * pageSize);

    const stats = data.stats || {};
    const providerCard = (name) => {
      const row = stats[name] || {};
      const status = row.sync_status === "error" ? "Последнее обновление завершилось ошибкой"
        : row.loaded ? "Есть сохранённый каталог"
        : row.available ? "Публичный каталог ещё не загружен"
        : row.connected ? "Подключён · каталог не загружен"
        : "Не подключён";
      const error = row.sync_status === "error" ? ` · ${esc(row.last_error_code || "ошибка API")}` : "";
      const samples = row.unparsed_samples || [];
      const recognizedUnits = Array.isArray(row.recognized_units) && row.recognized_units.length
        ? `<div class="muted">Распознаны типы: ${row.recognized_units.map(esc).join(", ")}</div>` : "";
      const samplesHtml = samples.length ? `<details class="compare-reasons"><summary>Что не удалось распознать (${samples.length})</summary><ul>${samples.map(value => `<li>${esc(value)}</li>`).join("")}</ul></details>` : "";
      const excluded = row.excluded_reason ? `<div class="muted">${esc(row.excluded_reason)}</div>` : "";
      const hint = name === "FoxReload" && row.categories > 0 && row.offer_categories === 0
        ? "Категории получены. Выбери подкатегории в панели FoxReload и загрузи товары."
        : name === "G2Bulk" && row.raw_offers > 0 && row.missing_currency > 0
          ? "Публичный каталог загружен, но API не указал валюту цены. Можно выбрать её вручную выше; такие сравнения останутся предварительными."
          : row.connected && !row.loaded ? "Подключение есть, но снимок каталога ещё не сохранён. Открой поставщика и загрузи подкатегории/предложения."
          : "";
      return `<div class="compare-provider-stat"><div class="compare-provider-stat-head"><strong>${esc(name)}</strong><span class="tag ${row.loaded ? "good" : "warn"}">${status}</span></div>${hint ? `<div class="muted">${esc(hint)}</div>` : ""}${recognizedUnits}<div class="compare-provider-stat-grid"><span>Категории<strong>${number(row.categories || 0)}</strong></span><span>Загружены предложения<strong>${number(row.offer_categories || 0)}</strong></span><span>Строки API<strong>${number(row.raw_offers || 0)}</strong></span><span>Распознано SKU<strong>${number(row.candidates || 0)}</strong></span><span>Не распознано<strong>${number(row.unparsed_denomination || 0)}</strong></span><span>Нет валюты<strong>${number(row.missing_currency || 0)}</strong></span><span>Цена зависит от суммы/количества<strong>${number(row.variable_price_skus || 0)}</strong></span><span>Без пары<strong>${number(row.unpaired_candidates || 0)}</strong></span></div>${error ? `<div class="muted">${error}</div>` : ""}${excluded}${samplesHtml}${row.last_success_at ? `<div class="muted">Последняя успешная загрузка: ${esc(row.last_success_at)}</div>` : ""}</div>`;
    };

    const pairCard = (pair) => {
      const offerCards = pair.offers.map(offer => {
        const isBest = pair.identityConfirmed && pair.priceComparable && pair.best
          && offer.provider === pair.best.provider && offer.comparablePrice === pair.best.comparablePrice;
        const priceCaption = pair.identityConfirmed ? "Расчётная цена с учётом текущих курса и расходов" : "Цена для справки — совместимость пока не подтверждена";
        const skuKindLabel = ({ fixed: "фиксированная цена", unit: "цена за единицу", amount: "цена за сумму" }[String(offer.sku_kind || "").toLowerCase()] || offer.sku_kind);
        return `<div class="compare-offer ${isBest ? "compare-offer-best" : ""}"><div class="compare-offer-top"><strong>${esc(offer.provider)}</strong>${isBest ? `<span class="tag good">Минимальная цена</span>` : ""}${offer.currency_assumed ? `<span class="tag warn">Валюта задана вручную</span>` : ""}</div><div class="compare-offer-title">${esc(offer.title || pair.nominal)}</div>${offer.category ? `<div class="compare-offer-sub">Категория поставщика: ${esc(offer.category)}</div>` : ""}${offer.category_slug ? `<div class="compare-offer-sub">Раздел каталога API: ${esc(offer.category_slug)}</div>` : ""}<div class="compare-offer-price">${rub(offer.comparablePrice)}</div><div class="compare-offer-sub">${priceCaption}: API ${esc(apiPrice(offer))} · после конвертации ${rub(offer.priceRub)} · расходы ${rub(offer.feeRub)}</div><div class="compare-offer-meta">Регион: ${esc(regionLabel(offer.region))} · выдача: ${esc(deliveryLabel(offer.delivery))} · ${esc(stockLabel(offer))}${offer.variant ? ` · режим ${esc(offer.variant.toUpperCase())}` : ""}</div>${offer.raw_delivery ? `<div class="compare-offer-sub">Поле выдачи поставщика: ${esc(offer.raw_delivery)}</div>` : ""}${offer.delivery_evidence ? `<div class="compare-offer-sub">${esc(offer.delivery_evidence)}</div>` : ""}${skuKindLabel ? `<div class="compare-offer-sub">Модель цены в API: ${esc(skuKindLabel)}${offer.sku_kind ? ` (${esc(offer.sku_kind)})` : ""}; это не способ выдачи.</div>` : ""}${offer.updated_at ? `<div class="compare-offer-sub">Обновлено у поставщика: ${esc(offer.updated_at)}</div>` : ""}${offer.cache_loaded_at ? `<div class="compare-offer-sub">Снимок получен: ${esc(offer.cache_loaded_at)}${offer.cache_age_minutes != null ? ` · ${number(offer.cache_age_minutes)} мин. назад` : ""}</div>` : `<div class="compare-offer-sub">Время загрузки снимка неизвестно</div>`}${offer.source_id ? `<div class="compare-offer-sub">SKU: ${esc(offer.source_id)}</div>` : ""}</div>`;
      }).join("");
      const stateTag = pair.confirmed ? `<span class="tag good">Совпадение и наличие подтверждены</span>`
        : pair.identityConfirmed ? `<span class="tag warn">Товар совпадает · наличие/цена требуют проверки</span>`
          : `<span class="tag warn">Только одинаковый номинал · не сравнивать</span>`;
      const best = !pair.identityConfirmed
        ? `<div class="compare-best-line compare-best-unknown"><span>Сравнение цен приостановлено</span><strong>Не подтверждены регион и/или способ выдачи</strong><span class="muted">Ни один поставщик не объявляется самым дешёвым. Ниже показаны только отдельные цены.</span></div>`
        : !pair.priceComparable
          ? `<div class="compare-best-line compare-best-unknown"><span>Итог по цене</span><strong>Обнови каталоги поставщиков</strong><span class="muted">Нет подтверждённого свежего снимка цен (не старше 30 минут). Старые цены не ранжируются.</span></div>`
        : pair.priceComparable
          ? `<div class="compare-best-line"><span>${pair.confirmed ? "Минимальная полная себестоимость" : "Минимальная расчётная цена · проверь наличие/условия"}</span><strong>${rub(pair.best.comparablePrice)}</strong><span class="muted">${esc(pair.best.provider)}</span></div>`
          : `<div class="compare-best-line compare-best-unknown"><span>Итог по цене</span><strong>Недостаточно сравнимых предложений в наличии</strong></div>`;
      const saving = pair.priceComparable && pair.identityConfirmed
        ? `<div class="compare-saving">Разница между сравнимыми ценами: <strong>${rub(pair.savingRub)}</strong> (${pair.savingPercent.toFixed(1)}%)</div>` : "";
      const reasons = (pair.reasons || []).length
        ? `<details class="compare-reasons"><summary>Что ещё требуется проверить</summary><ul>${pair.reasons.map(reason => `<li>${esc(reason)}</li>`).join("")}</ul></details>` : "";
      const typeLabel = ({ currency: "Игровая валюта", gift_card: "Подарочная карта", pass: "Пропуск / подписка" }[pair.product_type] || "Цифровой товар");
      const groupMeta = [pair.region ? regionLabel(pair.region) : "Регион не подтверждён",
        pair.delivery ? deliveryLabel(pair.delivery) : "Способ выдачи не подтверждён"].join(" · ");
      return `<article class="comparison-card"><div class="comparison-card-head"><div><div class="comparison-sku">${esc(pair.nominal)}</div><div class="muted">${esc(pair.game)} · ${esc(typeLabel)}</div><div class="compare-offer-sub">${esc(groupMeta)}</div></div>${stateTag}</div>${best}${saving}<div class="compare-offers-grid">${offerCards}</div>${reasons}</article>`;
    };

    const conclusion = overallLeader
      ? `<section class="comparison-conclusion"><div class="comparison-conclusion-title">ИТОГ ПО ${esc(game)}</div><div class="comparison-conclusion-main">По ${confirmedPairs.length} подтверждённым SKU самая низкая полная себестоимость чаще всего у <strong>${esc(overallLeader[0])}</strong> — ${overallLeader[1]} побед.</div><div class="comparison-conclusion-sub">Расчётная корзина: по одной позиции каждого SKU — ${rub(confirmedPairs.reduce((sum, pair) => sum + pair.best.comparablePrice, 0))}. Предварительная экономия относительно более дорогой сопоставленной цены: ${rub(confirmedPairs.reduce((sum, pair) => sum + pair.savingRub, 0))}.</div>${previewPairs.length ? `<div class="comparison-conclusion-sub">Ещё ${previewPairs.length} SKU имеют только предварительный результат и не учитываются в подтверждённом итоге.</div>` : ""}</section>`
      : previewLeader
        ? `<section class="comparison-conclusion comparison-conclusion-preview"><div class="comparison-conclusion-title">ПРЕДВАРИТЕЛЬНЫЙ ИТОГ ПО ${esc(game)}</div><div class="comparison-conclusion-main">По ${previewPairs.length} SKU с подтверждённым регионом и способом выдачи минимальная расчётная цена чаще у <strong>${esc(previewLeader[0])}</strong> — ${previewLeader[1]} побед.</div><div class="comparison-conclusion-sub">Расчётная корзина: ${rub(estimatedBasket)}. В наличии, валюте и дополнительных условиях ещё есть неопределённость; это не подтверждённая закупочная рекомендация.</div>${metadataIncompletePairs.length ? `<div class="comparison-conclusion-sub">Ещё ${metadataIncompletePairs.length} группы одинакового номинала не сравниваются: не подтверждены регион/способ выдачи.</div>` : ""}</section>`
        : metadataIncompletePairs.length
          ? `<section class="comparison-conclusion comparison-conclusion-empty"><div class="comparison-conclusion-title">ИТОГ ПО ${esc(game)}</div><div class="comparison-conclusion-main">Найдены одинаковые номиналы, но достоверного победителя пока нет.</div><div class="comparison-conclusion-sub">${number(metadataIncompletePairs.length)} групп отложены: минимум у одного поставщика не подтверждены регион или тип выдачи${metadataIncompletePairs.some(pair => (pair.offers || []).some(offer => offer.variant)) ? ", либо режим Auto/Fast" : ""}. Цены показаны отдельно для справки; минимальная себестоимость и экономия по этим группам не рассчитываются.</div></section>`
          : `<section class="comparison-conclusion comparison-conclusion-empty"><div class="comparison-conclusion-title">ИТОГ ПО ${esc(game)}</div><div class="comparison-conclusion-main">Пока нельзя определить более дешёвого поставщика.</div><div class="comparison-conclusion-sub">Найдено ${number(data.candidate_count || 0)} распознанных товаров; групп с одинаковым типом товара и номиналом: ${number(allPairs.length)}. Код активации, прямое пополнение, разные регионы и разные типы товара не объединяются. См. причины у каждого поставщика в диагностике ниже.</div></section>`;

    const summary = `<div class="kpi-grid comparison-kpis"><div class="metric"><span>Групп одинакового SKU</span><strong>${number(allPairs.length)}</strong></div><div class="metric"><span>Условия подтверждены</span><strong>${number(confirmedPairs.length)}</strong></div><div class="metric"><span>Нужна проверка региона/выдачи</span><strong>${number(metadataIncompletePairs.length)}</strong></div><div class="metric"><span>Сравнимая корзина</span><strong>${rankedPairs.length ? rub(estimatedBasket) : "—"}</strong></div></div>`;
    const diagnostics = `<details class="comparison-diagnostics"><summary>Диагностика поставщиков</summary><div class="comparison-diagnostics-grid">${providerCard("ReSellCodes")}${providerCard("FoxReload")}${providerCard("YuPay")}${providerCard("G2Bulk")}${providerCard("KOSell Rentals")}</div></details>`;
    const unmatchedSections = Object.entries(data.unmatched || {}).filter(([, rows]) => Array.isArray(rows) && rows.length)
      .map(([provider, rows]) => `<details class="comparison-diagnostics"><summary>${esc(provider)}: отдельные товары без пары (${number((stats[provider] || {}).unpaired_candidates || rows.length)})</summary><ul>${rows.map(row => `<li><strong>${esc(row.title || row.nominal)}</strong> — ${esc(row.reason)}${row.region ? ` · ${esc(regionLabel(row.region))}` : ""}${row.delivery ? ` · ${esc(deliveryLabel(row.delivery))}` : ""}</li>`).join("")}</ul></details>`).join("");
    const pager = visiblePairs.length > pageSize ? `<div class="provider-pagination"><button class="btn btn-quiet" id="provider-comparison-prev" ${state.providerComparisonPage <= 1 ? "disabled" : ""}>Назад</button><span class="muted">Страница ${state.providerComparisonPage} из ${pageCount} · показано ${number(visiblePairs.length)} SKU</span><button class="btn btn-quiet" id="provider-comparison-next" ${state.providerComparisonPage >= pageCount ? "disabled" : ""}>Далее</button></div>` : `<div class="muted">Позиций в результате: ${number(visiblePairs.length)}.</div>`;
    const typeName = (value) => ({ currency: "Игровая валюта", gift_card: "Подарочные карты", pass: "Пропуски / подписки" }[value] || "Цифровые товары");
    const regionName = (value) => value ? regionLabel(value) : "Регион не подтверждён";
    const deliveryName = (value) => value ? deliveryLabel(value) : "Способ выдачи не подтверждён";
    const groupValue = (pair) => {
      switch (state.providerComparisonGroupBy) {
        case "type_region_delivery": return `${typeName(pair.product_type)} · ${regionName(pair.region)} · ${deliveryName(pair.delivery)}`;
        case "region_delivery": return `${regionName(pair.region)} · ${deliveryName(pair.delivery)}`;
        case "region": return regionName(pair.region);
        case "delivery": return deliveryName(pair.delivery);
        case "variant": return pair.offers.every(offer => offer.variant && offer.variant === pair.offers[0].variant)
          ? pair.offers[0].variant.toUpperCase() : "Режим Auto/Fast не подтверждён";
        default: return "Все сопоставленные товары";
      }
    };
    const groupsForPage = new Map();
    for (const pair of pageRows) {
      const key = groupValue(pair);
      if (!groupsForPage.has(key)) groupsForPage.set(key, []);
      groupsForPage.get(key).push(pair);
    }
    const list = pageRows.length ? [...groupsForPage.entries()].map(([label, rows]) =>
      `<section class="comparison-result-group"><div class="comparison-result-group-title"><strong>${esc(label)}</strong><span class="tag">${number(rows.length)} SKU</span></div>${rows.map(pairCard).join("")}</section>`).join("")
      : `<div class="empty-state">По выбранному фильтру совпадений нет. Измени поиск или тип результата.</div>`;
    const pubgUnits = data.game === "PUBG Mobile" ? (data.recognized_units || []) : [];
    const pubgCatalogWarning = data.game === "PUBG Mobile" && pubgUnits.length
      ? `<div class="${pubgUnits.includes("UC") ? "muted" : "error-panel"}">${pubgUnits.includes("UC")
          ? `В сохранённых каталогах распознаны: ${pubgUnits.map(esc).join(", ")}. UC и WOW Coins разделяются как разные товары.`
          : `В сохранённых каталогах PUBG сейчас распознаны только: ${pubgUnits.map(esc).join(", ")}. UC не найдено. Это не означает, что UC = WOW Coins: проверь обновление категорий/каталогов поставщиков. Несопоставленные и неясные позиции показаны в диагностике.`}</div>` : "";
    box.innerHTML = `${summary}${conclusion}${pubgCatalogWarning}${currencyBlocked ? `<div class="error-panel">${number(currencyBlocked)} цен исключено: не удалось определить валюту или курс USD → RUB.</div>` : ""}${notEnoughAvailable ? `<div class="muted">${number(notEnoughAvailable)} групп не сравниваются по нижней цене: менее двух поставщиков имеют товар в наличии или с неизвестным остатком.</div>` : ""}<div class="section-head"><div class="section-title">Сопоставленные товары</div><div class="section-note">Показываем по ${pageSize} SKU на странице</div></div>${list}${pager}${unmatchedSections}${diagnostics}<div class="muted comparison-footnote">Курс и расходы применяются локально. Совпадение по названию и номиналу само по себе не считается сравнением: для ценовой пары обязательны одинаковые подтверждённые регион и способ выдачи; если поставщик указывает Auto/Fast, режим тоже должен совпадать. Для неполных данных показываются отдельные цены без победителя и расчёта экономии. Каталоги читаются из пользовательского SQLite-кэша; покупки не выполняются.</div>`;
    document.getElementById("provider-comparison-prev")?.addEventListener("click", () => {
      state.providerComparisonPage = Math.max(1, state.providerComparisonPage - 1); renderSupplierComparison();
    });
    document.getElementById("provider-comparison-next")?.addEventListener("click", () => {
      state.providerComparisonPage += 1; renderSupplierComparison();
    });
  }

  async function loadG2BulkCatalog(forceRefresh = false) {
    const box = document.getElementById("g2bulk-catalog-box"); if (!box) return;
    box.innerHTML = `<div class="loader"></div><div class="muted">${forceRefresh ? "Обновляем публичный каталог G2Bulk…" : "Загружаем сохранённый каталог G2Bulk…"}</div>`;
    try {
      state.g2bulkCatalog = await api(`/api/plugins/g2bulk/catalog${forceRefresh ? "?refresh=1" : ""}`);
      renderG2BulkCatalog();
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  function renderG2BulkCatalog() {
    const box = document.getElementById("g2bulk-catalog-box"), data = state.g2bulkCatalog;
    if (!box || !data) return;
    const sync = data.sync || {};
    const syncStatus = sync.status === "error"
      ? `<div class="error-panel">Обновление не удалось (${esc(sync.last_error_code || "ошибка API")}). Может отображаться предыдущий снимок.</div>`
      : `<div class="muted">${sync.last_success_at ? `Обновлено: ${esc(sync.last_success_at)}` : "Каталог получен."}${data.refresh_limited ? " · повторное обновление доступно позже" : ""}</div>`;
    const needle = (document.getElementById("g2bulk-filter")?.value || "").trim().toLocaleLowerCase();
    const rows = [];
    for (const game of (data.games || [])) for (const sku of (game.catalogues || [])) {
      const searchable = [game.target_game, game.name, game.code, sku.name, sku.id, "прямое пополнение"].join(" ").toLocaleLowerCase();
      if (!needle || searchable.includes(needle)) rows.push({ gameName: game.name || game.target_game, gameCode: game.code, skuName: sku.name || sku.id, price: sku.amount, currency: sku.currency || game.currency || data.currency, stock: sku.stock, delivery: "Прямое пополнение" });
    }
    for (const product of (data.products || [])) {
      const category = product.category_title || product.category_name || "Категория G2Bulk";
      const gameName = normalizeProviderGame(category) || product.game || "Другие товары";
      if (!gameName) continue;
      const searchable = [gameName, category, product.title, product.description, "код ваучер"].join(" ").toLocaleLowerCase();
      if (!needle || searchable.includes(needle)) rows.push({ gameName, gameCode: category, skuName: product.title || product.name || product.id, price: product.unit_price ?? product.price ?? product.amount, currency: product.currency || data.products_currency || data.currency, stock: product.stock, delivery: "Каталог ваучеров / кодов" });
    }
    const page = providerPage(rows, "g2bulk", 30);
    const categoryDetails = (data.categories || []).filter(row => row && (row.title || row.name))
      .map(row => `<li>${esc(row.title || row.name)} · ${number(row.product_count || 0)} товаров</li>`).join("");
    const categoryBlock = categoryDetails ? `<details class="comparison-diagnostics"><summary>Категории и подкатегории G2Bulk (${number(data.category_count || data.categories.length)})</summary><ul>${categoryDetails}</ul></details>` : "";
    box.innerHTML = `${syncStatus}<div class="muted">Категории: ${number(data.category_count ?? (data.categories || []).length)} · игровые каталоги: ${esc(data.game_count ?? data.games?.length ?? 0)} · номиналы: ${number((data.games || []).reduce((sum, game) => sum + (game.catalogues || []).length, 0))} · ваучеры/товары: ${number(data.product_count ?? (data.products || []).length)}. Валюта цены отображается только из API или явно заданного допущения. В ваучерах API отдаёт остаток; в игровом каталоге номиналов остаток и регион могут отсутствовать.</div>${categoryBlock}<div class="table-wrap"><table><thead><tr><th>Игра / категория</th><th>Товар</th><th>Тип выдачи</th><th>Цена по API</th><th>Остаток</th></tr></thead><tbody>${page.items.map((row) => `<tr><td>${esc(row.gameName)}<br><span class="muted">${esc(row.gameCode || "")}</span></td><td>${esc(row.skuName || "—")}</td><td>${esc(row.delivery)}</td><td><strong>${esc(row.price ?? "—")}</strong><br><span class="muted">${esc(row.currency || "валюта не указана")}</span></td><td>${esc(row.stock ?? "не указан")}</td></tr>`).join("") || `<tr><td colspan="5">Для целевых игр товары не найдены.</td></tr>`}</tbody></table></div>${page.footer}`;
    bindProviderPager(box, "g2bulk", page, renderG2BulkCatalog);
  }

  async function loadKosellOfflineWorkspace() {
    const box = document.getElementById("kosell-offline-workspace"); if (!box) return;
    box.innerHTML = `<div class="loader"></div><div class="muted">Загружаем KOSell Offline…</div>`;
    try {
      const [subscriptionResult, catalogResult, mappingsResult] = await Promise.allSettled([
        api("/api/plugins/kosell/offline/status"),
        api("/api/plugins/kosell/offline/catalog"),
        api("/api/plugins/kosell/offline/mappings")
      ]);
      if (subscriptionResult.status === "rejected" && catalogResult.status === "rejected"
          && mappingsResult.status === "rejected") throw subscriptionResult.reason;
      const subscription = subscriptionResult.status === "fulfilled" ? subscriptionResult.value : {};
      const catalog = catalogResult.status === "fulfilled" ? catalogResult.value : {};
      const mapped = mappingsResult.status === "fulfilled" ? mappingsResult.value : { mappings: [], fulfillments: [] };
      const products = catalog.games || catalog.products || catalog.items || catalog.results || [];
      const sub = subscription.subscription || subscription;
      const active = sub.active === true || sub.status === "active" || Boolean(sub.expires_at || sub.ends_at);
      const currency = document.getElementById("kosell-offline-currency")?.value || "RUB";
      box.innerHTML = `
        <div class="metric-row"><span>Подписка Offline</span><strong class="tag ${active ? "good" : "warn"}">${active ? "Активна" : esc(sub.status || "не активна")}</strong></div>
        ${subscriptionResult.status === "rejected" ? `<div class="error-panel">Не удалось проверить статус подписки: ${esc(subscriptionResult.reason?.message || "ошибка API")}</div>` : ""}
        <div class="metric-row"><span>Действует до</span><strong>${esc(sub.expires_at || sub.ends_at || "—")}</strong></div>
        <div class="metric-row"><span>Автопродление</span><strong>${sub.auto_renew === true || sub.renewal_enabled === true ? "Включено" : "Выключено"}</strong></div>
        <div class="toolbar"><select id="kosell-offline-currency" class="field select-field"><option value="RUB">RUB</option><option value="USD">USD</option></select><button id="kosell-offline-quote" class="btn">Рассчитать подписку</button><button id="kosell-offline-renew" class="btn btn-quiet">${sub.auto_renew === true || sub.renewal_enabled === true ? "Выключить автопродление" : "Включить автопродление"}</button></div>
        <div id="kosell-offline-subscription-result" class="operation-result"></div>
        <div class="section-title" style="margin-top:14px">Автовыдача Offline после оплаты Playerok</div>
        <p class="muted">Привяжите ID своего объявления к ID игры KOSell. Для каждого покупателя будет создан отдельный стабильный buyer_ref. Выдача запускается только после проверенного PAID; один deal — одна операция и один аккаунт.</p>
        <div class="toolbar"><input id="kosell-offline-mapping-item" class="field" maxlength="128" placeholder="ID объявления Playerok"><input id="kosell-offline-mapping-product" class="field" type="number" min="1" placeholder="ID игры Offline"><button id="kosell-offline-mapping-save" class="btn">Сохранить mapping</button></div>
        <div id="kosell-offline-mappings" class="operation-result">${mappingsResult.status === "rejected" ? `<div class="error-panel">Не удалось загрузить привязки: ${esc(mappingsResult.reason?.message || "ошибка API")}</div>` : ""}</div>
        ${catalogResult.status === "rejected" ? `<div class="error-panel">Каталог недоступен: ${esc(catalogResult.reason?.message || "ошибка API")}. Подписку и существующие выдачи можно продолжать обслуживать отдельно.</div>` : ""}
        <div class="section-title" style="margin-top:14px">Каталог Offline · ${number(products.length)} позиций</div>
        <div class="toolbar"><input id="kosell-offline-search" class="field" maxlength="100" placeholder="Поиск игры"><button id="kosell-offline-search-btn" class="btn btn-quiet">Найти</button></div>
        <div id="kosell-offline-products" class="operation-result">${products.slice(0,50).map((product) => {
          const id = product.id ?? product.product_id;
          const name = product.name || product.title || product.game_name || `Игра ${id ?? ""}`;
          const availability = product.available === false ? "Нет доступных аккаунтов" : (product.available_count ?? product.slots ?? product.available_accounts ?? "Доступность уточняется");
          return `<div class="metric-row"><span><strong>${esc(name)}</strong><br><span class="muted">ID ${esc(id ?? "—")} · ${esc(availability)}</span></span><button class="btn btn-quiet" data-offline-use-product="${esc(id ?? "")}">Выбрать</button></div>`;
        }).join("") || `<div class="empty-state">Каталог пуст или KOSell не вернул доступные позиции.</div>`}</div>
        <div class="section-title" style="margin-top:14px">Последние автоматические выдачи</div>
        <div id="kosell-offline-fulfillments" class="operation-result"></div>
        <div class="section-title" style="margin-top:14px">Клиенты KOSell · история по buyer_ref</div>
        <div class="toolbar"><input id="kosell-offline-buyers-search" class="field" maxlength="128" placeholder="Поиск buyer_ref"><button id="kosell-offline-buyers-load" class="btn btn-quiet">Найти клиентов</button></div>
        <div id="kosell-offline-buyers" class="operation-result"></div>
        <div class="section-title" style="margin-top:14px">Моя библиотека Offline</div><div id="kosell-offline-library" class="operation-result"><button id="kosell-offline-library-load" class="btn btn-quiet">Загрузить библиотеку</button></div>`;
      const currencyField = document.getElementById("kosell-offline-currency"); if (currencyField) currencyField.value = currency;
      document.getElementById("kosell-offline-quote")?.addEventListener("click", async (event) => {
        const button = event.currentTarget; button.disabled = true;
        try {
          const curr = document.getElementById("kosell-offline-currency").value;
          const quote = await api(`/api/plugins/kosell/offline/subscription/quote?currency=${encodeURIComponent(curr)}`);
          const quoteId = quote.id || quote.quote_id;
          if (!quoteId) throw new Error("KOSell не вернул quote_id.");
          const price = quote.amount ?? quote.price ?? quote.total ?? "—";
          const out = document.getElementById("kosell-offline-subscription-result");
          out.innerHTML = `<div class="panel"><div class="metric-row"><span>Стоимость подписки</span><strong>${esc(price)} ${esc(quote.currency || curr)}</strong></div><div class="muted">Котировка действует до ${esc(quote.expires_at || "времени, указанного KOSell")}</div><button id="kosell-offline-purchase" class="btn">Оплатить подписку KOSell</button></div>`;
          document.getElementById("kosell-offline-purchase")?.addEventListener("click", async (ev) => {
            if (!confirm(`Подтвердить покупку подписки KOSell Offline за ${price} ${quote.currency || curr}? Сумма будет списана с баланса поставщика.`)) return;
            ev.currentTarget.disabled = true;
            try {
              const requestId = makeRequestId();
              const job = await api("/api/plugins/kosell/offline/subscription/purchase", { method: "POST", body: { quote_id: String(quoteId), request_id: requestId, confirm: true } });
              await pollJob(job.job_id, out, "Покупка подписки KOSell Offline");
              await loadKosellOfflineWorkspace();
            } catch (error) { toast(error.message); ev.currentTarget.disabled = false; }
          });
        } catch (error) { toast(error.message); }
        finally { button.disabled = false; }
      });
      document.getElementById("kosell-offline-renew")?.addEventListener("click", async (event) => {
        const enabled = !(sub.auto_renew === true || sub.renewal_enabled === true);
        if (!confirm(`${enabled ? "Включить" : "Выключить"} автоматическое продление KOSell Offline? Списание выполняется из RUB-кошелька KOSell.`)) return;
        event.currentTarget.disabled = true;
        try { await api("/api/plugins/kosell/offline/subscription/auto-renew", { method: "POST", body: { enabled, confirm: true } }); toast("Настройка автопродления обновлена."); await loadKosellOfflineWorkspace(); }
        catch (error) { toast(error.message); event.currentTarget.disabled = false; }
      });
      document.getElementById("kosell-offline-mapping-save")?.addEventListener("click", async (event) => {
        const button = event.currentTarget; button.disabled = true;
        try {
          const body = { playerok_item_id: document.getElementById("kosell-offline-mapping-item").value.trim(), kosell_product_id: Number(document.getElementById("kosell-offline-mapping-product").value) };
          await api("/api/plugins/kosell/offline/mappings", { method: "POST", body });
          toast("Offline mapping сохранён. Для новых подтверждённых продаж включена автовыдача.");
          await loadKosellOfflineMappings();
        } catch (error) { toast(error.message); }
        finally { button.disabled = false; }
      });
      document.getElementById("kosell-offline-search-btn")?.addEventListener("click", async () => {
        const target = document.getElementById("kosell-offline-products"); target.textContent = "Ищем…";
        try {
          const search = document.getElementById("kosell-offline-search").value;
          const result = await api(`/api/plugins/kosell/offline/catalog?search=${encodeURIComponent(search)}`);
          const rows = result.games || result.products || result.items || result.results || [];
          target.innerHTML = rows.slice(0,50).map((product) => { const id = product.id ?? product.product_id; const name = product.name || product.title || product.game_name || `Игра ${id ?? ""}`; return `<div class="metric-row"><span><strong>${esc(name)}</strong><br><span class="muted">ID ${esc(id ?? "—")} · ${esc(product.available_count ?? product.slots ?? "")}</span></span><button class="btn btn-quiet" data-offline-use-product="${esc(id ?? "")}">Выбрать</button></div>`; }).join("") || `<div class="empty-state">Ничего не найдено.</div>`;
          bindOfflineProductSelect(target);
        } catch (error) { target.textContent = error.message; }
      });
      bindOfflineProductSelect(box);
      document.getElementById("kosell-offline-library-load")?.addEventListener("click", () => loadKosellOfflineLibrary());
      document.getElementById("kosell-offline-buyers-load")?.addEventListener("click", () => loadKosellOfflineBuyers(null, true));
      if (mappingsResult.status === "fulfilled") await loadKosellOfflineMappings(mapped);
      if (mappingsResult.status === "fulfilled") await loadKosellOfflineBuyers(null, true);
    } catch (error) {
      box.innerHTML = `<div class="error-panel">KOSell Offline: ${esc(error.message)}. Проверьте reseller-доступ и активность подписки Offline.</div>`;
    }
  }

  function bindOfflineProductSelect(root) {
    root.querySelectorAll("[data-offline-use-product]").forEach((button) => button.addEventListener("click", () => {
      const field = document.getElementById("kosell-offline-mapping-product"); if (field) field.value = button.dataset.offlineUseProduct;
      document.getElementById("kosell-offline-mapping-item")?.focus();
    }));
  }

  async function loadKosellOfflineMappings(payload = null) {
    const data = payload || await api("/api/plugins/kosell/offline/mappings");
    const box = document.getElementById("kosell-offline-mappings"); if (!box) return;
    box.innerHTML = (data.mappings || []).map((row) => `<div class="metric-row"><span><strong>Playerok ${esc(row.playerok_item_id)}</strong><br><span class="muted">Offline game ${esc(row.kosell_product_id)}</span></span><button class="btn btn-quiet" data-offline-map-remove="${esc(row.playerok_item_id)}">Удалить</button></div>`).join("") || `<div class="muted">Нет привязок Offline.</div>`;
    box.querySelectorAll("[data-offline-map-remove]").forEach((button) => button.addEventListener("click", async () => {
      if (!confirm("Удалить Offline-привязку? Новые сделки перестанут запускать выдачу.")) return;
      button.disabled = true;
      try { await api(`/api/plugins/kosell/offline/mappings/${encodeURIComponent(button.dataset.offlineMapRemove)}`, { method: "DELETE" }); await loadKosellOfflineMappings(); }
      catch (error) { toast(error.message); button.disabled = false; }
    }));
    const history = document.getElementById("kosell-offline-fulfillments");
    if (history) history.innerHTML = (data.fulfillments || []).map((row) => `<div class="metric-row"><span><strong>Сделка ${esc(row.playerok_deal_id)}</strong><br><span class="muted">Issue ${esc(row.issue_id || "—")} · Buyer ${esc(row.buyer_ref || "")}</span></span><span class="tag ${row.status === "sent" ? "good" : ["waiting","unknown","started"].includes(row.status) ? "warn" : "bad"}">${esc(row.status)}</span>${row.status === "waiting" || (["started", "unknown"].includes(row.status) && !row.issue_id) ? `<button class="btn btn-quiet" data-offline-fulfillment-retry="${esc(row.playerok_deal_id)}">Сверить и продолжить</button>` : row.status === "unknown" && row.issue_id ? `<span class="muted">Проверьте чат вручную — повторная отправка заблокирована</span>` : ""}${row.issue_id ? `<button class="btn btn-quiet" data-offline-guard="${esc(row.issue_id)}" data-buyer-ref="${esc(row.buyer_ref || "")}">Steam Guard</button>` : ""}</div>`).join("") || `<div class="muted">Автоматических Offline-выдач ещё не было.</div>`;
    history?.querySelectorAll("[data-offline-fulfillment-retry]").forEach((button) => button.addEventListener("click", async () => {
      if (!confirm("Проверить и продолжить выдачу уже созданного аккаунта? Новая платная выдача не запускается.")) return;
      button.disabled = true;
      try { const job = await api(`/api/plugins/kosell/offline/fulfillments/${encodeURIComponent(button.dataset.offlineFulfillmentRetry)}/retry`, { method: "POST", body: { confirm: true } }); await pollJob(job.job_id, history, "Продолжение Offline-выдачи"); await loadKosellOfflineMappings(); }
      catch (error) { toast(error.message); button.disabled = false; }
    }));
    history?.querySelectorAll("[data-offline-guard]").forEach((button) => button.addEventListener("click", async () => {
      button.disabled = true;
      try {
        const issueId = button.dataset.offlineGuard, buyerRef = button.dataset.buyerRef;
        const guardKey = `${issueId}:${buyerRef}`;
        const rules = await api(`/api/plugins/kosell/offline/issues/${encodeURIComponent(issueId)}/guard-rules?buyer_ref=${encodeURIComponent(buyerRef)}`);
        if (rules.can_request === false) { toast(`Steam Guard пока недоступен. Повтор через ${number(rules.retry_after || 0)} сек.`); return; }
        if (!confirm(`Запросить Steam Guard? Лимиты: ${JSON.stringify(rules.rules || rules)}. Запрос может расходовать слот/лимит.`)) return;
        const requestId = state.kosellOfflineGuardKeys.get(guardKey) || makeRequestId();
        state.kosellOfflineGuardKeys.set(guardKey, requestId);
        const result = await api(`/api/plugins/kosell/offline/issues/${encodeURIComponent(issueId)}/guard`, { method: "POST", body: { buyer_ref: buyerRef, request_id: requestId } });
        state.kosellOfflineGuardKeys.delete(guardKey);
        const code = result.guard_code || result.code || result.steam_guard_code || "Код не распознан — откройте ответ у KOSell.";
        history.insertAdjacentHTML("beforeend", `<div class="success-panel">Steam Guard: <strong>${esc(code)}</strong><button class="btn btn-quiet" data-clear-offline-guard>Скрыть код</button></div>`);
        history.querySelector("[data-clear-offline-guard]")?.addEventListener("click", (ev) => ev.currentTarget.parentElement.remove());
      } catch (error) { toast(error.message); }
      finally { button.disabled = false; }
    }));
  }

  async function loadKosellOfflineBuyers(before = null, reset = false) {
    const box = document.getElementById("kosell-offline-buyers"); if (!box) return;
    if (reset) { state.kosellOfflineBuyers = []; state.kosellOfflineBuyerCursor = null; }
    box.textContent = "Загружаем клиентов KOSell…";
    try {
      const search = document.getElementById("kosell-offline-buyers-search")?.value?.trim() || "";
      const params = new URLSearchParams({ search });
      if (before) params.set("before", String(before));
      const data = await api(`/api/plugins/kosell/offline/buyers?${params.toString()}`);
      const rows = data.buyers || data.customers || data.items || data.results || [];
      state.kosellOfflineBuyers = state.kosellOfflineBuyers.concat(rows);
      state.kosellOfflineBuyerCursor = data.next_cursor || data.nextCursor || null;
      box.innerHTML = state.kosellOfflineBuyers.map((buyer) => {
        const buyerRef = buyer.buyer_ref || buyer.ref || buyer.customer_ref || "";
        const count = buyer.issues_count ?? buyer.issue_count ?? buyer.accounts_count ?? buyer.total_issues ?? "—";
        const updated = buyer.last_issue_at || buyer.updated_at || buyer.last_activity_at || buyer.created_at || "";
        return `<div class="metric-row"><span><strong>${esc(buyerRef || buyer.name || "Клиент KOSell")}</strong><br><span class="muted">Выдач: ${esc(count)} ${updated ? `· ${esc(updated)}` : ""}</span></span>${buyerRef ? `<button class="btn btn-quiet" data-offline-buyer-library="${esc(buyerRef)}">История</button>` : ""}</div>`;
      }).join("") || `<div class="muted">Клиенты не найдены или KOSell не вернул записи.</div>`;
      if (state.kosellOfflineBuyerCursor) box.insertAdjacentHTML("beforeend", `<button class="btn btn-quiet" data-offline-buyers-next>Ещё клиенты</button>`);
      box.querySelectorAll("[data-offline-buyer-library]").forEach((button) => button.addEventListener("click", () =>
        loadKosellOfflineLibrary(button.dataset.offlineBuyerLibrary)));
      box.querySelector("[data-offline-buyers-next]")?.addEventListener("click", (event) => {
        event.currentTarget.disabled = true; loadKosellOfflineBuyers(state.kosellOfflineBuyerCursor, false);
      });
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  async function loadKosellOfflineLibrary(buyerRef = "") {
    const box = document.getElementById("kosell-offline-library"); if (!box) return;
    box.textContent = "Загружаем библиотеку…";
    try {
      const query = buyerRef ? `?buyer_ref=${encodeURIComponent(buyerRef)}` : "";
      const data = await api(`/api/plugins/kosell/offline/library${query}`);
      const rows = data.items || data.issues || data.accounts || data.results || [];
      box.innerHTML = `${buyerRef ? `<div class="muted">История клиента ${esc(buyerRef)}</div>` : ""}${rows.map((row) => {
        const productId = row.product_id ?? row.game_id ?? row.kosell_product_id;
        return `<div class="metric-row"><span><strong>${esc(row.game_name || row.product_name || row.name || `Issue ${row.issue_id || row.id || ""}`)}</strong><br><span class="muted">Issue ${esc(row.issue_id || row.id || "—")} · ${esc(row.status || row.validity || "")}</span></span>${buyerRef && productId ? `<button class="btn btn-quiet" data-offline-account="${esc(productId)}" data-offline-account-ref="${esc(buyerRef)}">Данные доступа</button>` : ""}</div>`;
      }).join("") || `<div class="muted">Библиотека пуста.</div>`}`;
      box.querySelectorAll("[data-offline-account]").forEach((button) => button.addEventListener("click", async () => {
        button.disabled = true;
        try {
          const result = await api(`/api/plugins/kosell/offline/account?product_id=${encodeURIComponent(button.dataset.offlineAccount)}&buyer_ref=${encodeURIComponent(button.dataset.offlineAccountRef)}`);
          const queue = [result]; let credentials = null;
          while (queue.length && !credentials) {
            const current = queue.shift(); if (!current || typeof current !== "object") continue;
            const login = current.login || current.username || current.email || current.account_login || current.steam_login;
            const password = current.password || current.pass || current.account_password || current.steam_password;
            if (login && password) credentials = { login, password };
            else Object.values(current).forEach((value) => { if (value && typeof value === "object") Array.isArray(value) ? queue.push(...value) : queue.push(value); });
          }
          if (!credentials) throw new Error("KOSell не вернул распознаваемые поля логина и пароля.");
          const panel = document.createElement("div"); panel.className = "success-panel";
          panel.innerHTML = `Логин: <strong>${esc(credentials.login)}</strong><br>Пароль: <strong>${esc(credentials.password)}</strong><br><button class="btn btn-quiet" data-clear-offline-account>Скрыть данные</button>`;
          box.appendChild(panel); panel.querySelector("[data-clear-offline-account]")?.addEventListener("click", () => panel.remove());
        } catch (error) { toast(error.message); }
        finally { button.disabled = false; }
      }));
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  async function loadKosellCatalog(forceRefresh = false) {
    const box = document.getElementById("kosell-catalog-box"); if (!box) return;
    box.innerHTML = `<div class="loader"></div><div class="muted">${forceRefresh ? "Обновляем каталог KOSell…" : "Загружаем каталог KOSell…"}</div>`;
    try {
      const currency = document.getElementById("kosell-currency")?.value || "RUB";
      state.kosellCatalog = await api(`/api/plugins/kosell/catalog?currency=${encodeURIComponent(currency)}${forceRefresh ? "&refresh=1" : ""}`);
      state.kosellCatalogPage = 1;
      renderKosellCatalog();
    } catch (error) {
      const message = String(error.message || "Не удалось загрузить каталог KOSell.");
      const status403 = Number(error && error.status) === 403 || /HTTP\s*403|permission_denied|доступ.*API-раздел/i.test(message);
      const status502 = Number(error && error.status) === 502 || /HTTP\s*502|upstream_error/i.test(message);
      const help = status403
        ? `<div class="kosell-access-help"><strong>Что это означает</strong><p>Подключение ключа к аккаунту прошло проверку, но сервер KOSell не разрешает читать каталог Rentals. По документации HTTP 403 означает ограничение прав или подписки.</p><p>Обратись в поддержку KOSell и попроси включить доступ к Rentals API для твоего API-ключа. Переиздавать ключ без подтверждения поддержки пока не нужно.</p><a href="https://www.kosell.store/developers" target="_blank" rel="noopener">Официальная документация KOSell</a></div>`
        : status502
          ? `<div class="kosell-access-help"><strong>Временная ошибка сервера KOSell</strong><p>Повторная попытка уже предусмотрена. Если ошибка сохраняется, каталог можно показать только из ранее сохранённого успешного снимка.</p></div>`
          : `<div class="kosell-access-help"><strong>Проверь подключение</strong><p>Открой баланс KOSell. Если баланс доступен, но каталог нет — это ограничение именно каталога Rentals.</p></div>`;
      box.innerHTML = `<div class="error-panel"><strong>${esc(message)}</strong>${help}</div>`;
    }
  }

  function renderKosellCatalog() {
    const box = document.getElementById("kosell-catalog-box"), data = state.kosellCatalog;
    if (!box || !data) return;
    const products = Array.isArray(data.products) ? data.products : [];
    const categoryOf = (row) => {
      const raw = row.category_name || row.category || row.platform || row.type || row.genre || row.group || "Без категории";
      return typeof raw === "object" ? String(raw.name || raw.title || raw.slug || "Без категории") : String(raw);
    };
    const categories = [...new Set(products.map(categoryOf))].sort((a, b) => a.localeCompare(b));
    const select = document.getElementById("kosell-category");
    if (select) {
      if (state.kosellCategory && !categories.includes(state.kosellCategory)) state.kosellCategory = "";
      select.innerHTML = `<option value="">Все категории (${number(products.length)})</option>${categories.map(category => `<option value="${esc(category)}">${esc(category)} (${number(products.filter(row => categoryOf(row) === category).length)})</option>`).join("")}`;
      select.value = state.kosellCategory || "";
    }
    const needle = (document.getElementById("kosell-search")?.value || "").trim().toLocaleLowerCase();
    const rows = products.filter(row => {
      const category = categoryOf(row);
      const searchable = [row.name, row.title, row.game_name, row.slug, row.id, row.product_id, category, row.description].join(" ").toLocaleLowerCase();
      return (!state.kosellCategory || category === state.kosellCategory) && (!needle || searchable.includes(needle));
    });
    const pageSize = 30, pageCount = Math.max(1, Math.ceil(rows.length / pageSize));
    state.kosellCatalogPage = Math.max(1, Math.min(state.kosellCatalogPage, pageCount));
    const pageRows = rows.slice((state.kosellCatalogPage - 1) * pageSize, state.kosellCatalogPage * pageSize);
    const sync = data.sync || {};
    const syncLine = sync.stale ? `<div class="error-panel">KOSell временно вернул ошибку ${esc(sync.last_error_code || "API error")}. Показан последний успешный каталог${sync.last_success_at ? ` от ${esc(sync.last_success_at)}` : ""}.</div>`
      : `<div class="muted">${sync.cached ? "Показан сохранённый каталог" : "Каталог синхронизирован"}${sync.last_success_at ? ` · ${esc(sync.last_success_at)}` : ""}</div>`;
    box.innerHTML = `${syncLine}<div class="metric-row"><span>Всего товаров</span><strong>${number(products.length)}</strong></div><div class="muted">Категорий: ${number(categories.length)} · найдено: ${number(rows.length)} · страница ${state.kosellCatalogPage} / ${pageCount}. Поля цены/наличия отображаются по данным KOSell.</div><div class="table-wrap"><table><thead><tr><th>Игра / товар</th><th>Категория</th><th>Цена</th><th>Наличие</th><th>Срок</th><th></th></tr></thead><tbody>${pageRows.map(product => {
      const id = product.id ?? product.product_id;
      const name = product.name || product.title || product.game_name || product.slug || `Товар ${id ?? "—"}`;
      const primaryPrice = product.price ?? (document.getElementById("kosell-currency")?.value === "USD" ? product.price_usd : product.price_rub) ?? product.price_rub ?? product.price_usd ?? "—";
      const currency = product.currency || (product.price_rub != null && primaryPrice === product.price_rub ? "RUB" : product.price_usd != null && primaryPrice === product.price_usd ? "USD" : "");
      const available = product.available_accounts ?? product.available ?? product.stock ?? product.accounts_available ?? "—";
      const minHours = product.min_hours ?? product.minHours ?? "—", maxHours = product.max_hours ?? product.maxHours ?? "—";
      return `<tr><td><strong>${esc(name)}</strong><br><span class="muted">ID ${esc(id ?? "—")}</span></td><td>${esc(categoryOf(product))}</td><td><strong>${esc(primaryPrice)} ${esc(currency)}</strong></td><td>${esc(available)}</td><td>${esc(minHours)}–${esc(maxHours)} ч</td><td>${id ? `<button class="btn btn-quiet" data-kosell-quote="${esc(id)}">Расчёт</button>` : "—"}</td></tr>`;
    }).join("") || `<tr><td colspan="6">По текущему фильтру товаров нет.</td></tr>`}</tbody></table></div><div class="toolbar">${state.kosellCatalogPage > 1 ? `<button class="btn btn-quiet" id="kosell-page-prev">Назад</button>` : ""}${state.kosellCatalogPage < pageCount ? `<button class="btn btn-quiet" id="kosell-page-next">Ещё товары</button>` : ""}</div>`;
    document.getElementById("kosell-page-prev")?.addEventListener("click", () => { state.kosellCatalogPage -= 1; renderKosellCatalog(); });
    document.getElementById("kosell-page-next")?.addEventListener("click", () => { state.kosellCatalogPage += 1; renderKosellCatalog(); });
    box.querySelectorAll("[data-kosell-quote]").forEach((button) => button.addEventListener("click", async () => {
      const productId = Number(button.dataset.kosellQuote); button.disabled = true;
      try {
        const hours = Number(document.getElementById("kosell-rent-hours")?.value || 24);
        if (!Number.isInteger(hours) || hours < 1 || hours > 720) throw new Error("Укажите аренду от 1 до 720 часов.");
        const quote = await api(`/api/plugins/kosell/quote?product_id=${productId}&hours=${hours}`);
        const currency = document.getElementById("kosell-currency")?.value || "RUB";
        const target = document.getElementById("kosell-rentals-box");
        target.innerHTML = `<div class="success-panel">Расчёт аренды ${hours}ч: <pre>${esc(JSON.stringify(quote, null, 2))}</pre></div><button id="kosell-rent-confirm" class="btn">Подтвердить аренду</button><div class="muted">Списание баланса KOSell произойдёт только после отдельного подтверждения.</div>`;
        document.getElementById("kosell-rent-confirm").addEventListener("click", async (event) => {
          const confirmButton = event.currentTarget;
          if (!confirm(`Оформить аренду на ${hours} часов в KOSell? Будет списан баланс поставщика.`)) return;
          confirmButton.disabled = true; const requestId = makeRequestId();
          try { const job = await api("/api/plugins/kosell/rent", { method: "POST", body: { product_id: productId, hours, currency, request_id: requestId } }); await pollJob(job.job_id, target, "Аренда KOSell"); }
          catch (error) { toast(error.message); confirmButton.disabled = false; }
        });
      } catch (error) { toast(error.message); } finally { button.disabled = false; }
    }));
  }

  async function loadKosellMappings() {
    const box = document.getElementById("kosell-mappings-box"); if (!box) return; box.textContent = "Загружаем привязки и историю автовыдачи…";
    try {
      const data = await api("/api/plugins/kosell/mappings");
      const mappings = data.mappings || [], fulfillments = data.fulfillments || [];
      box.innerHTML = `<div class="section-title">Привязки (${number(mappings.length)})</div>${mappings.map((row) => `<div class="metric-row"><span><strong>Playerok ${esc(row.playerok_item_id)}</strong><br><span class="muted">KOSell ${number(row.kosell_product_id)} · ${number(row.duration_hours)}ч · ${esc(row.currency)}</span></span><button class="btn btn-quiet" data-kosell-mapping-remove="${esc(row.playerok_item_id)}">Удалить</button></div>`).join("") || `<div class="empty-state">Привязок нет. Автовыдача пока выключена.</div>`}<div class="section-title" style="margin-top:12px">Последние автоматические выдачи</div>${fulfillments.map((row) => `<div class="metric-row"><span><strong>Сделка ${esc(row.playerok_deal_id)}</strong><br><span class="muted">Товар ${esc(row.playerok_item_id)} · аренда ${esc(row.rental_uid || "не назначена")}</span></span><span class="tag ${row.status === "sent" ? "good" : row.status === "waiting" || row.status === "unknown" ? "warn" : "bad"}">${esc(row.status)}</span>${row.status === "waiting" ? `<button class="btn btn-quiet" data-kosell-fulfillment-retry="${esc(row.playerok_deal_id)}">Проверить готовность</button>` : ""}</div>`).join("") || `<div class="muted">Автоматических выдач ещё не было.</div>`}`;
      box.querySelectorAll("[data-kosell-mapping-remove]").forEach((button) => button.addEventListener("click", async () => { if (!confirm("Удалить привязку? Новые сделки больше не будут автоматически арендовать аккаунт.")) return; button.disabled = true; try { await api(`/api/plugins/kosell/mappings/${encodeURIComponent(button.dataset.kosellMappingRemove)}`, { method: "DELETE" }); await loadKosellMappings(); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
      box.querySelectorAll("[data-kosell-op-retry]").forEach((button) => button.addEventListener("click", async () => { if (!confirm("Сверить аренду с KOSell по прежнему UUID? Используется прежний idempotency key.")) return; button.disabled = true; try { const key = button.dataset.kosellOpRetry; const job = await api(`/api/plugins/operations/${encodeURIComponent(key)}/retry`, { method: "POST", body: { confirm: true } }); await pollJob(job.job_id, box, "Сверка аренды KOSell"); await loadKosellMappings(); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
      box.querySelectorAll("[data-kosell-fulfillment-retry]").forEach((button) => button.addEventListener("click", async () => { if (!confirm("Проверить готовность аренды и продолжить выдачу? Повторное списание не запускается.")) return; button.disabled = true; try { const dealId = button.dataset.kosellFulfillmentRetry; const job = await api(`/api/plugins/kosell/fulfillments/${encodeURIComponent(dealId)}/retry`, { method: "POST", body: { confirm: true } }); await pollJob(job.job_id, box, "Проверка автовыдачи KOSell"); await loadKosellMappings(); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  async function loadKosellRentals() {
    const box = document.getElementById("kosell-rentals-box"); if (!box) return; box.textContent = "Загружаем аренды…";
    try {
      const data = await api("/api/plugins/kosell/active"); const rentals = data.rentals || data.items || data.active || [];
      box.innerHTML = `<div class="section-title">Активные аренды</div>${rentals.map((rental) => { const uid = rental.rental_uid || rental.uid || rental.id; return `<div class="panel section-spaced"><div class="metric-row"><strong>${esc(rental.rental_number || uid)}</strong><span class="tag">${esc(rental.status || "active")}</span></div><div class="muted">${esc(rental.game_name || rental.product_name || "Аренда")} · до ${esc(rental.expires_at || rental.ends_at || "—")}</div><div class="action-row"><button class="btn btn-quiet" data-kosell-credentials="${esc(uid)}">Данные доступа</button><button class="btn btn-quiet" data-kosell-guard="${esc(uid)}">Steam Guard</button><button class="btn btn-quiet" data-kosell-rockstar="${esc(uid)}">Rockstar code</button><button class="btn btn-quiet" data-kosell-rotate="${esc(uid)}">Сменить пароль</button><button class="btn btn-quiet" data-kosell-rotate-status="${esc(uid)}">Статус пароля</button><button class="btn btn-quiet" data-kosell-full-logout="${esc(uid)}">Сброс сессий</button><button class="btn btn-quiet" data-kosell-full-logout-status="${esc(uid)}">Статус сброса</button><button class="btn btn-quiet" data-kosell-extend="${esc(uid)}">Продлить 1ч</button><button class="btn btn-danger" data-kosell-terminate="${esc(uid)}">Завершить</button></div></div>`; }).join("") || `<div class="empty-state">Активных аренд не найдено.</div>`}`;
      box.querySelectorAll("[data-kosell-credentials]").forEach((button) => button.addEventListener("click", async () => { button.disabled = true; try { const result = await api(`/api/plugins/kosell/${encodeURIComponent(button.dataset.kosellCredentials)}/credentials`); box.insertAdjacentHTML("beforeend", `<section class="panel"><div class="section-title">Данные доступа (не сохраняются)</div><pre>${esc(JSON.stringify(result, null, 2))}</pre><button class="btn btn-quiet" id="clear-kosell-credentials">Скрыть данные</button></section>`); document.getElementById("clear-kosell-credentials")?.addEventListener("click", (e) => e.currentTarget.parentElement.remove()); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
      box.querySelectorAll("[data-kosell-guard]").forEach((button) => button.addEventListener("click", async () => { button.disabled = true; try { const requestId = makeRequestId(); const result = await api(`/api/plugins/kosell/${encodeURIComponent(button.dataset.kosellGuard)}/guard`, { method: "POST", body: { request_id: requestId } }); box.insertAdjacentHTML("beforeend", `<div class="success-panel">Steam Guard: <pre>${esc(JSON.stringify(result, null, 2))}</pre></div>`); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
      box.querySelectorAll("[data-kosell-rockstar]").forEach((button) => button.addEventListener("click", async () => { button.disabled = true; try { const requestId = makeRequestId(); const result = await api(`/api/plugins/kosell/${encodeURIComponent(button.dataset.kosellRockstar)}/rockstar-code`, { method: "POST", body: { request_id: requestId } }); box.insertAdjacentHTML("beforeend", `<div class="success-panel">Rockstar: <pre>${esc(JSON.stringify(result, null, 2))}</pre><button class="btn btn-quiet" data-clear-sensitive>Скрыть код</button></div>`); box.querySelector("[data-clear-sensitive]")?.addEventListener("click", (e) => e.currentTarget.parentElement.remove()); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
      box.querySelectorAll("[data-kosell-rotate]").forEach((button) => button.addEventListener("click", async () => { if (!confirm("Запустить смену пароля аренды? Операция выполняется один раз, потом нужно смотреть статус.")) return; button.disabled = true; try { const requestId = makeRequestId(); const job = await api(`/api/plugins/kosell/${encodeURIComponent(button.dataset.kosellRotate)}/rotate-password`, { method: "POST", body: { request_id: requestId } }); await pollJob(job.job_id, box, "Смена пароля KOSell"); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
      box.querySelectorAll("[data-kosell-rotate-status]").forEach((button) => button.addEventListener("click", async () => { button.disabled = true; try { const result = await api(`/api/plugins/kosell/${encodeURIComponent(button.dataset.kosellRotateStatus)}/rotate-password/status`); box.insertAdjacentHTML("beforeend", `<div class="success-panel">Статус смены пароля: <pre>${esc(JSON.stringify(result, null, 2))}</pre></div>`); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
      box.querySelectorAll("[data-kosell-full-logout]").forEach((button) => button.addEventListener("click", async () => { if (!confirm("Сбросить все сессии аккаунта? Аренда останется активной, но текущие входы завершатся.")) return; button.disabled = true; try { const requestId = makeRequestId(); const job = await api(`/api/plugins/kosell/${encodeURIComponent(button.dataset.kosellFullLogout)}/full-logout`, { method: "POST", body: { request_id: requestId, confirm: true } }); await pollJob(job.job_id, box, "Сброс сессий KOSell"); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
      box.querySelectorAll("[data-kosell-full-logout-status]").forEach((button) => button.addEventListener("click", async () => { button.disabled = true; try { const result = await api(`/api/plugins/kosell/${encodeURIComponent(button.dataset.kosellFullLogoutStatus)}/full-logout/status`); box.insertAdjacentHTML("beforeend", `<div class="success-panel">Статус сброса сессий: <pre>${esc(JSON.stringify(result, null, 2))}</pre></div>`); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
      box.querySelectorAll("[data-kosell-extend]").forEach((button) => button.addEventListener("click", async () => { button.disabled = true; const uid = button.dataset.kosellExtend; try { const quote = await api(`/api/plugins/kosell/${encodeURIComponent(uid)}/extend-quote?hours=1`); if (!confirm(`Продлить аренду на 1 час? ${JSON.stringify(quote)}`)) return; const requestId = makeRequestId(); const job = await api(`/api/plugins/kosell/${encodeURIComponent(uid)}/extend`, { method: "POST", body: { hours: 1, currency: document.getElementById("kosell-currency")?.value || "RUB", request_id: requestId } }); await pollJob(job.job_id, box, "Продление KOSell"); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
      box.querySelectorAll("[data-kosell-terminate]").forEach((button) => button.addEventListener("click", async () => { button.disabled = true; const uid = button.dataset.kosellTerminate; try { if (!confirm("Завершить аренду? Поставщик не возвращает деньги за завершение.")) return; const requestId = makeRequestId(); const job = await api(`/api/plugins/kosell/${encodeURIComponent(uid)}/terminate`, { method: "POST", body: { request_id: requestId, confirm: true } }); await pollJob(job.job_id, box, "Завершение аренды KOSell"); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  function renderAccount() {
    const data = state.bootstrap.dashboard;
    const user = state.bootstrap.user;
    view.innerHTML = `
      ${pageHeader("ПРОФИЛЬ И НАСТРОЙКИ", "Аккаунт и доступ", "Профиль, тариф, подключение Playerok и набор доступных функций.")}
      <section class="panel">
        <div class="eyebrow">TELEGRAM PROFILE</div><div class="hero-greeting">${esc([user.first_name, user.last_name].filter(Boolean).join(" ") || "Пользователь")}</div><div class="muted">${user.username ? `@${esc(user.username)}` : "Telegram-профиль подтверждён"}</div>
        <div class="metric-row" style="margin-top:12px"><div class="metric-name">Тариф</div><div class="metric-value">${esc(data.plan || "Нет подписки")}</div></div>
        <div class="metric-row"><div class="metric-name">Подписка до</div><div class="metric-value">${date(data.subscription_expires_at)}</div></div>
        <div class="metric-row"><div class="metric-name">Часовой пояс</div><div class="metric-value">${esc(data.stats_timezone)}</div></div>
        <div class="metric-row"><div class="metric-name">Отчёты</div><div class="metric-value">${data.stats_visible ? "Включены" : "Отключены"}</div></div>
      </section>
      <div class="section-head"><div class="section-title">Подключения Playerok</div><div class="section-note">${(data.connections || []).length} шт.</div></div>
      <section class="panel">${connectionRows(data.connections, true)}</section>
      <p class="muted" style="margin:8px 3px">Смена активного аккаунта переключает каталог, сделки, шаблоны выдачи и автоматизации. Подключить или переподключить аккаунт можно в Telegram-боте.</p>
      <div class="section-head"><div class="section-title">Состояние аккаунта Playerok</div><button id="seller-account-refresh" class="btn btn-quiet">Обновить</button></div>
      <section class="panel"><div id="seller-account-state"><div class="loader"></div><div class="muted">Загружаем профиль и состояние кошелька…</div></div></section>
      <div class="section-head"><div class="section-title">Доступные функции</div></div>
      <section class="panel">${(data.features || []).map((feature) => `<span class="tag" style="margin:3px">${esc(featureName(feature))}</span>`).join("") || `<div class="muted">Пока нет активных функций.</div>`}</section>
      <div class="muted" style="margin:12px 3px">Подключить, отключить или переподключить аккаунт и изменить тариф можно через Telegram-бота. Секреты подключения не доступны в Mini App.</div>
      <div class="section-head"><div class="section-title">👥 Команда магазина</div><div class="section-note">Сотрудники и права</div></div>
      <section class="panel"><div id="team-settings"><div class="loader"></div><div class="muted">Загружаем команду…</div></div></section>
      <div class="section-head"><div class="section-title">🔔 Центр уведомлений</div><div class="section-note">Продажи · сообщения · инциденты · дайджест</div></div>
      <section class="panel"><div id="notification-settings"><div class="loader"></div><div class="muted">Загружаем настройки уведомлений…</div></div></section>
      <div class="section-head"><div class="section-title">🩺 Диагностика</div><div class="section-note">Без торговых изменений</div></div>
      <section class="panel"><div id="account-diagnostics"><div class="loader"></div><div class="muted">Проверяем локальное состояние…</div></div></section>`;
    bindConnectionSwitch();
    loadSellerAccount();
    document.getElementById("seller-account-refresh")?.addEventListener("click", loadSellerAccount);
    loadNotificationSettings();
    loadAccountDiagnostics();
    loadTeam();
  }

  async function loadTeam() {
    const box = document.getElementById("team-settings");
    if (!box) return;
    try {
      const data = await api("/api/team");
      const members = data.members || [];
      box.innerHTML = `<p class="muted">Добавляйте сотрудников по Telegram ID. Оператор может выполнять доступные магазину действия. Аналитик видит товары, продажи и состояние операций, но не может ничего менять.</p>
        <div class="automation-form-grid"><input id="team-telegram-id" class="field" type="number" min="1" step="1" placeholder="Telegram ID сотрудника"><select id="team-role" class="field select-field"><option value="operator">Оператор</option><option value="analyst">Аналитик · только чтение</option></select></div>
        <button id="team-add" class="btn" style="margin-top:9px">Добавить сотрудника</button>
        <div class="section-note" style="margin-top:14px">Сотрудники</div>${members.length ? members.map((item) => `<div class="metric-row"><div><div class="metric-name">${esc(item.member_telegram_id)}</div><div class="muted">${item.role === "analyst" ? "Аналитик · только просмотр" : "Оператор · действия магазина"}</div></div><button class="btn btn-danger" data-team-remove="${number(item.id)}">Удалить</button></div>`).join("") : `<div class="empty-state">Сотрудников пока нет.</div>`}`;
      document.getElementById("team-add").addEventListener("click", async (event) => {
        const button = event.currentTarget; const raw = document.getElementById("team-telegram-id").value.trim();
        const memberId = Number(raw); const role = document.getElementById("team-role").value;
        if (!/^\d{1,20}$/.test(raw) || !Number.isSafeInteger(memberId) || memberId <= 0) { toast("Введите корректный Telegram ID."); return; }
        button.disabled = true;
        try { const result = await api("/api/team", { method: "POST", body: { telegram_id: memberId, role } }); toast(result.message || "Сотрудник добавлен."); await loadTeam(); }
        catch (error) { toast(error.message); button.disabled = false; }
      });
      box.querySelectorAll("[data-team-remove]").forEach((button) => button.addEventListener("click", async () => {
        if (!window.confirm("Удалить сотрудника из команды?")) return;
        button.disabled = true;
        try { await api(`/api/team/${button.dataset.teamRemove}`, { method: "DELETE", body: {} }); toast("Доступ сотрудника отозван."); await loadTeam(); }
        catch (error) { toast(error.message); button.disabled = false; }
      }));
    } catch (error) {
      box.innerHTML = `<div class="muted">${esc(error.message)} ${error.message?.includes("владельцем") ? "Командой может управлять только владелец магазина." : ""}</div>`;
    }
  }

  async function loadSellerAccount() {
    const box = document.getElementById("seller-account-state"); if (!box) return;
    box.innerHTML = `<div class="muted">Запрашиваем состояние Playerok…</div>`;
    try {
      const data = await api("/api/seller/account"); const account = data.account || {}; const balance = data.balance || account.balance || {};
      const flags = [
        ["Блокировка", account.is_blocked === true ? "Обнаружена" : account.is_blocked === false ? "Нет" : "Неизвестно", account.is_blocked === true ? "bad" : "good"],
        ["Замороженный баланс", account.has_frozen_balance === true ? "Есть" : account.has_frozen_balance === false ? "Нет" : "Неизвестно", account.has_frozen_balance === true ? "warn" : "good"],
        ["Может продавать", account.can_publish_items === true ? "Да" : account.can_publish_items === false ? "Нет" : "Неизвестно", account.can_publish_items === false ? "bad" : "good"],
        ["Телефон подтверждён", account.has_confirmed_phone_number === true ? "Да" : account.has_confirmed_phone_number === false ? "Нет" : "Неизвестно", ""],
      ];
      box.innerHTML = `<div class="hero-greeting">${esc(account.username || "Playerok аккаунт")}</div><div class="muted">${esc(account.role || "роль не указана")} · ${account.is_online ? "Онлайн" : "Статус онлайн неизвестен"}</div><div class="kpi-grid">${metric("Рейтинг", account.rating == null ? "—" : `${account.rating} / 5`)}${metric("Отзывы", number(account.reviews_count))}${metric("Доступно", money(balance.available))}${metric("Всего", money(balance.value))}</div>${flags.map(([label, value, kind]) => `<div class="metric-row"><span class="metric-name">${esc(label)}</span><span class="tag ${kind}">${esc(value)}</span></div>`).join("")}${account.is_blocked_for ? `<div class="error-panel">Причина ограничения: ${esc(account.is_blocked_for)}</div>` : ""}${!data.balance_available ? `<div class="muted">Отдельный баланс временно недоступен; показаны только данные профиля.</div>` : ""}${account.demo ? `<div class="muted">Демо-аккаунт</div>` : ""}`;
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  async function loadNotificationSettings() {
    const box = document.getElementById("notification-settings");
    if (!box) return;
    try {
      const data = await api("/api/notifications");
      const labels = { sales: "Новые продажи", refunds: "Возвраты и неуспешные сделки", messages: "Новые сообщения", competitors: "Изменения цен конкурентов" };
      const modeNames = { sound: "Со звуком", silent: "Без звука", off: "Выключено" };
      const modeRows = Object.entries(data.modes || {}).map(([key, mode]) => `
        <label class="metric-row"><span class="metric-name">${esc(labels[key] || key)}</span>
          <select class="field select-field" style="max-width:150px" data-notification-mode="${esc(key)}">
            ${Object.entries(modeNames).map(([value, title]) => `<option value="${value}" ${mode === value ? "selected" : ""}>${title}</option>`).join("")}
          </select></label>`).join("");
      const radar = data.radar_available ? `<label class="metric-row"><span class="metric-name">Seller Radar: критические инциденты</span><input id="notify-radar" type="checkbox" ${data.radar_enabled ? "checked" : ""}></label>` : "";
      const deadlines = data.deadlines_available ? `<label class="metric-row"><span class="metric-name">Напоминания о сроке выполнения заказа 24 часа</span><input id="notify-deadlines" type="checkbox" ${data.deadlines_enabled ? "checked" : ""}></label>` : "";
      const digest = data.digest_available ? `
        <label class="metric-row"><span class="metric-name">Ежедневный дайджест</span><input id="digest-enabled" type="checkbox" ${data.digest_enabled ? "checked" : ""}></label>
        <div class="toolbar"><label class="metric-name" for="digest-time">Время отправки</label><input id="digest-time" class="field" type="time" value="${String(data.digest_hour).padStart(2, "0")}:${String(data.digest_minute).padStart(2, "0")}"></div>` : "";
      const timezones = ["Asia/Bishkek", "Europe/Moscow", "Asia/Almaty", "Asia/Tashkent", "Europe/Kyiv", "Europe/Minsk"];
      box.innerHTML = `${modeRows || `<div class="muted">Нет доступных категорий уведомлений на текущем тарифе.</div>`}${radar}${deadlines}${digest}
        <div class="toolbar" style="margin-top:12px"><label class="metric-name" for="notification-timezone">Часовой пояс</label><select id="notification-timezone" class="field select-field">${timezones.map((zone) => `<option value="${zone}" ${data.timezone === zone ? "selected" : ""}>${zone}</option>`).join("")}</select></div>
        <div class="button-row" style="display:flex;gap:8px;margin-top:13px"><button id="save-notifications" class="btn">Сохранить настройки</button><button id="test-notification" class="btn btn-quiet">Тест</button></div>
        <p class="muted" style="margin-top:9px">Настройки применяются ко всем подключённым аккаунтам этого Telegram-пользователя. Дайджест формируется из доступных функций.</p>`;
      document.getElementById("save-notifications").addEventListener("click", async (event) => {
        const button = event.currentTarget; button.disabled = true;
        const payload = {};
        box.querySelectorAll("[data-notification-mode]").forEach((select) => { payload[select.dataset.notificationMode] = select.value; });
        const radarInput = document.getElementById("notify-radar");
        if (radarInput) payload.radar = radarInput.checked;
        const deadlinesInput = document.getElementById("notify-deadlines");
        if (deadlinesInput) payload.deadlines = deadlinesInput.checked;
        const digestInput = document.getElementById("digest-enabled");
        if (digestInput) {
          payload.digest_enabled = digestInput.checked;
          const timeValue = document.getElementById("digest-time").value || "09:00";
          const parts = timeValue.split(":").map(Number);
          payload.digest_hour = parts[0]; payload.digest_minute = parts[1];
        }
        payload.timezone = document.getElementById("notification-timezone").value;
        try { await api("/api/notifications", { method: "POST", body: payload }); toast("Настройки уведомлений сохранены."); await loadNotificationSettings(); }
        catch (error) { toast(error.message); button.disabled = false; }
      });
      document.getElementById("test-notification").addEventListener("click", async (event) => {
        const button = event.currentTarget; button.disabled = true;
        try { const result = await api("/api/notifications/test", { method: "POST", body: {} }); toast(result.message || "Тест отправлен."); }
        catch (error) { toast(error.message); }
        finally { button.disabled = false; }
      });
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  async function loadAccountDiagnostics() {
    const box = document.getElementById("account-diagnostics");
    if (!box) return;
    try {
      const data = await api("/api/diagnostics");
      const rows = (data.checks || []).map((item) => `<div class="metric-row"><div><div class="metric-name">${esc(item.title)}</div><div class="muted">${esc(item.message)}</div></div><span class="status-chip ${item.status === "ok" ? "success" : "danger"}">${item.status === "ok" ? "OK" : "ВНИМАНИЕ"}</span></div>`).join("");
      box.innerHTML = `${rows}<div class="button-row" style="display:flex;gap:8px;margin-top:12px"><button id="check-playerok" class="btn">Проверить Playerok</button><button id="refresh-diagnostics" class="btn btn-quiet">Обновить</button></div><div id="playerok-check-result" class="muted" style="margin-top:9px">${esc(data.note || "")}</div>`;
      document.getElementById("refresh-diagnostics").addEventListener("click", loadAccountDiagnostics);
      document.getElementById("check-playerok").addEventListener("click", async (event) => {
        const button = event.currentTarget; button.disabled = true;
        const resultBox = document.getElementById("playerok-check-result");
        if (resultBox) resultBox.textContent = "Отправляем read-only проверочный запрос…";
        try {
          const result = await api("/api/diagnostics/connection", { method: "POST", body: {} });
          if (resultBox) resultBox.textContent = `${result.message} ${result.latency_ms != null ? `Время ответа: ${result.latency_ms} мс.` : ""}`;
          toast(result.ok ? "Подключение Playerok работает." : "Проверка подключения не пройдена.");
        } catch (error) { if (resultBox) resultBox.textContent = error.message; }
        finally { button.disabled = false; }
      });
    } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  }

  function showError(container, message) {
    if (container) {
      container.setAttribute("aria-busy", "false");
      container.innerHTML = `<div class="error-panel" role="alert">${esc(message)}<div style="margin-top:9px"><button class="btn btn-quiet" id="retry" type="button">Повторить</button></div></div>`;
    }
    const retry = document.getElementById("retry");
    if (retry) retry.addEventListener("click", () => {
      if (state.active === "items") loadItems();
      else if (state.active === "operations") renderOperations();
      else if (state.active === "analytics") loadAnalytics();
      else if (state.active === "delivery") loadDelivery();
      else if (state.active === "competitors") loadCompetitors();
      else if (state.active === "plugins") renderPlugins();
      else if (state.active === "crm") renderCrm();
      else if (state.active === "tools") renderTools();
      else if (state.active === "analytics") renderAnalytics();
      else bootstrap();
    });
  }

  function bindQuickNav() {
    document.querySelectorAll("[data-go]").forEach((button) => button.addEventListener("click", () => navigate(button.dataset.go)));
  }

  function navigate(name) {
    if (!state.bootstrap) return;
    const allowedViews = new Set(["home", "items", "operations", "delivery", "analytics", "tools", "wallet", "crm", "competitors", "plugins", "account"]);
    const target = allowedViews.has(name) ? name : "home";
    setActiveNav(target);
    view.setAttribute("aria-busy", "false");
    if (target === "home") renderHome();
    else if (target === "items") renderItems();
    else if (target === "operations") renderOperations();
    else if (target === "delivery") renderDelivery();
    else if (target === "analytics") renderAnalytics();
    else if (target === "tools") renderTools();
    else if (target === "wallet") renderWallet();
    else if (target === "crm") renderCrm();
    else if (target === "competitors") renderCompetitors();
    else if (target === "plugins") renderPlugins();
    else renderAccount();
    if (window.matchMedia && window.matchMedia("(max-width: 760px)").matches) {
      window.scrollTo({ top: 0, behavior: "auto" });
    }
  }

  async function bootstrap() {
    if (!initData) {
      view.innerHTML = `${pageHeader("АВТОРИЗАЦИЯ", "Откройте панель в Telegram", "Рабочее пространство доступно только через Mini App вашего бота.")}<div class="error-panel">Не вводите Telegram ID вручную. Откройте чат Playerok Assistant и нажмите кнопку «Открыть панель».</div>`;
      view.setAttribute("aria-busy", "false");
      return;
    }
    try {
      state.bootstrap = await api("/api/bootstrap");
      updateWorkspaceChrome();
      navigate(state.active);
    } catch (error) { showError(view, error.message); }
  }

  document.querySelectorAll("[data-view]").forEach((button) => button.addEventListener("click", () => navigate(button.dataset.view)));
  const moreToggle = document.querySelector("[data-more-toggle]");
  if (moreToggle) moreToggle.addEventListener("click", () => toggleMoreMenu());
  document.querySelector("[data-more-close]")?.addEventListener("click", closeMoreMenu);
  document.getElementById("more-backdrop")?.addEventListener("click", closeMoreMenu);
  document.querySelector("[data-home-link]")?.addEventListener("click", (event) => { event.preventDefault(); navigate("home"); });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && state.moreOpen) closeMoreMenu();
  });
  bootstrap();
})();
