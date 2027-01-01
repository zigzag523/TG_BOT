/** Экран «Конкуренты».
 *
 * Вынесено из монолитного app.js (P1-05); поведение не менялось.
 */
import { api, beginRead, date, esc, metric, money, number, pageHeader, pollJob, state, timestamp, toast, view } from "../core.js?v=266";
import { bindPeerPrices } from "../peer-prices.js?v=266";

export function renderCompetitors() {
  const features = new Set(state.bootstrap.dashboard.features || []);
  if (!features.has("competitor_prices")) {
    view.innerHTML = `${pageHeader("Мониторинг рынка", "Конкуренты", "Мониторинг публичных цен и безопасные рекомендации для ваших товаров.")}<section class="panel"><div class="empty-state">Мониторинг конкурентов доступен на ULTRA или должен быть включён владельцем.</div></section>`;
    return;
  }
  view.innerHTML = `${pageHeader("Мониторинг рынка", "Конкуренты", "Свяжите публичную карточку конкурента со своим товаром. Получайте рекомендации по цене с защитой минимальной прибыли.")}
    <div class="section-head watch-heading"><div class="section-title">Наблюдения и правила</div><button id="competitor-refresh" class="btn btn-quiet">Обновить</button></div>
    <div id="competitor-peer-prices"></div>
    <div id="competitor-watch-list"><section class="panel loading-card"><div class="skeleton-stack" aria-hidden="true"><div class="skeleton skeleton-line"></div><div class="skeleton skeleton-line"></div><div class="skeleton skeleton-line short"></div></div><div class="loading-title">Загружаем публичные цены</div></section></div>
    <section class="panel section-spaced"><div class="section-title">Рекомендации цены</div><p class="muted">Только рекомендации. Применение требует отдельного нажатия и проходит через защищённую очередь изменения цены.</p><div id="competitor-recommendations"><div class="loader"></div></div></section>
    <details class="panel competitor-compact studio-card-details" id="competitor-link-setup"><summary class="section-title">Связать свой товар с конкурентом</summary>
      <div class="field-row"><input class="field" data-own-search="single" maxlength="100" placeholder="Название моего товара">
        <button class="btn btn-quiet" data-search-own-item="single">Найти</button></div>
      <div class="muted" data-own-search-result="single"></div>
      <select class="field" data-own-item="single"><option value="">Выберите свой товар</option></select>
      <input id="link-ref" class="field" maxlength="500" placeholder="ID или ссылка на товар конкурента">
      <button class="btn" id="link-preview">Проверить пару</button><div id="link-result" aria-live="polite"></div>
    </details>
    <details class="panel competitor-compact studio-card-details" id="competitor-watch-setup"><summary class="section-title">Добавить публичную карточку</summary><p class="muted">Укажите ссылку Playerok. Система проверит только публичную карточку и сохранит её текущую цену.</p>
      <input id="competitor-url" class="field" maxlength="500" placeholder="https://playerok.com/products/..." aria-label="Ссылка конкурента">
      <div class="field-row competitor-threshold" style="margin-top:9px"><label class="field-label" for="competitor-threshold">Порог уведомления, %</label><input id="competitor-threshold" class="field" type="number" min="1" max="50" value="5"></div>
      <button id="competitor-add" class="btn" style="width:100%;margin-top:9px">Добавить наблюдение</button></details>
`;
  document.querySelector('[data-search-own-item="single"]').addEventListener("click", () => searchCompetitorOwnItems("single"));
  document.getElementById("link-preview").addEventListener("click", previewSingleLink);
  document.getElementById("link-ref")?.addEventListener("input", invalidateSingleLinkPreview);
  document.querySelector('[data-own-item="single"]')?.addEventListener("change", invalidateSingleLinkPreview);
  document.getElementById("competitor-add").addEventListener("click", addCompetitorWatch);
  document.getElementById("competitor-refresh").addEventListener("click", loadCompetitors);
  loadCompetitors();
}

