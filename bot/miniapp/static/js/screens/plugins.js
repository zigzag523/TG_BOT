/** Экран «Плагины» и офлайн-мастерская Kosell.
 *
 * Вынесено из монолитного app.js (P1-05); поведение не менялось.
 */
import { api, beginRead, esc, makeRequestId, number, pageHeader, pollJob, providerComparePrefs, state, toast, view } from "../core.js?v=266";
import { loadFoxReloadCatalog, loadFoxReloadCategories, loadG2BulkCatalog, loadReSellCodesCategories, loadReSellCodesOffers, loadSupplierComparison, loadYuPayCatalog, renderFoxReloadCatalog, renderG2BulkCatalog, renderSupplierComparison, renderYuPayCatalog, saveProviderComparePrefs } from "./providers.js?v=318";

import { mountSteamGifts } from "./steam_gifts.js?v=266";
import { mountProcurementTest } from "./procurement_test.js?v=266";
import { bindPriceRefresh } from "./refresh_prices.js?v=270";
import { initRoster } from "./partner_controls.js?v=304";
import { cataloguePartnerConnected, mountProductCatalogue } from "./product_catalogue.js?v=323";
import { yuPayCheckMarkup, mountYuPayCheck } from "./yupay_check.js?v=270";
import { partnerFees } from "./supplier_cost.js?v=266";
import { partnerFeeFields } from "./supplier_fee_fields.js?v=276";
import { closeProcurementOrders, mountProcurementOrders, procurementOrdersMarkup } from "../procurement-orders.js?v=320";

function kosellMaxPrice(value) {
  const cap = String(value || "").trim().replace(",", ".");
  if (!/^[0-9]{1,12}(?:\.[0-9]{1,4})?$/.test(cap) || !(Number(cap) > 0)) {
    toast("Введите максимальную сумму списания (до 4 десятичных знаков).");
    return null;
  }
  return cap;
}

export function selectSupplierTab(compare) {
  const selected = compare === true ? "compare" : compare === false ? "connections" : compare;
  if (selected !== "compare") document.getElementById("steam-gifts")?.dispatchEvent(new Event("steam-gifts-reset"));
  if (selected !== "orders") closeProcurementOrders();
  if (selected !== "connections") document.getElementById("yupay-check")?.dispatchEvent(new Event("yupay-check-reset"));
  for (const [key, id] of Object.entries({
    compare: "provider-comparison-panel", orders: "supplier-orders", connections: "supplier-management"
  })) {
    const panel = document.getElementById(id);
    if (panel) panel.hidden = key !== selected;
    const button = document.getElementById("supplier-tab-" + key);
    button?.setAttribute("aria-pressed", String(key === selected));
    button?.classList.toggle("btn-quiet", key !== selected);
  }
}

