/** Экран «Обзор»: краткая сводка магазина, воронка каталога и лента событий.
 *
 * Основа — утверждённый гибрид «Сводка» + компактная лента «Рынка»:
 * тёмная тема, синий акцент, график и 5 слотов нижней навигации.
 * Данные только из уже существующего dashboard; новых API нет.
 */
import { bindQuickNav, connectionStatus, esc, metric, money, number, state, timestamp, view } from "../core.js";

const conversionFormat = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 });

function homeStatusTone(value) {
  if (value === "active") return "success";
  if (value === "auth_failed" || value === "error") return "danger";
  return "warn";
}

function homeConnectionEvent(data) {
  const status = String(data.active_connection_status || "not_connected");
  if (status === "not_available") {
    return { tone: "info", title: "Подключения скрыты", meta: "Аккаунты Playerok доступны владельцу и оператору." };
  }
  const connections = Array.isArray(data.connections) ? data.connections : [];
  const active = connections.find((row) => row && row.active) || null;
  if (status === "auth_failed") {
    return { tone: "danger", title: "Нужно переподключить Playerok", meta: "Откройте аккаунт и обновите подключение — без него продажи и каталог не обновляются.", target: "account", action: "Аккаунт" };
  }
  if (status === "error") {
    return { tone: "danger", title: "Ошибка подключения Playerok", meta: "Проверьте аккаунт и повторите подключение.", target: "account", action: "Аккаунт" };
  }
  if (active) {
    const updated = active.updated_at ? ` · ${timestamp(active.updated_at)}` : "";
    return { tone: homeStatusTone(active.status), title: `Playerok · ${connectionStatus(active.status)}`, meta: `${active.label || "Аккаунт продавца"}${updated}`, target: "account", action: "Аккаунт" };
  }
  return { tone: "warn", title: "Playerok не подключён", meta: "Подключите аккаунт, чтобы видеть продажи, каталог и баланс.", target: "account", action: "Подключить" };
}

function buildHomeEvents(data, sales, snapshot) {
  const events = [homeConnectionEvent(data)];
  if (data.stats_visible === false) {
    events.push({ tone: "warn", title: "Статистика продаж скрыта", meta: "Показ статистики выключен в настройках аккаунта.", target: "account", action: "Настройки" });
  } else if (sales) {
    if (data.sales_sync_state === "partial") {
      events.push({ tone: "warn", title: "История сделок загружена частично", meta: "Накопительные показатели могут быть неполными.", target: "analytics", action: "Аналитика" });
    } else if (data.sales_sync_state && data.sales_sync_state !== "done" && data.sales_sync_state !== "not_available") {
      events.push({ tone: "info", title: "История сделок ещё загружается", meta: "Показатели могут быть неполными, пока синхронизация не завершена.", target: "analytics", action: "Аналитика" });
    }
    if (sales.balance_at) {
      events.push({ tone: "info", title: "Снимок баланса обновлён", meta: timestamp(sales.balance_at) });
    } else if (sales.frozen_balance == null) {
      events.push({ tone: "info", title: "Снимок баланса ещё не получен", meta: "Сумма в заморозке не подменяется расчётом по активным сделкам.", target: "analytics", action: "Аналитика" });
    }
  }
  if (snapshot) {
    const collected = snapshot.collected_at ? ` · ${timestamp(snapshot.collected_at)}` : "";
    events.push({ tone: "info", title: "Каталог обновлён", meta: `${number(snapshot.items)} карточек${collected}`, target: "analytics", action: "Аналитика" });
  } else if (data.active_connection_status === "active") {
    events.push({ tone: "info", title: "Снимок каталога ещё не готов", meta: "Он появится после синхронизации каталога.", target: "analytics", action: "Аналитика" });
  }
  if (data.trial_available) {
    events.push({ tone: "info", title: "Доступен пробный период", meta: "Откройте тариф, чтобы проверить возможности.", target: "account", action: "Тариф" });
  }
  return events.slice(0, 5);
}

function renderEvent(event) {
  const value = event.value ? `<strong>${esc(event.value)}</strong>` : "";
  const action = event.target
    ? `<button class="event-link" type="button" data-go="${esc(event.target)}">${esc(event.action || "Открыть")}</button>`
    : "";
  return `<div class="event-row event-${event.tone || "info"}">
    <span class="event-dot" aria-hidden="true"></span>
    <div class="event-copy"><strong>${esc(event.title)}</strong><span>${esc(event.meta)}</span></div>
    <div class="event-side">${value}${action}</div>
  </div>`;
}

