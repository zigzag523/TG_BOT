/** Экран «Операции»: перевыставление, пересоздание, автоматизации и очередь цен.
 *
 * Вынесено из монолитного app.js (P1-05); поведение не менялось.
 */
import { api, beginRead, date, esc, initData, metric, money, number, pageHeader, pollJob, runAppAction, state, timestamp, toast, view } from "../core.js?v=191";
import { readWorkflowDraft, mountWorkflowPreview } from "../workflow-preview.js?v=191";

export function renderOperations() {
  const features = new Set(state.bootstrap.dashboard.features || []);
  const canRelist = features.has("relist_expired");
  const canRecreate = features.has("recreate_items");
  const canAutomation = features.has("automation_repeat");
  const canEdit = features.has("edit_items");
  const canListingRules = features.has("excel_import_listing");
  view.innerHTML = `
    ${pageHeader("Операции магазина", "Автоматизации", "Состояние очередей, фоновых заданий и журнала операций. Здесь видно, что требуется от вас, и что бот сделает дальше.")}
    <details class="panel section-spaced studio-other-actions"><summary id="control-summary">Состояние работы бота</summary>
      <button id="control-refresh" class="btn btn-quiet">Обновить</button>
      <div id="control-center-state" class="operation-result"></div></details>
    ${canAutomation ? `<section class="panel section-spaced"><div class="section-title">Автоматизации</div><div class="muted">Включайте, приостанавливайте и проверяйте существующие правила.</div><div id="automation-list" class="operation-result"><div class="loader"></div></div>
      <details class="section-spaced studio-card-details"><summary class="section-title">Создать новое правило</summary><div id="automation-create-area" class="automation-create"></div></details><details class="section-spaced studio-card-details" id="workflow-history-details"><summary class="section-title">История сценариев</summary><div class="section-head"><button id="workflow-history-refresh" class="btn btn-quiet">Обновить</button></div><div id="workflow-history" class="operation-result"><div class="loader"></div></div></details></section>` : `<section class="panel section-spaced"><div class="muted">Повторные автоматизации недоступны на текущем тарифе или выключены владельцем.</div></section>`}
    ${canEdit ? `<section class="panel section-spaced"><div class="section-title">Смены цен · защита от конфликтов</div><p class="muted">Это список запросов на изменение цены, а не дополнительная комиссия. Бот выполняет их по очереди, перед записью заново читает цену на Playerok и отменяет устаревшее изменение, если цена уже была изменена вручную. Здесь видны ожидание, результат и ошибки.</p><div id="price-queue" class="operation-result"><div class="loader"></div></div></section>` : ""}
    ${canRelist || canRecreate || canListingRules ? `<details class="panel studio-other-actions" id="operations-advanced"><summary class="section-title">Разовые действия и прежние правила</summary>
    ${canRelist ? `<details class="panel section-spaced studio-other-actions"><summary class="section-title">Разовое автоподнятие истёкших карточек</summary><p class="muted">Автоподнятие здесь означает повторную публикацию только товаров со статусом «истёк», а не покупку платного продвижения. Можно выбрать до 20 карточек за запуск (для первого пробного запуска — 1); перед каждой операцией проверяется статус и доступность бесплатного тарифа. Для регулярного запуска используйте раздел «Создать новое правило».</p><label class="field-label">Лимит за запуск (1–20, сохранится при проверке)<input id="relist-limit" class="field" type="number" min="1" max="20" step="1" required value="${esc(state.bootstrap.dashboard.relist_limit ?? 20)}"></label><button id="relist-preview" class="btn">Проверить истёкшие</button><div id="relist-box" class="operation-result"></div></details>` : ""}
    ${canRecreate ? `<details class="panel section-spaced studio-other-actions"><summary class="section-title">Замена старой карточки вручную</summary><p class="muted">Автоматическая замена запрещена правилами Playerok. Подготовьте данные в Excel и проверьте карточки вручную на playerok.com.</p><div class="action-row"><button id="recreate-preview" class="btn">Условия замены</button><button id="recreate-manual" class="btn btn-quiet">Шаблон Excel</button></div><div id="recreate-box" class="operation-result"></div></details>` : ""}
    ${canListingRules ? `<details class="panel section-spaced studio-other-actions" id="listing-rules-details"><summary class="section-title">Шаблоны и прежние правила</summary><p class="muted">Правила Playerok запрещают автоматическое создание карточек, включая черновики. Прежние расписания не выполняются. Проверьте карточки вручную на playerok.com.</p>
      <div id="listing-rule-list" class="operation-result"><div class="loader"></div></div>
      <div id="listing-rule-builder" class="automation-create"></div></details>` : ""}
    </details>` : ""}`;

  const controlRefresh = document.getElementById("control-refresh");
  if (controlRefresh) controlRefresh.addEventListener("click", loadControlCenter);
  loadControlCenter();
  if (canRelist) {
    document.getElementById("relist-preview").addEventListener("click", loadRelistPreview);
    document.getElementById("relist-limit").addEventListener("input", () => {
      state.relistPreview = null;
      document.getElementById("relist-box").textContent = "Проверьте список заново после изменения лимита.";
    });
  }
  if (canRecreate) {
    document.getElementById("recreate-preview").addEventListener("click", loadRecreatePreview);
    document.getElementById("recreate-manual")?.addEventListener("click", openManualRecreate);
  }
  if (canAutomation) {
    loadAutomations(features);
    const history = document.getElementById("workflow-history-details");
    let loaded = false;
    history?.addEventListener("toggle", () => {
      if (history.isConnected !== false && history.open && !loaded) {
        loaded = true;
        loadAutomationHistory();
      }
    });
    document.getElementById("workflow-history-refresh")?.addEventListener("click", loadAutomationHistory);
  }
  if (canListingRules) {
    const legacy = document.getElementById("listing-rules-details");
    let loaded = false;
    legacy?.addEventListener("toggle", () => {
      if (legacy.isConnected !== false && legacy.open && !loaded) {
        loaded = true;
        loadListingRules();
      }
    });
  }
  if (canEdit) loadPriceQueue();
}