export async function loadCompetitors() {
  const list = document.getElementById("competitor-watch-list");
  if (!list) return;
  const current = beginRead(list);
  const recBox = document.getElementById("competitor-recommendations");
  const peerBox = document.getElementById("competitor-peer-prices");
  if (peerBox) peerBox.textContent = "";
  if (!list || !recBox) return;
  const recommendationsRequest = api("/api/competitors/recommendations").then(data => ({data}), error => ({error}));
  try {
    const data = await api("/api/competitors");
    if (!current()) return;
    const canAutoReprice = (state.bootstrap.dashboard.features || []).includes("edit_items");
    const rows = data.items || [];
    const setup = document.getElementById("competitor-watch-setup");
    if (setup && Array.isArray(data.items)) {
      if (rows.length) delete setup.dataset.emptyAutoOpened;
      else if (!setup.dataset.emptyAutoOpened) {
        setup.open = true;
        setup.dataset.emptyAutoOpened = "1";
      }
    }
    const activeConnection = state.bootstrap?.dashboard?.connections?.find(row=>row.active)?.id;
    if (activeConnection != null && data.comparison_connection_id === activeConnection) bindPeerPrices(data, peerBox);
    list.innerHTML = rows.length ? rows.map((item) => {
      const points = (item.history || []).map((point) => `<span class="tag">${money(point.price)} · ${esc(date(point.recorded_at))}</span>`).join(" ");
      const rule = item.rule;
      return `<article class="panel section-spaced competitor-compact">
        <div class="delivery-template-head"><div><div class="delivery-template-title">${esc(item.label || item.item_id)}</div><div class="muted">${esc(item.item_id)}</div></div><span class="tag ${item.enabled ? "good" : "warn"}">${item.enabled ? "Работает" : "На паузе"}</span></div>
        <div class="kpi-grid watch-prices">${metric("Текущая цена", money(item.last_price))}${metric("Базовая цена", money(item.baseline_price))}</div>
        ${[item.last_price, item.baseline_price].every(value => (typeof value === "number" || (typeof value === "string" && value.trim())) && Number.isFinite(Number(value)))
          ? `<div class="watch-difference">К базовой цене <strong>${Number(item.last_price) > Number(item.baseline_price) ? "+" : ""}${money(Number(item.last_price) - Number(item.baseline_price))}</strong></div>` : ""}
        <div class="muted">Последняя проверка: ${esc(timestamp(item.last_checked_at))} · порог ${number(item.threshold_percent)}%</div>
        <details class="studio-card-details"><summary>История изменений цены</summary><div class="price-history-points">${points || "Истории изменений пока нет."}</div></details>
        ${rule ? `<div class="metric-row"><span class="metric-name">Связанный товар</span><strong>${esc(rule.own_item_name || rule.own_item_id || "—")}</strong></div><div class="muted">Автоснижение: ${rule.auto_apply ? "включено" : "выключено"}</div>` : '<div class="muted">Свой товар ещё не привязан.</div>'}
        <details class="studio-card-details"><summary>${rule ? "Настроить связанную карточку и стратегию" : "Связать со своим товаром"}</summary>
        <div class="automation-form-grid competitor-grid">
          <div class="field-row competitor-wide"><input class="field" data-own-search="${item.id}" maxlength="100" placeholder="Название моего товара"><button class="btn btn-quiet" type="button" data-search-own-item="${item.id}">Найти</button></div>
          <select class="field select-field competitor-wide" data-own-item="${item.id}" aria-label="Мой товар"><option value="${esc(rule?.own_item_id || "")}">${esc(rule ? (rule.own_item_name || `Связанный товар · ${rule.own_item_id}`) : "Сначала найдите свой товар")}</option></select>
          <div class="muted competitor-wide" data-own-search-result="${item.id}">Выберите собственную карточку по названию. ID будет повторно проверен Playerok при сохранении.</div>
          <label class="competitor-wide">Стратегия<select class="field select-field" data-strategy="${item.id}"><option value="undercut" ${!rule || rule.strategy === "undercut" ? "selected" : ""}>Ниже конкурента</option><option value="match" ${rule?.strategy === "match" ? "selected" : ""}>На уровне конкурента</option></select></label>
          <label>Шаг, ₽<input class="field" data-adjustment="${item.id}" type="number" min="0" max="100000" value="${Number(rule?.adjustment ?? 1)}" placeholder="Сколько ₽ ниже"></label>
          <label>Минимум, ₽<input class="field" data-min-price="${item.id}" type="number" min="1" max="1000000000" value="${Number(rule?.min_price ?? 1)}" placeholder="Минимальная цена ₽"></label>
          <label class="competitor-wide">Целевая прибыль, ₽ (необязательно)<input class="field" data-target-profit="${item.id}" type="number" min="1" max="1000000000" value="${rule?.target_profit == null ? "" : Number(rule.target_profit)}" placeholder="Не задана"></label>
        </div>
        <div class="muted">Если указана целевая прибыль, минимальная цена будет рассчитана по себестоимости и комиссии. Если данных не хватает, правило не сохранится.</div>
        <details class="studio-card-details competitor-advanced" ${rule?.auto_apply ? "open" : ""}><summary>Автоматическое снижение и ограничения</summary>
        <label class="item-select"><input type="checkbox" data-auto-apply="${item.id}" ${rule?.auto_apply ? "checked" : ""} ${canAutoReprice ? "" : "disabled"}> Снижать цену автоматически при снижении цены конкурента</label>
        <div class="competitor-grid"><label class="field-label" for="auto-drop-${item.id}">За шаг, %<input id="auto-drop-${item.id}" class="field" data-max-drop="${item.id}" type="number" min="1" max="25" value="${Number(rule?.max_drop_percent ?? 10)}" ${canAutoReprice ? "" : "disabled"}></label>
        <label class="field-label" for="auto-daily-drop-${item.id}">За 24 ч, %<input id="auto-daily-drop-${item.id}" class="field" data-max-daily-drop="${item.id}" type="number" min="1" max="25" value="${Number(rule?.max_daily_drop_percent ?? 10)}" ${canAutoReprice ? "" : "disabled"}></label>
        <label class="field-label competitor-wide" for="auto-cooldown-${item.id}">Пауза, мин (15–1440)<input id="auto-cooldown-${item.id}" class="field" data-cooldown="${item.id}" type="number" min="15" max="1440" value="${Number(rule?.cooldown_minutes ?? 60)}" ${canAutoReprice ? "" : "disabled"}></label></div>
        <div class="muted">По умолчанию выключено. Бот ограничивает снижение за шаг и за скользящие 24 часа, выдерживает паузу между изменениями, не пересекает защитный минимум и пропускает карточки с продажей за последние 24 часа. Изменение проходит через очередь; автоматического повышения нет.</div></details>
        <div class="delivery-template-actions"><button class="btn" data-save-competitor-rule="${item.id}">Сохранить стратегию</button>${rule ? `<button class="btn btn-quiet" data-remove-competitor-rule="${item.id}">Отвязать товар</button>` : ""}</div></details>
        <div class="delivery-template-actions"><button class="btn btn-quiet" data-toggle-competitor="${item.id}" data-enabled="${item.enabled ? "1" : "0"}">${item.enabled ? "Пауза" : "Включить"}</button><button class="btn btn-danger" data-remove-competitor="${item.id}">Удалить наблюдение</button></div>
      </article>`;
    }).join("") : `<section class="panel"><div class="empty-state">Пока нет наблюдений. Добавьте публичную карточку конкурента в форме ниже.</div></section>`;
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
  } catch (error) {
    if (!current()) return;
    list.innerHTML = `<section class="panel"><div class="error-panel">${esc(error.message)}</div></section>`;
  }
  const recommendations = await recommendationsRequest;
  if (!current()) return;
  if (recommendations.error) {
    recBox.innerHTML = `<div class="error-panel">Рекомендации недоступны: ${esc(recommendations.error.message)}</div>`;
  } else {
    renderCompetitorRecommendations(recBox, recommendations.data);
  }
}