function renderFunnel(snapshot) {
  if (!snapshot) {
    return `<div class="empty-state"><strong>Снимок каталога ещё не готов</strong><span>Он появится после подключения Playerok и синхронизации каталога.</span></div>`;
  }
  const views = snapshot.views == null ? null : Number(snapshot.views);
  const deals = snapshot.deals == null ? null : Number(snapshot.deals);
  if (views == null || !Number.isFinite(views) || views < 0) {
    return `<div class="empty-state"><strong>Просмотры пока не получены</strong><span>Playerok не вернул счётчик просмотров в последнем снимке каталога.</span></div>`;
  }
  if (views === 0 && (deals == null || deals === 0)) {
    return `<div class="empty-state"><strong>Пока нет просмотров</strong><span>Снимок каталога пуст: у карточек ещё не было просмотров и сделок.</span></div>`;
  }
  const max = Math.max(1, views, deals == null ? 0 : deals);
  const dealsValue = deals == null ? "Нет данных" : number(deals);
  const dealsWidth = deals == null ? 0 : Math.max(0, Math.min(100, deals / max * 100));
  const conversion = deals != null && views > 0 ? conversionFormat.format(deals / views * 100) : null;
  const conversionText = conversion == null ? "Конверсия пока не рассчитана" : `Конверсия ${conversion}%`;
  const collected = snapshot.collected_at ? ` · снимок от ${timestamp(snapshot.collected_at)}` : "";
  const aria = `Воронка каталога: просмотры ${number(views)}, сделки ${deals == null ? "нет данных" : number(deals)}`;
  return `<div class="funnel" role="img" aria-label="${esc(aria)}">
    <div class="funnel-row">
      <div class="funnel-head"><span>Просмотры</span><strong>${number(views)}</strong></div>
      <div class="funnel-track"><div class="funnel-fill" style="width:100%"></div></div>
    </div>
    <div class="funnel-row">
      <div class="funnel-head"><span>Сделки</span><strong>${dealsValue}</strong></div>
      <div class="funnel-track"><div class="funnel-fill funnel-fill-deals" style="width:${dealsWidth}%"></div></div>
    </div>
  </div>
  <div class="funnel-note">${esc(conversionText)}${esc(collected)}</div>`;
}

function renderQuickActions(data) {
  const actions = [
    { view: "operations", symbol: "⌘", title: "Автоматизации", note: "Очередь, цены и состояние" },
    { view: "delivery", symbol: "⇧", title: "Автовыдача", note: "Шаблоны и лимиты" },
    { view: "tools", symbol: "⚖", title: "Помощники продавца", note: "Сроки, расчёты и текст" },
    { view: "competitors", symbol: "↗", title: "Конкуренты", note: "Цены и рекомендации" },
    { view: "plugins", symbol: "⌬", title: "Поставщики и плагины", note: "Каталоги и интеграции" },
  ];
  if (data.wallet_history_available) {
    actions.push({ view: "wallet", symbol: "₽", title: "Кошелёк", note: "Пополнения и списания" });
  }
  actions.push({ view: "account", symbol: "◉", title: "Аккаунт и настройки", note: "Подключения и тариф" });
  return actions.map((action) => `<button class="quick-action" type="button" data-go="${action.view}"><span class="symbol" aria-hidden="true">${action.symbol}</span><span><strong>${esc(action.title)}</strong><small>${esc(action.note)}</small></span></button>`).join("");
}

export function renderHome() {
  const data = state.bootstrap.dashboard;
  const sales = data.sales;
  const snapshot = data.analytics_snapshot || null;
  const plan = data.plan || "Без подписки";
  const events = buildHomeEvents(data, sales, snapshot);
  view.innerHTML = `
    <header class="page-header home-head">
      <div class="home-head-row">
        <div><p class="eyebrow">Обзор</p><h1 class="page-heading">Сводка магазина</h1></div>
        <span class="plan-chip">${esc(plan)}</span>
      </div>
      <p class="page-description">Продажи, ожидания и события магазина — без лишних переходов.</p>
    </header>
    <div class="kpi-grid home-kpis">
      ${metric("Подтверждённые продажи", sales ? number(sales.confirmed_count) : (data.stats_visible ? "Недоступно" : "Отключено"), "")}
      ${metric("Выручка", sales ? money(sales.revenue) : (data.stats_visible ? "Недоступно" : "Отключено"), "kpi-cyan")}
      ${metric("Ожидают подтверждения", sales ? number(sales.waiting_count) : (data.stats_visible ? "Недоступно" : "Отключено"), "kpi-violet")}
      ${metric("В заморозке", sales && sales.frozen_balance != null ? money(sales.frozen_balance) : (data.stats_visible ? "Недоступно" : "Отключено"), "kpi-green")}
    </div>
    <div class="home-panels">
      <section class="panel home-panel home-chart-panel">
        <div class="home-panel-head">
          <div><div class="section-title">Воронка каталога</div><div class="section-note">Просмотры и сделки по снимку</div></div>
          <button class="btn btn-quiet btn-small" type="button" data-go="analytics">Аналитика</button>
        </div>
        ${renderFunnel(snapshot)}
      </section>
      <section class="panel home-panel home-events-panel">
        <div class="home-panel-head">
          <div><div class="section-title">Лента событий</div><div class="section-note">Что происходит в магазине</div></div>
        </div>
        <div class="event-feed">${events.length ? events.map(renderEvent).join("") : `<div class="empty-state"><strong>Событий пока нет</strong><span>Подключите Playerok, и здесь появится состояние магазина.</span></div>`}</div>
      </section>
    </div>
    <div class="section-head"><div class="section-title">Быстрый доступ</div><div class="section-note">Инструменты вне нижней навигации</div></div>
    <div class="quick-grid home-quick">${renderQuickActions(data)}</div>`;
  bindQuickNav();
}