export async function loadControlCenter() {
  const box = document.getElementById("control-center-state");
  const refresh = document.getElementById("control-refresh");
  if (!box) return;
  const current = beginRead(box);
  if (refresh) refresh.disabled = true;
  box.innerHTML = `<div class="loader"></div><div class="muted">Проверяем состояние работы бота…</div>`;
  try {
    const data = await api("/api/operations");
    if (!current()) return;
    renderControlCenter(box, data);
  } catch (error) {
    if (!current()) return;
    const summary = document.getElementById("control-summary");
    if (summary) summary.textContent = "Состояние работы бота · проверка недоступна";
    box.innerHTML = `<div class="muted">Не удалось обновить состояние. Попробуйте ещё раз.</div><details class="studio-card-details"><summary>Подробности ошибки</summary><p>${esc(error.message)}</p></details>`;
  } finally {
    if (refresh) refresh.disabled = false;
  }
}

export function renderControlCenter(box, data) {
  const s = data.snapshot || {};
  const incidents = Array.isArray(data.incidents) ? data.incidents : [];
  const activeIncidents = incidents.filter((item) => item.status === "active");
  const history = Array.isArray(data.history) ? data.history : [];
  const jobs = Array.isArray(data.jobs) ? data.jobs : [];
  const warnings = Array.isArray(data.warnings) ? data.warnings : [];
  const runningJobs = jobs.filter((job) => job.status === "running");
  const count = raw => typeof raw === "number" && Number.isSafeInteger(raw) && raw >= 0 ? raw : null;
  const groups = [
    {keys:["task_errors"], title:"Ошибки правил", next:"Откройте действующие правила ниже и проверьте последнюю ошибку.", anchor:"automation-list", action:"К правилам"},
    {keys:["price_failed"], title:"Ошибки изменения цен", next:"Проверьте очередь цен ниже, прежде чем повторять изменение.", anchor:"price-queue", action:"К очереди цен"},
    {keys:["delivery_attention"], title:"Выдачи, требующие проверки", next:"Проверьте сделку и переписку в «Автовыдаче». При неизвестном исходе не повторяйте выдачу.", target:"delivery", action:"Открыть автовыдачу"},
    {keys:["relist_attention","recreate_attention","listing_attention"], title:"Карточки, требующие проверки", next:"Сверьте фактическое состояние карточек на Playerok вручную.", target:"items", action:"К товарам"},
    {keys:["recovery_failed","recovery_unknown","recovery_interrupted"], title:"Незавершённые операции", next:"Сначала проверьте результат на Playerok, не запускайте повтор вслепую."},
  ];
  const problems = groups.map(group=>({...group, observed:group.keys.reduce((total,key)=>total+(count(s[key]) ?? 0),0)})).filter(group=>group.observed>0);
  const status = String(s.connection_status || "");
  const connectionBroken = status.startsWith("🔴");
  const alert = connectionBroken || activeIncidents.length > 0 || problems.length > 0;
  const incomplete = data.snapshot_available !== true || warnings.length > 0 || !status.startsWith("🟢");
  const health = alert ? "Требует внимания" : incomplete ? "Проверка пока неполная" : "Нет активных предупреждений";
  const summary = document.getElementById("control-summary");
  if (summary) summary.textContent = `Состояние работы бота · ${health.toLocaleLowerCase("ru-RU")}`;
  if (data.snapshot_available === false) {
    box.innerHTML = `<p class="muted">Не удалось получить состояние операций. Проверьте подключение Playerok и нажмите «Обновить». Сохранённые правила не изменены.</p>
      ${warnings.length ? `<details class="studio-card-details"><summary>Почему проверка недоступна</summary><p class="muted">${warnings.map(esc).join(" ")}</p></details>` : ""}`;
    return;
  }
  const severity = (value) => ({ critical: "Критично", high: "Важно", medium: "Проверить", info: "Информация" })[value] || "Проблема";
  const statusText = (value) => ({ active: "Активна", resolved: "Устранена" })[value] || value || "—";
  const resultText = (value) => ({ ok: "Выполнено", fail: "Ошибка", denied: "Доступ отклонён" })[value] || value || "—";
  const incidentMarkup = [...activeIncidents, ...incidents.filter(item=>item.status !== "active")].slice(0, 12).map((item, index) => `
    <div class="automation-row"><div class="automation-main"><strong>${esc(item.title)}</strong>
      <div class="muted">${esc(severity(item.severity))} · ${esc(statusText(item.status))} · элементов: ${number(item.item_count)}</div>
      <div class="muted">Обнаружено: ${timestamp(item.first_seen_at)} · последнее наблюдение: ${timestamp(item.last_seen_at)}</div>
      <div class="incident-detail" id="incident-detail-${index}" hidden>${esc(item.description)}<div class="muted" style="margin-top:7px">Диагностика основана на локальной базе. Перед повтором публикации или выдачи сверьте результат на Playerok.</div></div>
    </div><div class="automation-actions"><button class="btn btn-quiet" data-incident-toggle="${index}">Подробнее</button></div></div>`).join("");
  const historyMarkup = history.slice(0, 15).map((row) => `
    <div class="metric-row"><div><div class="metric-name">${esc(row.operation || "Операция")}</div><div class="muted">${timestamp(row.created_at)}</div></div><div class="metric-value">${esc(resultText(row.result))}</div></div>`).join("");
  const failureBreakdown = Array.isArray(s.failure_breakdown) ? s.failure_breakdown : [];
  const failureMarkup = failureBreakdown.map((row) => `<div class="metric-row"><span class="metric-name">${esc(row[0] || "Операция")}</span><span class="metric-value">${number(row[1] || 0)}</span></div>`).join("");
  const jobMarkup = jobs.slice(0, 8).map((job) => `
    <div class="metric-row"><div><div class="metric-name">${esc(job.action || "Операция")} · ${esc(String(job.job_id || "").slice(0, 8))}</div><div class="muted">${timestamp(Number(job.created_at) * 1000)}</div></div><div class="metric-value">${job.status === "running" ? "Выполняется" : job.status === "succeeded" ? "Выполнено" : job.status === "failed" ? "Ошибка" : "Не завершено"}</div></div>`).join("");
  box.innerHTML = `
    <div class="status-chip ${alert ? "danger" : incomplete ? "" : "success"}">${esc(health)}</div>
    ${connectionBroken ? '<p class="muted">Подключение Playerok требует проверки. Проверьте ключ.</p><button type="button" class="btn btn-quiet btn-small" data-health-go="account">К аккаунту</button>' : !status.startsWith("🟢") ? '<p class="muted">Подключение ещё не подтверждено. Это не означает, что бот сломан.</p>' : ""}
    ${problems.map(group=>`<div class="metric-row"><div><strong>${esc(group.title)}</strong><div class="muted">${esc(group.next)}</div>${group.target || group.anchor && document.getElementById(group.anchor) ? `<button type="button" class="btn btn-quiet btn-small" ${group.target ? `data-health-go="${group.target}"` : `data-health-anchor="${group.anchor}"`}>${esc(group.action)}</button>` : ""}</div><strong>${number(group.observed)}</strong></div>`).join("")}
    ${activeIncidents.length ? `<section class="section-spaced"><div class="section-title">Сигналы, требующие проверки</div>${activeIncidents.slice(0,6).map(item=>`<div class="metric-row"><span>${esc(item.title || "Проверьте операцию")}</span><span class="tag warn">${esc(severity(item.severity))}</span></div>`).join("")}</section>` : ""}
    ${!alert && !incomplete ? '<p class="muted">В последней локальной проверке активных предупреждений нет. Это не гарантия состояния Playerok.</p>' : incomplete ? '<p class="muted">Часть сведений не получена; полная оценка недоступна. Подробности ниже.</p>' : ""}
    <details class="studio-card-details" id="control-technical-details"><summary>Технические подробности и журнал</summary>
    ${warnings.length ? `<div class="muted" style="margin-top:8px">${warnings.map(esc).join(" ")}</div>` : ""}
    <div class="kpi-grid" style="margin-top:12px">
      ${metric("Подключение", s.connection_status || "—")}
      ${metric("Активные задачи", number(count(s.enabled_tasks)), "kpi-cyan")}
      ${metric("Ожидают цену", number(count(s.price_pending)), "kpi-violet")}
      ${metric("Неуспешные записи в журнале · 24 ч", number(count(s.failures_24h)), "kpi-violet")}
    </div>
    ${failureMarkup ? `<div class="section-head"><div class="section-title">Из чего складывается счётчик</div><div class="section-note">По типу операции</div></div>${failureMarkup}` : ""}
    <div class="section-head"><div class="section-title">Состояние очередей</div><div class="section-note">${esc(s.connection_label || "—")}</div></div>
    <div class="metric-row"><span class="metric-name">Задачи · на паузе / с ошибками</span><span class="metric-value">${number(count(s.paused_tasks))} / ${number(count(s.task_errors))}</span></div>
    <div class="metric-row"><span class="metric-name">Цены · ожидают / ошибки</span><span class="metric-value">${number(count(s.price_pending))} / ${number(count(s.price_failed))}</span></div>
    <div class="metric-row"><span class="metric-name">Истёкшие · требуют проверки</span><span class="metric-value">${number(count(s.relist_attention))}</span></div>
    <div class="metric-row"><span class="metric-name">Пересоздание · требуют проверки</span><span class="metric-value">${number(count(s.recreate_attention))}</span></div>
    <div class="metric-row"><span class="metric-name">Автовыдача · требуют проверки</span><span class="metric-value">${number(count(s.delivery_attention))}</span></div>
    <div class="metric-row"><span class="metric-name">Публикация · неизвестный результат</span><span class="metric-value">${number(count(s.listing_attention))}</span></div>
    <div class="metric-row"><span class="metric-name">Мониторинг конкурентов</span><span class="metric-value">${number(count(s.competitor_watches))}</span></div>
    <div class="metric-row"><span class="metric-name">Восстановление · сбой, неизвестный исход, прервано</span><span class="metric-value">${number(count(s.recovery_failed))} / ${number(count(s.recovery_unknown))} / ${number(count(s.recovery_interrupted))}</span></div>
    <div class="section-head"><div class="section-title">Радар продавца</div><div class="section-note">Активных проблем: ${number(activeIncidents.length)}</div></div>
    ${incidentMarkup || (warnings.length ? "" : `<div class="empty-state">В сохранённом списке нет активных инцидентов.</div>`)}
    <div class="section-head"><div class="section-title">Фоновые задания</div><div class="section-note">Активно: ${number(runningJobs.length)}</div></div>
    ${jobMarkup || `<div class="empty-state">Заданий Mini App в текущем процессе нет.</div>`}
    <div class="section-head"><div class="section-title">Последние события</div><div class="section-note">Без технических деталей и секретов</div></div>
    ${historyMarkup || `<div class="empty-state">Событий пока нет.</div>`}
    <p class="muted">Обновлено: ${timestamp(data.generated_at)}. ${esc(data.note || "")} Счётчик неуспешных записей включает, например, отклонённые попытки входа и ошибки синхронизации каталогов; это не число активных поломок. — означает отсутствие подтверждённого показателя. Активные проблемы показаны выше. Фоновые задания отображаются только пока работает текущий процесс; постоянный журнал операций хранится отдельно.</p></details>`;
  box.querySelectorAll("[data-health-go]").forEach(button => button.addEventListener("click", () => {
    runAppAction("navigate", button.dataset.healthGo);
  }));
  box.querySelectorAll("[data-health-anchor]").forEach(button => button.addEventListener("click", () => {
    document.getElementById(button.dataset.healthAnchor)?.scrollIntoView?.({block:"start",behavior:"auto"});
  }));
  box.querySelectorAll("[data-incident-toggle]").forEach((button) => button.addEventListener("click", () => {
    const detail = box.querySelector(`#incident-detail-${Number(button.dataset.incidentToggle)}`);
    if (!detail) return;
    detail.hidden = !detail.hidden;
    button.textContent = detail.hidden ? "Подробнее" : "Скрыть";
  }));
}