export async function addCompetitorWatch() {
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

export async function searchCompetitorOwnItems(watchId) {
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
    if (watchId === "single" && select.isConnected && select.value !== previous) invalidateSingleLinkPreview();
    resultBox.textContent = items.length
      ? `Найдено: ${items.length}. Источник: ${data.source === "cache" ? (data.stale ? "старый кэш (Playerok недоступен)" : "кэш полного каталога") : "Playerok"}.${data.truncated ? " Показаны первые совпадения; уточните запрос для более точного поиска." : ""} Выберите нужную карточку.`
      : data.truncated
        ? "Каталог слишком большой: просмотрено не более 60 страниц. Уточните название и повторите поиск."
        : "Совпадений нет. Попробуйте другое название или проверьте, что карточка ещё принадлежит этому аккаунту.";
  } catch (error) {
    resultBox.textContent = error.message;
  } finally { button.disabled = false; }
}

export async function saveCompetitorRule(watchId) {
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

export function renderCompetitorRecommendations(box, data) {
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

function invalidateSingleLinkPreview() {
  const box = document.getElementById("link-result");
  if (!box?.textContent) return;
  beginRead(box);
  box.textContent = "Пара изменилась. Проверьте пару заново.";
}

export async function previewSingleLink() {
  const box = document.getElementById("link-result");
  const ownField = document.querySelector('[data-own-item="single"]');
  const competitorField = document.getElementById("link-ref");
  const own = ownField.value;
  const competitor = competitorField.value.trim();
  const current = beginRead(box);
  const matches = () => current() && ownField.value === own && competitorField.value.trim() === competitor;
  if (!own || !competitor) { box.textContent = "Выберите свой товар и укажите конкурента."; return; }
  box.textContent = "Проверяем обе карточки…";
  try {
    const data = await api("/api/competitors/link/preview", {
      method: "POST", body: { own_item_id: own, competitor }
    });
    if (!matches()) return;
    const card = item => `${esc(item.name)} · ID ${esc(item.id)} · ${money(item.price)}`;
    box.innerHTML = `<p>Мой товар: ${card(data.own)}</p><p>Конкурент: ${card(data.competitor)}</p>
      <p class="muted">Только рекомендации по цене конкурента. Минимум — текущая цена своего товара.
      Автоснижение выключено. Цена на Playerok не изменится.</p>
      <button class="btn" id="link-confirm">Связать эти товары</button>`;
    document.getElementById("link-confirm").addEventListener("click", async () => {
      if (!matches()) return;
      box.textContent = "Сохраняем…";
      try {
        await api("/api/competitors/link/confirm", { method: "POST", body: { confirmation_token: data.confirmation_token } });
        const message = "Связь сохранена. Автоснижение выключено.";
        if (current()) box.textContent = message;
        else if (box.isConnected) toast(message);
        if (box.isConnected) await loadCompetitors();
      } catch (error) {
        if (current()) box.textContent = error.message;
        else if (box.isConnected) toast(error.message);
      }
    });
  } catch (error) {
    if (matches()) box.textContent = error.message;
  }
}
