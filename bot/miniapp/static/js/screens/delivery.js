/** Экран «Автовыдача».
 *
 * Вынесено из монолитного app.js (P1-05); поведение не менялось.
 */
import { api, beginRead, date, esc, number, pageHeader, state, toast, view } from "../core.js?v=266";
import { manualStockPlan } from "../stock-planning.js?v=266";

const variantFields = { platform: "Платформа (STEAM)", region: "Регион (KZ)",
  denomination: "Номинал (4000)", currency: "Валюта номинала (KZT)" };

function variantInputs(source, label) {
  return `<fieldset><legend>${label}</legend>${Object.entries(variantFields).map(([key, title]) =>
    `<input id="variant-${source}-${key}" class="field" maxlength="32" autocomplete="off" placeholder="${title}" aria-label="${label} · ${title}">`).join("")}</fieldset>`;
}

function readVariant(source) {
  return Object.fromEntries(Object.keys(variantFields).map(key =>
    [key, document.getElementById(`variant-${source}-${key}`)?.value.trim() || ""]));
}

export function renderDelivery() {
  const features = new Set(state.bootstrap.dashboard.features || []);
  view.innerHTML = `${pageHeader("Выполнение заказов", "Автовыдача", "Зашифрованные шаблоны для цифровых товаров и контроль неуспешных отправок.")}
    ${features.has("auto_delivery") ? `
      <div class="section-head"><div class="section-title">Требуют внимания</div><div class="section-note">ошибка, неизвестный исход, отмена</div></div>
      <section class="panel delivery-queue"><div id="delivery-attention"><div class="skeleton skeleton-line" aria-hidden="true"></div><div class="skeleton skeleton-line short" aria-hidden="true"></div></div></section>
      <div class="section-head"><div class="section-title">Шаблоны</div><button id="delivery-refresh" class="btn btn-quiet">Обновить</button></div>
      <section class="panel"><div id="delivery-templates"><div class="skeleton skeleton-line" aria-hidden="true"></div><div class="skeleton skeleton-line short" aria-hidden="true"></div></div></section>
      <details class="panel studio-card-details" id="delivery-template-setup">
        <summary class="section-title">Новый шаблон выдачи</summary>
        <p class="muted">Укажите ID одного товара, * для общего шаблона на все товары или name:часть названия для правила на каждую карточку, в названии которой встречается эта часть. Например, name:аккаунт охватит все объявления со словом «аккаунт» (в том числе новые, если название совпадёт), а не одну карточку. Это широкое правило — проверьте список совпадений перед использованием. Чтобы настроить ровно один товар — используйте его ID. Содержимое хранится в защищённом хранилище секретов в зашифрованном виде и не показывается после сохранения.</p>
        <input id="delivery-item-id" class="field" maxlength="128" placeholder="ID товара, * или name:часть названия" aria-label="ID или правило товара">
        <textarea id="delivery-payload" class="field" rows="4" maxlength="8000" placeholder="Текст, инструкция, ссылка или данные для покупателя" aria-label="Содержимое шаблона" style="margin-top:9px"></textarea>
        <button id="delivery-save" class="btn" style="width:100%;margin-top:9px">Сохранить зашифрованный шаблон</button>
      </details>
      <div id="delivery-stock-hold" role="status"></div>
      <details class="panel studio-card-details section-spaced" id="delivery-stock-setup">
        <summary class="section-title">Пополнить одноразовый склад</summary>
        <p class="muted">Добавьте ключи, аккаунты или другие данные, которые выдаются покупателю только один раз.</p>
        <p class="muted">Одна позиция на строку. Проверяем точные повторы во всех шаблонах магазина, включая удалённые позиции. Один повтор отклонит весь список. Проверка действует с момента обновления. Старый склад без подтверждённой истории требует ручной сверки. Не загружайте повторно позиции с неизвестным исходом.</p>
        <select id="delivery-pool-template" class="field select-field" aria-label="Шаблон склада"><option value="">Выберите существующий шаблон</option></select>
        <textarea id="delivery-stock-entries" class="field" rows="6" maxlength="2000000" placeholder="KEY-001
KEY-002
Логин: пароль" style="margin-top:9px" aria-label="Позиции одноразового склада"></textarea>
        <label>Себестоимость одной позиции, ₽
          <input id="delivery-stock-cost" class="field" inputmode="decimal" autocomplete="off" placeholder="Неизвестна">
        </label>
        <p class="muted">Каждая строка получит эту цену. Укажите до двух знаков после запятой. Пустое поле — неизвестно, 0 — бесплатно. После импорта сумму изменить нельзя.</p>
        <label>Срок активации всей партии
          <select id="delivery-expiry-kind" class="field select-field">
            <option value="">Без изменения настроек</option>
            <option value="utc">До указанного момента UTC</option>
            <option value="never">Бессрочно</option>
            <option value="unknown">Срок неизвестен — удержать</option>
          </select>
        </label>
        <div id="delivery-expiry-date-row" hidden><label for="delivery-expiry-at">Срок активации (UTC)</label><input id="delivery-expiry-at" class="field" placeholder="2030-12-31T23:59:59Z" aria-label="Окончание активации в UTC"></div>
        <p class="muted">Выбор срока навсегда включает контроль для склада этого ID в магазине. Позиции без срока, включая старые, и просроченные останутся на сверке. Сначала выдаются ближайшие по сроку, затем бессрочные. Проверка до отправки не гарантирует активацию.</p>
        <details><summary>Проверка варианта товара и партии</summary>
          <p class="muted">Сверьте отдельно карточку и партию. Нужны точный ID и срок активации. Используйте заглавные латинские коды. Если регион или номинал неприменимы, укажите N/A (для номинала также в валюте). Неизвестные данные требуют ручной проверки.</p>
          ${variantInputs("item", "Товар")}${variantInputs("lot", "Партия")}
          <p class="muted">При первом подтверждении привязка станет постоянной. Старые партии, смена подключения или замена шаблона потребуют сверки. Бот сравнивает ваши данные и не проверяет коды у поставщика.</p>
        </details>
        <button id="delivery-stock-import" class="btn" style="width:100%;margin-top:9px">Зашифровать и добавить позиции</button>
        <div id="delivery-stock-result" class="muted" style="margin-top:8px"></div>
      </details>
      <details class="panel studio-card-details section-spaced">
        <summary class="section-title">План пополнения и себестоимость</summary>
        <p class="muted">Только сохранённые подтверждённые позиции и локально подтверждённые выдачи за 30 дней. Это не объём заказов или полный спрос. История может быть неполной; автоматический прогноз недоступен.</p>
        <button id="stock-plan-read" class="btn btn-quiet">План и себестоимость</button>
        <div id="stock-plan-panel" role="status"></div>
      </details>
    ` : `<section class="panel"><div class="empty-state">Автовыдача недоступна для текущей подписки или отключена владельцем.</div></section>`}`;
  if (!features.has("auto_delivery")) return;
  document.getElementById("delivery-save").addEventListener("click", saveDeliveryTemplate);
  document.getElementById("delivery-refresh").addEventListener("click", loadDelivery);
  document.getElementById("delivery-stock-import").addEventListener("click", importDeliveryStock);
  document.getElementById("stock-plan-read").addEventListener("click", loadStockPlan);
  document.getElementById("delivery-pool-template").addEventListener("change", resetExpiry);
  document.getElementById("delivery-expiry-kind")?.addEventListener("change", syncExpiryField);
  loadDelivery();
}

