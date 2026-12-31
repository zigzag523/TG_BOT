/** Экран «Операции»: перевыставление, пересоздание, автоматизации и очередь цен.
 *
 * Вынесено из монолитного app.js (P1-05); поведение не менялось.
 */
import { api, beginRead, date, esc, initData, metric, money, number, pageHeader, pollJob, runAppAction, state, timestamp, toast, view } from "../core.js?v=144";
import { readWorkflowDraft, mountWorkflowPreview } from "../workflow-preview.js?v=1";

export function renderOperations() {
  const features = new Set(state.bootstrap.dashboard.features || []);
  const canRelist = features.has("relist_expired");
  const canRecreate = features.has("recreate_items");
  const canAutomation = features.has("automation_repeat");
  const canEdit = features.has("edit_items");
  const canListingRules = features.has("excel_import_listing");
  view.innerHTML = `
    ${pageHeader("Операции магазина", "Автоматизации", "Состояние очередей, фоновых заданий и журнала операций. Здесь видно, что требуется от вас, и что бот сделает дальше.")}
    <details class="panel section-spaced"><summary id="control-summary">Диагностика операций</summary>
      <button id="control-refresh" class="btn btn-quiet">Обновить</button>
      <div id="control-center-state" class="operation-result"></div></details>
    ${canRelist ? `<section class="panel section-spaced"><div class="section-title">Массовое автоподнятие просроченных карточек</div><p class="muted">Автоподнятие здесь означает повторную публикацию только товаров со статусом «истёк», а не покупку платного продвижения. Можно выбрать до 20 карточек за запуск (для первого пробного запуска — 1); перед каждой операцией проверяется статус и доступность бесплатного тарифа. Для регулярного запуска создайте автоматизацию ниже.</p><label class="field-label">Лимит за запуск (1–20, сохранится при проверке)<input id="relist-limit" class="field" type="number" min="1" max="20" step="1" required value="${esc(state.bootstrap.dashboard.relist_limit ?? 20)}"></label><button id="relist-preview" class="btn">Проверить истёкшие</button><div id="relist-box" class="operation-result"></div></section>` : ""}
    ${canRecreate ? `<section class="panel section-spaced"><div class="section-title">Замена старой карточки</div><p class="muted">Сначала проверим, доступно ли безопасное копирование. Если Playerok скрыл данные для выдачи, используйте собственные исходные значения через Excel. Старая карточка не удаляется до проверки новой. Действуют правила площадки о дубликатах.</p><div class="action-row"><button id="recreate-preview" class="btn">Проверить возможность замены</button><button id="recreate-manual" class="btn btn-quiet">Замена из Excel</button></div><div id="recreate-box" class="operation-result"></div></section>` : ""}
    ${canAutomation ? `<section class="panel section-spaced"><div class="section-title">Автоматизации</div><div class="muted">Управление задачами, которые уже поддерживаются планировщиком.</div><div id="automation-list" class="operation-result"><div class="loader"></div></div>
      <div id="automation-create-area" class="automation-create"></div><div class="section-head"><div class="section-title">История сценариев</div><button id="workflow-history-refresh" class="btn btn-quiet">Обновить</button></div><div id="workflow-history" class="operation-result"><div class="loader"></div></div></section>` : `<section class="panel section-spaced"><div class="muted">Повторные автоматизации недоступны на текущем тарифе или выключены владельцем.</div></section>`}
    ${canListingRules ? `<details class="panel section-spaced"><summary class="section-title">Дополнительно · расписание новых карточек</summary><p class="muted">Не перевыставляет старые товары. Сохраняет шаблон нового товара и запускает его создание по расписанию. Подходит только если вам действительно нужны разные новые карточки и это разрешено правилами Playerok. Для проверки сначала используйте черновики. Не создавайте дубликаты.</p>
      <div class="builder-flow"><span>1 · Расписание</span><span class="builder-arrow">→</span><span>2 · Создать товары</span><span class="builder-arrow">→</span><span>3 · Черновик / публикация</span></div>
      <div id="listing-rule-list" class="operation-result"><div class="loader"></div></div>
      <div id="listing-rule-builder" class="automation-create"></div></details>` : ""}
    ${canEdit ? `<section class="panel section-spaced"><div class="section-title">Смены цен · защита от конфликтов</div><p class="muted">Это список запросов на изменение цены, а не дополнительная комиссия. Бот выполняет их по очереди, перед записью заново читает цену на Playerok и отменяет устаревшее изменение, если цена уже была изменена вручную. Здесь видны ожидание, результат и ошибки.</p><div id="price-queue" class="operation-result"><div class="loader"></div></div></section>` : ""}`;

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
    loadAutomations(features); loadAutomationHistory();
    document.getElementById("workflow-history-refresh")?.addEventListener("click", loadAutomationHistory);
  }
  if (canListingRules) loadListingRules();
  if (canEdit) loadPriceQueue();
}

