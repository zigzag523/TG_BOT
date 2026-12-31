/** Observed own deal statuses: local display only, no SLA or actions. */
import { api, beginRead, esc, number, state, timestamp } from "./core.js?v=145";
import { mountManualChecklist } from "./manual-checklist.js?v=1";

function worklistStore() {
  const dashboard = state.bootstrap?.dashboard;
  if (dashboard?.deal_worklist_available !== true || !Array.isArray(dashboard.features)
      || !dashboard.features.includes("sales_stats") || !Array.isArray(dashboard.connections)) return null;
  const active = dashboard.connections.filter(row => row?.active === true);
  return active.length === 1 && active[0].status === "active"
    && Number.isSafeInteger(active[0].id) && active[0].id > 0 ? active[0] : null;
}

export function observedWorklistMarkup(expanded = false) {
  return worklistStore() ? `<details class="section-spaced" ${expanded ? "open" : ""}><summary class="section-title">Локальная очередь PAID/SENT · только просмотр</summary><p class="muted">Отдельно показываем сохранённые оплаченные и отмеченные отправленными сделки, в том числе без подтверждённого источника времени оплаты. Сроки здесь не рассчитываются.</p><button id="observed-worklist-load" class="btn btn-quiet" type="button">Показать / обновить очередь</button><div id="observed-worklist-result" aria-live="polite"></div><div id="manual-checklist-result" aria-live="polite"></div><details class="section-spaced"><summary>Подготовить сведения для обращения</summary><label class="muted">ID сделки для черновика обращения<input id="deal-evidence-id" class="field" maxlength="128" placeholder="ID сделки"></label><button id="deal-evidence-load" type="button" class="btn btn-quiet">Подготовить сведения по сделке</button><div id="deal-evidence-result" aria-live="polite"></div></details></details>` : "";
}

const validReference = value => typeof value === "string" && /^[A-Za-z0-9_-]{1,128}$/.test(value);

function validWorklist(data, cid) {
  return data?.version === 1 && data.connection_id === cid && data.read_only === true
    && data.coverage === "local_history_unknown" && data.deadline === "unknown" && data.payment_time === "unknown"
    && data.order === "local_insert" && typeof data.as_of === "string"
    && Array.isArray(data.groups) && data.groups.length === 2
    && data.groups[0]?.status === "PAID" && data.groups[1]?.status === "SENT"
    && data.groups.every(group => Number.isSafeInteger(group.local_count) && group.local_count >= 0
      && Number.isSafeInteger(group.shown_count) && group.shown_count >= 0 && group.shown_count <= 30
      && group.shown_count <= group.local_count && group.truncated === (group.local_count > group.shown_count)
      && Array.isArray(group.items) && group.items.length === group.shown_count
      && group.items.every(row => row && typeof row.deal_id === "string" && typeof row.item_name === "string"
        && (row.first_recorded_at === null || typeof row.first_recorded_at === "string")));
}

export function renderObservedWorklist(data) {
  return `<p class="muted">Локальный снимок на ${esc(timestamp(data.as_of))}. Актуальность и полнота истории неизвестны: данные Playerok сейчас не сверялись. Время оплаты и фактический срок не подтверждены. Порядок локального сохранения, не приоритет SLA.</p>
    ${data.groups.map(group => `<section class="section-spaced"><h3 class="section-title">${group.status === "PAID" ? "PAID · отмечены оплаченными" : "SENT · отмечены отправленными"}</h3><p class="muted">Локальных записей: ${number(group.local_count)} · показано ${number(group.shown_count)}${group.truncated ? " · список ограничен" : ""}.</p>
    ${group.items.length ? group.items.map(row => `<article class="crm-card"><strong>${esc(row.item_name || "Заказ")}</strong><div class="muted">ID сделки: ${esc(row.deal_id)} · Первое локальное сохранение (в т.ч. импорт): ${esc(row.first_recorded_at ? timestamp(row.first_recorded_at) : "неизвестно")}</div>${validReference(row.deal_id) ? `<button type="button" class="btn btn-quiet" data-checklist-deal="${esc(row.deal_id)}" data-checklist-status="${esc(group.status)}">Ручной чек-лист</button>` : ""}</article>`).join("") : '<p class="muted">Нет записей этого статуса в локальной БД. Это не означает отсутствие заказов на Playerok.</p>'}</section>`).join("")}`;
}

function clearManualChecklist() {
  const container = document.getElementById("manual-checklist-result");
  if (container) { beginRead(container); container.textContent = ""; }
}