export function stockCostSummary(rows) {
  const labels = { available: "Доступно", reserved: "В резерве", unknown: "Исход неизвестен",
    held: "Удержано для сверки", abandoned: "Отменено", unverified: "Не проверено" };
  if (!rows?.length) return "";
  return `<h3>Себестоимость по данным продавца</h3>
    <p class="muted">Позиции без статуса «отправлено». Неизвестный исход может означать уже отправленную позицию. Это не доступный капитал и не прибыль; суммы только по указанным ценам.</p>
    ${rows.map(row => {
      const digits = String(row.known_minor ?? "").padStart(3, "0");
      const value = row.known_minor == null ? "н/д" : `${digits.slice(0, -2)},${digits.slice(-2)} ₽`;
      return `<p><b>${esc(row.item_id)}</b> · ${esc(labels[row.state])} · ${esc(value)}<br>
        Указана цена: ${number(row.known)} · неизвестна: ${number(row.unknown)}</p>`;
    }).join("")}`;
}

export function stockConsumptionSummary(rows) {
  return `<h3>Себестоимость отправленных позиций</h3>
    <p class="muted">Только новые зафиксированные локальные успешные отправки по этому магазину за период.
      Старые или неоднозначные выдачи не восстанавливаются. Это не прибыль, не факт активации и не расчёт возврата.</p>
    ${Array.isArray(rows) && rows.length ? rows.map(row => {
      const digits = typeof row.known_minor === "string" && /^[0-9]+$/.test(row.known_minor)
        ? row.known_minor.padStart(3, "0") : null;
      const value = digits === null ? "н/д" : `${digits.slice(0,-2)},${digits.slice(-2)} ₽`;
      return `<p><b>${esc(row.item_id)}</b> · ${esc(value)}<br>
        Зафиксировано: ${number(row.receipts)} · известная цена: ${number(row.known)} · неизвестная: ${number(row.unknown)}</p>`;
    }).join("") : '<p class="muted">Нет зафиксированных новых отправок в периоде (это не нулевая себестоимость всей истории).</p>'}`;
}