export async function renderPlugins() {
  const inManagement = document.getElementById("supplier-management")?.hidden === false;
  state.providerComparisonData = null;
  state.providerComparisonRequest++;
  view.innerHTML = `${pageHeader("Каталог и подключения", "Поставщики и плагины", "")}
  <section class="panel supplier-nav">
    <div class="muted procurement-status">Автоматическая оплата закупок отключена.</div>
    <div class="supplier-nav-tabs" role="group" aria-label="Раздел поставщиков">
      <button id="supplier-tab-compare" class="btn" aria-pressed="true">Закупки</button>
      <button id="supplier-tab-orders" class="btn btn-quiet" aria-pressed="false">Заказы</button>
      <button id="supplier-tab-connections" class="btn btn-quiet" aria-pressed="false">Подключения</button>
    </div>
    <div id="supplier-orders" hidden><h3>Заказы поставщикам</h3>
      ${procurementOrdersMarkup()}
      <details id="manual-test-orders" class="comparison-diagnostics" hidden></details>
      <details id="auto-test-orders" class="comparison-diagnostics" hidden></details>
      <button id="supplier-show-tools" class="btn btn-quiet">Открыть KOSell Rentals и Offline</button>
    </div>
    <div id="provider-comparison-panel">
    <details id="procurement-test" class="comparison-diagnostics" hidden></details>
    <div id="product-first-catalogue" class="section-spaced"></div>
    <details class="comparison-diagnostics"><summary>Сравнение по играм и платформам</summary>
    <div class="procurement-game"><label class="field-label"><span class="sr-only">Игра или платформа</span><select id="provider-compare-game" class="field select-field"><option>PUBG Mobile</option><option>Mobile Legends</option><option>Free Fire</option><option>Roblox</option><option>Genshin Impact</option><option>Steam</option><option>PSN</option><option>Xbox</option><option>Nintendo eShop</option><option>Apple iTunes</option><option>Google Play</option></select></label><button id="provider-refresh-prices" class="btn btn-quiet">Обновить цены</button></div>
    <div class="comparison-filterbar procurement-search"><label class="field-label"><span class="sr-only">Поиск в каталоге</span><input type="search" id="provider-comparison-filter" enterkeyhint="search" class="field" maxlength="100" placeholder="Поиск по каталогу"></label><button id="provider-comparison-filter-apply" class="btn btn-quiet">Найти</button></div><div class="comparison-filterbar comparison-quick-filters"><label class="field-label">Номинал<select id="provider-comparison-quantity" class="field"><option value="all">Все номиналы</option></select></label><label class="field-label">Регион<select id="provider-comparison-region" class="field"><option value="all">Все регионы</option><option value="GLOBAL">Глобальный</option><option value="EUROPE">Европа</option><option value="TURKEY">Турция</option><option value="USA">США</option><option value="RUSSIA">Россия</option><option value="CIS">СНГ</option><option value="ASIA">Азия</option><option value="MENA">Ближний Восток</option><option value="unknown">Не указан</option></select></label></div><div class="comparison-options"><details class="comparison-diagnostics" id="provider-advanced-filters"><summary>Дополнительные фильтры</summary><div class="comparison-filterbar"><label class="field-label">Поставщик<select id="provider-comparison-provider" class="field"><option value="all">Все поставщики</option></select></label><label class="field-label">Наличие<select id="provider-comparison-stock" class="field"><option value="all">Любое наличие</option><option value="available">В наличии</option><option value="on_demand">По запросу</option><option value="out">Нет в наличии</option><option value="unknown">Неизвестно</option></select></label><label class="field-label">Тип результата<select id="provider-comparison-status" class="field"><option value="all">Все совпадения</option><option value="confirmed">Только подтверждённые</option><option value="preview">Только предварительные</option></select></label><label class="field-label">Тип товара<select id="provider-comparison-type" class="field"><option value="all">Все типы</option><option value="currency">Игровая валюта</option><option value="gift_card">Подарочные карты</option><option value="pass">Пропуски и подписки</option></select></label><label class="field-label">Способ выдачи<select id="provider-comparison-delivery" class="field"><option value="all">Все способы</option><option value="direct_topup">Прямое пополнение</option><option value="login_topup">По логину</option><option value="redeem_code">Код активации</option><option value="gift_card_code">Подарочная карта</option><option value="esim">eSIM-код</option><option value="banking_card">Банковская карта</option><option value="banking_card_topup">Пополнение банковской карты</option><option value="unknown">Не указан</option></select></label><label class="field-label">Разделять результаты<select id="provider-comparison-group" class="field"><option value="none">Без группировки</option><option value="type_region_delivery">Тип + регион + выдача</option><option value="region_delivery">Регион + выдача</option><option value="region">Регион</option><option value="delivery">Способ выдачи</option><option value="variant">Режим Auto/Fast</option></select></label></div><button id="provider-comparison-reset" class="btn btn-quiet">Сбросить фильтры</button></details>
    <div id="supplier-item-panel" class="operation-result"></div></div>
    <div id="provider-comparison-result" class="operation-result"><div class="muted">Загружаем сохранённые цены…</div></div>
    <details id="steam-gifts" class="comparison-diagnostics steam-catalog"></details>
    <div id="provider-refresh-report" role="status" aria-live="polite"></div>
    <div class="supplier-nav-actions"><button id="provider-compare-run" class="btn btn-quiet">Из сохранённых цен</button><button id="provider-open-connections" class="btn btn-quiet">Подключения</button></div>
    <div id="supplier-rate-controls"></div>
    <details class="comparison-diagnostics" id="provider-extra-costs"><summary>Комиссии и расходы поставщиков</summary><div class="muted">Укажите только расходы сверх цены API и курса. Процент начисляется на цену после пересчёта, фиксированная сумма добавляется один раз за товар.</div><div class="workflow-grid provider-fee-grid"><div class="workflow-step"><strong>ReSellCodes · USD</strong><label class="field-label">Доп. расходы, %<input id="provider-resellcodes-fee" class="field" type="number" min="0" max="1000" step="0.01" value="${esc(providerComparePrefs.fees.resell)}"></label><label class="field-label">Фикс. расходы, ₽<input id="provider-resellcodes-fixed" class="field" type="number" min="0" max="100000" step="0.01" value="${esc(providerComparePrefs.fixed.resell)}"></label></div><div class="workflow-step"><strong>FoxReload · RUB</strong><label class="field-label">Доп. расходы, %<input id="provider-foxreload-fee" class="field" type="number" min="0" max="1000" step="0.01" value="${esc(providerComparePrefs.fees.fox)}"></label><label class="field-label">Фикс. расходы, ₽<input id="provider-foxreload-fixed" class="field" type="number" min="0" max="100000" step="0.01" value="${esc(providerComparePrefs.fixed.fox)}"></label></div><div class="workflow-step"><strong>YuPay · USD</strong><label class="field-label">Доп. расходы, %<input id="provider-yupay-fee" class="field" type="number" min="0" max="1000" step="0.01" value="${esc(providerComparePrefs.fees.yupay)}"></label><label class="field-label">Фикс. расходы, ₽<input id="provider-yupay-fixed" class="field" type="number" min="0" max="100000" step="0.01" value="${esc(providerComparePrefs.fixed.yupay)}"></label></div><div class="workflow-step"><strong>G2Bulk · публичная цена</strong><label class="field-label">Валюта неуточнённых цен G2Bulk<select id="provider-g2bulk-currency" class="field"><option value="" ${providerComparePrefs.g2bulkCurrency ? "" : "selected"}>Не задана</option><option value="USD" ${providerComparePrefs.g2bulkCurrency === "USD" ? "selected" : ""}>USD</option><option value="RUB" ${providerComparePrefs.g2bulkCurrency === "RUB" ? "selected" : ""}>RUB</option></select></label><div class="muted">Ручной выбор применяется только к строкам без валюты. Такие цены останутся справочными.</div><label class="field-label">Доп. расходы, %<input id="provider-g2bulk-fee" class="field" type="number" min="0" max="1000" step="0.01" value="${esc(providerComparePrefs.fees.g2bulk)}"></label><label class="field-label">Фикс. расходы, ₽<input id="provider-g2bulk-fixed" class="field" type="number" min="0" max="100000" step="0.01" value="${esc(providerComparePrefs.fixed.g2bulk)}"></label></div></div><details><summary>Дополнительные расходы партнёров</summary><div class="bulk-form">${partnerFeeFields()}</div></details></details>
    </details></div></section>
    <div id="supplier-management" hidden>
    <section class="panel section-spaced"><div class="section-title">Общие поставщики TG_BOT</div>
      <p class="muted">Доступ к общим закупкам пока не подтверждён. Личные ключи остаются в вашем магазине.</p></section>
    <details id="kosell-panel" class="panel section-spaced"><summary class="section-title">KOSell Rentals и Offline · открыть</summary><div class="muted">Внешний поставщик. Запрашивается только по вашему нажатию; каталоги не загружаются при открытии Mini App.</div><section class="panel section-spaced"><div class="section-title">KOSell Rentals</div><p class="muted">Аренда игровых аккаунтов, продление, получение доступа и Steam Guard. Платные действия выполняются только после отдельного подтверждения.</p><div id="kosell-workspace"><div class="muted">Нажмите заголовок KOSell выше, чтобы загрузить инструменты.</div></div></section><section class="panel section-spaced"><div class="section-title">KOSell Offline</div><p class="muted">Каталог офлайн-аккаунтов, подписка реселлера, библиотека и автоматическая выдача после подтверждённой оплаты Playerok.</p><div id="kosell-offline-workspace"><div class="muted">Загрузка отложена до открытия раздела KOSell.</div></div></section></details>
    <section class="panel section-spaced" id="supplier-partners"><div class="section-title">Мои поставщики</div><div id="supplier-partner-controls" role="region" aria-label="Подключения партнёров"><div class="muted">Загружаем сохранённые подключения…</div></div></section>
    ${yuPayCheckMarkup(state.bootstrap)}
    <details class="panel section-spaced provider-panel" id="provider-yupay"><summary>YuPay Reseller · каталог</summary><div class="provider-panel-body"><p class="muted">Профиль и каталог оптовых цен. Только чтение, заказы отключены.</p><div id="yupay-workspace"><div class="loader"></div></div></div></details>
    <details class="panel section-spaced provider-panel" id="provider-foxreload"><summary>FoxReload REST · каталог</summary><div class="provider-panel-body"><p class="muted">Игровые категории, цены и остатки. Только чтение, заказы отключены.</p><div id="foxreload-workspace"><div class="loader"></div></div></div></details>
    <details class="panel section-spaced provider-panel" id="provider-resellcodes"><summary>ReSellCodes REST · каталог</summary><div class="provider-panel-body"><p class="muted">Сначала выбери игру, затем регион/режим выдачи и конкретный номинал. Загружаются только выбранные подкатегории, а не весь каталог сразу. Только GET-запросы.</p><div id="resellcodes-workspace"><div class="loader"></div></div></div></details>
    <details class="panel section-spaced provider-panel" id="provider-g2bulk"><summary>G2Bulk · публичный каталог</summary><div class="provider-panel-body"><p class="muted">Два каталога: прямые пополнения и ваучеры/коды. Новые номиналы и цены ваучеров за единицу документированы в USD. Старые и другие цены без валюты остаются справочными. Регион и остаток не угадываются.</p><div id="g2bulk-workspace"><div class="loader"></div></div></div></details>
    <details class="panel section-spaced" id="provider-connections"><summary>Состояние подключений</summary>
      <div id="plugin-list" class="operation-result"><div class="loader"></div></div></details></div>`;
  mountProcurementOrders();
  mountYuPayCheck(document.getElementById("yupay-check"));
  mountSteamGifts(document.getElementById("steam-gifts"));
  void mountProcurementTest(document.getElementById("procurement-test"), document.getElementById("manual-test-orders"),
    document.getElementById("auto-test-orders"), document.getElementById("supplier-orders-note"));
  if (inManagement) selectSupplierTab(false);
  document.getElementById("supplier-tab-orders")?.addEventListener("click", () => selectSupplierTab("orders"));
  document.getElementById("supplier-show-tools")?.addEventListener("click", () => {
    selectSupplierTab(false);
    kosellPanel.open = true;
    kosellPanel.scrollIntoView({ block: "nearest" });
  });
  const list = document.getElementById("plugin-list"); const workspace = document.getElementById("kosell-workspace");
  let autoRefreshComparison = () => {};
  document.getElementById("supplier-tab-connections")?.addEventListener("click", () => selectSupplierTab(false));
  document.getElementById("supplier-tab-compare")?.addEventListener("click", () => { selectSupplierTab(true); autoRefreshComparison(); });
  document.getElementById("provider-open-connections")?.addEventListener("click", () => selectSupplierTab(false));
  if (!list || !workspace) return;
  const current = beginRead(list);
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
    if (!current()) return;
    const partnerHost = document.getElementById("supplier-partner-controls");
    if (pluginAccessError) {
      partnerHost.textContent = "Не удалось проверить доступ. Откройте раздел повторно. Ключи не изменены.";
      document.getElementById("provider-comparison-panel").innerHTML =
        '<p>Каталог недоступен. Проверьте подключение и доступ к плагинам.</p><button class="btn" id="supplier-retry">Повторить</button>';
      document.getElementById("supplier-retry").onclick = () => renderPlugins();
    } else {
      initRoster(partnerHost, data, loadSupplierComparison);
    }
    list.innerHTML = pluginAccessError
      ? '<p class="muted">Не удалось прочитать подключения. Ключи не изменены.</p>'
      : (data.plugins || []).slice().sort((a,b) => Number(b.connected)-Number(a.connected)).map(plugin => {
        const next = plugin.connected && plugin.procurement_readiness?.next_step;
        return `<div class="metric-row"><span><strong>${esc(plugin.title)}</strong>
          <br><span class="muted">${esc(plugin.description)}</span>
          ${next ? `<br><span class="muted">${esc(next)}</span>` : ""}</span>
          <span class="tag ${plugin.connected ? "good" : "warn"}">${plugin.connected ? "Подключён" : "Не подключён"}</span></div>`;
      }).join("") || '<p class="muted">Список подключений недоступен.</p>';
    const kosell = (data.plugins || []).find((plugin) => plugin.key === "kosell_rentals");
    kosellCanAccess = !pluginAccessError;
    kosellIsConnected = Boolean(kosell && kosell.connected);
    const yupay = (data.plugins || []).find((plugin) => plugin.key === "yupay_reseller");
    if (!pluginAccessError) mountProductCatalogue(document.getElementById("product-first-catalogue"), Boolean(yupay?.connected), () => selectSupplierTab(false),
      cataloguePartnerConnected(data.partner_management, "gtd", state.bootstrap?.dashboard),
      cataloguePartnerConnected(data.partner_management, "bulkepin", state.bootstrap?.dashboard),
      (data.plugins || []).some(plugin=>plugin.key==="resellcodes_rest" && plugin.connected===true && plugin.status==="active"));
    const foxreload = (data.plugins || []).find((plugin) => plugin.key === "foxreload_rest");
    const resellcodes = (data.plugins || []).find((plugin) => plugin.key === "resellcodes_rest");
    const g2bulk = (data.plugins || []).find((plugin) => plugin.key === "g2bulk_public");
    const g2bulkWorkspace = document.getElementById("g2bulk-workspace");
    const foxreloadWorkspace = document.getElementById("foxreload-workspace");
    const resellcodesWorkspace = document.getElementById("resellcodes-workspace");
    const yupayWorkspace = document.getElementById("yupay-workspace");
    yupayWorkspace.innerHTML = pluginAccessError ? `<div class="muted">Внешние интеграции требуют доступа к разделу плагинов.</div>` : yupay && yupay.connected
      ? `<div class="section-head"><span class="tag good">YuPay подключён</span><button id="yupay-refresh" class="btn">Обновить каталог</button><button id="yupay-me" class="btn btn-quiet">Профиль</button><button id="yupay-disconnect" class="btn btn-quiet">Отключить</button></div><div id="yupay-profile" class="operation-result"></div><div class="toolbar"><select id="yupay-game" class="field select-field" aria-label="Игра YuPay"><option value="Roblox">Roblox</option><option value="PUBG Mobile">PUBG Mobile</option><option value="Mobile Legends">Mobile Legends</option><option value="Free Fire">Free Fire</option><option value="Genshin Impact">Genshin Impact</option><option value="">Все игры (старый каталог)</option></select><select id="yupay-product" class="field select-field" disabled><option value="">Сначала выбери игру</option></select></div><label class="muted">Поиск по выбранной игре / подкатегории<input id="yupay-filter" class="field" maxlength="80" placeholder="Номинал, регион, способ выдачи…"></label><div id="yupay-catalog-box" class="operation-result"><div class="loader"></div></div>`
      : `<label class="muted">Новый API-ключ YuPay (ypk_)<input id="yupay-api-key" class="field" type="password" autocomplete="off" maxlength="512" placeholder="Вставьте API-ключ YuPay"></label><button id="yupay-connect" class="btn">Проверить и подключить</button><div id="yupay-connect-result" class="operation-result"></div>`;
    foxreloadWorkspace.innerHTML = pluginAccessError ? `<div class="muted">Внешние интеграции требуют доступа к разделу плагинов.</div>` : foxreload && foxreload.connected
      ? `<div class="section-head"><span class="tag good">FoxReload подключён · только GET</span><button id="foxreload-me" class="btn btn-quiet">Профиль</button><button id="foxreload-disconnect" class="btn btn-quiet">Отключить</button></div><div id="foxreload-profile" class="operation-result"></div><div class="toolbar"><select id="foxreload-game" class="field select-field"><option value="">Выбери игру…</option><option>PUBG Mobile</option><option>Mobile Legends</option><option>Free Fire</option><option>Roblox</option><option>Genshin Impact</option></select><select id="foxreload-category" class="field select-field" disabled><option value="">Сначала выбери игру</option></select><button id="foxreload-refresh" class="btn btn-quiet" disabled>Обновить</button></div><label class="muted">Поиск в выбранной категории<input id="foxreload-filter" class="field" maxlength="80" placeholder="Номинал, регион, способ выдачи…"></label><div id="foxreload-catalog-box" class="operation-result"><div class="muted">Выбери игру, затем категорию. Товары загружаются только для выбранной категории.</div></div>`
      : `<label class="muted">API-ключ FoxReload<input id="foxreload-api-key" class="field" type="password" autocomplete="off" maxlength="512" placeholder="Вставьте API-ключ из кабинета FoxReload"></label><button id="foxreload-connect" class="btn">Проверить и подключить</button><div id="foxreload-connect-result" class="operation-result"></div>`;
    resellcodesWorkspace.innerHTML = pluginAccessError ? `<div class="muted">Внешние интеграции требуют доступа к разделу плагинов.</div>` : resellcodes && resellcodes.connected
      ? `<div class="section-head"><span class="tag good">ReSellCodes подключён · только GET</span><button id="resellcodes-me" class="btn btn-quiet">Профиль</button><button id="resellcodes-disconnect" class="btn btn-quiet">Отключить</button></div><div id="resellcodes-profile" class="operation-result"></div><div class="toolbar"><select id="resellcodes-family" class="field select-field"><option value="topups">Игровые пополнения</option><option value="gift_cards">Подарочные карты</option></select><select id="resellcodes-game" class="field select-field"><option value="">Выбери игру…</option><option>PUBG Mobile</option><option>Mobile Legends</option><option>Free Fire</option><option>Roblox</option><option>Genshin Impact</option><option data-card disabled hidden>Steam</option><option data-card disabled hidden>PSN</option><option data-card disabled hidden>Xbox</option><option data-card disabled hidden>Nintendo eShop</option></select></div><div class="toolbar"><select id="resellcodes-category" class="field select-field" disabled><option value="">Сначала выбери игру</option></select><button id="resellcodes-refresh" class="btn btn-quiet" disabled>Обновить</button></div><div id="resellcodes-catalog-box" class="operation-result"><div class="muted">Выбери игру — покажу её категории и подкатегории. Номиналы загрузятся отдельно после выбора категории.</div></div>`
      : `<label class="muted">API-ключ ReSellCodes (rsc_live_)<input id="resellcodes-api-key" class="field" type="password" autocomplete="off" maxlength="64" placeholder="rsc_live_ + 48 hex-символов"></label><button id="resellcodes-connect" class="btn">Проверить и подключить</button><div class="muted">Ключ выдаётся в личном кабинете, раздел API. По документации для первого API-вызова нужно пополнить баланс минимум на $3 USDT. Не отправляй ключ в чат.</div><div id="resellcodes-connect-result" class="operation-result"></div>`;
    g2bulkWorkspace.innerHTML = pluginAccessError ? `<div class="muted">Внешние интеграции требуют доступа к разделу плагинов.</div>` : g2bulk && g2bulk.connected
      ? `<div class="section-head"><span class="tag good">Публичный каталог · без ключа</span><button id="g2bulk-refresh" class="btn">Обновить каталог</button></div><label class="muted">Фильтр по игре или номиналу<input id="g2bulk-filter" class="field" maxlength="80" placeholder="PUBG Mobile, MLBB, Free Fire…"></label><div id="g2bulk-catalog-box" class="operation-result"><div class="loader"></div></div>`
      : `<div class="muted">Публичный каталог недоступен в текущей конфигурации.</div>`;
    if (!pluginAccessError) {
      for (const [panel, link] of [[yupayWorkspace, "https://reseller.yupay.uz/docs/reference"],
        [foxreloadWorkspace, "https://foxreload.com/ru/docs/api"],
        [resellcodesWorkspace, "https://resell.codes/en/api"],
        [g2bulkWorkspace, "https://api.g2bulk.com/docs"]]) {
        if (panel) panel.innerHTML += `<p class="muted"><a href="${link}" target="_blank" rel="noopener noreferrer">Официальная документация API</a></p>`;
      }
    }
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
      document.getElementById("kosell-operations").addEventListener("click", async () => { const box = document.getElementById("kosell-rentals-box"); box.textContent = "Загружаем журнал…"; try { const data = await api("/api/plugins/operations"); box.innerHTML = `<div class="section-title">Последние операции</div>${(data.operations || []).map((row) => `<div class="metric-row"><span>${esc(row.action)}${row.max_price ? ` · лимит ${esc(row.max_price)}` : ""}<br><span class="muted">${esc(row.created_at)}</span></span><span class="tag ${row.status === "succeeded" ? "good" : row.status === "unknown" || row.status === "started" ? "warn" : "bad"}">${esc(row.status)}</span>${row.retryable === true ? `<button class="btn btn-quiet" data-kosell-op-retry="${esc(row.operation_key)}">Сверить с KOSell</button>` : row.action.startsWith("rent:") && ["unknown", "started"].includes(row.status) ? `<span class="muted">Сверьте в KOSell вручную</span>` : ""}</div>`).join("") || `<div class="empty-state">Операций пока нет.</div>`}`; } catch (error) { box.textContent = error.message; } });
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
        document.getElementById("yupay-game")?.addEventListener("change", (event) => { state.yupayV2Game = event.currentTarget.value; state.yupayProduct = ""; state.providerPages.yupay = 1; void loadYuPayCatalog(); });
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
          const cards = familySelect.value === "gift_cards";
          for (const option of gameSelect.options) {
            const unavailable = option.value && option.value !== "Roblox" && cards !== option.hasAttribute("data-card");
            option.disabled = option.hidden = Boolean(unavailable);
          }
          gameSelect.value = cards ? "Roblox" : "";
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
      autoRefreshComparison = bindPriceRefresh(loadSupplierComparison);
      document.getElementById("provider-compare-run")?.addEventListener("click", () => loadSupplierComparison(false));
      const applyComparisonFilter = () => {
        state.providerComparisonSearch = (document.getElementById("provider-comparison-filter")?.value || "").trim().toLocaleLowerCase();
        state.providerComparisonStatus = document.getElementById("provider-comparison-status")?.value || "all";
        state.providerComparisonType = document.getElementById("provider-comparison-type")?.value || "all";
        state.providerComparisonDelivery = document.getElementById("provider-comparison-delivery")?.value || "all";
        state.providerComparisonRegion = document.getElementById("provider-comparison-region")?.value || "all";
        state.providerComparisonGroupBy = document.getElementById("provider-comparison-group")?.value || "none";
        state.providerComparisonQuantity = document.getElementById("provider-comparison-quantity")?.value || "all";
        state.providerComparisonProvider = document.getElementById("provider-comparison-provider")?.value || "all";
        state.providerComparisonStock = document.getElementById("provider-comparison-stock")?.value || "all";
        state.providerComparisonPage = 1;
        renderSupplierComparison();
      };
      document.getElementById("provider-comparison-filter-apply")?.addEventListener("click", applyComparisonFilter);
      document.getElementById("provider-comparison-reset")?.addEventListener("click", () => {
        for (const id of ["provider-comparison-status", "provider-comparison-type", "provider-comparison-region",
          "provider-comparison-delivery", "provider-comparison-quantity", "provider-comparison-provider", "provider-comparison-stock"]) {
          const select = document.getElementById(id); if (select) select.value = "all";
        }
        const input = document.getElementById("provider-comparison-filter"); if (input) input.value = "";
        const group = document.getElementById("provider-comparison-group"); if (group) group.value = "none";
        applyComparisonFilter();
      });
      document.getElementById("provider-comparison-filter")?.addEventListener("keydown", (event) => {
        if (event.key === "Enter") { event.preventDefault(); applyComparisonFilter(); }
      });
      document.getElementById("provider-comparison-filter")?.addEventListener("input", event => {
        if (!event.target.value) applyComparisonFilter();
      });
      ["provider-comparison-status", "provider-comparison-type", "provider-comparison-delivery", "provider-comparison-region", "provider-comparison-group", "provider-comparison-quantity", "provider-comparison-provider", "provider-comparison-stock"].forEach((id) => document.getElementById(id)?.addEventListener("change", applyComparisonFilter));
      document.getElementById("provider-g2bulk-currency")?.addEventListener("change", () => {
        saveProviderComparePrefs(); loadSupplierComparison(false);
      });
      const compareInputs = [...Object.keys(partnerFees).flatMap(key => [`provider-${key}-fee`, `provider-${key}-fixed`]),
        "provider-resellcodes-fee", "provider-foxreload-fee", "provider-yupay-fee", "provider-g2bulk-fee", "provider-resellcodes-fixed", "provider-foxreload-fixed", "provider-yupay-fixed", "provider-g2bulk-fixed"];
      compareInputs.forEach((id) => document.getElementById(id)?.addEventListener("input", () => {
        saveProviderComparePrefs(); renderSupplierComparison();
      }));
      document.getElementById("provider-compare-game")?.addEventListener("change", async () => {
        state.providerComparisonPage = 1;
        await loadSupplierComparison(false);
        autoRefreshComparison();
      });
      applyComparisonFilter();
      await loadSupplierComparison(true);
      autoRefreshComparison();
    }
  } catch (error) { if (!current()) return; list.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; workspace.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

export async function loadKosellOfflineWorkspace() {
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

export function bindOfflineProductSelect(root) {
  root.querySelectorAll("[data-offline-use-product]").forEach((button) => button.addEventListener("click", () => {
    const field = document.getElementById("kosell-offline-mapping-product"); if (field) field.value = button.dataset.offlineUseProduct;
    document.getElementById("kosell-offline-mapping-item")?.focus();
  }));
}

export async function loadKosellOfflineMappings(payload = null) {
  const data = payload || await api("/api/plugins/kosell/offline/mappings");
  const box = document.getElementById("kosell-offline-mappings"); if (!box) return;
  box.innerHTML = (data.mappings || []).map((row) => `<div class="metric-row"><span><strong>Playerok ${esc(row.playerok_item_id)}</strong><br><span class="muted">Товар Offline ${esc(row.kosell_product_id)}</span></span><button class="btn btn-quiet" data-offline-map-remove="${esc(row.playerok_item_id)}">Удалить</button></div>`).join("") || `<div class="muted">Нет привязок Offline.</div>`;
  box.querySelectorAll("[data-offline-map-remove]").forEach((button) => button.addEventListener("click", async () => {
    if (!confirm("Удалить Offline-привязку? Новые сделки перестанут запускать выдачу.")) return;
    button.disabled = true;
    try { await api(`/api/plugins/kosell/offline/mappings/${encodeURIComponent(button.dataset.offlineMapRemove)}`, { method: "DELETE" }); await loadKosellOfflineMappings(); }
    catch (error) { toast(error.message); button.disabled = false; }
  }));
  const history = document.getElementById("kosell-offline-fulfillments");
  if (history) history.innerHTML = (data.fulfillments || []).map((row) => `<div class="metric-row"><span><strong>Сделка ${esc(row.playerok_deal_id)}</strong><br><span class="muted">Обращение ${esc(row.issue_id || "—")} · покупатель ${esc(row.buyer_ref || "")}</span></span><span class="tag ${row.status === "sent" ? "good" : ["waiting","unknown","started"].includes(row.status) ? "warn" : "bad"}">${esc(row.status)}</span>${row.status === "waiting" || (["started", "unknown"].includes(row.status) && !row.issue_id) ? `<button class="btn btn-quiet" data-offline-fulfillment-retry="${esc(row.playerok_deal_id)}">Сверить и продолжить</button>` : row.status === "unknown" && row.issue_id ? `<span class="muted">Проверьте чат вручную — повторная отправка заблокирована</span>` : ""}${row.issue_id ? `<button class="btn btn-quiet" data-offline-guard="${esc(row.issue_id)}" data-buyer-ref="${esc(row.buyer_ref || "")}">Steam Guard</button>` : ""}</div>`).join("") || `<div class="muted">Автоматических Offline-выдач ещё не было.</div>`;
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

export async function loadKosellOfflineBuyers(before = null, reset = false) {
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

export async function loadKosellOfflineLibrary(buyerRef = "") {
  const box = document.getElementById("kosell-offline-library"); if (!box) return;
  box.textContent = "Загружаем библиотеку…";
  try {
    const query = buyerRef ? `?buyer_ref=${encodeURIComponent(buyerRef)}` : "";
    const data = await api(`/api/plugins/kosell/offline/library${query}`);
    const rows = data.items || data.issues || data.accounts || data.results || [];
    box.innerHTML = `${buyerRef ? `<div class="muted">История клиента ${esc(buyerRef)}</div>` : ""}${rows.map((row) => {
      const productId = row.product_id ?? row.game_id ?? row.kosell_product_id;
      return `<div class="metric-row"><span><strong>${esc(row.game_name || row.product_name || row.name || `Issue ${row.issue_id || row.id || ""}`)}</strong><br><span class="muted">Обращение ${esc(row.issue_id || row.id || "—")} · ${esc(row.status || row.validity || "")}</span></span>${buyerRef && productId ? `<button class="btn btn-quiet" data-offline-account="${esc(productId)}" data-offline-account-ref="${esc(buyerRef)}">Данные доступа</button>` : ""}</div>`;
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

export async function loadKosellCatalog(forceRefresh = false) {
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

export function renderKosellCatalog() {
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
      const currency = document.getElementById("kosell-currency")?.value || "RUB";
      const preview = await api("/api/plugins/kosell/rent/preview", { method: "POST", body: { product_id: productId, hours, currency } });
      const target = document.getElementById("kosell-rentals-box");
      target.innerHTML = `<div class="success-panel">Расчёт аренды ${hours}ч: <pre>${esc(JSON.stringify(preview.quote ?? preview, null, 2))}</pre></div><label class="field-label">Максимум списания, ${esc(currency)}<input id="kosell-rent-cap" class="field" inputmode="decimal" maxlength="18" placeholder="Введите максимальную сумму"></label><button id="kosell-rent-confirm" class="btn">Подтвердить аренду с лимитом</button><div class="muted">Запрос уйдёт только с жёстким лимитом. Если цена превышает его, по контракту KOSell списания нет.</div>`;
      document.getElementById("kosell-rent-confirm").addEventListener("click", async (event) => {
        const confirmButton = event.currentTarget;
        const maxPrice = kosellMaxPrice(document.getElementById("kosell-rent-cap")?.value);
        if (!maxPrice || !confirm(`Оформить аренду на ${hours} часов? Максимум списания: ${maxPrice} ${currency}.`)) return;
        confirmButton.disabled = true; const requestId = makeRequestId();
        try { const job = await api("/api/plugins/kosell/rent", { method: "POST", body: { confirmation_token: preview.confirmation_token, request_id: requestId, max_price: maxPrice } }); await pollJob(job.job_id, target, "Аренда KOSell"); }
        catch (error) { toast(error.message); confirmButton.disabled = false; }
      });
    } catch (error) { toast(error.message); } finally { button.disabled = false; }
  }));
}

export async function loadKosellMappings() {
  const box = document.getElementById("kosell-mappings-box"); if (!box) return; box.textContent = "Загружаем привязки и историю автовыдачи…";
  try {
    const data = await api("/api/plugins/kosell/mappings");
    const mappings = data.mappings || [], fulfillments = data.fulfillments || [];
    box.innerHTML = `<div class="section-title">Привязки (${number(mappings.length)})</div>${mappings.map((row) => `<div class="metric-row"><span><strong>Playerok ${esc(row.playerok_item_id)}</strong><br><span class="muted">KOSell ${number(row.kosell_product_id)} · ${number(row.duration_hours)}ч · ${esc(row.currency)}</span></span><button class="btn btn-quiet" data-kosell-mapping-remove="${esc(row.playerok_item_id)}">Удалить</button></div>`).join("") || `<div class="empty-state">Привязок нет. Автовыдача пока выключена.</div>`}<div class="section-title" style="margin-top:12px">Последние автоматические выдачи</div>${fulfillments.map((row) => `<div class="metric-row"><span><strong>Сделка ${esc(row.playerok_deal_id)}</strong><br><span class="muted">Товар ${esc(row.playerok_item_id)} · аренда ${esc(row.rental_uid || "не назначена")}</span></span><span class="tag ${row.status === "sent" ? "good" : row.status === "waiting" || row.status === "unknown" ? "warn" : "bad"}">${esc(row.status)}</span>${row.status === "waiting" ? `<button class="btn btn-quiet" data-kosell-fulfillment-retry="${esc(row.playerok_deal_id)}">Проверить готовность</button>` : ""}</div>`).join("") || `<div class="muted">Автоматических выдач ещё не было.</div>`}`;
    box.querySelectorAll("[data-kosell-mapping-remove]").forEach((button) => button.addEventListener("click", async () => { if (!confirm("Удалить привязку? Новые сделки больше не будут автоматически арендовать аккаунт.")) return; button.disabled = true; try { await api(`/api/plugins/kosell/mappings/${encodeURIComponent(button.dataset.kosellMappingRemove)}`, { method: "DELETE" }); await loadKosellMappings(); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
    box.querySelectorAll("[data-kosell-op-retry]").forEach((button) => button.addEventListener("click", async () => { if (!confirm("Сверить аренду по прежнему UUID и прежнему лимиту? Если предыдущий запрос не был выполнен, возможна оплата в пределах лимита.")) return; button.disabled = true; try { const key = button.dataset.kosellOpRetry; const job = await api(`/api/plugins/operations/${encodeURIComponent(key)}/retry`, { method: "POST", body: { confirm: true } }); await pollJob(job.job_id, box, "Сверка аренды KOSell"); await loadKosellMappings(); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
    box.querySelectorAll("[data-kosell-fulfillment-retry]").forEach((button) => button.addEventListener("click", async () => { if (!confirm("Проверить готовность аренды и продолжить выдачу? Повторное списание не запускается.")) return; button.disabled = true; try { const dealId = button.dataset.kosellFulfillmentRetry; const job = await api(`/api/plugins/kosell/fulfillments/${encodeURIComponent(dealId)}/retry`, { method: "POST", body: { confirm: true } }); await pollJob(job.job_id, box, "Проверка автовыдачи KOSell"); await loadKosellMappings(); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
  } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

export async function loadKosellRentals() {
  const box = document.getElementById("kosell-rentals-box"); if (!box) return; box.textContent = "Загружаем аренды…";
  try {
    const data = await api("/api/plugins/kosell/active"); const rentals = data.rentals || data.items || data.active || [];
    box.innerHTML = `<div class="section-title">Активные аренды</div>${rentals.map((rental) => { const uid = rental.rental_uid || rental.uid || rental.id; return `<div class="panel section-spaced"><div class="metric-row"><strong>${esc(rental.rental_number || uid)}</strong><span class="tag">${esc(rental.status || "active")}</span></div><div class="muted">${esc(rental.game_name || rental.product_name || "Аренда")} · до ${esc(rental.expires_at || rental.ends_at || "—")}</div><div class="action-row"><button class="btn btn-quiet" data-kosell-credentials="${esc(uid)}">Данные доступа</button><button class="btn btn-quiet" data-kosell-guard="${esc(uid)}">Steam Guard</button><button class="btn btn-quiet" data-kosell-rockstar="${esc(uid)}">Код Rockstar</button><button class="btn btn-quiet" data-kosell-rotate="${esc(uid)}">Сменить пароль</button><button class="btn btn-quiet" data-kosell-rotate-status="${esc(uid)}">Статус пароля</button><button class="btn btn-quiet" data-kosell-full-logout="${esc(uid)}">Сброс сессий</button><button class="btn btn-quiet" data-kosell-full-logout-status="${esc(uid)}">Статус сброса</button><button class="btn btn-quiet" data-kosell-extend="${esc(uid)}">Продлить 1ч</button><button class="btn btn-danger" data-kosell-terminate="${esc(uid)}">Завершить</button></div></div>`; }).join("") || `<div class="empty-state">Активных аренд не найдено.</div>`}`;
    box.querySelectorAll("[data-kosell-credentials]").forEach((button) => button.addEventListener("click", async () => { button.disabled = true; try { const result = await api(`/api/plugins/kosell/${encodeURIComponent(button.dataset.kosellCredentials)}/credentials`); box.insertAdjacentHTML("beforeend", `<section class="panel"><div class="section-title">Данные доступа (не сохраняются)</div><pre>${esc(JSON.stringify(result, null, 2))}</pre><button class="btn btn-quiet" id="clear-kosell-credentials">Скрыть данные</button></section>`); document.getElementById("clear-kosell-credentials")?.addEventListener("click", (e) => e.currentTarget.parentElement.remove()); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
    box.querySelectorAll("[data-kosell-guard]").forEach((button) => button.addEventListener("click", async () => { button.disabled = true; try { const requestId = makeRequestId(); const result = await api(`/api/plugins/kosell/${encodeURIComponent(button.dataset.kosellGuard)}/guard`, { method: "POST", body: { request_id: requestId } }); box.insertAdjacentHTML("beforeend", `<div class="success-panel">Steam Guard: <pre>${esc(JSON.stringify(result, null, 2))}</pre></div>`); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
    box.querySelectorAll("[data-kosell-rockstar]").forEach((button) => button.addEventListener("click", async () => { button.disabled = true; try { const requestId = makeRequestId(); const result = await api(`/api/plugins/kosell/${encodeURIComponent(button.dataset.kosellRockstar)}/rockstar-code`, { method: "POST", body: { request_id: requestId } }); box.insertAdjacentHTML("beforeend", `<div class="success-panel">Rockstar: <pre>${esc(JSON.stringify(result, null, 2))}</pre><button class="btn btn-quiet" data-clear-sensitive>Скрыть код</button></div>`); box.querySelector("[data-clear-sensitive]")?.addEventListener("click", (e) => e.currentTarget.parentElement.remove()); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
    box.querySelectorAll("[data-kosell-rotate]").forEach((button) => button.addEventListener("click", async () => { if (!confirm("Запустить смену пароля аренды? Операция выполняется один раз, потом нужно смотреть статус.")) return; button.disabled = true; try { const requestId = makeRequestId(); const job = await api(`/api/plugins/kosell/${encodeURIComponent(button.dataset.kosellRotate)}/rotate-password`, { method: "POST", body: { request_id: requestId, confirm: true } }); await pollJob(job.job_id, box, "Смена пароля KOSell"); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
    box.querySelectorAll("[data-kosell-rotate-status]").forEach((button) => button.addEventListener("click", async () => { button.disabled = true; try { const result = await api(`/api/plugins/kosell/${encodeURIComponent(button.dataset.kosellRotateStatus)}/rotate-password/status`); box.insertAdjacentHTML("beforeend", `<div class="success-panel">Статус смены пароля: <pre>${esc(JSON.stringify(result, null, 2))}</pre></div>`); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
    box.querySelectorAll("[data-kosell-full-logout]").forEach((button) => button.addEventListener("click", async () => { if (!confirm("Сбросить все сессии аккаунта? Аренда останется активной, но текущие входы завершатся.")) return; button.disabled = true; try { const requestId = makeRequestId(); const job = await api(`/api/plugins/kosell/${encodeURIComponent(button.dataset.kosellFullLogout)}/full-logout`, { method: "POST", body: { request_id: requestId, confirm: true } }); await pollJob(job.job_id, box, "Сброс сессий KOSell"); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
    box.querySelectorAll("[data-kosell-full-logout-status]").forEach((button) => button.addEventListener("click", async () => { button.disabled = true; try { const result = await api(`/api/plugins/kosell/${encodeURIComponent(button.dataset.kosellFullLogoutStatus)}/full-logout/status`); box.insertAdjacentHTML("beforeend", `<div class="success-panel">Статус сброса сессий: <pre>${esc(JSON.stringify(result, null, 2))}</pre></div>`); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
    box.querySelectorAll("[data-kosell-extend]").forEach(button => button.addEventListener("click", async () => {
      button.disabled = true;
      const uid = button.dataset.kosellExtend;
      try {
        const currency = document.getElementById("kosell-currency")?.value || "RUB";
        const preview = await api(`/api/plugins/kosell/${encodeURIComponent(uid)}/extend/preview`, { method: "POST", body: { hours: 1, currency } });
        if (!box.isConnected) return;
        box.querySelector("[data-kosell-extend-preview]")?.remove();
        const panel = document.createElement("div");
        panel.dataset.kosellExtendPreview = "1"; panel.className = "panel";
        panel.innerHTML = `<div class="section-title">Продление на 1 час</div><pre>${esc(JSON.stringify(preview.quote ?? preview, null, 2))}</pre><label class="field-label">Максимум списания, ${esc(currency)}<input class="field" inputmode="decimal" maxlength="18" placeholder="Введите максимальную сумму"></label><button class="btn" type="button">Подтвердить с лимитом</button>`;
        box.append(panel); panel.scrollIntoView?.({ block: "nearest" });
        panel.querySelector("button").addEventListener("click", async event => {
          const maxPrice = kosellMaxPrice(panel.querySelector("input")?.value);
          if (!maxPrice || !confirm(`Продлить на 1 час? Максимум списания: ${maxPrice} ${currency}.`)) return;
          event.currentTarget.disabled = true;
          try {
            const job = await api(`/api/plugins/kosell/${encodeURIComponent(uid)}/extend`, { method: "POST", body: { confirmation_token: preview.confirmation_token, request_id: makeRequestId(), max_price: maxPrice } });
            await pollJob(job.job_id, box, "Продление KOSell");
          } catch (error) { toast(error.message); }
        });
      } catch (error) { toast(error.message); } finally { button.disabled = false; }
    }));

    box.querySelectorAll("[data-kosell-terminate]").forEach((button) => button.addEventListener("click", async () => { button.disabled = true; const uid = button.dataset.kosellTerminate; try { if (!confirm("Завершить аренду? Поставщик не возвращает деньги за завершение.")) return; const requestId = makeRequestId(); const job = await api(`/api/plugins/kosell/${encodeURIComponent(uid)}/terminate`, { method: "POST", body: { request_id: requestId, confirm: true } }); await pollJob(job.job_id, box, "Завершение аренды KOSell"); } catch (error) { toast(error.message); } finally { button.disabled = false; } }));
  } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}
