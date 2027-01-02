/** Экран «Аккаунт»: команда, настройки уведомлений и диагностика.
 *
 * Вынесено из монолитного app.js (P1-05); поведение не менялось.
 */
import { bindCostPackage, costPackageCard } from "../cost-package.js?v=266";
import { api, beginRead, runAppAction, bindConnectionSwitch, connectionRows, date, esc, featureName, metric, money, number, pageHeader, state, toast, view } from "../core.js?v=266";

import { bindLowDataToggle } from "../display-prefs.js?v=266";

// The server returns this owner-only projection from the signed bootstrap.
function onboardingChecklist(data) {
  const step = data.onboarding_readiness;
  if (!step || step.version !== 1 || !Array.isArray(data.connections)) return "";
  const selected = data.connections.filter(row => row?.active);
  if (selected.length > 1 || (selected[0]?.id ?? null) !== step.connection_id) return "";
  const connLabels = { missing: "Нет подключения", disabled: "Подключения отключены",
    pending: "Не подтверждено", unverified: "Нет локального подтверждения",
    auth_failed: "Последняя авторизация отклонена", error: "Последняя проверка с ошибкой",
    recorded: "Подтверждение записано локально", unknown: "Неизвестно" };
  const accessLabels = { allowed: "Разрешён", no_subscription: "Нет действующей подписки",
    disabled: "Недоступен на текущем тарифе или отключён", unknown: "Неизвестно" };
  const localSnapshot = step.connection === "recorded" && step.catalog_access === "allowed"
    && step.first_snapshot === "observed" && selected[0]?.status === "active";
  const next = localSnapshot
    ? "Откройте обзор и посмотрите имеющийся снимок каталога без торговых изменений."
    : step.connection !== "recorded"
      ? "Сначала уточните допустимый способ подключения и проверьте его состояние."
      : step.catalog_access !== "allowed"
        ? "Сначала проверьте текущий тариф и доступ к просмотру каталога."
        : "Дождитесь первого локального снимка. Пока нельзя сделать вывод о наличии товаров.";
  return `<section class="panel"><div class="section-title">Первый результат · проверочный список</div>
    <div class="metric-row"><span class="metric-name">Подключение</span><span>${esc(connLabels[step.connection] || "Неизвестно")}</span></div>
    <div class="metric-row"><span class="metric-name">Доступ к каталогу</span><span>${esc(accessLabels[step.catalog_access] || "Неизвестно")}</span></div>
    <div class="metric-row"><span class="metric-name">Первый локальный снимок</span><span>${localSnapshot ? "Получен ранее" : "Неизвестно"}</span></div>
    <p class="muted">${esc(next)}</p>
    ${localSnapshot ? '<button id="onboarding-overview" type="button" class="btn btn-quiet">Открыть обзор</button>' : ""}
    <p class="muted">Только локальная проверка. Полнота каталога, текущая авторизация Playerok и разрешение на хранение ключей в облаке не подтверждаются; ключ здесь не запрашивается.</p>
    </section>`;
}

// The exact UTC intervals are persisted locally; no estimate or renewal action.
function subscriptionTimeline(data) {
  const timeline = data.subscription_timeline;
  if (!timeline || timeline.version !== 1 || timeline.source !== "local_subscription_records") return "";
  const stamp = value => typeof value === "string" && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(value)
    && Number.isFinite(Date.parse(value)) ? value.replace("T", " ").replace("Z", " UTC") : null;
  const valid = row => row && ["START", "PRO", "ULTRA"].includes(row.plan)
    && stamp(row.starts_at) && stamp(row.expires_at) && row.starts_at < row.expires_at;
  const states = ["active", "none", "owner", "unknown"];
  const asOf = stamp(timeline.as_of);
  if (!states.includes(timeline.state) || !asOf || !Array.isArray(timeline.queued)
      || timeline.queued.length > 20 || typeof timeline.has_more !== "boolean") return "";
  const rowMarkup = (row, label) => `<div class="metric-row"><div><strong>${esc(row.plan)}</strong><div class="muted">${esc(label)}</div>
      <div class="muted">С ${esc(stamp(row.starts_at))}<br>До ${esc(stamp(row.expires_at))} (не включительно)</div></div></div>`;
  const validRows = timeline.queued.every(valid)
    && (timeline.state === "active" ? valid(timeline.current) : timeline.current === null);
  let content = "";
  if (!validRows || timeline.state === "unknown") {
    content = '<div class="muted">Периоды не подтверждены по локальным записям.</div>';
  } else if (timeline.state === "owner") {
    content = '<div class="muted">Служебный доступ OWNER не зависит от срока подписки.</div>';
  } else {
    content = timeline.state === "active" ? rowMarkup(timeline.current, "Действующий период")
      : '<div class="muted">На момент снимка действующей подписки нет.</div>';
    content += timeline.queued.length ? timeline.queued.map(row => rowMarkup(row, "Записанный будущий период")).join("")
      : '<div class="muted">Других записанных будущих периодов нет.</div>';
    if (timeline.has_more) content += '<div class="muted">Показаны первые 20 будущих периодов; список ограничен.</div>';
  }
  return `<details class="panel studio-other-actions"><summary class="section-title">Периоды подписки</summary>
    <p class="muted">Локальные записи на ${esc(asOf)}. Границы указаны в UTC.</p>
    ${content}
    <p class="muted">Будущий период не обещает автоматическое продление или неизменные права. Доступные сейчас функции указаны ниже; права проверяются отдельно при каждом действии. Этот список ничего не меняет и не оплачивает.</p></details>`;
}

