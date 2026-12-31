/** Личные виды каталога: только просмотр первой страницы явного магазина. */
import { api, beginRead, esc, pageHeader, state, statusName, view } from "./core.js?v=145";

const labels = { ALL: "Все статусы", APPROVED: "Активные", DRAFT: "Черновики", EXPIRED: "Истёкшие",
  SOLD: "Проданные", PENDING_APPROVAL: "На проверке", PENDING_MODERATION: "Модерация",
  DECLINED: "Отклонённые", BLOCKED: "Заблокированные" };
const knownStatus = status => typeof status === "string" && Object.prototype.hasOwnProperty.call(labels, status);
const integer = (value, min, max) => Number.isSafeInteger(value) && value >= min && value <= max;

export function catalogViewStore() {
  const dashboard = state.bootstrap?.dashboard;
  if (dashboard?.catalog_saved_views_available !== true || !Array.isArray(dashboard.features)
      || !dashboard.features.includes("items_list") || !Array.isArray(dashboard.connections)) return null;
  const active = dashboard.connections.filter(row => row?.active === true);
  if (active.length !== 1 || active[0].status !== "active" || !integer(active[0].id, 1, Number.MAX_SAFE_INTEGER)) return null;
  return active[0];
}

function clearLegacyCatalog() {
  state.selectedItemIds.clear();
  state.relistPreview = null;
  state.recreatePreview = "";
  state.items = [];
  state.itemsMeta = null;
  state.itemPage = 1;
  state.itemQuery = "";
  state.itemFolderFilter = "";
  state.itemFolders = [];
}

function checkedSlot(row) {
  return row && integer(row.slot, 1, 5) && integer(row.revision, 0, Number.MAX_SAFE_INTEGER)
    && ((row.status === null && row.favorites_only === null)
      || (row.revision > 0 && knownStatus(row.status) && typeof row.favorites_only === "boolean"));
}

function projectSlot(row) {
  return { slot: row.slot, revision: row.revision, status: row.status, favorites_only: row.favorites_only };
}

function slotLabel(row) {
  return `Вид ${row.slot} · ${row.status === null ? "пусто" : labels[row.status] + (row.favorites_only ? " · избранное" : "")}`;
}

export function renderBoundCatalog(data, slot) {
  const rows = data.items;
  return `<h3 class="section-title">${esc(slotLabel(slot))}</h3>
    <p class="muted">Только первая страница · загружено ${esc(data.loaded_count)}, показано ${rows.length}.
    ${data.has_next ? "Сервер сообщает о следующих страницах; они не проверены." : "Сервер не сообщил о следующей странице; покрытие ограничено первой страницей."}
    ${slot.favorites_only ? "Избранное фильтруется только на этой странице." : ""}
    Отсутствие совпадений здесь не означает отсутствие товара во всём каталоге. Управление товарами недоступно в этом режиме.</p>
    ${rows.length ? rows.map(row => `<article class="crm-card"><strong>${esc(row.name)}</strong><div class="muted">${esc(statusName(row.status))}${row.favorite ? " · Избранное" : ""}</div></article>`).join("") : '<p class="muted">На первой странице совпадений нет.</p>'}`;
}

function checkedPage(data, cid, slot) {
  return data?.version === 1 && data.connection_id === cid && data.status === slot.status
    && data.favorites_only === slot.favorites_only && data.coverage === "first_page_only"
    && data.read_only === true && data.page === 1 && data.page_size === 24
    && integer(data.loaded_count, 0, 24) && typeof data.has_next === "boolean"
    && Array.isArray(data.items) && data.items.length <= data.loaded_count
    && data.items.every(row => row && typeof row.name === "string"
      && (knownStatus(row.status) && row.status !== "ALL" || row.status === "UNKNOWN")
      && typeof row.favorite === "boolean" && (slot.status === "ALL" || row.status === slot.status)
      && (!slot.favorites_only || row.favorite === true));
}