async function loadStockPlan() {
  const panel = document.getElementById("stock-plan-panel");
  if (!panel) return;
  const current = beginRead(panel);
  const connection = (state.bootstrap?.dashboard?.connections || []).find(row => row.active);
  if (!connection) { panel.textContent = "Выберите магазин."; return; }
  panel.textContent = "Загрузка…";
  try {
    const data = await api(`/api/delivery/stock/observed?connection_id=${encodeURIComponent(connection.id)}`);
    if (!current() || Number(data.connection_id) !== Number(connection.id)) return;
    const pools = data.pools || [];
    panel.innerHTML = `<p class="muted">Период: ${date(data.period_start)} — ${date(data.period_end)}. Автоматический прогноз: н/д (неполная история).</p>
      ${(data.expiry || []).map(row => `<p><b>${esc(row.item_id)}</b> · Контроль срока, без резерва<br>
        Истекло: ${number(row.expired)} · истекает за 1 / 7 / 30 дней: ${number(row.day)} / ${number(row.week)} / ${number(row.month)}<br>
        Бессрочно: ${number(row.never)} · срок неизвестен: ${number(row.unknown)} · на сверке всего: ${number(row.held)}</p>`).join("")}
      ${stockCostSummary(data.stock_costs)}
      ${stockConsumptionSummary(data.stock_consumption)}
      ${data.unverified ? '<p class="muted">Есть непроверенные позиции магазина. Расчёт пополнения недоступен до сверки.</p>' : ''}
      ${pools.length ? pools.map((pool, index) => `<div class="delivery-template"><div class="delivery-template-title">${esc(pool.item_id)}</div>
        <p class="muted">Подтверждённый доступный остаток: ${number(pool.available)}; подтверждённые локальные выдачи: ${pool.observed_sent > 0 ? 'не менее ' + number(pool.observed_sent) : 'н/д'}.</p>
        ${data.unverified ? '' : `<div data-stock-plan="${index}"><p class="muted">Ручной сценарий (ваша оценка расхода, не прогноз)</p>
          <label>Позиций/день <input class="field" data-rate type="number" min="0.01" max="1000000" step="any"></label>
          <label>Дней поставки <input class="field" data-lead type="number" min="1" max="365" step="1"></label>
          <label>Страховой остаток <input class="field" data-safety type="number" min="0" max="1000000" step="1" value="0"></label>
          <div data-plan-result class="muted" role="status">Введите расход и срок поставки.</div>
          </div>`}</div>`).join('') : '<p class="muted">Нет одноразовых складов.</p>'}`;
    panel.querySelectorAll("[data-stock-plan]").forEach(form => {
      const pool = pools[Number(form.dataset.stockPlan)];
      const output = form.querySelector("[data-plan-result]");
      const update = () => {
        if (!current()) return;
        const fields = ["rate", "lead", "safety"].map(name => form.querySelector(`[data-${name}]`).value);
        const plan = fields.every(value => value.trim() !== "") ? manualStockPlan(pool.available, ...fields.map(Number)) : null;
        output.textContent = plan
          ? `При заданном расходе: около ${number(Math.floor(plan.days * 10) / 10)} дн.; пополнить на ${number(plan.replenish)} позиций. Проверьте актуальный остаток.`
          : "Введите корректный расход, срок и страховой остаток.";
      };
      form.addEventListener("input", update);
    });
  } catch (error) {
    if (current()) panel.textContent = "Данные плана недоступны: " + error.message;
  }
}