export async function loadControlCenter() {
  const box = document.getElementById("control-center-state");
  const refresh = document.getElementById("control-refresh");
  if (!box) return;
  const current = beginRead(box);
  if (refresh) refresh.disabled = true;
  box.innerHTML = `<div class="loader"></div><div class="muted">Обновляем состояние очередей и диагностику…</div>`;
  try {
    const data = await api("/api/operations");
    if (!current()) return;
    renderControlCenter(box, data);
  } catch (error) {
    if (!current()) return;
    box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`;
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
  const attention = Number(s.relist_attention || 0) + Number(s.recreate_attention || 0)
    + Number(s.delivery_attention || 0) + Number(s.listing_attention || 0)
    + Number(s.recovery_failed || 0) + Number(s.recovery_unknown || 0)
    + Number(s.recovery_interrupted || 0);
  const status = String(s.connection_status || "");
  const alert = status.startsWith("🔴") || activeIncidents.length > 0 || attention > 0
    || Number(s.price_failed || 0) > 0 || Number(s.task_errors || 0) > 0;
  const incomplete = data.snapshot_available === false || warnings.length || !status.startsWith("🟢");
  const health = alert ? "Требует внимания" : incomplete ? "Данные неполные" : "Нет активных предупреждений";
  const summary = document.getElementById("control-summary");
  if (summary) summary.textContent = alert ? "Диагностика операций · требует внимания" : "Диагностика операций";
  if (data.snapshot_available === false) {
    box.innerHTML = `<div class="muted">${warnings.map(esc).join(" ")} Состояние очередей неизвестно.</div>`;
    return;
  }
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
    <div class="metric-row"><div><div class="metric-name">${esc(row.operation || "Операция")}</div><div class="muted">${timestamp(row.created_at)}</div></div><div class="metric-value">${esc(resultText(row.result))}</div></div>`).join("");
  const failureBreakdown = Array.isArray(s.failure_breakdown) ? s.failure_breakdown : [];
  const failureMarkup = failureBreakdown.map((row) => `<div class="metric-row"><span class="metric-name">${esc(row[0] || "Операция")}</span><span class="metric-value">${number(row[1] || 0)}</span></div>`).join("");
  const jobMarkup = jobs.slice(0, 8).map((job) => `
    <div class="metric-row"><div><div class="metric-name">${esc(job.action || "Операция")} · ${esc(String(job.job_id || "").slice(0, 8))}</div><div class="muted">${timestamp(Number(job.created_at) * 1000)}</div></div><div class="metric-value">${job.status === "running" ? "Выполняется" : job.status === "succeeded" ? "Выполнено" : job.status === "failed" ? "Ошибка" : "Не завершено"}</div></div>`).join("");
  box.innerHTML = `
    <div class="status-chip ${alert ? "danger" : incomplete ? "" : "success"}">${esc(health)}</div>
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
    <div class="metric-row"><span class="metric-name">Истёкшие · требуют проверки</span><span class="metric-value">${number(s.relist_attention || 0)}</span></div>
    <div class="metric-row"><span class="metric-name">Пересоздание · требуют проверки</span><span class="metric-value">${number(s.recreate_attention || 0)}</span></div>
    <div class="metric-row"><span class="metric-name">Автовыдача · требуют проверки</span><span class="metric-value">${number(s.delivery_attention || 0)}</span></div>
    <div class="metric-row"><span class="metric-name">Публикация · неизвестный результат</span><span class="metric-value">${number(s.listing_attention || 0)}</span></div>
    <div class="metric-row"><span class="metric-name">Мониторинг конкурентов</span><span class="metric-value">${number(s.competitor_watches || 0)}</span></div>
    <div class="metric-row"><span class="metric-name">Восстановление · сбой, неизвестный исход, прервано</span><span class="metric-value">${number(s.recovery_failed || 0)} / ${number(s.recovery_unknown || 0)} / ${number(s.recovery_interrupted || 0)}</span></div>
    <div class="section-head"><div class="section-title">Радар продавца</div><div class="section-note">Активных проблем: ${number(activeIncidents.length)}</div></div>
    ${incidentMarkup || (warnings.length ? "" : `<div class="empty-state">Активных инцидентов не обнаружено.</div>`)}
    <div class="section-head"><div class="section-title">Фоновые задания</div><div class="section-note">Активно: ${number(runningJobs.length)}</div></div>
    ${jobMarkup || `<div class="empty-state">Заданий Mini App в текущем процессе нет.</div>`}
    <div class="section-head"><div class="section-title">Последние события</div><div class="section-note">Без технических деталей и секретов</div></div>
    ${historyMarkup || `<div class="empty-state">Событий пока нет.</div>`}
    <p class="muted">Обновлено: ${timestamp(data.generated_at)}. ${esc(data.note || "")} Счётчик неуспешных записей включает, например, отклонённые попытки входа и ошибки синхронизации каталогов; это не число активных поломок. Активные проблемы показаны отдельными очередями выше. Фоновые задания отображаются только пока работает текущий процесс; постоянный журнал операций хранится отдельно.</p>`;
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
  } catch (error) { if (!current()) return; list.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

export function renderListingRuleBuilder(container) {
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
  box.innerHTML = `<div class="muted">Подбираем карточку и проверяем ограничения…</div>`;
  try {
    const data = await api("/api/actions/recreate/preview", { method: "POST", body: {} });
    if (!current()) return;
    state.recreatePreview = data.can_confirm ? String(data.confirmation_token || "") : "";
    box.innerHTML = `<div class="preview-copy">${esc(data.message).replace(/\n/g, "<br>")}</div>${data.can_confirm ? `<div class="action-row"><button id="recreate-confirm" class="btn">Подтверждаю пересоздание</button><button id="recreate-cancel" class="btn btn-quiet">Отмена</button></div>` : ""}`;
    const confirm = document.getElementById("recreate-confirm");
    const cancel = document.getElementById("recreate-cancel");
    if (confirm) confirm.addEventListener("click", runRecreate);
    if (cancel) cancel.addEventListener("click", async () => {
      try { const result = await api("/api/actions/recreate/cancel", { method: "POST", body: {} }); box.innerHTML = `<div class="muted">${esc(result.message)}</div>`; state.recreatePreview = ""; }
      catch (error) { toast(error.message); }
    });
  } catch (error) { if (current()) box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

export async function runRecreate() {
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

export async function loadAutomations(features) {
  const box = document.getElementById("automation-list");
  const createArea = document.getElementById("automation-create-area");
  try {
    const data = await api("/api/automations");
    const rows = (data.items || []).map((task) => {
      const typeName = ({ relist_expired: "Автоподнятие истёкших (повторная публикация)", recreate_auto: "Авто-пересоздание", auto_discount: "Автоскидка", event_workflow: "Сценарий по событию" })[task.type] || task.type;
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
              <details class="workflow-preview" open>
                <summary>Тестовый пример (без запуска)</summary>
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
            : `<label class="field-label">Количество истёкших карточек за запуск<input id="automation-limit" class="field" type="number" min="1" max="20" value="20" aria-label="Количество истёкших карточек за запуск"></label>`;
          hint.textContent = recreate
            ? "Авто-пересоздание доступно только после успешного ручного пересоздания и проверки результата."
            : "Регулярная повторная публикация только истёкших карточек: до 20 за запуск. Первый пробный автоматический запуск защищён лимитом в 1 карточку; платное продвижение активных товаров здесь не покупается.";
        }
      };
      typeSelect.addEventListener("change", updateExtra);
      updateExtra();
      document.getElementById("automation-create").addEventListener("click", async () => {
        let settings;
        if (typeSelect.value === "event_workflow") {
          try { settings = readWorkflowDraft(extra); }
          catch (error) { toast(error.message); return; }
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