/** The whole catalog surface is replaced: no legacy action controls or result IDs remain. */
export function renderCatalogViews(onClose) {
  const store = catalogViewStore();
  if (!store) return;
  const cid = store.id;
  const initialStatus = knownStatus(state.itemStatus) ? state.itemStatus : "ALL";
  const initialFavorite = state.itemFavoritesOnly === true;
  clearLegacyCatalog();
  view.innerHTML = `${pageHeader("Каталог", "Личные виды", "Только просмотр · первая страница")}
    <section id="catalog-views-panel" class="panel section-spaced">
      <div class="action-row"><button id="catalog-views-close" class="btn btn-quiet" type="button">Вернуться в каталог</button></div>
      <p class="muted">Магазин: ${esc(store.label || "Аккаунт Playerok")}. Пять личных ячеек. Сохраняются только статус и избранное; папка, поиск, товары и выбор не сохраняются. Для просмотра используется сохранённая версия вида. Этот режим ничего не меняет на Playerok.</p>
      <label class="field-label">Личный вид<select id="catalog-view-slot" class="field select-field" disabled></select></label>
      <label class="field-label">Статус<select id="catalog-view-status" class="field select-field" disabled>${Object.entries(labels).map(([value, label]) => `<option value="${value}">${esc(label)}</option>`).join("")}</select></label>
      <label class="field-label"><input id="catalog-view-favorite" type="checkbox" disabled> Только избранное</label>
      <div class="action-row">
        <button id="catalog-view-save" class="btn btn-quiet" type="button" disabled>Сохранить вид</button>
        <button id="catalog-view-delete" class="btn btn-quiet" type="button" disabled>Удалить вид</button>
        <button id="catalog-view-apply" class="btn" type="button" disabled>Показать сохранённый вид</button>
        <button id="catalog-view-reload" class="btn btn-quiet" type="button">Обновить виды</button>
      </div>
      <p id="catalog-view-message" class="muted" role="status" aria-live="polite"></p>
      <div id="catalog-view-results" aria-live="polite"></div>
    </section>`;
  const panel = document.getElementById("catalog-views-panel");
  const slotSelect = document.getElementById("catalog-view-slot");
  const status = document.getElementById("catalog-view-status");
  const favorite = document.getElementById("catalog-view-favorite");
  const save = document.getElementById("catalog-view-save");
  const remove = document.getElementById("catalog-view-delete");
  const apply = document.getElementById("catalog-view-apply");
  const reload = document.getElementById("catalog-view-reload");
  const message = document.getElementById("catalog-view-message");
  const results = document.getElementById("catalog-view-results");
  const read = beginRead(panel);
  const current = () => read() && catalogViewStore()?.id === cid;
  const path = `/api/items/saved-views?connection_id=${encodeURIComponent(cid)}`;
  let slots = [], busy = false, selected = 1;
  const selectedSlot = () => slots.find(row => row.slot === selected);
  const updateControls = () => {
    const slot = selectedSlot();
    slotSelect.disabled = busy || !slots.length;
    status.disabled = favorite.disabled = save.disabled = busy || !slot;
    remove.disabled = apply.disabled = busy || !slot || slot.status === null;
    reload.disabled = busy;
  };
  const selectSlot = () => {
    const slot = selectedSlot();
    slotSelect.value = String(selected);
    status.value = slot?.status ?? initialStatus;
    favorite.checked = slot?.favorites_only ?? initialFavorite;
    results.textContent = "";
    updateControls();
  };
  const paintSlots = () => {
    slotSelect.innerHTML = slots.map(row => `<option value="${row.slot}">${esc(slotLabel(row))}</option>`).join("");
    selectSlot();
  };
  const run = async (fn, clearOnError = false) => {
    if (busy || !current()) return;
    busy = true;
    message.textContent = "";
    results.textContent = "";
    updateControls();
    try { await fn(); }
    catch (error) {
      if (current()) {
        if (clearOnError) { slots = []; paintSlots(); }
        message.textContent = `${error.message || "Не удалось выполнить запрос."} ${clearOnError ? "Обновите виды перед повтором." : ""}`;
      }
    } finally {
      if (current()) { busy = false; updateControls(); }
    }
  };
  const refresh = () => run(async () => {
    message.textContent = "Загружаем личные виды…";
    const data = await api(path);
    if (!current()) return;
    if (data.version !== 1 || data.connection_id !== cid || !Array.isArray(data.slots)
      || data.slots.length !== 5 || !data.slots.every(checkedSlot)
      || new Set(data.slots.map(row => row.slot)).size !== 5) throw new Error("Некорректные данные видов.");
    slots = data.slots.map(projectSlot).sort((a, b) => a.slot - b.slot);
    paintSlots();
    message.textContent = "Выберите ячейку.";
  }, true);
  const persist = deleting => run(async () => {
    const slot = selectedSlot();
    if (!slot || (!deleting && !knownStatus(status.value))) return;
    const payload = { version: 1, slot: slot.slot, revision: slot.revision,
      status: deleting ? null : status.value, favorites_only: deleting ? null : favorite.checked === true };
    const data = await api(path, { method: "POST", body: payload });
    if (!current()) return;
    if (data.version !== 1 || data.connection_id !== cid || !checkedSlot(data.saved) || data.saved.slot !== slot.slot
      || data.saved.status !== payload.status || data.saved.favorites_only !== payload.favorites_only
      || ![slot.revision, slot.revision + 1].includes(data.saved.revision)) throw new Error("Некорректный ответ сохранения.");
    slots = slots.map(row => row.slot === slot.slot ? projectSlot(data.saved) : row);
    paintSlots();
    message.textContent = deleting ? "Вид удалён." : "Вид сохранён.";
  }, true);
  slotSelect.addEventListener("change", () => {
    if (busy || !current()) return;
    selected = Number(slotSelect.value);
    selectSlot();
    message.textContent = "";
  });
  save.addEventListener("click", () => { void persist(false); });
  remove.addEventListener("click", () => { void persist(true); });
  reload.addEventListener("click", () => { void refresh(); });
  apply.addEventListener("click", () => { void run(async () => {
    const slot = selectedSlot();
    if (!slot || slot.status === null) return;
    clearLegacyCatalog();
    message.textContent = "Читаем первую страницу выбранного магазина…";
    const data = await api(`/api/items/bound-page?connection_id=${encodeURIComponent(cid)}&status=${encodeURIComponent(slot.status)}&favorites_only=${slot.favorites_only}`);
    if (!current()) return;
    if (!checkedPage(data, cid, slot)) throw new Error("Некорректный ответ каталога.");
    results.innerHTML = renderBoundCatalog(data, slot);
    message.textContent = "Сохранённый вид открыт только для просмотра.";
  }); });
  document.getElementById("catalog-views-close").addEventListener("click", () => {
    if (!current()) return;
    clearLegacyCatalog();
    onClose();
  });
  void refresh();
}