export async function loadDelivery() {
  const planPanel = document.getElementById("stock-plan-panel");
  if (planPanel) {
    beginRead(planPanel);
    planPanel.textContent = "";
  }
  const templatesBox = document.getElementById("delivery-templates");
  if (!templatesBox) return;
  const current = beginRead(templatesBox);
  const attentionBox = document.getElementById("delivery-attention");
  if (!templatesBox || !attentionBox) return;
  try {
    const data = await api("/api/delivery");
    if (!current()) return;
    if (data.available === false) {
      templatesBox.textContent = "Автовыдача недоступна. Проверьте активное подключение Playerok.";
      attentionBox.textContent = "";
      return;
    }
    const templates = data.templates || [];
    // A new seller should see how to get started, instead of an empty list
    // and a closed setup disclosure. Existing sellers keep the compact view.
    const setup = document.getElementById("delivery-template-setup");
    if (!templates.length && setup) setup.open = true;
    document.getElementById("delivery-stock-hold").textContent = data.stock_unverified
      ? `Импорт остановлен. Без проверки: ${number(data.stock_unverified)}. Обратитесь к администратору для сверки истории.`
      : "";
    templatesBox.innerHTML = `<label class="metric-row"><span class="metric-name">Приостанавливать выдачу, если склад пуст</span><input id="delivery-auto-pause" type="checkbox" ${data.auto_pause_on_empty ? "checked" : ""}></label><p class="muted">Пауза касается только выдачи в боте. Карточка Playerok остаётся опубликованной.</p>` + (templates.length ? `<div class="delivery-list">${templates.map((item) => `
      <article class="delivery-template">
        <div class="delivery-template-head"><div><div class="delivery-template-title">${esc(item.label)}</div><div class="muted">${esc(item.item_id)}</div></div><span class="tag ${item.enabled ? "good" : "warn"}">${item.enabled ? "Включён" : "Выключен"}</span></div>
        ${item.stock_mode === "pool" ? `<div class="metric-row"><span class="metric-name">Одноразовый склад</span><span class="metric-value">${item.pool?.available == null ? "Остаток неизвестен" : `${number(item.pool.available)} доступно`}</span></div><div class="muted">Зарезервировано: ${number(item.pool?.reserved || 0)} · выдано: ${number(item.pool?.sent || 0)} · неизвестный исход: ${number(item.pool?.unknown || 0)} · на сверке: ${number(item.pool?.quarantined || 0)} · заблокировано: ${number(item.pool?.abandoned || 0)}</div><details class="studio-card-details"><summary>Управление доступными позициями</summary>${(item.available_stock || []).length ? `<div class="pool-stock-list">${item.available_stock.map((stock) => `<div class="metric-row"><span class="metric-name">Позиция #${number(stock.id)} · ${date(stock.created_at)}</span><button class="btn btn-quiet" data-stock-remove="${number(stock.id)}">Удалить</button></div>`).join("")}</div>` : `<div class="muted">Нет доступных позиций для удаления.</div>`}<button class="btn btn-danger" data-stock-clear="${esc(item.item_id)}" ${Number(item.pool?.available || 0) === 0 ? "disabled" : ""}>Очистить доступный остаток</button></details>` : `<div class="delivery-stock-row"><input class="field" type="number" min="0" max="100000" step="1" data-delivery-stock="${esc(item.item_id)}" value="${item.stock_left == null ? "" : Number(item.stock_left)}" placeholder="Без лимита" aria-label="Лимит выдач"><button class="btn btn-quiet" data-stock-save="${esc(item.item_id)}">Сохранить</button></div>`}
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
      const sameStore = Number(poolSelect.dataset.connectionId) === data.connection_id;
      const previous = sameStore ? poolSelect.value : "";
      const previousRevision = poolSelect.selectedOptions?.[0]?.dataset.revision;
      if (poolSelect.dataset.connectionId && !sameStore) {
        document.getElementById("delivery-stock-entries").value = "";
        const costField = document.getElementById("delivery-stock-cost");
        if (costField) costField.value = "";
        resetExpiry();
      }
      poolSelect.dataset.connectionId = data.connection_id;
      poolSelect.innerHTML = `<option value="">Выберите существующий шаблон</option>${templates.map((item) =>
        `<option data-revision="${esc(item.revision || "")}" value="${esc(item.item_id)}">${esc(item.label)}${item.stock_mode === "pool" ? " · склад" : ""}</option>`).join("")}`;
      if (templates.some((item) => item.item_id === previous)) poolSelect.value = previous;
      if (previous && previousRevision !== poolSelect.selectedOptions?.[0]?.dataset.revision) {
        resetExpiry();
        document.getElementById("delivery-stock-entries").value = "";
        toast("Подключение или шаблон изменились. Проверьте партию заново.");
      }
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
      if (!window.confirm("Удалить доступные позиции этого шаблона? Резерв, позиции на сверке и уже выданные останутся.")) return;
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
      <div class="metric-row queue-line"><div><div class="metric-name">Сделка ${esc(row.deal_id)}</div><div class="muted">Товар ${esc(row.item_id)} · ${date(row.updated_at)}</div></div><span class="tag ${row.status === "unknown" ? "bad" : "warn"}">${row.status === "unknown" ? "Исход неизвестен" : row.status === "failed" ? "Ошибка" : row.status === "abandoned" ? "Отменено" : esc(row.status)}</span></div>`).join("") : `<div class="empty-state">Нет выдач, требующих внимания.</div>`;
    if (attention.some((row) => row.status === "unknown")) {
      attentionBox.insertAdjacentHTML("beforeend", `<p class="muted" style="margin-top:10px">Если исход выдачи неизвестен, сначала проверьте чат покупателя: сообщение могло уже уйти. Автоматический повтор заблокирован.</p>`);
    }
  } catch (error) {
    if (!current()) return;
    templatesBox.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`;
    attentionBox.innerHTML = `<div class="muted">Данные выдачи недоступны.</div>`;
  }
}

function resetExpiry() {
  for (const source of ["item", "lot"]) {
    for (const key of Object.keys(variantFields)) {
      const input = document.getElementById(`variant-${source}-${key}`);
      if (input) input.value = "";
    }
  }
  for (const id of ["delivery-expiry-kind", "delivery-expiry-at"]) {
    const field = document.getElementById(id);
    if (field) field.value = "";
  }
  syncExpiryField();
}

// UTC is the only mode that takes a timestamp. Clearing an unused draft date
// avoids an invisible form value preventing a valid "never"/"unknown" import.
export function syncExpiryField() {
  const kind = document.getElementById("delivery-expiry-kind");
  const dateRow = document.getElementById("delivery-expiry-date-row");
  const stamp = document.getElementById("delivery-expiry-at");
  const show = kind?.value === "utc";
  if (dateRow) dateRow.hidden = !show;
  if (stamp && !show) stamp.value = "";
}

export async function importDeliveryStock() {
  const selector = document.getElementById("delivery-pool-template");
  const connectionId = Number(selector?.dataset.connectionId);
  const itemId = selector?.value || "";
  const field = document.getElementById("delivery-stock-entries");
  const cost = document.getElementById("delivery-stock-cost");
  const lot = { version: 1, currency: "RUB", unit_cost: cost?.value?.trim() || null };
  const kind = document.getElementById("delivery-expiry-kind");
  const stamp = document.getElementById("delivery-expiry-at");
  const entries = field?.value || "";
  const count = entries.split(/\r?\n/).filter((line) => line.trim()).length;
  if (!itemId || !count) { toast("Выберите шаблон и добавьте позиции склада."); return; }
  if (count > 500) { toast("За один импорт можно добавить не более 500 позиций."); return; }
  if (stamp?.value.trim() && kind?.value !== "utc") { toast("Выберите срок UTC или очистите дату."); return; }
  const itemVariant = readVariant("item"), lotVariant = readVariant("lot");
  const values = [...Object.values(itemVariant), ...Object.values(lotVariant)];
  const checkVariant = values.some(Boolean);
  if (checkVariant && (!kind?.value || !values.every(Boolean))) {
    toast("Выберите срок и заполните оба варианта полностью."); return;
  }
  if (kind?.value) {
    if (itemId === "*" || itemId.startsWith("name:")) { toast("Выберите шаблон с точным ID товара."); return; }
    const notice = checkVariant
      ? `Подтверждаю постоянную привязку товара ${itemId} к варианту ${Object.values(itemVariant).join(" / ")} и контроль срока.`
      : `Контроль срока для склада ${itemId} нельзя отключить.`;
    if (!window.confirm(`${notice} Старые позиции без отметки будут удержаны. Продолжить?`)) return;
    Object.assign(lot, { version: 2, enable_expiry: true, expiry_kind: kind.value,
      expires_at: kind.value === "utc" ? stamp.value.trim() : null });
    if (checkVariant) Object.assign(lot, { version: 3, enable_variant: true,
      revision: selector.selectedOptions?.[0]?.dataset.revision, item_variant: itemVariant, lot_variant: lotVariant });
  }
  const button = document.getElementById("delivery-stock-import");
  button.disabled = true;
  try {
    const result = await api("/api/delivery/stock/import", { method: "POST", body: { item_id: itemId, entries, connection_id: connectionId, lot } });
    field.value = "";
    if (cost) cost.value = "";
    resetExpiry();
    document.getElementById("delivery-stock-result").textContent = result.message || `Добавлено: ${number(result.added)}.`;
    toast("Одноразовый склад зашифрован и сохранён.");
    await loadDelivery();
  } catch (error) {
    document.getElementById("delivery-stock-result").textContent = error.message;
    toast(error.message);
  } finally { button.disabled = false; }
}

export async function saveDeliveryTemplate() {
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