export async function loadSupportSnapshot(container, connection) {
  if (!container || !Number.isInteger(connection) || connection <= 0) return;
  const current = beginRead(container);
  container.textContent = "Формируем локальный пакет без секретов…";
  try {
    const data = await api(`/api/diagnostics/support?connection_id=${connection}`);
    if (!current()) return;
    if (data.connection_id !== connection || data.schema !== 1 || typeof data.text !== "string") {
      container.textContent = "Не удалось подтвердить область пакета. Повторите запрос.";
      return;
    }
    container.innerHTML = '<label class="muted">Проверьте текст перед передачей поддержке<textarea readonly rows="9" class="field" data-support-preview></textarea></label><button type="button" class="btn btn-quiet" data-support-copy>Скопировать</button><div data-support-copy-status aria-live="polite" class="muted"></div>';
    const field = container.querySelector("[data-support-preview]");
    field.value = data.text;
    const copy = container.querySelector("[data-support-copy]");
    copy.addEventListener("click", async () => {
      if (!current()) return;
      const note = container.querySelector("[data-support-copy-status]");
      try {
        await window.navigator.clipboard.writeText(field.value);
        if (current()) note.textContent = "Скопировано. Передайте текст поддержке вручную.";
      } catch {
        field.focus(); field.select();
        if (current()) note.textContent = "Текст выделен. Скопируйте его вручную.";
      }
    });
  } catch (error) {
    if (current()) container.textContent = error.message || "Не удалось сформировать пакет.";
  }
}

export function keyLifecycleNote(data) {
  if (data?.mode === "no_expiry") return "По вашей отметке ключ бессрочный; Playerok это не подтверждал.";
  if (data?.mode === "date" && Number.isInteger(data.days_remaining)) {
    const days = data.days_remaining;
    return days < 0 ? "Введённая дата уже прошла. Проверьте ключ в официальных настройках."
      : days === 0 ? "Введённая дата наступает сегодня; точное время истечения неизвестно."
      : `До введённой даты: ${number(days)} дн. Это ориентир, не проверка Playerok.`;
  }
  return "Срок ключа неизвестен. При желании укажите дату из официальных настроек.";
}

