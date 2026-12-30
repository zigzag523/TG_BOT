/** Экран «Главная».
 *
 * Вынесено из монолитного app.js (P1-05); поведение не менялось.
 */
import { bindQuickNav, connectionRows, esc, metric, money, number, pageHeader, state, timestamp, view } from "../core.js";

export function renderHome() {
  const data = state.bootstrap.dashboard;
  const user = state.bootstrap.user;
  const sales = data.sales;
  const plan = data.plan || "Без подписки";
  const name = user.first_name || "продавец";
  view.innerHTML = `
    ${pageHeader("Сводка магазина", "Обзор", "Ключевые показатели магазина Playerok, быстрые переходы и состояние подключения. Данные поступают из подключённого аккаунта.")}
    <section class="panel hero-panel">
      <div class="hero-row"><div><div class="eyebrow">Магазин</div><div class="hero-greeting">Привет, ${esc(name)}.</div><div class="hero-copy">Все основные инструменты продавца собраны в одном рабочем пространстве.</div></div><span class="plan-chip">${esc(plan)}</span></div>
    </section>
    <div class="section-head"><div class="section-title">Показатели магазина</div><div class="section-note">За всё время · по данным синхронизации</div></div>
    <div class="kpi-grid">
      ${metric("Подтверждённые продажи", sales ? number(sales.confirmed_count) : (data.stats_visible ? "Недоступно" : "Отключено"), "")}
      ${metric("Выручка", sales ? money(sales.revenue) : (data.stats_visible ? "Недоступно" : "Отключено"), "kpi-cyan")}
      ${metric("Ожидают подтверждения", sales ? number(sales.waiting_count) : (data.stats_visible ? "Недоступно" : "Отключено"), "kpi-violet")}
      ${metric("В заморозке", sales && sales.frozen_balance != null ? money(sales.frozen_balance) : (data.stats_visible ? "Недоступно" : "Отключено"), "kpi-green")}
    </div>
    ${sales && data.sales_sync_state === "partial" ? `<div class="section-note note-spaced">История сделок загружена частично: накопительные показатели могут быть неполными.</div>`
      : sales && data.sales_sync_state !== "done" ? `<div class="section-note note-spaced">История сделок ещё загружается. Накопительные показатели могут быть неполными.</div>` : ""}
    ${sales?.balance_at ? `<div class="section-note note-spaced">Баланс обновлён: ${esc(timestamp(sales.balance_at))}. Если Playerok временно недоступен, показывается последний сохранённый снимок.</div>` : sales && sales.frozen_balance == null ? `<div class="section-note note-spaced">Снимок баланса ещё не получен. Сумма не подменяется расчётом по активным сделкам.</div>` : ""}
    <div class="home-grid">
      <div>
        <div class="section-head"><div class="section-title">Быстрый доступ</div><div class="section-note">Частые действия</div></div>
        <div class="quick-grid">
          <button class="quick-action" data-go="items"><span class="symbol">▦</span><span><strong>Мои товары</strong><small>Каталог и статусы</small></span></button>
          <button class="quick-action" data-go="operations"><span class="symbol">⚙</span><span><strong>Автоматизации</strong><small>Цены, правила и очередь задач</small></span></button>
          <button class="quick-action" data-go="delivery"><span class="symbol">⇧</span><span><strong>Автовыдача</strong><small>Шаблоны и лимиты</small></span></button>
          <button class="quick-action" data-go="analytics"><span class="symbol">⌁</span><span><strong>Аналитика</strong><small>Просмотры и сделки</small></span></button>
          <button class="quick-action" data-go="competitors"><span class="symbol">↗</span><span><strong>Конкуренты</strong><small>Цены и рекомендации</small></span></button>
          <button class="quick-action" data-go="account"><span class="symbol">◉</span><span><strong>Аккаунт</strong><small>Подключение и настройки</small></span></button>
          <button class="quick-action" data-go="plugins"><span class="symbol">⌬</span><span><strong>Поставщики</strong><small>Каталоги и сравнение цен</small></span></button>
          ${data.wallet_history_available ? `<button class="quick-action wallet-quick-action" data-go="wallet"><span class="symbol">₽</span><span><strong>Кошелёк</strong><small>Пополнения и списания</small></span></button>` : ""}
        </div>
      </div>
      <div>
        <div class="section-head"><div class="section-title">Подключение</div><div class="section-note">Состояние аккаунтов</div></div>
        <section class="panel">${connectionRows(data.connections)}</section>
      </div>
    </div>`;
  bindQuickNav();
}