export async function loadObservedWorklist() {
  clearManualChecklist();
  const store = worklistStore();
  const box = document.getElementById("observed-worklist-result");
  if (!store || !box) return;
  const cid = store.id;
  const read = beginRead(box);
  const current = () => read() && worklistStore()?.id === cid;
  box.textContent = "Читаем локальную очередь…";
  try {
    const data = await api(`/api/seller-tools/worklist?connection_id=${encodeURIComponent(cid)}`);
    if (!current()) return;
    if (!validWorklist(data, cid)) throw new Error("Некорректный ответ очереди.");
    box.innerHTML = renderObservedWorklist(data);
    box.querySelectorAll("[data-checklist-deal]").forEach(button => {
      button.addEventListener("click", () => {
        if (current()) void loadManualChecklist(button.dataset.checklistDeal, button.dataset.checklistStatus);
      });
    });
  } catch (error) { if (current()) box.textContent = error.message || "Не удалось прочитать очередь."; }
}

export async function loadManualChecklist(dealId, expectedStatus) {
  const store = worklistStore();
  const container = document.getElementById("manual-checklist-result");
  if (!store || !container) return;
  const evidence = document.getElementById("deal-evidence-result");
  if (evidence) { beginRead(evidence); evidence.textContent = ""; }
  const read = beginRead(container);
  const cid = store.id;
  const current = () => read() && worklistStore()?.id === cid;
  if (!validReference(dealId) || !["PAID", "SENT"].includes(expectedStatus)) {
    container.textContent = "Выберите активную локальную запись из очереди.";
    return;
  }
  container.textContent = "Проверяем локальную запись…";
  container.scrollIntoView?.({block: "nearest"});
  try {
    const data = await api(`/api/seller-tools/deal-evidence?connection_id=${cid}&deal_id=${encodeURIComponent(dealId)}`);
    if (!current()) return;
    if (data.version !== 1 || data.connection_id !== cid || data.deal_id !== dealId
        || data.read_only !== true || data.observed_status !== expectedStatus) {
      container.textContent = "Запись или локальный статус изменились. Обновите очередь.";
      return;
    }
    mountManualChecklist(container, {dealId, observedStatus: expectedStatus, current, esc});
  } catch {
    if (current()) container.textContent = "Чек-лист недоступен. Обновите очередь и проверьте магазин.";
  }
}

export async function loadDealEvidence(dealId) {
  clearManualChecklist();
  const store = worklistStore();
  const container = document.getElementById("deal-evidence-result");
  if (!store || !container) return;
  const read = beginRead(container);
  const cid = store.id;
  const current = () => read() && worklistStore()?.id === cid;
  if (typeof dealId !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(dealId)) {
    container.textContent = "Введите корректный ID сделки.";
    return;
  }
  container.textContent = "Формируем локальные сведения…";
  try {
    const data = await api(`/api/seller-tools/deal-evidence?connection_id=${cid}&deal_id=${encodeURIComponent(dealId)}`);
    if (!current()) return;
    if (data.version !== 1 || data.connection_id !== cid || data.deal_id !== dealId || data.read_only !== true || typeof data.text !== "string") {
      container.textContent = "Магазин или запись изменились. Повторите запрос.";
      return;
    }
    container.innerHTML = '<label class="muted">Сведения для ручной проверки<textarea class="field" rows="9" readonly data-evidence-preview></textarea></label><button class="btn btn-quiet" type="button" data-evidence-copy>Скопировать черновик</button><div class="muted" data-evidence-status aria-live="polite"></div>';
    const preview = container.querySelector("[data-evidence-preview]");
    preview.value = data.text;
    container.querySelector("[data-evidence-copy]").addEventListener("click", async () => {
      if (!current()) return;
      const status = container.querySelector("[data-evidence-status]");
      try {
        await window.navigator.clipboard.writeText(preview.value);
        if (current()) status.textContent = "Скопировано. Проверьте сведения и дополните их вручную.";
      } catch {
        preview.focus(); preview.select();
        if (current()) status.textContent = "Текст выделен, скопируйте вручную.";
      }
    });
  } catch (error) { if (current()) container.textContent = error.message || "Сведения недоступны."; }
}

export function bindObservedWorklist() {
  document.getElementById("observed-worklist-load")?.addEventListener("click", () => { void loadObservedWorklist(); });
  const field = document.getElementById("deal-evidence-id"), result = document.getElementById("deal-evidence-result");
  field?.addEventListener("input", () => { clearManualChecklist(); if (result) { beginRead(result); result.textContent = ""; } });
  document.getElementById("deal-evidence-load")?.addEventListener("click", () => { void loadDealEvidence(field?.value.trim()); });
}