export async function loadKeyLifecycle(container, connection) {
  if (!container || !Number.isSafeInteger(connection) || connection <= 0) return;
  const read = beginRead(container);
  const current = () => read() && state.bootstrap?.dashboard?.connections?.find(row => row.active)?.id === connection;
  container.textContent = "Читаем локальную отметку срока…";
  function render(data) {
    if (!current()) return;
    if (data.connection_id !== connection || data.actual_expiry_verified !== false
        || !["unknown","date","no_expiry"].includes(data.mode)
        || typeof data.generation !== "string" || !/^[a-f0-9]{64}$/.test(data.generation)
        || !Number.isSafeInteger(data.revision)) {
      container.textContent = "Не удалось подтвердить текущую отметку. Обновите страницу.";
      return;
    }
    container.innerHTML = `<div class="muted">${esc(keyLifecycleNote(data))}</div>
      <label>Срок действия по вашей отметке<select class="field select-field" data-key-mode>
        <option value="unknown">Не знаю</option><option value="date">Известна дата</option><option value="no_expiry">Бессрочный</option></select></label>
      <label>Дата из Playerok<input type="date" min="2000-01-01" max="2100-12-31" class="field" data-key-date></label>
      <button type="button" class="btn btn-quiet" data-key-save>Сохранить отметку</button><div aria-live="polite" class="muted" data-key-status></div>
      <p class="muted">Никаких проверок, замены или отзыва ключа. Дата вводится вручную и не доказывает действительность ключа.</p>`;
    const mode = container.querySelector("[data-key-mode]"), dateField = container.querySelector("[data-key-date]");
    const save=container.querySelector("[data-key-save]"), note=container.querySelector("[data-key-status]");
    mode.value=data.mode; dateField.value=data.expiry_date || ""; dateField.disabled=data.mode!=="date";
    mode.addEventListener("change",()=>{dateField.disabled=mode.value!=="date";});
    save.addEventListener("click",async()=>{
      if(!current() || save.disabled) return;
      const value=mode.value, expiry=value==="date"?dateField.value:null;
      if(value==="date" && !expiry){note.textContent="Укажите дату.";return;}
      save.disabled=true;
      try{
        const updated=await api("/api/accounts/key-lifecycle",{method:"POST",body:{
          connection_id:connection,generation:data.generation,revision:data.revision,mode:value,expiry_date:expiry}});
        if(!current()) return;
        render(updated);
        const result=container.querySelector("[data-key-status]");
        if(result) result.textContent="Локальная отметка сохранена.";
      }catch(error){if(current()) note.textContent="Не удалось сохранить отметку. Обновите данные: ключ или права могли измениться.";}
      finally{save.disabled=false;}
    });
  }
  try{
    const data=await api(`/api/accounts/key-lifecycle?connection_id=${connection}`);
    if(current()) render(data);
  }catch(error){if(current()) container.textContent="Не удалось проверить локальную отметку срока.";}
}

export function accountConnectionControls(data) {
  const connected = (data.connections || []).some(row => row.active && row.status === "active");
  return `
    <div class="section-head"><div class="section-title">Подключения Playerok</div><div class="section-note">${(data.connections || []).length} шт.</div></div>
    <section class="panel">${connectionRows(data.connections, data.can_manage_connections === true)}</section>
    ${data.key_lifecycle_available===true ? '<section class="panel"><details><summary class="section-title">Срок API-ключа</summary><p class="muted">Ручная отметка даты существующего ключа, без передачи или повторной авторизации.</p><button id="key-lifecycle-load" type="button" class="btn btn-quiet">Показать отметку</button><div id="key-lifecycle-content" aria-live="polite"></div></details></section>' : ""}
    ${data.can_manage_connections === true && data.active_connection_status !== "not_available" ? `<details class="panel studio-other-actions" ${connected ? "" : "open"}><summary class="section-title">Подключить магазин или заменить API-ключ</summary>
      <label for="key-target">Подключение Playerok</label>
        <select id="key-target" class="field select-field">
          <option value="">Новый аккаунт</option>
          ${(data.connections || []).filter(row => row.status !== "disabled").map(row =>
            `<option value="${Number(row.id)}">Заменить ключ · ${esc(row.label)}</option>`).join("")}
        </select>
        <label for="playerok-key">API-ключ Playerok</label>
        <input id="playerok-key" type="password" class="field" placeholder="plk_…" autocomplete="off" autocapitalize="off" spellcheck="false" maxlength="1024">
      <p class="muted">При смене способа входа выберите прежний аккаунт, чтобы сохранить настройки и историю.</p>
      <button id="save-key" class="btn">Проверить и сохранить</button>
    </details>` : ""}
    <p class="muted" style="margin:8px 3px">${data.can_manage_connections === true ? "Смена активного аккаунта переключает каталог, сделки, шаблоны выдачи и автоматизации. API-ключ можно заменить выше или отправить боту в личном чате командой /connect." : "Активный магазин и его подключение выбирает владелец."}</p>
`;
}

function diagnosticsPanel(expanded) {
  return `<details class="panel studio-other-actions" id="account-diagnostics-details" ${expanded ? "open" : ""}><summary class="section-title">Диагностика подключения (без торговых изменений)</summary><div id="account-diagnostics"><div class="skeleton skeleton-line" aria-hidden="true"></div><div class="skeleton skeleton-line short" aria-hidden="true"></div><div class="muted">Проверяем локальное состояние…</div></div></details>`;
}

