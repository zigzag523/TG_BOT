/** Экран «Товары»: каталог, массовые операции и превью.
 *
 * Вынесено из монолитного app.js (P1-05); поведение не менялось.
 */
import { api, beginRead, date, downloadListingTemplate, esc, metric, money, number, pageHeader, pollJob, showError, state, statusClass, statusName, timestamp, toast, uploadListingWorkbook, view } from "../core.js?v=202";

import { isLowData } from "../display-prefs.js?v=191";
import { catalogViewStore, renderCatalogViews } from "../catalog-views.js?v=203";

function productPhotoUrl(item) {
  const url = item.photo_url;
  const safe = typeof url === "string" && url.length <= 2048 &&
    /^https:\/\/(?:[a-z0-9-]+\.)*playerok\.com\/[^\s\\<>"'\x00-\x1f\x7f]+$/i.test(url);
  return safe ? url : null;
}
function productPhoto(url) {
  return `<img data-item-photo loading="lazy" decoding="async" alt="" referrerpolicy="no-referrer" style="position:absolute;inset:0;width:100%;height:100%;object-fit:cover;background:var(--surface)" src="${esc(url)}">`;
}
function watchPhoto(image) {
  image.addEventListener("error", () => image.remove(), { once: true });
  if (image.complete && !image.naturalWidth) image.remove();
}
export function productMark(item) {
  const initials = esc(String(item.name || "Т").trim().slice(0, 2).toLocaleUpperCase("ru-RU"));
  const url = productPhotoUrl(item);
  return `<span class="studio-product-mark" aria-hidden="true" style="position:relative;overflow:hidden">${initials}${url && !isLowData() ? productPhoto(url) : ""}</span>`;
}

function renderCatalogObservationAge(data) {
  const observed = data.catalog_observations;
  const counts = [observed?.recent_count, observed?.older_count, observed?.unknown_count];
  if (observed?.age_window_seconds !== 1800 || observed.current_coverage !== "unknown"
      || !counts.every(value => Number.isSafeInteger(value) && value >= 0)
      || counts.reduce((sum, value) => sum + value, 0) !== data.cached_count
      || typeof observed.as_of !== "string") return "";
  const dates = counts[0] + counts[1] > 0
    ? `Самая ранняя: ${esc(timestamp(observed.oldest_at))} · последняя: ${esc(timestamp(observed.newest_at))}.`
    : "Нет записей с подтверждённым временем наблюдения.";
  return `<p class="muted"><strong>Возраст записей кэша</strong> (на ${esc(timestamp(observed.as_of))}):
    до 30 мин — ${number(counts[0])}, старше — ${number(counts[1])}, время неизвестно — ${number(counts[2])}.
    ${dates} Порог 30 мин используется для повторного использования снимка в аналитике, а не как гарантия актуальности.
    Последняя попытка синхронизации и текущее покрытие неизвестны.</p>`;
}

function renderRecordComparison(data, item) {
  const row = data.record_comparison;
  if (row?.item_id !== item.id || row.source !== "local_raw_snapshots") return "";
  if (row.state !== "compared") return '<p class="muted">Сравнение: недостаточно двух записей с известным временем.</p>';
  const fields = [["Цена в сохранённых записях", row.price, value =>
    typeof value === "number" && Number.isFinite(value) && value >= 0 ? esc(String(value)) : null],
    ["Статус", row.status, value => typeof value === "string" ? esc(statusName(value)) : null]];
  return `<details class="section-spaced"><summary class="section-title">Сравнить две сохранённые записи</summary>
    <p class="muted">${esc(timestamp(row.previous_at))} → ${esc(timestamp(row.latest_at))}. Это наблюдения, а не журнал действий, реальное время изменения или текущие данные Playerok. Валюта в этих снимках не записана.</p>
    ${fields.map(([label, field, format]) => {
      const old = format(field?.previous), current = format(field?.latest);
      if (!["same", "changed"].includes(field?.state) || old === null || current === null)
        return `<p class="muted">${label}: нет сопоставимых данных.</p>`;
      return `<p class="muted">${label}: ${old} → ${current}${field.state === "changed" ? " · отличается" : " · совпадает"}.</p>`;
    }).join("")}</details>`;
}

export function renderCachedSearch(data) {
  const rows = Array.isArray(data.items) ? data.items : [];
  return `<p class="muted">В кэше: ${number(data.cached_count)} · Последняя отмеченная полная синхронизация: ${data.last_full_sync_at ? esc(timestamp(data.last_full_sync_at)) : "неизвестно"}.
    Кэш может быть неполным или устаревшим даже после полной синхронизации. Учитываются активные, истёкшие, черновики и проданные; другие статусы не входят в поиск. Отсутствие результата не означает отсутствие товара на Playerok.</p>
    ${renderCatalogObservationAge(data)}
    ${data.truncated ? '<p class="muted">Первые 50 результатов. Уточните запрос.</p>' : ""}
    ${rows.length ? rows.map(item => `<article class="crm-card"><strong>${esc(item.name)}</strong><div class="muted">${esc(item.id)} · ${esc(statusName(item.status))} · ${item.price == null ? "Цена неизвестна" : esc(money(item.price))}</div><div class="muted">Сохранено: ${esc(timestamp(item.synced_at))}</div>${renderRecordComparison(data, item)}</article>`).join("") : '<p class="muted">Нет совпадений в сохранённых данных.</p>'}`;
}

export async function loadCachedItems() {
    const box = document.getElementById("cached-search-results");
    const query = document.getElementById("cached-search-query").value.trim();
    const connectionId = (state.bootstrap?.dashboard?.connections || []).find(row => row.active)?.id;
    const current = beginRead(box);
    if (!connectionId || query.length < 2 || query.length > 128) {
      box.textContent = "Выберите магазин и введите от 2 до 128 символов.";
      return;
    }
    box.textContent = "Ищем в локальном кэше…";
    try {
      const data = await api(`/api/items/cached-search?connection_id=${encodeURIComponent(connectionId)}&q=${encodeURIComponent(query)}`);
      if (!current() || data.connection_id !== connectionId) return;
      box.innerHTML = renderCachedSearch(data);
    } catch (error) { if (current()) showError(box, error.message); }
}

export function renderItems() {
  const features = new Set(state.bootstrap.dashboard.features || []);
  const listingModes = `${features.has("excel_import_listing") ? `<option value="create">Шаблон новых карточек</option>` : ""}${features.has("recreate_items") ? `<option value="recreate">Шаблон замены карточек</option>` : ""}`;
  view.innerHTML = `
    ${pageHeader("Каталог", "Мои товары", "Поиск, цены и управление карточками.")}
    <div class="toolbar studio-items-toolbar"><input id="item-search" class="field" type="search" placeholder="Поиск на текущей странице…" value="${esc(state.itemQuery)}" aria-label="Поиск по карточкам"><select id="item-status" class="field select-field" aria-label="Фильтр статуса"><option value="ALL">Все статусы</option><option value="APPROVED">Активные</option><option value="DRAFT">Черновики</option><option value="EXPIRED">Истёкшие</option><option value="SOLD">Проданные</option><option value="PENDING_APPROVAL">На проверке</option><option value="PENDING_MODERATION">Модерация</option><option value="DECLINED">Отклонённые</option><option value="BLOCKED">Заблокированные</option></select><select id="item-folder-filter" class="field select-field" aria-label="Фильтр папки"><option value="">Все папки</option></select><label class="muted" style="display:flex;align-items:center;gap:7px;white-space:nowrap"><input id="item-favorites-only" type="checkbox" ${state.itemFavoritesOnly ? "checked" : ""}> Избранное</label></div>
    <details class="panel section-spaced studio-other-actions" id="cached-search"><summary class="section-title">Поиск по всему сохранённому каталогу</summary><p class="muted">Поиск сохранённых названий и ID по всему локальному кэшу, без обращения к Playerok. Текущая страница и выбор карточек не меняются.</p><form id="cached-search-form" class="toolbar"><input id="cached-search-query" class="field" type="search" minlength="2" maxlength="128" required placeholder="Название или точный ID" aria-label="Поиск по синхронизированным товарам"><button class="btn btn-quiet" type="submit">Найти</button></form><div id="cached-search-results" aria-live="polite"></div></details>
    <details class="studio-card-details" id="catalog-items-list" open><summary id="catalog-list-summary" class="section-title">Свернуть список товаров</summary><div id="items-results"><section class="panel loading-card"><div class="skeleton-stack" aria-hidden="true"><div class="skeleton skeleton-line"></div><div class="skeleton skeleton-line"></div><div class="skeleton skeleton-line short"></div></div><div class="loading-title">Загружаем каталог</div></section></div></details>
    ${catalogViewStore() ? '<details class="panel studio-other-actions" id="catalog-extra-views"><summary class="section-title">Дополнительные фильтры</summary><p class="muted">Ранее сохранённые статус и избранное. Только просмотр первой страницы, без управления товарами.</p><button id="catalog-views-open" class="btn btn-quiet" type="button">Сохранённые виды</button></details>' : ""}
    ${listingModes ? `<details class="panel section-spaced studio-import"><summary class="section-title">Excel · шаблоны для ручной работы</summary><p class="muted"><strong>Выберите, в какую игру и категорию создавать товары:</strong> найдите игру, затем категорию и способ получения по понятным названиям. Их технические ID бот подставит в шаблон сам — вручную искать и копировать ID не нужно.</p><div class="bulk-form"><label>Поиск игры Playerok<input id="listing-game-search" class="field" maxlength="100" placeholder="Например, PUBG Mobile"></label><button id="listing-game-search-btn" class="btn btn-quiet">Найти игру</button></div><div class="bulk-form"><label>Игра<select id="listing-game" class="field select-field" disabled><option value="">Сначала найдите игру</option></select></label><label>Категория<select id="listing-category" class="field select-field" disabled><option value="">Сначала выберите игру</option></select></label><label>Способ получения<select id="listing-obtaining" class="field select-field" disabled><option value="">Сначала выберите категорию</option></select></label></div><div id="listing-option-fields"></div><div id="listing-data-fields"></div><p class="muted"><strong>Что делать с файлом:</strong> скачайте его → откройте лист «Импорт» → одна строка = один товар → заполните название, цену и описание → загрузите файл обратно. Категория, способ получения, параметры и описания обязательных полей сохраняются в шаблоне; ID спрятаны в служебной вкладке. Значения данных товара вводите только в скачанный Excel для каждой строки. Листы «Инструкция», «Пример строки» и «Примеры JSON» только для пояснения.</p><div class="toolbar"><select id="listing-upload-mode" class="field select-field">${listingModes}</select><input id="listing-workbook" class="field" type="file" accept=".xlsx,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"></div><div class="action-row"><button id="listing-template" class="btn btn-quiet" disabled>Скачать готовый шаблон</button><button id="listing-upload" class="btn">Проверить заполненный файл</button></div><p class="muted">Загрузка доступна только для проверки файла. Правила Playerok запрещают автоматическое создание и удаление карточек. Выполните эти действия вручную на playerok.com.</p><div id="listing-upload-result" class="operation-result"></div></details>` : ""}`;
  const catalogList = document.getElementById("catalog-items-list");
  const catalogSummary = document.getElementById("catalog-list-summary");
  catalogList?.addEventListener("toggle", () => {
    if (catalogSummary) catalogSummary.textContent = catalogList.open ? "Свернуть список товаров" : "Показать список товаров";
  });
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
  document.getElementById("catalog-views-open")?.addEventListener("click", () => renderCatalogViews(renderItems));
  const cachedForm = document.getElementById("cached-search-form");
  cachedForm.addEventListener("submit", event => { event.preventDefault(); void loadCachedItems(); });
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
    let templateLoading = false;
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
    const updateTemplateAvailability = () => {
      const selected = new Set(selectedOptionIds());
      const requiredGroupsSelected = Array.from(optionGroups().entries()).every(([group, rows]) => {
        if ((rows[0]?.type || "").toUpperCase() !== "SELECTOR") return true;
        return rows.some((row) => selected.has(row.id));
      });
      templateButton.disabled = templateLoading || !(gameSelect.value && categorySelect.value && obtainingSelect.value
        && requiredGroupsSelected && listingDataFieldsLoaded);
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
      dataFieldsBox.innerHTML = `<div class="section-title" style="margin:12px 0 8px">Поля данных товара</div>` +
        availableListingDataFields.map((field) => `<div class="metric-row"><span>${esc(field.label)}</span><span class="tag ${field.required ? "warn" : ""}">${field.required ? "Обязательно" : "Необязательно"}</span></div>`).join("") +
        `<p class="muted">Значения не вводятся в Mini App при скачивании. Заполните поле value в столбце «Данные товара (JSON)» на листе «Импорт». Обязательные поля проверятся при загрузке файла.</p>`;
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
      const current = beginRead(gameSelect);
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
        if (!current()) return;
        const rows = data.items || [];
        gameSelect.innerHTML = `<option value="">${rows.length ? "Выберите игру из найденных" : "Игры не найдены"}</option>` + rows.map((game) =>
          `<option value="${esc(game.id)}">${esc(game.name)}</option>`).join("");
        gameSelect.disabled = !rows.length;
        if (!rows.length) toast("Игры не найдены. Попробуйте другое название.");
        else toast(`Найдено игр: ${rows.length}.`);
      } catch (error) {
        if (!current()) return;
        gameSelect.innerHTML = `<option value="">Не удалось выполнить поиск</option>`;
        toast(error.message || "Не удалось загрузить список игр.");
      } finally { if (current()) searchButton.disabled = false; }
    };
    document.getElementById("listing-game-search-btn").addEventListener("click", searchCatalogGames);
    gameSearch.addEventListener("keydown", (event) => {
      if (event.key === "Enter") { event.preventDefault(); searchCatalogGames(); }
    });
    gameSelect.addEventListener("change", async () => {
      const current = beginRead(gameSelect);
      resetCatalogSelect(categorySelect, "Загружаем категории…");
      resetCatalogSelect(obtainingSelect, "Сначала выберите категорию");
      resetOptionFields();
      resetDataFields();
      updateTemplateAvailability();
      if (!gameSelect.value) return;
      try {
        const data = await api(`/api/listing-catalog/games/${encodeURIComponent(gameSelect.value)}/categories?mode=${encodeURIComponent(listingMode.value)}`);
        if (!current()) return;
        const rows = data.items || [];
        categorySelect.innerHTML = `<option value="">Выберите категорию</option>` + rows.map((row) =>
          `<option value="${esc(row.id)}">${esc(row.label || row.name)}</option>`).join("");
        categorySelect.disabled = !rows.length;
        if (!rows.length) toast("Для этой игры Playerok не вернул категории.");
      } catch (error) { if (!current()) return; resetCatalogSelect(categorySelect, "Не удалось загрузить категории"); toast(error.message); }
    });
    categorySelect.addEventListener("change", async () => {
      const current = beginRead(gameSelect);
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
        if (!current()) return;
        const rows = obtainingData.items || [];
        obtainingSelect.innerHTML = `<option value="">Выберите способ получения</option>` + rows.map((row) =>
          `<option value="${esc(row.id)}">${esc(row.name)}</option>`).join("");
        obtainingSelect.disabled = !rows.length;
        renderOptionFields(optionsData.items || []);
        if (!rows.length) toast("Для категории не найден способ получения.");
      } catch (error) {
        if (!current()) return;
        resetCatalogSelect(obtainingSelect, "Не удалось загрузить способы получения");
        resetOptionFields(`Не удалось загрузить параметры: ${error.message || "ошибка каталога"}`);
        toast(error.message);
      }
      updateTemplateAvailability();
    });
    obtainingSelect.addEventListener("change", async () => {
      const current = beginRead(gameSelect);
      resetDataFields(obtainingSelect.value ? "Загружаем обязательные поля товара…" : "");
      updateTemplateAvailability();
      if (!obtainingSelect.value || !categorySelect.value) return;
      try {
        const categoryId = encodeURIComponent(categorySelect.value);
        const obtainingId = encodeURIComponent(obtainingSelect.value);
        const mode = encodeURIComponent(listingMode.value);
        const data = await api(`/api/listing-catalog/categories/${categoryId}/data-fields?obtaining_id=${obtainingId}&mode=${mode}`);
        if (!current()) return;
        renderDataFields(data.items || []);
      } catch (error) {
        if (!current()) return;
        resetDataFields(`Не удалось загрузить обязательные поля: ${error.message || "ошибка каталога"}`);
        updateTemplateAvailability();
        toast(error.message || "Не удалось загрузить обязательные поля товара.");
      }
    });
    listingMode.addEventListener("change", () => {
      beginRead(gameSelect);
      document.getElementById("listing-game-search-btn").disabled = false;
      resetCatalogSelect(gameSelect, "Найдите игру заново для выбранного режима");
      resetCatalogSelect(categorySelect, "Сначала выберите игру");
      resetCatalogSelect(obtainingSelect, "Сначала выберите категорию");
      resetOptionFields();
      resetDataFields();
      updateTemplateAvailability();
    });
    templateButton.addEventListener("click", async () => {
      if (templateLoading || templateButton.disabled) return;
      const signature = () => JSON.stringify([listingMode.value, gameSelect.value, categorySelect.value,
        obtainingSelect.value, selectedOptionIds().sort()]);
      const selection = signature();
      templateLoading = true;
      updateTemplateAvailability();
      try { await downloadListingTemplate(listingMode.value, selectedOptionIds(), {}, () => signature() === selection); }
      finally { templateLoading = false; if (gameSelect.isConnected !== false) updateTemplateAvailability(); }
    });
    document.getElementById("listing-upload").addEventListener("click", uploadListingWorkbook);
  }
  loadItems();
}