export async function loadListingRules() {
  const list = document.getElementById("listing-rule-list");
  if (!list) return;
  const current = beginRead(list);
  const builder = document.getElementById("listing-rule-builder");
  if (!list || !builder) return;
  try {
    const data = await api("/api/listing-rules");
    if (!current()) return;
    const rows = (data.items || []).map((rule) => `
      <div class="automation-row"><div class="automation-main"><strong>${esc(rule.key)} · ${esc(rule.name)}</strong>
        <div class="muted">${number(rule.per_run)} шт. · ${money(rule.price)} · ${rule.publish ? "Публикация" : "Черновики"}${rule.interval_minutes ? ` · каждые ${number(rule.interval_minutes)} мин` : " · один запуск"}</div>
        <div class="muted">Последнее состояние · ${esc(rule.state_label || rule.state)}${rule.runs_completed ? ` · запусков: ${number(rule.runs_completed)}` : ""}</div>
        ${rule.last_error ? `<div class="muted">${esc(rule.last_error)}</div>` : ""}</div>
        <div class="automation-actions"><button class="btn btn-quiet" data-listing-toggle="${rule.id}" ${rule.enabled ? "" : "disabled"}>${rule.enabled ? "Отключить" : "Отключено"}</button><button class="btn btn-danger" data-listing-delete="${rule.id}">Удалить</button></div></div>`).join("");
    list.innerHTML = rows || `<div class="empty-state">Сохранённых правил нет.</div>`;
    list.querySelectorAll("[data-listing-toggle]").forEach((button) => button.addEventListener("click", async () => {
      button.disabled = true;
      const action = "pause";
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
  } catch (error) { if (!current()) return; list.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

export function renderListingRuleBuilder(container) {
  container.innerHTML = `
    <div class="section-title" style="margin:15px 0 9px">Предпросмотр шаблона</div>
    <p class="muted">Проверьте категорию и примеры названий без сохранения правила. В названии используйте {n:03} для номера товара, {total} для общего числа, {run} для номера запуска. Пример: «UC пакет {n:03}».</p>
    <div class="toolbar"><input id="rule-key" class="field" maxlength="32" placeholder="Метка правила, например keys-30" aria-label="Метка правила"><input id="rule-name" class="field" maxlength="200" placeholder="Название, например Ключ {n:03}" aria-label="Шаблон названия"></div>
    <div class="bulk-form"><label>Найти игру Playerok<input id="rule-game-search" class="field" maxlength="100" placeholder="Начните вводить название игры"></label><button id="rule-game-search-btn" class="btn btn-quiet">Найти игру</button><select id="rule-game" class="field select-field"><option value="">Сначала найдите и выберите игру</option></select></div>
    <div class="bulk-form"><label>Категория<select id="rule-category" class="field select-field" disabled><option value="">Сначала выберите игру</option></select></label><label>Способ получения<select id="rule-obtaining" class="field select-field" disabled><option value="">Сначала выберите категорию</option></select></label></div>
    <div id="rule-catalog-hint" class="muted">Выбор по названиям. Служебные ID подставляются автоматически и не требуют ручного ввода.</div>
    <div class="toolbar"><input id="rule-price" class="field" type="number" min="1" max="1000000000000" step="1" placeholder="Цена, ₽" aria-label="Цена"><input id="rule-quantity" class="field" type="number" min="1" max="50" step="1" value="1" aria-label="Количество примеров"></div>
    <textarea id="rule-description" class="field" rows="3" maxlength="5000" placeholder="Описание. Подстановки: {n}, {total}, {run}, {date}, {time}." aria-label="Описание"></textarea>
    <button id="rule-preview" class="btn">Проверить шаблон</button><div id="rule-preview-result" class="operation-result"></div>`;
  const gameSearch = container.querySelector("#rule-game-search");
  const gameSelect = container.querySelector("#rule-game");
  const categorySelect = container.querySelector("#rule-category");
  const obtainingSelect = container.querySelector("#rule-obtaining");
  const catalogHint = container.querySelector("#rule-catalog-hint");
  const searchGames = async () => {
    const query = gameSearch.value.trim();
    if (query.length < 2) { toast("Введите минимум 2 символа названия игры."); return; }
    const current = beginRead(gameSelect);
    catalogHint.textContent = "Загружаем игры из каталога Playerok…";
    gameSelect.innerHTML = `<option value="">Ищем игры…</option>`; gameSelect.disabled = true;
    categorySelect.innerHTML = `<option value="">Сначала выберите игру</option>`; categorySelect.disabled = true;
    obtainingSelect.innerHTML = `<option value="">Сначала выберите категорию</option>`; obtainingSelect.disabled = true;
    try {
      const data = await api(`/api/listing-catalog/games?q=${encodeURIComponent(query)}`);
      if (!current()) return;
      const rows = data.items || [];
      gameSelect.innerHTML = `<option value="">${rows.length ? "Выберите игру" : "Игры не найдены"}</option>${rows.map((row) => `<option value="${esc(row.id)}">${esc(row.name)}</option>`).join("")}`;
      gameSelect.disabled = !rows.length;
      catalogHint.textContent = rows.length ? `Найдено игр: ${rows.length}. Выберите нужную.` : "Игры по запросу не найдены.";
    } catch (error) { if (!current()) return;
      gameSelect.innerHTML = `<option value="">Не удалось выполнить поиск</option>`;
      catalogHint.textContent = error.message;
    }
  };
  container.querySelector("#rule-game-search-btn").addEventListener("click", searchGames);
  gameSearch.addEventListener("keydown", (event) => { if (event.key === "Enter") { event.preventDefault(); searchGames(); } });
  gameSelect.addEventListener("change", async () => {
    const current = beginRead(gameSelect);
    categorySelect.innerHTML = `<option value="">Загружаем категории…</option>`; categorySelect.disabled = true;
    obtainingSelect.innerHTML = `<option value="">Сначала выберите категорию</option>`; obtainingSelect.disabled = true;
    if (!gameSelect.value) return;
    try {
      const data = await api(`/api/listing-catalog/games/${encodeURIComponent(gameSelect.value)}/categories`);
      if (!current()) return;
      categorySelect.innerHTML = `<option value="">Выберите категорию</option>${(data.items || []).map((row) => `<option value="${esc(row.id)}">${esc(row.label || row.name)}</option>`).join("")}`;
      categorySelect.disabled = !(data.items || []).length;
      catalogHint.textContent = (data.items || []).length ? `Категорий: ${(data.items || []).length}. Выберите категорию.` : "Для этой игры не вернулись категории.";
    } catch (error) { if (!current()) return; categorySelect.innerHTML = `<option value="">Не удалось загрузить</option>`; catalogHint.textContent = error.message; }
  });
  categorySelect.addEventListener("change", async () => {
    const current = beginRead(gameSelect);
    obtainingSelect.innerHTML = `<option value="">Загружаем способы…</option>`; obtainingSelect.disabled = true;
    if (!categorySelect.value) return;
    try {
      const data = await api(`/api/listing-catalog/categories/${encodeURIComponent(categorySelect.value)}/obtaining`);
      if (!current()) return;
      obtainingSelect.innerHTML = `<option value="">Выберите способ получения</option>${(data.items || []).map((row) => `<option value="${esc(row.id)}">${esc(row.name)}</option>`).join("")}`;
      obtainingSelect.disabled = !(data.items || []).length;
      catalogHint.textContent = (data.items || []).length ? `Способов получения: ${(data.items || []).length}. ID выбраны автоматически.` : "Для этой категории Playerok не вернул способы получения.";
    } catch (error) { if (!current()) return; obtainingSelect.innerHTML = `<option value="">Не удалось загрузить</option>`; catalogHint.textContent = error.message; }
  });
  container.querySelector("#rule-preview").addEventListener("click", async (event) => {
    const button = event.currentTarget; const resultBox = container.querySelector("#rule-preview-result");
    const value = (id) => container.querySelector(`#${id}`).value.trim();
    const payload = {
      key: value("rule-key"), name: value("rule-name"), category_id: value("rule-category"),
      obtaining_id: value("rule-obtaining"), price: Number(value("rule-price")),
      quantity: Number(value("rule-quantity")), description: value("rule-description"),
    };
    if (!Number.isSafeInteger(payload.price) || !Number.isSafeInteger(payload.quantity)) {
      toast("Проверьте цену и количество."); return;
    }
    button.disabled = true; resultBox.innerHTML = `<div class="muted">Проверяем параметры и права доступа…</div>`;
    try {
      const preview = await api("/api/listing-rules/preview", { method: "POST", body: payload });
      const samples = (preview.sample_names || []).map((name) => `<div class="metric-row"><span class="metric-name">${esc(name)}</span></div>`).join("");
      resultBox.innerHTML = `<div class="success-panel"><strong>Предпросмотр шаблона</strong><div>${number(preview.quantity)} шт. · ${money(preview.price)}</div><div>${esc(preview.message)}</div></div>${samples}`;
    } catch (error) { resultBox.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
    finally { button.disabled = false; }
  });
}

export async function loadRelistPreview() {
  const box = document.getElementById("relist-box");
  if (!box) return;
  const input = document.getElementById("relist-limit");
  if (!input.reportValidity()) return;
  const limit = Number(input.value);
  const button = document.getElementById("relist-preview");
  button.disabled = input.disabled = true;
  state.relistPreview = null;
  box.innerHTML = `<div class="muted">Проверяем истёкшие карточки…</div>`;
  try {
    const data = await api("/api/actions/relist/preview", { method: "POST", body: { limit } });
    if (!box.isConnected) return;
    state.bootstrap.dashboard.relist_limit = data.requested_limit;
    state.relistPreview = data;
    const rows = (data.items || []).map((item) => `<div class="metric-row"><span class="metric-name">${esc(item.name)}</span><span class="metric-value">${money(item.price)}</span></div>`).join("");
    box.innerHTML = `<div class="muted" style="margin:10px 0">Найдено истёкших: ${number(data.found)} · Лимит: ${number(data.limit)}${data.truncated ? " · список неполный" : ""}</div>${rows || `<div class="empty-state">Просроченных карточек нет.</div>`}<p class="muted">${esc(data.message)}</p>${data.found ? `<button id="relist-confirm" class="btn">Подтвердить перевыставление</button>` : ""}`;
    const confirm = document.getElementById("relist-confirm");
    if (confirm) confirm.addEventListener("click", runRelist);
  } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  finally { button.disabled = input.disabled = false; }
}

export async function runRelist() {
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

export function openManualRecreate() {
  runAppAction("navigate", "items");
  const details = document.querySelector("details.studio-import");
  const mode = document.getElementById("listing-upload-mode");
  if (!details || !mode || !Array.from(mode.options).some(option => option.value === "recreate")) return;
  details.open = true;
  mode.value = "recreate";
  mode.dispatchEvent(new Event("change", {bubbles:true}));
  details.scrollIntoView?.({block:"start"});
}

export async function loadRecreatePreview() {
  const box = document.getElementById("recreate-box");
  if (!box) return;
  const current = beginRead(box);
  state.recreatePreview = "";
  box.innerHTML = `<div class="muted">Проверяем доступ…</div>`;
  try {
    const data = await api("/api/actions/recreate/preview", { method: "POST", body: {} });
    if (!current()) return;
    box.textContent = data.message;
  } catch (error) { if (current()) box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

export async function loadAutomations(features) {
  const box = document.getElementById("automation-list");
  const createArea = document.getElementById("automation-create-area");
  if (!box || !createArea) return;
  const current = beginRead(box);
  const duration = (minutes) => {
    const value = Number(minutes);
    if (minutes == null || !Number.isFinite(value) || value <= 0) return "не указан";
    if (value % 1440 === 0) return `${number(value / 1440)} сут.`;
    if (value % 60 === 0) return `${number(value / 60)} ч`;
    return `${number(value)} мин`;
  };
  const scheduleText = minutes => duration(minutes) === "не указан" ? "Когда: интервал не указан" : `Когда: каждые ${duration(minutes)}`;
  const resultText = (value) => {
    const text = String(value || "");
    if (!text) return "";
    const labels = {sold_recently: "Пропущено: недавняя продажа", not_active: "Пропущено: карточка неактивна",
      floor_reached: "Снижение остановлено на защитной цене"};
    if (labels[text]) return labels[text];
    if (text.startsWith("queued:")) return "Запрос цены добавлен в очередь; применение ещё не подтверждено";
    if (text.startsWith("error:")) return "Ошибка проверки; подробности в журнале";
    return text;
  };
  const taskNames = {
    relist_expired: "Повторная публикация истёкших карточек",
    recreate_auto: "Старое правило пересоздания",
    auto_discount: "Регулярное снижение цены",
    event_workflow: "Уведомление по событию сделки"
  };
  const triggerNames = {deal_paid: "Покупатель оплатил", deal_confirmed: "Сделка подтверждена",
    deal_refund: "Возврат", deal_failed: "Сделка не состоялась"};
  try {
    const data = await api("/api/automations");
    if (!current()) return;
    if (data.available === false || !Array.isArray(data.items)) {
      box.innerHTML = '<div class="empty-state">Сервис автоматизаций сейчас недоступен. Попробуйте обновить экран.</div>';
      createArea.innerHTML = "";
      return;
    }
    const items = data.items;
    const rows = items.map((task) => {
      const obsolete = task.type === "recreate_auto";
      const known = Object.prototype.hasOwnProperty.call(taskNames, task.type);
      const typeName = known ? taskNames[task.type] : "Неизвестное правило";
      const enabled = task.enabled === true, knownEnabled = typeof task.enabled === "boolean";
      const status = obsolete ? "Не выполняется" : !known ? "Тип неизвестен" : !knownEnabled ? "Состояние не подтверждено" : task.quarantine_until ? "Ограничение" : enabled ? "Включено" : "На паузе";
      const statusClass = !obsolete && known && enabled && !task.quarantine_until ? "good" : "warn";
      const event = task.type === "event_workflow";
      const actions = Array.isArray(task.actions) ? task.actions : [];
      const lines = [];
      if (obsolete) {
        lines.push("Автоматическая замена карточек запрещена. Это сохранённое старое правило; используйте ручную подготовку в «Разовые действия».");
      } else if (task.type === "relist_expired") {
        lines.push(scheduleText(task.interval_minutes),
          "Что: повторная публикация только истёкших карточек при доступной бесплатной опции",
          `Лимит за запуск: ${task.limit == null ? "не указан" : number(task.limit)}`);
      } else if (task.type === "auto_discount") {
        lines.push(`Карточка: ${task.item_id || "ID неизвестен"}`,
          scheduleText(task.interval_hours == null ? null : Number(task.interval_hours) * 60),
          `Что: снизить цену на ${!(Number(task.percent) > 0) ? "неизвестный процент" : number(task.percent) + "%"} через очередь`,
          `Защитная цена: ${task.min_price > 0 ? money(task.min_price) : "не подтверждена"}${task.min_profit > 0 ? " · прибыль от " + money(task.min_profit) : ""}`);
      } else if (event) {
        lines.push(`Когда: ${triggerNames[task.trigger] || "событие неизвестно"}`,
          `Условия: ${task.item_id ? "карточка " + task.item_id : "все карточки"} · ${task.buyer_id ? "покупатель " + task.buyer_id : "любой покупатель"}`,
          `Сумма: ${task.min_price > 0 ? "от " + money(task.min_price) : "без минимума"}${task.max_price > 0 ? " · до " + money(task.max_price) : " · без максимума"}`,
          `Что: уведомления владельцу, шагов ${Math.max(1, actions.length)}`);
        if (task.pending_steps != null) lines.push(`Отложено шагов: ${number(task.pending_steps)}`);
      } else {
        lines.push("Тип правила не распознан. Уточните в журнале перед использованием.");
      }
      const stepsPreview = event ? `<details class="workflow-preview"><summary>Текст и порядок уведомлений</summary>${actions.map((step, index) =>
        `<div class="workflow-preview-step"><span>${index + 1}. ${Number(step.delay_minutes) > 0 ? "через " + duration(step.delay_minutes) + " после предыдущего" : "без паузы"}</span><span>${step.type === "notify_owner" ? esc(step.message || "Уведомление владельцу") : "Неизвестное действие"}</span></div>`).join("") || '<div class="muted">Старый сценарий: одно уведомление сразу.</div>'}</details>` : "";
      const latest = resultText(task.last_result);
      const next = obsolete ? "Запуск заблокирован правилами площадки." : !known || !knownEnabled ? "Запуск не подтверждён." : !enabled ? "Возобновится только после включения."
        : event ? "Срабатывает при новом подходящем событии." : `Следующая проверка: ${task.next_run_at ? timestamp(task.next_run_at) : "время неизвестно"}`;
      const quarantine = task.quarantine_until ? `<div class="muted">Ограничение до ${esc(timestamp(task.quarantine_until))}. Проверьте журнал.</div>` : "";
      return `<div class="automation-row"><div class="automation-main"><div class="section-head" style="margin:0 0 6px"><strong>${esc(typeName)}</strong><span class="tag ${statusClass}">${status}</span></div>${lines.map(line => `<div class="muted">${esc(line)}</div>`).join("")}${stepsPreview}<div class="muted">${esc(next)}</div>${quarantine}${latest ? `<div class="muted">Последняя проверка: ${esc(latest)}</div>` : ""}<div class="muted">Правило #${number(task.id)}</div></div><div class="automation-actions"><button class="btn btn-quiet" data-task-toggle="${esc(task.id)}" data-enabled="${enabled ? "1" : "0"}" ${!known || !knownEnabled || (obsolete && !enabled) ? "disabled" : ""}>${enabled ? "Пауза" : "Включить"}</button><button class="btn btn-danger" data-task-delete="${esc(task.id)}">Удалить</button></div></div>`;
    }).join("");
    box.innerHTML = rows || '<div class="empty-state">Правил пока нет. Создайте первое правило ниже: публикация истёкших, снижение цены или уведомление по событию (в зависимости от доступных функций).</div>';
    box.querySelectorAll("[data-task-toggle]").forEach((button) => button.addEventListener("click", async () => {
      if (!current()) return;
      button.disabled = true;
      try { await api(`/api/automations/${button.dataset.taskToggle}`, { method: "PATCH", body: { enabled: button.dataset.enabled !== "1" } }); toast("Состояние задачи обновлено."); if (current()) loadAutomations(features); }
      catch (error) { toast(error.message); button.disabled = false; }
    }));
    box.querySelectorAll("[data-task-delete]").forEach((button) => button.addEventListener("click", async () => {
      if (!current() || !window.confirm("Удалить это правило автоматизации?")) return;
      button.disabled = true;
      try { await api(`/api/automations/${button.dataset.taskDelete}`, { method: "DELETE" }); toast("Задача удалена."); if (current()) loadAutomations(features); }
      catch (error) { toast(error.message); button.disabled = false; }
    }));

    const canCreateRelist = features.has("relist_expired") && features.has("automation_repeat");
    const canCreateDiscount = features.has("edit_items") && features.has("automation_repeat");
    const canCreateWorkflow = features.has("automation_repeat");
    const options = `${canCreateRelist ? `<option value="relist_expired">Повторно публиковать истёкшие карточки</option>` : ""}${canCreateDiscount ? `<option value="auto_discount">Снижать цену по расписанию</option>` : ""}${canCreateWorkflow ? `<option value="event_workflow">Получать уведомления о сделках</option>` : ""}`;
    createArea.innerHTML = options ? `<div class="section-title" style="margin:12px 0 9px">1. Что должен делать бот?</div><label class="field-label">Тип правила<select id="automation-type" class="field select-field">${options}</select></label><p id="automation-hint" class="muted" role="status" aria-live="polite"></p><div class="section-title" style="margin:12px 0 9px">2. Когда и при каких условиях?</div><div id="automation-interval-wrap"></div><div id="automation-extra"></div><p class="muted">3. После сохранения правило будет включено. Для проверки уведомлений используйте вымышленный пример; он не запускает правило.</p><button id="automation-create" class="btn">Создать и включить правило</button>` : `<div class="muted">Нет функций, для которых можно создать расписание.</div>`;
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
                <label class="field-label">Когда произошло<select id="workflow-trigger" class="field"><option value="deal_paid">Покупатель оплатил</option><option value="deal_confirmed">Сделка подтверждена</option><option value="deal_refund">Возврат</option><option value="deal_failed">Неуспешная сделка</option></select></label>
                <label class="field-label">ID карточки (необязательно, в деталях товара)<input id="workflow-item-id" class="field" maxlength="128" placeholder="Любая карточка"></label>
                <label class="field-label">ID покупателя (необязательно)<input id="workflow-buyer-id" class="field" maxlength="128" placeholder="Любой покупатель"></label>
                <label class="field-label">Сумма от, ₽<input id="workflow-min-price" class="field" type="number" min="0" max="1000000000" value="0"></label>
                <label class="field-label">Сумма до, ₽<input id="workflow-max-price" class="field" type="number" min="0" max="1000000000" placeholder="Без ограничения"></label>
              </div>
              <div class="workflow-steps-head"><div><strong>Уведомления владельцу</strong><div class="muted">До 5 сообщений вам, не покупателю. Паузы считаются от предыдущего шага и сохраняются при перезапуске.</div></div><button type="button" id="workflow-add-step" class="btn btn-quiet">＋ Добавить шаг</button></div>
              <div id="workflow-step-list" class="workflow-step-list"></div>
              <details class="workflow-preview">
                <summary>Проверить на примере (без запуска)</summary>
                <p class="muted">Используйте вымышленные данные. Пустые поля считаются неизвестными. Проверка ничего не отправляет и не сохраняет.</p>
                <div class="workflow-grid">
                  <label class="field-label">Статус примера<select id="workflow-sample-status" class="field"><option value="PAID">Оплачен</option><option value="CONFIRMED">Подтверждён</option><option value="REFUNDED">Возврат</option><option value="FAILED">Неуспешный</option><option value="SENT">Отправлен (без триггера)</option><option value="">Неизвестен</option></select></label>
                  <label class="field-label">Направление<select id="workflow-sample-direction" class="field"><option value="OUT">Продажа</option><option value="IN">Покупка</option><option value="">Неизвестно</option></select></label>
                  <label class="field-label">ID карточки примера<input id="workflow-sample-item" class="field" maxlength="128" placeholder="Неизвестен"></label>
                  <label class="field-label">ID покупателя примера<input id="workflow-sample-buyer" class="field" maxlength="128" placeholder="Неизвестен"></label>
                  <label class="field-label">Сумма примера, ₽<input id="workflow-sample-price" class="field" inputmode="decimal" maxlength="15" value="100" placeholder="Неизвестна"></label>
                </div>
                <button type="button" id="workflow-simulate" class="btn btn-quiet">Проверить на примере</button>
                <div id="workflow-simulation-result" class="operation-result" aria-live="polite"></div>
              </details>
            </div>`;
          const stepList = extra.querySelector("#workflow-step-list");
          let invalidatePreview = () => {};
          const addStep = (delay = 0, message = "") => {
            if (stepList.children.length >= 5) { toast("Максимум 5 шагов в одном сценарии."); return; }
            const index = stepList.children.length + 1;
            const step = document.createElement("div"); step.className = "workflow-step";
            step.innerHTML = `<div class="workflow-step-top"><strong>Шаг ${index}</strong><button type="button" class="btn btn-danger btn-small" data-workflow-remove>Удалить</button></div><label class="field-label">Пауза до этого шага, минут<input class="field workflow-delay" type="number" min="0" max="10080" step="1" value="${Number(delay) || 0}"></label><label class="field-label">Текст уведомления<textarea class="field workflow-message" maxlength="240" rows="2" placeholder="{item} · {price} ₽ · сделка #{deal_id}">${esc(message)}</textarea></label>`;
            step.querySelector("[data-workflow-remove]").addEventListener("click", () => { step.remove(); Array.from(stepList.children).forEach((row, i) => { const heading = row.querySelector(".workflow-step-top strong"); if (heading) heading.textContent = `Шаг ${i + 1}`; }); invalidatePreview(); });
            stepList.appendChild(step);
            invalidatePreview();
          };
          addStep(0, "Новая сделка: {item} · {price} ₽ · #{deal_id}");
          extra.querySelector("#workflow-add-step").addEventListener("click", () => addStep(60, "Напоминание по сделке #{deal_id}"));
          const connectionId = (state.bootstrap?.dashboard?.connections || []).find(row => row.active)?.id;
          invalidatePreview = mountWorkflowPreview(extra.querySelector(".workflow-config"), {
            api, beginRead, connectionId, esc
          });
          hint.textContent = "Бот отправит вам уведомление при подходящем новом событии продажи. Сообщения покупателю настраиваются в «Чаты → Автоответы». ID товара и покупателя можно скопировать из карточки или чата; пустые поля означают все товары и покупателей. Действия с товаром или ценой здесь не выполняются.";
        } else if (type === "auto_discount") {
          intervalWrap.innerHTML = "";
          extra.innerHTML = `<div class="workflow-grid"><label class="field-label">ID вашей карточки<input id="discount-item-id" class="field" maxlength="128" placeholder="Скопируйте ID из «Товары»" aria-label="ID товара"></label><label class="field-label">Снизить за один шаг, % (1–50)<input id="discount-percent" class="field" type="number" min="1" max="50" value="5" aria-label="Шаг снижения в процентах"></label><label class="field-label">Проверять каждые, часов (1–2160)<input id="discount-interval-hours" class="field" type="number" min="1" max="2160" value="24" aria-label="Интервал в часах"></label><label class="field-label">Защитная цена, ₽<input id="discount-min-price" class="field" type="number" min="1" max="1000000000" placeholder="Ниже неё не снижать" aria-label="Минимальная цена"></label><label class="field-label">Минимальная прибыль, ₽ (необязательно)<input id="discount-min-profit" class="field" type="number" min="1" max="1000000000" placeholder="Не задана" aria-label="Минимальная прибыль"></label></div>`;
          hint.textContent = "Скидка пропускает недавно проданные и неактивные товары. Новая цена применяется через проверяемую очередь. При заданной минимальной прибыли защитная цена рассчитывается из сохранённой себестоимости и комиссии и имеет приоритет над минимальной ценой.";
        } else {
          intervalWrap.innerHTML = `<label class="field-label">Проверять каждые, минут (15–1440)<input id="automation-interval" class="field" type="number" min="15" max="1440" step="1" value="360" aria-label="Интервал в минутах"></label>`;
          extra.innerHTML = `<label class="field-label">Не больше карточек за запуск (1–20)<input id="automation-limit" class="field" type="number" min="1" max="20" value="20" aria-label="Количество истёкших карточек за запуск"></label>`;
          hint.textContent = "Бот повторно публикует только истёкшие карточки и только при подтверждённой бесплатной опции. Первый пробный запуск — не больше одной карточки. Платное продвижение не покупается. Для ручной проверки откройте «Разовые действия и прежние правила».";
        }
      };
      typeSelect.addEventListener("change", updateExtra);
      updateExtra();
      document.getElementById("automation-create").addEventListener("click", async () => {
        if (!current()) return;
        let settings;
        if (typeSelect.value === "event_workflow" && canCreateWorkflow) {
          try { settings = readWorkflowDraft(extra); }
          catch (error) { toast(error.message); return; }
        } else if (typeSelect.value === "auto_discount" && canCreateDiscount) {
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
        } else if (typeSelect.value === "relist_expired" && canCreateRelist) {
          const interval = Number(document.getElementById("automation-interval").value);
          const limit = Number(document.getElementById("automation-limit").value);
          if (!Number.isSafeInteger(interval) || interval < 15 || interval > 1440
              || !Number.isSafeInteger(limit) || limit < 1 || limit > 20) {
            toast("Укажите целые числа: интервал 15–1440 минут, лимит 1–20 карточек."); return;
          }
          settings = { interval_minutes: interval, limit };
        } else {
          toast("Этот тип автоматизации недоступен."); return;
        }
        const button = document.getElementById("automation-create"); button.disabled = true;
        try { const result = await api("/api/automations", { method: "POST", body: { type: typeSelect.value, settings } }); toast(result.message || "Правило создано."); if (current()) loadAutomations(features); }
        catch (error) { toast(error.message); button.disabled = false; }
      });
    }
  } catch (error) {
    if (current()) box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`;
  }
}

export async function loadAutomationHistory() {
  const box = document.getElementById("workflow-history");
  if (!box) return;
  const current = beginRead(box);
  try {
    const data = await api("/api/automations/history");
    if (!current()) return;
    const labels = { event_workflow_create: "Сценарий создан", event_workflow_run: "Событие обработано", event_workflow_action: "Отложенный шаг выполнен" };
    const rows = (data.items || []).map((item) => `<div class="metric-row"><div><strong class="metric-name">${esc(labels[item.operation] || item.operation)}</strong><div class="muted">${esc(date(item.created_at))}</div></div><span class="tag ${item.result === "ok" ? "good" : "warn"}">${esc(item.result || "—")}</span></div>`).join("");
    box.innerHTML = rows || `<div class="empty-state">Пока нет выполненных сценариев.</div>`;
  } catch (error) { if (!current()) return; box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

export async function loadPriceQueue() {
  const box = document.getElementById("price-queue");
  if (!box) return;
  const current = beginRead(box);
  try {
    const data = await api("/api/price-queue");
    if (!current()) return;
    const reasonLabels = { manual: "Ручное изменение", discount: "Скидка", competitor_recommendation: "Рекомендация конкурента", competitor_auto_reprice: "Автоснижение по конкуренту" };
    const rows = (data.items || []).map((row) => `<div class="metric-row"><div><div class="metric-name">#${number(row.id)} · ${esc(row.item_id)}</div><div class="muted">${esc(reasonLabels[row.reason] || row.reason || "Изменение цены")} · ${esc(row.status)}${row.error ? ` · ${esc(row.error)}` : ""}</div></div><div class="metric-value">${money(row.old_price)} → ${money(row.new_price)}</div></div>`).join("");
    box.innerHTML = rows || `<div class="empty-state">Очередь пока пуста.</div>`;
  } catch (error) { if (!current()) return; box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

export async function downloadFinanceCsv() {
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