export function renderAccount() {
  const data = state.bootstrap.dashboard;
  const user = state.bootstrap.user;
  const connectionAttention = ["auth_failed", "error"].includes(data.active_connection_status);
  view.innerHTML = `
    ${pageHeader("Профиль и подключения", "Аккаунт и настройки", "Профиль Telegram, тариф и доступные функции.")}
    ${accountConnectionControls(data)}
    ${connectionAttention ? diagnosticsPanel(true) : ""}
    ${state.bootstrap.dashboard.active_connection_status !== "active" ? onboardingChecklist(data) : ""}
    <section class="panel profile-card">
      <div class="eyebrow">Профиль Telegram</div><div class="hero-greeting">${esc([user.first_name, user.last_name].filter(Boolean).join(" ") || "Пользователь")}</div><div class="muted">${user.username ? `@${esc(user.username)}` : "Telegram-профиль подтверждён"}</div>
      <div class="metric-row" style="margin-top:12px"><div class="metric-name">Тариф</div><div class="metric-value">${esc(data.plan || "Нет подписки")}</div></div>
      <div class="metric-row"><div class="metric-name">Подписка до</div><div class="metric-value">${date(data.subscription_expires_at)}</div></div>
      <div class="metric-row"><div class="metric-name">Часовой пояс</div><div class="metric-value">${esc(data.stats_timezone || "Не указан")}</div></div>
      <div class="metric-row"><div class="metric-name">Отчёты</div><div class="metric-value">${data.stats_visible ? "Включены" : "Отключены"}</div></div>
    </section>
    ${subscriptionTimeline(data)}
    <div class="section-head"><div class="section-title">Состояние аккаунта Playerok</div><button id="seller-account-refresh" class="btn btn-quiet">Обновить</button></div>
    <section class="panel"><div id="seller-account-state"><div class="skeleton skeleton-line" aria-hidden="true"></div><div class="skeleton skeleton-line short" aria-hidden="true"></div><div class="muted">Загружаем профиль и состояние кошелька…</div></div></section>
    <div class="section-head"><div class="section-title">Центр уведомлений</div><div class="section-note">Продажи · сообщения · инциденты · дайджест</div></div>
    <section class="panel"><div id="notification-settings"><div class="skeleton skeleton-line" aria-hidden="true"></div><div class="skeleton skeleton-line short" aria-hidden="true"></div><div class="muted">Загружаем настройки уведомлений…</div></div></section>
    <details class="panel studio-other-actions" id="account-advanced"><summary class="section-title">Дополнительные настройки</summary>
    ${state.bootstrap.dashboard.active_connection_status === "active" ? onboardingChecklist(data) : ""}
    <details class="panel studio-other-actions"><summary class="section-title">Отображение и экономия трафика</summary>
      <label class="muted" style="display:flex;align-items:center;gap:8px;margin:8px 0"><input type="checkbox" id="low-data-toggle"> Экономить трафик</label>
      <p class="muted">В этой сессии фото товаров и следующие страницы кошелька и отзывов загружаются только по запросу. Не меняет работу магазина и автоматизаций.</p>
    </details>
    <div class="section-head"><div class="section-title">Доступные функции</div></div>
    <section class="panel">${(data.features || []).map((feature) => `<span class="tag tag-list">${esc(featureName(feature))}</span>`).join("") || `<div class="muted">Пока нет активных функций.</div>`}</section>
    <div class="muted" style="margin:12px 3px">Сохранённый API-ключ нигде не показывается. ${data.can_manage_connections === true ? "Заменить ключ или подключить новый аккаунт можно выше или в Telegram-боте командой /connect." : "Управлять подключением может только владелец."}</div>
    <details class="panel studio-other-actions" id="account-team-details"><summary class="section-title">Команда магазина · сотрудники и приглашения</summary><div id="team-settings"><div class="skeleton skeleton-line" aria-hidden="true"></div><div class="skeleton skeleton-line short" aria-hidden="true"></div><div class="muted">Загружаем команду…</div></div></details>
    ${connectionAttention ? "" : diagnosticsPanel(false)}
    ${costPackageCard(data)}
    ${data.support_snapshot_available === true ? '<section class="panel"><details><summary class="section-title">Пакет для поддержки</summary><p class="muted">Только владельцу: сохранённые категории состояния без ключей, реквизитов и сырых журналов. Никуда не отправляется автоматически.</p><button id="support-snapshot-load" type="button" class="btn btn-quiet">Подготовить пакет</button><div id="support-snapshot-content"></div></details></section>' : ""}
    </details>`;
  const onboardingOverview = document.getElementById("onboarding-overview");
  onboardingOverview?.addEventListener("click", () => {
    if (onboardingOverview.isConnected && state.bootstrap?.dashboard === data) runAppAction("navigate", "home");
  });
  bindLowDataToggle(document.getElementById("low-data-toggle"));
  bindConnectionSwitch();
  bindCostPackage(data);
  document.getElementById("key-lifecycle-load")?.addEventListener("click",()=>{
    const connection=state.bootstrap?.dashboard?.connections?.find(row=>row.active)?.id;
    loadKeyLifecycle(document.getElementById("key-lifecycle-content"),connection);
  });
  document.getElementById("support-snapshot-load")?.addEventListener("click", () => {
    const store = state.bootstrap?.dashboard?.connections?.find(row => row.active);
    loadSupportSnapshot(document.getElementById("support-snapshot-content"), store?.id);
  });
  document.getElementById("save-key")?.addEventListener("click", async event => {
    if (data.can_manage_connections !== true || state.bootstrap?.dashboard !== data) return;
    const field = document.getElementById("playerok-key");
    const target = document.getElementById("key-target").value;
    const button = event.currentTarget;
    button.disabled = true;
    try {
      const request = api("/api/accounts/key", {
        method: "POST", body: { api_key: field.value.trim(), connection_id: target ? Number(target) : null }
      });
      field.value = "";
      const result = await request;
      toast(result.message);
      if (result.ok) await runAppAction("bootstrap");
    } catch (error) {
      toast(error.message);
    } finally {
      field.value = "";
      button.disabled = false;
    }
  });
  loadSellerAccount();
  document.getElementById("seller-account-refresh")?.addEventListener("click", loadSellerAccount);
  loadNotificationSettings();
  bindLazyAccountPanel("account-team-details", loadTeam);
  bindLazyAccountPanel("account-diagnostics-details", loadAccountDiagnostics);
}