export function paintItems() {
  const container = document.getElementById("items-results");
  if (!container) return;
  const bulkOpen = Boolean(container.querySelector(".studio-bulk-menu")?.open);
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
  const canCost = state.bootstrap.dashboard.features.includes("profit");
  const canSelect = canBulk || canPromote || canCost;
  const cards = items.map((item) => `
    <article class="product-card">
      ${canSelect ? `<label class="item-select"><input type="checkbox" data-select-item="${esc(item.id)}" ${state.selectedItemIds.has(item.id) ? "checked" : ""} ${!state.selectedItemIds.has(item.id) && state.selectedItemIds.size >= 50 ? "disabled" : ""}> Выбрать для массового действия</label>` : ""}
      <div class="product-title-row">${productMark(item)}<div class="product-title">${esc(item.name)}</div><div class="product-price">${money(item.price)}</div></div>
      ${isLowData() && productPhotoUrl(item) ? `<div><button type="button" class="btn btn-quiet" data-show-item-photo="${esc(item.id)}">Показать фото</button></div>` : ""}
      <div class="product-meta"><span class="tag ${statusClass(item.status)}">${esc(statusName(item.status))}</span><span>◉ ${item.views == null ? "Просмотры: нет данных" : `${number(item.views)} просмотров`}</span><span>↗ ${item.deals == null ? "Сделки: нет данных" : `${number(item.deals)} сделок`}</span>${item.favorite ? "<span class='tag good'>Избранное</span>" : ""}</div>
      <details class="studio-card-details"><summary>Детали и управление товаром</summary><div class="product-foot"><span>ID: ${esc(item.id)}</span><span>Создан: ${date(item.created_at)}</span></div>
      <div class="product-foot"><span>Опубликован: ${date(item.published_at)}</span><span>${esc(item.folder || "Без папки")}</span></div>
      ${item.tags?.length ? `<div class="product-foot">${item.tags.map((tag) => `<span class="tag">${esc(tag)}</span>`).join(" ")}</div>` : ""}
      <details class="item-organizer"><summary>Мои метки товара · папка, теги, заметка</summary><p class="muted">Это ваши внутренние метки только в Mini App. Они не меняют объявление Playerok и не видны покупателям. Папка — одна группа (например, «Аккаунты»). Теги — несколько коротких признаков через запятую (например, «PUBG, UC, готов к выдаче»); по ним можно найти товар поиском. Заметка — личное напоминание.</p>
        <div class="bulk-form"><input class="field" data-org-folder list="item-folder-suggestions" maxlength="40" value="${esc(item.folder || "")}" placeholder="Папка, например Аккаунты">
        <input class="field" data-org-tags maxlength="384" value="${esc((item.tags || []).join(", "))}" placeholder="Например: PUBG, UC, готов к выдаче (до 12)"></div>
        <textarea class="field" data-org-note rows="2" maxlength="300" placeholder="Личная заметка">${esc(item.note || "")}</textarea>
        <label class="muted" style="display:flex;align-items:center;gap:8px;margin:8px 0"><input type="checkbox" data-org-favorite ${item.favorite ? "checked" : ""}> В избранном</label>
        <button class="btn btn-quiet" data-org-save="${esc(item.id)}">Сохранить организацию</button>
      </details>
      ${item.quantity_listing ? '<div class="muted">Цена за минимальный заказ. Измените её напрямую в Playerok.</div>' : canEditPrice && item.price != null ? `<div class="price-editor"><input class="field price-input" id="price-${esc(item.id)}" type="number" min="1" max="1000000000" step="1" value="${esc(item.price)}" aria-label="Новая цена"><button class="btn" data-price-save="${esc(item.id)}">Поставить цену</button></div>` : ""}
      ${state.bootstrap.dashboard.features.includes("profit") ? `<div class="price-editor"><input class="field" data-item-cost="${esc(item.id)}" type="number" min="0" max="1000000000000" step="0.01" value="${item.cost_price == null ? "" : esc(item.cost_price)}" placeholder="Себестоимость закупки, ₽"><button class="btn btn-quiet" data-cost-save="${esc(item.id)}">Сохранить себестоимость</button></div><div class="muted">Здесь укажите, сколько вам обошёлся именно этот товар (закупка/создание), а не цену продажи. Сумма действует с момента сохранения для новых продаж с подтверждённой датой. Пустое поле удаляет только настройку, а не историю.</div>` : ""}
      <div class="action-row"><button class="btn btn-quiet" data-item-stats="${esc(item.id)}">Отзывы и рейтинг товара</button><button class="btn btn-quiet" data-card-review="${esc(item.id)}">Анализ текста карточки</button>${item.status === "APPROVED" ? `<button class="btn btn-quiet" data-promotion-options="${esc(item.id)}">Стоимость поднятия</button>` : ""}</div><div class="operation-result" data-item-stats-box="${esc(item.id)}"></div><div class="operation-result" data-card-review-box="${esc(item.id)}"></div><div class="operation-result" data-promotion-box="${esc(item.id)}"></div></details>
    </article>`).join("");
  container.innerHTML = `
    <div class="section-head" style="margin-top:0"><div class="section-title">Каталог <span class="section-note">${state.items.length} загружено${totalText}</span></div><button id="refresh-items" class="btn btn-quiet">Обновить</button></div>
    ${canSelect ? `<details class="panel studio-bulk-menu" ${bulkOpen ? "open" : ""}><summary>Массовые действия <span class="studio-count" data-selection-count>${number(state.selectedItemIds.size)}</span></summary>` : ""}
    ${canCost ? `<details class="panel bulk-toolbar studio-bulk-details"><summary class="section-title">Себестоимость нескольких товаров · <span data-selection-count>${number(state.selectedItemIds.size)}</span></summary>
      <p>Выбрано: <span data-selection-count>${number(state.selectedItemIds.size)}</span>. До 20 карточек за раз. Укажите общую сумму за единицу или загрузите отдельные суммы по ID.</p>
      <input class="field" id="cost-common" inputmode="decimal" placeholder="Себестоимость каждого выбранного товара, ₽">
      <button class="btn btn-quiet" id="cost-selection">Проверить выбранные</button>
      <p class="muted">Файл UTF-8 без заголовка. Каждая строка — ID товара и сумма через точку с запятой или табуляцию. Файл используется вместо выбора.</p>
      <input type="file" id="cost-file" accept=".csv,.tsv,.txt"><button class="btn btn-quiet" id="cost-import">Проверить файл</button>
      <div id="cost-result"></div></details>` : ""}
    ${canBulk ? `<details class="panel bulk-toolbar studio-bulk-details"><summary class="section-title">Массовое управление · <span data-selection-count>${number(state.selectedItemIds.size)}</span></summary><div class="muted">Можно выбрать до 50 своих карточек за один пакет. Переключайте страницы — выбранные товары остаются отмеченными. Сначала бот покажет, что именно изменится; запись начнётся только после подтверждения, каждый товар перепроверяется.</div><div class="muted" style="margin-top:7px">Выбрано: <strong><span data-selection-count>${number(state.selectedItemIds.size)}</span> / 50</strong></div><div class="bulk-form"><select id="bulk-field" class="field select-field"><option value="price">Цена</option><option value="name">Название</option><option value="description">Описание</option></select><input id="bulk-value" class="field" type="text" maxlength="10000" placeholder="Новое значение"><button id="bulk-preview" class="btn" ${state.selectedItemIds.size === 0 ? "disabled" : ""}>Предпросмотр изменений</button></div><div id="bulk-preview-box" class="operation-result"></div></details>` : ""}
    ${canPromote ? `<details class="panel bulk-toolbar studio-bulk-details"><summary class="section-title">Массовое продвижение карточек · <span data-selection-count>${number(state.selectedItemIds.size)}</span></summary><p class="muted">Выберите до 50 активных карточек выше. Бот найдёт общий тариф, покажет стоимость по каждой карточке и общую сумму. Доступен только расчёт. Покупка отключена.</p><div class="muted">Выбрано: <strong><span data-selection-count>${number(state.selectedItemIds.size)}</span> / 50</strong></div><button id="bulk-promotion-preview" class="btn" ${state.selectedItemIds.size === 0 ? "disabled" : ""}>Проверить тарифы и сумму</button><div id="bulk-promotion-box" class="operation-result"></div></details>` : ""}
    ${canSelect ? "</details>" : ""}
    <datalist id="item-folder-suggestions">${state.itemFolders.map((folder) => `<option value="${esc(folder)}"></option>`).join("")}</datalist>
    ${cards ? `<div class="product-list">${cards}</div>` : `<div class="empty-state"><div class="empty-icon">▦</div>${needle ? "На текущей странице совпадений нет. Переключите страницу или очистите поиск." : "На этой странице карточек нет."}</div>`}
    <div class="pager"><button id="prev-page" class="btn btn-quiet" ${!state.itemsMeta || !state.itemsMeta.has_previous ? "disabled" : ""}>← Назад</button><span class="muted">Страница ${state.itemsMeta ? state.itemsMeta.page : state.itemPage}</span><button id="next-page" class="btn" ${!state.itemsMeta || !state.itemsMeta.has_next ? "disabled" : ""}>Далее →</button></div>
    <details class="panel studio-other-actions"><summary>Как работает очередь цен</summary><p class="muted">Изменения выполняются по одному. Перед записью бот перечитывает цену на Playerok; если вы уже поменяли её вручную, устаревший запрос отменится, а не затрёт новое значение. Это не платная услуга и не комиссия. Статус — раздел «Автоматизации → Смены цен».</p></details>`;
  container.querySelectorAll("[data-item-photo]").forEach(watchPhoto);
  container.querySelectorAll("[data-show-item-photo]").forEach(button => button.addEventListener("click", () => {
    const item = items.find(row => String(row.id) === button.dataset.showItemPhoto);
    const mark = button.closest(".product-card")?.querySelector(".studio-product-mark");
    const url = item && productPhotoUrl(item);
    if (!mark || !url || !mark.isConnected || mark.querySelector("[data-item-photo]")) return;
    mark.insertAdjacentHTML("beforeend", productPhoto(url));
    const image = mark.querySelector("[data-item-photo]");
    if (image) watchPhoto(image);
    button.hidden = true;
  }));
  document.getElementById("prev-page").addEventListener("click", () => { state.itemPage = Math.max(1, state.itemPage - 1); loadItems(); });
  document.getElementById("next-page").addEventListener("click", () => { state.itemPage += 1; loadItems(); });
  document.getElementById("refresh-items").addEventListener("click", () => loadItems());
  container.querySelectorAll("[data-select-item]").forEach((checkbox) => checkbox.addEventListener("change", () => {
    if (checkbox.checked) {
      if (state.selectedItemIds.size >= 50) { checkbox.checked = false; toast("Можно выбрать не более 50 товаров."); return; }
      state.selectedItemIds.add(checkbox.dataset.selectItem);
    } else state.selectedItemIds.delete(checkbox.dataset.selectItem);
    const count = state.selectedItemIds.size;
    container.querySelectorAll("[data-selection-count]").forEach(label => { label.textContent = number(count); });
    container.querySelectorAll("[data-select-item]").forEach(input => {
      input.disabled = !input.checked && count >= 50;
    });
    for (const id of ["bulk-preview", "bulk-promotion-preview"]) {
      const button = document.getElementById(id);
      if (button) button.disabled = count === 0;
    }
    // Disconnect results tied to the old selection so late previews stay hidden.
    for (const id of ["bulk-preview-box", "bulk-promotion-box", "cost-result"]) {
      const result = document.getElementById(id);
      if (result) result.replaceWith(result.cloneNode(false));
    }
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
    if (!field.checkValidity()) { toast("Проверьте сумму до копеек."); return; }
    if (!raw && !window.confirm("Удалить себестоимость этой карточки?")) return;
    const cost = raw === "" ? null : Number(raw);
    if (cost !== null && (!Number.isFinite(cost) || cost < 0)) { toast("Введите себестоимость в рублях — неотрицательное число."); return; }
    if (cost !== null && !window.confirm("Сохранить сумму для новых продаж и применить к прошлым продажам этой карточки без себестоимости или с общей настройкой? Ручные суммы и суммы по версии товара сохранятся.")) return;
    button.disabled = true;
    try {
      const saved = await api(`/api/items/${encodeURIComponent(button.dataset.costSave)}/cost`, { method: "PATCH", body: { cost_price: cost } });
      const item = state.items.find((row) => row.id === button.dataset.costSave);
      if (item) item.cost_price = saved.cost_price;
      toast(saved.message || "Себестоимость сохранена.");
    } catch (error) { toast(error.message); }
    finally { button.disabled = false; }
  }));
  document.getElementById("cost-selection")?.addEventListener("click", () => previewCosts(false));
  document.getElementById("cost-import")?.addEventListener("click", () => previewCosts(true));
  const bulkPreview = document.getElementById("bulk-preview");
  if (bulkPreview) bulkPreview.addEventListener("click", createBulkPreview);
  const bulkPromotionPreview = document.getElementById("bulk-promotion-preview");
  if (bulkPromotionPreview) bulkPromotionPreview.addEventListener("click", createBulkPromotionPreview);
  container.querySelectorAll("[data-item-stats]").forEach((button) => button.addEventListener("click", async () => {
    const box = container.querySelector(`[data-item-stats-box="${CSS.escape(button.dataset.itemStats)}"]`);
    if (!box) return;
    button.disabled = true; box.innerHTML = `<div class="muted">Проверяем сохранённые отзывы по сделкам…</div>`;
    try {
      const stats = await api(`/api/items/${encodeURIComponent(button.dataset.itemStats)}/testimonial-stats`);
      if (stats.available === false) {
        box.textContent = "В синхронизированной истории нет опубликованных отзывов, связанных с этой карточкой. Данные Playerok могут быть неполными.";
        return;
      }
      box.innerHTML = `<div class="kpi-grid">${metric("Опубликованных отзывов", stats.reviews_count == null ? "Нет данных" : number(stats.reviews_count))}${metric("Средняя оценка", stats.rating == null ? "Нет оценок" : `${Number(stats.rating).toFixed(2)} / 5`)}</div><div class="muted">По синхронизированной истории сделок этой карточки. Оценок: ${number(stats.ratings_count)}. Данные могут быть неполными.</div>`;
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
    button.disabled = true; box.innerHTML = '<div class="muted">Проверяем стоимость продвижения карточки…</div>';
    const current = beginRead(box);
    try {
      const data = await api(`/api/items/${encodeURIComponent(itemId)}/promotion-options`);
      if (!current()) return;
      box.innerHTML = renderPromotionQuote(data, itemId);
    } catch (error) { if (current()) box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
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

/** A quote panel, not a list of purchase products. Group display-equivalent
 * entries while retaining every distinct price/period/price-range condition. */
export function renderPromotionQuote(data, itemId) {
  const opts = Array.isArray(data?.options) ? data.options : [];
  const typeLabels = { DEFAULT: "Базовый статус", PREMIUM: "Premium", VIP: "VIP", CUSTOM: "Особый статус" };
  const knownNumber = raw => (typeof raw === "number" || (typeof raw === "string" && raw.trim() !== ""))
    && Number.isFinite(Number(raw)) && Number(raw) >= 0 ? Number(raw) : null;
  const groups = new Map();
  for (const option of opts) {
    if (!option || typeof option !== "object") continue;
    const type = String(option.type || "").trim().toUpperCase();
    const name = String(option.name || "").trim();
    const label = name || typeLabels[type] || "Статус продвижения";
    const key = JSON.stringify([type, label]);
    const price = knownNumber(option.price);
    const free = option.is_free === true;
    const period = knownNumber(option.period_days);
    const min = knownNumber(option.min_item_price), max = knownNumber(option.max_item_price);
    const quoteKey = JSON.stringify([free, free ? 0 : price, period, min, max]);
    if (!groups.has(key)) groups.set(key, {label, quotes: new Map()});
    const group = groups.get(key);
    if (group.quotes.has(quoteKey)) continue;
    const conditions = [];
    if (period !== null && period > 0) conditions.push(`Срок: ${number(period)} дн.`);
    if (min !== null && max !== null) conditions.push(`При цене товара ${money(min)}–${money(max)}`);
    else if (min !== null) conditions.push(`При цене товара от ${money(min)}`);
    else if (max !== null) conditions.push(`При цене товара до ${money(max)}`);
    group.quotes.set(quoteKey, {price: free ? "Бесплатно" : price === null ? "Цена неизвестна" : money(price), conditions});
  }
  const rows = Array.from(groups.values()).map(group => `<section class="section-spaced promotion-quote"><div class="section-title">${esc(group.label)}</div>${Array.from(group.quotes.values()).map(quote =>
    `<div class="metric-row"><span class="muted">${esc(quote.conditions.join(" · ") || "По данным Playerok")}</span><strong>${esc(quote.price)}</strong></div>`).join("")}</section>`).join("");
  return `<div class="${rows ? "success-panel" : "muted"}">Стоимость поднятия · ${esc(data?.item_name || itemId)} · цена товара ${money(data?.item_price)}</div>
    ${rows || '<div class="empty-state">Playerok не вернул стоимость для этой карточки.</div>'}
    <p class="muted">${esc(data?.note || "Справочная стоимость, покупка недоступна.")}</p>`;
}

export async function createBulkPreview() {
  const box = document.getElementById("bulk-preview-box");
  const field = document.getElementById("bulk-field")?.value || "price";
  const value = document.getElementById("bulk-value")?.value ?? "";
  if (!state.selectedItemIds.size || !String(value).trim()) { toast("Выберите товары и укажите новое значение."); return; }
  if (box) box.innerHTML = `<div class="muted">Проверяем выбранные карточки…</div>`;
  try {
    const result = await api("/api/bulk/preview", { method: "POST", body: { item_ids: Array.from(state.selectedItemIds), field, value } });
    if (box?.isConnected === false) return;
    if (!result.ready) { if (box) box.innerHTML = `<div class="error-panel">${esc(result.message)}</div>`; return; }
    if (box) {
      box.innerHTML = `<div class="preview-copy">${esc(result.preview).replace(/\n/g, "<br>")}</div><div class="action-row"><button id="bulk-confirm" class="btn">Подтвердить изменения</button><button id="bulk-cancel" class="btn btn-quiet">Закрыть</button></div>`;
      document.getElementById("bulk-confirm").addEventListener("click", () => runBulkConfirm(result.confirmation_token, box));
      document.getElementById("bulk-cancel").addEventListener("click", () => { box.innerHTML = `<div class="muted">Предпросмотр закрыт. Товары не изменены.</div>`; });
    }
  } catch (error) { if (box) box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

export async function createBulkPromotionPreview() {
  const box = document.getElementById("bulk-promotion-box");
  if (!box || !state.selectedItemIds.size) return;
  box.innerHTML = `<div class="muted">Проверяем активные карточки, тарифы и баланс…</div>`;
  try {
    const data = await api("/api/items/promotion/bulk/preview", {
      method: "POST", body: { item_ids: Array.from(state.selectedItemIds) },
    });
    if (box.isConnected === false) return;
    if (!Array.isArray(data.options) || !data.options.length) {
      box.innerHTML = `<div class="error-panel">Общий тариф для выбранных карточек не найден.</div>`;
      return;
    }
    const options = data.options;
    const optionRows = options.map((option) => `<option value="${esc(option.id)}">${esc(option.name)}${option.period_days ? ` · ${number(option.period_days)} дн.` : ""} · всего ${money(option.total_price)}</option>`).join("");
    box.innerHTML = `<div class="muted">${esc(data.note || "Доступен только расчёт.")}</div><label class="field-label">Общий тариф<select id="bulk-promotion-option" class="field select-field">${optionRows}</select></label><div id="bulk-promotion-details" class="preview-copy"></div>`;
    const select = document.getElementById("bulk-promotion-option");
    const details = document.getElementById("bulk-promotion-details");
    const renderDetails = () => {
      const option = options.find((row) => row.id === select.value);
      if (!option) return;
      details.innerHTML = `<strong>Ориентировочно ${money(option.total_price)}</strong>\n${option.items.map((row) => `${esc(row.name)} — ${money(row.price)}`).join("\n")}`;
    };
    select.addEventListener("change", renderDetails);
    renderDetails();
  } catch (error) {
    box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`;
  }
}

export async function runBulkConfirm(token, box) {
  if (!token || !box) return;
  box.innerHTML = `<div class="muted">Создаём задание…</div>`;
  try {
    const job = await api("/api/bulk/confirm", { method: "POST", body: { confirmation_token: token } });
    await pollJob(job.job_id, box, "Массовое изменение");
    state.selectedItemIds.clear();
    await loadItems();
  } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

export async function loadItems() {
  const container = document.getElementById("items-results");
  if (!container) return;
  const current = beginRead(container);
  if (container) container.innerHTML = `<section class="panel loading-card"><div class="skeleton-stack" aria-hidden="true"><div class="skeleton skeleton-line"></div><div class="skeleton skeleton-line"></div><div class="skeleton skeleton-line short"></div></div><div class="loading-title">Синхронизируем каталог</div><div class="muted">Запрашиваем данные Playerok</div></section>`;
  try {
    const [data, organization] = await Promise.all([
      api(`/api/items?status=${encodeURIComponent(state.itemStatus)}&page=${state.itemPage}`),
      api("/api/items/organization").catch(() => ({ folders: [] })),
    ]);
    if (!current()) return;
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
  } catch (error) { if (current()) showError(container, error.message); }
}

export async function previewCosts(fromFile) {
  const box = document.getElementById("cost-result");
  box.textContent = "Проверяем товары и себестоимость…";
  try {
    let items;
    if (fromFile) {
      const file = document.getElementById("cost-file").files?.[0];
      if (!file || file.size > 16384) throw new Error("Выберите файл до 16 КБ.");
      items = (await file.text()).trim().split(/\r?\n/).map(line => {
        const fields = line.split(/[;\t]/);
        if (fields.length !== 2) throw new Error("Ожидается ID и сумма в каждой строке.");
        return { id: fields[0].trim(), cost_price: fields[1].trim() };
      });
    } else {
      const amount = document.getElementById("cost-common").value.trim();
      items = Array.from(state.selectedItemIds, id => ({ id, cost_price: amount }));
    }
    if (!items.length || items.length > 20) throw new Error("Укажите от 1 до 20 товаров.");
    if (box.isConnected === false) return;
    const data = await api("/api/items/costs/preview", { method: "POST", body: { items }, timeoutMs: 60000 });
    if (box.isConnected === false) return;
    box.innerHTML = data.items.map(row => `<p>${esc(row.name)} · ID ${esc(row.id)}<br>
      ${row.old_cost == null ? "Не задана" : money(row.old_cost)} → ${money(row.cost_price)}</p>`).join("") +
      `<p class="muted">Суммы действуют для новых продаж с подтверждённой датой и исправляют прошлые продажи выбранных карточек без себестоимости или с общей настройкой. Ручные суммы и суммы по версии товара сохранятся.</p><button id="cost-apply" class="btn">Сохранить себестоимость · ${number(data.items.length)}</button>`;
    document.getElementById("cost-apply").addEventListener("click", async () => {
      box.textContent = "Сохраняем…";
      try {
        const result = await api("/api/items/costs/confirm", { method: "POST", body: { confirmation_token: data.confirmation_token } });
        for (const row of data.items) {
          const item = state.items.find(item => item.id === row.id);
          if (item) item.cost_price = row.cost_price;
        }
        state.selectedItemIds.clear();
        paintItems();
        toast(`Себестоимость сохранена для ${number(result.saved)} товаров.`);
      } catch (error) { box.textContent = error.message; }
    });
  } catch (error) { box.textContent = error.message; }
}