function bindLazyAccountPanel(id, load) {
  const section = document.getElementById(id);
  let loaded = false;
  const open = () => {
    if (section && section.isConnected !== false && section.open && !loaded) {
      loaded = true;
      load();
    }
  };
  section?.addEventListener("toggle", open);
  open();
}

export async function loadTeam() {
  const box = document.getElementById("team-settings");
  if (!box) return;
  const current = beginRead(box);
  try {
    const data = await api("/api/team");
    if (!current()) return;
    const members = data.members || [];
    box.innerHTML = `<p class="muted">Добавляйте сотрудников по Telegram ID. Оператор может выполнять доступные магазину действия. Аналитик видит товары, продажи и состояние операций, но не может ничего менять. Приглашение начнёт действовать только после подтверждения самим сотрудником в его Telegram-аккаунте.</p>
      <div class="automation-form-grid"><input id="team-telegram-id" class="field" type="number" min="1" step="1" placeholder="Telegram ID сотрудника"><select id="team-role" class="field select-field"><option value="operator">Оператор</option><option value="analyst">Аналитик · только чтение</option></select></div>
      <button id="team-add" class="btn" style="margin-top:9px">Пригласить сотрудника</button>
      <div class="section-note" style="margin-top:14px">Сотрудники</div>${members.length ? members.map((item) => `<div class="metric-row"><div><div class="metric-name">${esc(item.member_telegram_id)}</div><div class="muted">${item.role === "analyst" ? "Аналитик · только просмотр" : "Оператор · действия магазина"}${item.consent_status === "pending" ? " · ожидает подтверждения" : item.consent_status === "declined" ? " · приглашение отклонено" : ""}</div></div><button class="btn btn-danger" data-team-remove="${number(item.id)}">Удалить</button></div>`).join("") : `<div class="empty-state">Сотрудников пока нет.</div>`}`;
    document.getElementById("team-add").addEventListener("click", async (event) => {
      const button = event.currentTarget; const raw = document.getElementById("team-telegram-id").value.trim();
      const memberId = Number(raw); const role = document.getElementById("team-role").value;
      if (!/^\d{1,20}$/.test(raw) || !Number.isSafeInteger(memberId) || memberId <= 0) { toast("Введите корректный Telegram ID."); return; }
      button.disabled = true;
      try { const result = await api("/api/team", { method: "POST", body: { telegram_id: memberId, role } }); toast(result.message || "Приглашение отправлено."); await loadTeam(); }
      catch (error) { toast(error.message); button.disabled = false; }
    });
    box.querySelectorAll("[data-team-remove]").forEach((button) => button.addEventListener("click", async () => {
      if (!window.confirm("Удалить сотрудника из команды?")) return;
      button.disabled = true;
      try { await api(`/api/team/${button.dataset.teamRemove}`, { method: "DELETE", body: {} }); toast("Доступ сотрудника отозван."); await loadTeam(); }
      catch (error) { toast(error.message); button.disabled = false; }
    }));
  } catch (error) {
    if (!current()) return;
    if (String(error.message || "").includes("владельц")) {
      box.innerHTML = `<div class="muted">${esc(error.message)} Командой может управлять только владелец магазина.</div>`;
      return;
    }
    try {
      const invites = (await api("/api/team/invites")).invites || [];
      if (!current()) return;
      box.innerHTML = `<p class="muted">Входящие приглашения в команду. Доступ появится только после вашего подтверждения.</p>${invites.length ? invites.map((item) => `<div class="metric-row"><div><div class="metric-name">Магазин TG ${esc(item.owner_telegram_id)}</div><div class="muted">${item.role === "analyst" ? "Аналитик · только просмотр" : "Оператор · действия магазина"}</div></div><span><button class="btn" data-team-accept="${esc(item.invite_token)}">Принять</button> <button class="btn btn-quiet" data-team-decline="${esc(item.invite_token)}">Отклонить</button></span></div>`).join("") : `<div class="empty-state">Приглашений нет.</div>`}`;
      const respond = async (id, accept) => {
        try { const result = await api(`/api/team/invites/${id}`, { method: "POST", body: { accept } }); toast(result.message || "Готово."); await runAppAction("bootstrap"); }
        catch (error) { toast(error.message); }
      };
      box.querySelectorAll("[data-team-accept]").forEach((button) => button.addEventListener("click", () => respond(button.dataset.teamAccept, true)));
      box.querySelectorAll("[data-team-decline]").forEach((button) => button.addEventListener("click", () => respond(button.dataset.teamDecline, false)));
    } catch (_) {
      if (!current()) return;
      box.innerHTML = `<div class="muted">${esc(error.message)} ${error.message?.includes("владельцем") ? "Командой может управлять только владелец магазина." : ""}</div>`;
    }
  }
}

export async function loadSellerAccount() {
  const box = document.getElementById("seller-account-state"); if (!box) return;
  const current = beginRead(box);
  box.innerHTML = `<div class="muted">Запрашиваем состояние Playerok…</div>`;
  try {
    const data = await api("/api/seller/account");
    if (!current()) return; const account = data.account || {}; const balance = data.balance || account.balance || {};
    const flags = [
      ["Блокировка", account.is_blocked === true ? "Обнаружена" : account.is_blocked === false ? "Нет" : "Неизвестно", account.is_blocked === true ? "bad" : account.is_blocked === false ? "good" : ""],
      ["Замороженный баланс", account.has_frozen_balance === true ? "Есть" : account.has_frozen_balance === false ? "Нет" : "Неизвестно", account.has_frozen_balance === true ? "warn" : account.has_frozen_balance === false ? "good" : ""],
      ["Может продавать", account.can_publish_items === true ? "Да" : account.can_publish_items === false ? "Нет" : "Неизвестно", account.can_publish_items === false ? "bad" : account.can_publish_items === true ? "good" : ""],
      ["Телефон", account.phone_linked === true ? "Привязан · номер скрыт" : "Привязка неизвестна", ""],
      ["Телефон подтверждён", account.has_confirmed_phone_number === true ? "Да" : account.has_confirmed_phone_number === false ? "Нет" : "Неизвестно", ""],
    ];
    box.innerHTML = `<div class="hero-greeting">${esc(account.username || "Playerok аккаунт")}</div><div class="muted">${esc(account.role || "роль не указана")} · ${account.is_online ? "Онлайн" : "Статус онлайн неизвестен"}</div><div class="kpi-grid">${metric("Рейтинг", account.rating == null ? "—" : `${account.rating} / 5`)}${metric("Отзывы", number(account.reviews_count))}${metric("Доступно", money(balance.available))}${metric("Всего", money(balance.value))}</div>${flags.map(([label, value, kind]) => `<div class="metric-row"><span class="metric-name">${esc(label)}</span><span class="tag ${kind}">${esc(value)}</span></div>`).join("")}<p class="muted">API профиля Playerok не передаёт сам номер телефона.</p>${account.is_blocked_for ? `<div class="error-panel">Причина ограничения: ${esc(account.is_blocked_for)}</div>` : ""}${!data.balance_available ? `<div class="muted">${data.balance_error === "forbidden" ? "Нет разрешения на запрос баланса." : "Отдельный баланс временно недоступен."} Показаны только данные профиля.</div>` : ""}${account.demo ? `<div class="muted">Демо-аккаунт</div>` : ""}`;
  } catch (error) { if (!current()) return; box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

// Mirrors the existing deadline worker's two flags and normal notify() request.
// This is a settings projection, not a delivery test or new routing policy.
export function effectiveDeadlineRouting(sales, deadlines, verified) {
  if (verified !== true || typeof deadlines !== "boolean") return "unknown";
  if (!deadlines) return "disabled";
  if (sales === "off") return "blocked_sales";
  if (sales === "silent") return "eligible_normal_despite_silent";
  if (sales === "sound") return "eligible_normal";
  return "unknown";
}

function deadlineRoutingText(status) {
  if (status === "disabled") return "Напоминания о сроках выключены своим переключателем.";
  if (status === "blocked_sales") return "Внимание: напоминания о сроках включены, но текущий обработчик не отправляет их, если новые продажи выключены.";
  if (status === "eligible_normal_despite_silent") return "Напоминания разрешены по настройкам. Режим продаж «Без звука» на них не распространяется: запрашивается обычная доставка Telegram.";
  if (status === "eligible_normal") return "Напоминания разрешены по настройкам; запрашивается обычная доставка Telegram.";
  return "Эффект настроек неизвестен.";
}

function notificationScopeMatches(data, bootstrap) {
  const dashboard = bootstrap?.dashboard;
  if (state.bootstrap !== bootstrap || !Array.isArray(dashboard?.connections)
      || dashboard.active_connection_status === "not_available") return false;
  const selected = dashboard.connections.filter(row => row?.active === true);
  return selected.length === 1 && Number.isSafeInteger(selected[0].id) && selected[0].id > 0
    && data.active_connection_id === selected[0].id;
}

export async function loadNotificationSettings() {
  const box = document.getElementById("notification-settings");
  if (!box) return;
  const current = beginRead(box);
  const bootstrap = state.bootstrap;
  try {
    const data = await api("/api/notifications");
    if (!current()) return;
    const labels = { sales: "Новые продажи", refunds: "Возвраты и неуспешные сделки", messages: "Новые сообщения", competitors: "Изменения цен конкурентов" };
    const modeNames = { sound: "Со звуком", silent: "Без звука", off: "Выключено" };
    const modeRows = Object.entries(data.modes || {}).map(([key, mode]) => `
      <label class="metric-row"><span class="metric-name">${esc(labels[key] || key)}</span>
        <select class="field select-field" style="max-width:150px" data-notification-mode="${esc(key)}">
          ${Object.entries(modeNames).map(([value, title]) => `<option value="${value}" ${mode === value ? "selected" : ""}>${title}</option>`).join("")}
        </select></label>`).join("");
    const radar = data.radar_available ? `<label class="metric-row"><span class="metric-name">Радар продавца: критические инциденты</span><input id="notify-radar" type="checkbox" ${data.radar_enabled ? "checked" : ""}></label>` : "";
    const deadlines = data.deadlines_available ? `<label class="metric-row"><span class="metric-name">Напоминания о сроке выполнения заказа 24 часа</span><input id="notify-deadlines" type="checkbox" ${data.deadlines_enabled ? "checked" : ""}></label>${data.deadlines_available === true ? '<p id="deadline-routing-preview" class="muted" role="status" aria-live="polite"></p>' : ""}` : "";
    const digest = data.digest_available ? `
      <label class="metric-row"><span class="metric-name">Ежедневный дайджест</span><input id="digest-enabled" type="checkbox" ${data.digest_enabled ? "checked" : ""}></label>
      <div class="toolbar"><label class="metric-name" for="digest-time">Время отправки</label><input id="digest-time" class="field" type="time" value="${String(data.digest_hour).padStart(2, "0")}:${String(data.digest_minute).padStart(2, "0")}"></div>` : "";
    const timezones = ["Asia/Bishkek", "Europe/Moscow", "Asia/Almaty", "Asia/Tashkent", "Europe/Kyiv", "Europe/Minsk"];
    box.innerHTML = `${modeRows || `<div class="muted">Нет доступных категорий уведомлений на текущем тарифе.</div>`}${radar}${deadlines}${digest}
      <div class="toolbar" style="margin-top:12px"><label class="metric-name" for="notification-timezone">Часовой пояс</label><select id="notification-timezone" class="field select-field">${timezones.map((zone) => `<option value="${zone}" ${data.timezone === zone ? "selected" : ""}>${zone}</option>`).join("")}</select></div>
      <div class="button-row" style="display:flex;gap:8px;margin-top:13px"><button id="save-notifications" class="btn">Сохранить настройки</button><button id="test-notification" class="btn btn-quiet">Тест</button></div>
      <p class="muted" style="margin-top:9px">Настройки применяются ко всем подключённым аккаунтам этого Telegram-пользователя. Дайджест формируется из доступных функций.</p>`;
    const preview = document.getElementById("deadline-routing-preview");
    const salesSelect = box.querySelector('[data-notification-mode="sales"]');
    const deadlineCheckbox = document.getElementById("notify-deadlines");
    const savedSales = data.modes?.sales, savedDeadlines = data.deadlines_enabled;
    const validBaseline = data.deadlines_available === true && typeof savedDeadlines === "boolean"
      && ["sound", "silent", "off"].includes(savedSales) && salesSelect && deadlineCheckbox;
    let saveState = "";
    const updateDeadlinePreview = () => {
      if (!preview || !current()) return;
      if (!validBaseline || !notificationScopeMatches(data, bootstrap)) {
        preview.textContent = "Эффект настроек неизвестен. Проверьте текущий аккаунт и обновите настройки.";
        return;
      }
      const draftSales = salesSelect.value, draftDeadlines = deadlineCheckbox.checked;
      const saved = deadlineRoutingText(effectiveDeadlineRouting(savedSales, savedDeadlines, true));
      const draft = deadlineRoutingText(effectiveDeadlineRouting(draftSales, draftDeadlines, true));
      const changed = draftSales !== savedSales || draftDeadlines !== savedDeadlines;
      const note = " Режим звука и факт доставки на устройстве не гарантируются.";
      if (saveState === "unconfirmed") {
        preview.textContent = "Сохранение не подтверждено. Текущий выбор: " + draft
          + " Последние загруженные настройки: " + saved + note;
      } else if (saveState === "pending") {
        preview.textContent = "Сохранение в процессе. Текущий выбор пока не подтверждён: " + draft + note;
      } else if (changed) {
        preview.textContent = "Предпросмотр (не сохранено): " + draft
          + " Последние загруженные настройки: " + saved + note;
      } else {
        preview.textContent = "По загруженным настройкам: " + saved + note;
      }
    };
    salesSelect?.addEventListener("change", updateDeadlinePreview);
    deadlineCheckbox?.addEventListener("change", updateDeadlinePreview);
    updateDeadlinePreview();
    document.getElementById("save-notifications").addEventListener("click", async (event) => {
      const button = event.currentTarget; button.disabled = true;
      saveState = "pending";
      updateDeadlinePreview();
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
      catch (error) {
        saveState = "unconfirmed";
        updateDeadlinePreview();
        toast(error.message); button.disabled = false;
      }
    });
    document.getElementById("test-notification").addEventListener("click", async (event) => {
      const button = event.currentTarget; button.disabled = true;
      try { const result = await api("/api/notifications/test", { method: "POST", body: {} }); toast(result.message || "Тест отправлен."); }
      catch (error) { toast(error.message); }
      finally { button.disabled = false; }
    });
  } catch (error) { if (!current()) return; box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

export async function loadAccountDiagnostics() {
  const box = document.getElementById("account-diagnostics");
  if (!box) return;
  const current = beginRead(box);
  try {
    const data = await api("/api/diagnostics");
    if (!current()) return;
    const rows = (data.checks || []).map((item) => `<div class="metric-row"><div><div class="metric-name">${esc(item.title)}</div><div class="muted">${esc(item.message)}</div></div><span class="status-chip ${item.status === "ok" ? "success" : "danger"}">${item.status === "ok" ? "Норма" : "Внимание"}</span></div>`).join("");
    box.innerHTML = `${rows}<div class="button-row" style="display:flex;gap:8px;margin-top:12px"><button id="check-playerok" class="btn">Проверить Playerok</button><button id="refresh-diagnostics" class="btn btn-quiet">Обновить</button></div><div id="playerok-check-result" class="muted" style="margin-top:9px">${esc(data.note || "")}</div>`;
    document.getElementById("refresh-diagnostics").addEventListener("click", loadAccountDiagnostics);
    document.getElementById("check-playerok").addEventListener("click", async (event) => {
      const button = event.currentTarget; button.disabled = true;
      const resultBox = document.getElementById("playerok-check-result");
      if (resultBox) resultBox.textContent = "Отправляем пробный запрос только на чтение…";
      try {
        const result = await api("/api/diagnostics/connection", { method: "POST", body: {} });
        if (resultBox) resultBox.textContent = `${result.message} ${result.latency_ms != null ? `Время ответа: ${result.latency_ms} мс.` : ""}`;
        toast(result.ok ? "Подключение Playerok работает." : "Проверка подключения не пройдена.");
      } catch (error) { if (resultBox) resultBox.textContent = error.message; }
      finally { button.disabled = false; }
    });
  } catch (error) { if (!current()) return; box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}
