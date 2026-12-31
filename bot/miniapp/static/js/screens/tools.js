/** Экран «Инструменты».
 *
 * Вынесено из монолитного app.js (P1-05); поведение не менялось.
 */
import { api, beginRead, esc, money, number, pageHeader, state, view } from "../core.js?v=191";
import { calculatePremium, checkComplianceText, loadDealDeadlines, loadSalesHeatmap, loadSellerReviews } from "./wallet.js?v=193";

import { enhancePeriodSelect } from "../studio.js?v=191";
import { bindObservedWorklist, observedWorklistMarkup } from "../deal-worklist.js?v=191";
import { bindReviewQuality, reviewQualityMarkup } from "../review-quality.js?v=191";
import { bindBusinessRisks, businessRiskMarkup } from "../business-risk.js?v=191";
import { bindEventCalendar, eventCalendarMarkup } from "../event-calendar.js?v=191";
import { bindSkuJournal, skuJournalMarkup } from "../sku-review-journal.js?v=191";

// Exact kopecks, not binary floating point. Blank is unknown, never zero.
function scenarioMoney(value, negative = false) {
  if (typeof value !== "string" || !value.trim()) return null;
  const normalized = value.trim().replace(",", ".");
  if (!/^-?\d{1,9}(?:\.\d{1,2})?$/.test(normalized) || (!negative && normalized.startsWith("-"))) return null;
  const sign = normalized.startsWith("-") ? -1n : 1n;
  const [rubles, cents = ""] = normalized.replace(/^-/, "").split(".");
  return sign * (BigInt(rubles) * 100n + BigInt(cents.padEnd(2, "0")));
}

// Inputs are seller-entered scenario assumptions, not synchronized accounting.
export function breakEvenScenario(fixed, contribution, target) {
  const f = scenarioMoney(fixed), c = scenarioMoney(contribution, true), t = scenarioMoney(target);
  if ([f, c, t].some(value => value === null)) return { status: "unknown" };
  if (c <= 0n) return { status: "nonpositive" };
  const ceil = n => Number((n + c - 1n) / c);
  return { status: "ok", break_even_orders: ceil(f), goal_orders: ceil(f + t) };
}

export function activeHourScenario(contribution, minutes) {
  const c = scenarioMoney(contribution, true);
  if (c === null || typeof minutes !== "string" || !/^\d{1,6}$/.test(minutes.trim())) return { status: "unknown" };
  const m = BigInt(minutes.trim());
  if (m <= 0n || m > 525600n) return { status: "unknown" };
  const abs = c < 0n ? -c : c;
  const cents = (abs * 60n + m / 2n) / m;
  return { status: "ok", contribution_per_hour: Number(c < 0n ? -cents : cents) / 100 };
}

function renderBusinessScenarios() {
  return `<section class="panel"><details><summary class="section-title">Экономика магазина: сценарии</summary>
    <p class="muted">Локальный расчёт по вашим предположениям, без загрузки или изменения финансовой истории. Все суммы в ₽, вклад — после переменных расходов.</p>
    <div class="section-title">Точка безубыточности за выбранный вами период</div>
    <div class="bulk-form">
      <label>Постоянные расходы, ₽<input id="scenario-fixed" class="field" inputmode="decimal" placeholder="3000" maxlength="13"></label>
      <label>Ожидаемый вклад с заказа, ₽<input id="scenario-contribution" class="field" inputmode="decimal" placeholder="150" maxlength="13"></label>
      <label>Цель сверх расходов, ₽<input id="scenario-target" class="field" inputmode="decimal" placeholder="0" maxlength="13"></label>
    </div><button id="scenario-break-even" type="button" class="btn btn-quiet">Рассчитать число заказов</button><div id="scenario-break-even-result" class="operation-result" aria-live="polite"></div>
    <div class="section-title">Вклад за час ручной работы</div>
    <p class="muted">Введите суммарный вклад выбранных заказов и фактическое активное время вручную, без ожидания покупателя или простоя.</p>
    <div class="bulk-form">
      <label>Суммарный вклад, ₽<input id="scenario-hour-contribution" class="field" inputmode="decimal" placeholder="400" maxlength="13"></label>
      <label>Активные минуты<input id="scenario-hours-minutes" class="field" inputmode="numeric" placeholder="100" maxlength="6"></label>
    </div><button id="scenario-hour" type="button" class="btn btn-quiet">Рассчитать вклад в час</button><div id="scenario-hour-result" class="operation-result" aria-live="polite"></div>
  </details></section>`;
}

export function bindBusinessScenarios() {
  const value = id => document.getElementById(id)?.value || "";
  const breakEvenResult = document.getElementById("scenario-break-even-result");
  const hourResult = document.getElementById("scenario-hour-result");
  const clearOnEdit = (ids, result) => ids.forEach(id => document.getElementById(id)?.addEventListener("input", () => { result.textContent = ""; }));
  document.getElementById("scenario-break-even")?.addEventListener("click", () => {
    const r = breakEvenScenario(value("scenario-fixed"), value("scenario-contribution"), value("scenario-target"));
    breakEvenResult.textContent = r.status === "ok"
      ? `Для покрытия расходов: ${number(r.break_even_orders)} заказов. Для цели: ${number(r.goal_orders)} заказов. Это сценарий, не прогноз продаж.`
      : r.status === "nonpositive" ? "При нулевом или отрицательном вкладе положительная безубыточность не достигается."
        : "Укажите все три суммы, в том числе 0 для отсутствующих расходов или цели. Не более двух знаков после запятой.";
  });
  document.getElementById("scenario-hour")?.addEventListener("click", () => {
    const r = activeHourScenario(value("scenario-hour-contribution"), value("scenario-hours-minutes"));
    hourResult.textContent = r.status === "ok"
      ? `Вклад: ${money(r.contribution_per_hour)} за активный час. Это не заработная плата и не денежный остаток.`
      : "Укажите вклад и положительное целое число активных минут. Без данных результат неизвестен.";
  });
  clearOnEdit(["scenario-fixed", "scenario-contribution", "scenario-target"], breakEvenResult);
  clearOnEdit(["scenario-hour-contribution", "scenario-hours-minutes"], hourResult);
}

function reviewDate(text) {
  if (typeof text !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(text)) return null;
  const date = new Date(`${text}T00:00:00Z`);
  return Number.isFinite(date.getTime()) && date.toISOString().slice(0,10) === text
    && date.getUTCFullYear() >= 2000 && date.getUTCFullYear() <= 2100 ? date : null;
}

export function promotionRefundReview(event, eventDate, exclusion, evidence, today) {
  const at=reviewDate(eventDate), now=reviewDate(today);
  if (!["admin_block","deal_refund"].includes(event) || !at || !now || at>now)
    return {status:"unknown"};
  if (exclusion==="yes") return {status:"excluded"};
  if (exclusion!=="no" || evidence!=="confirmed") return {status:"unknown"};
  const elapsed=Math.floor((now-at)/86400000);
  const reviewBy=new Date(at.getTime()+29*86400000).toISOString().slice(0,10);
  return {status:elapsed>=30?"window_check":"manual_review",review_by:reviewBy,elapsed_days:elapsed};
}

function promotionRefundReviewMarkup() {
  return `<section class="panel"><details><summary class="section-title">Возмещение расходов на продвижение</summary>
    <p class="muted">Ручная проверка по <a href="https://playerok.com/terms-of-sale" target="_blank" rel="noopener noreferrer">условиям Playerok</a> (проверены 31.12.2026). Не подтверждает право на возврат и ничего не отправляет.</p>
    <div class="bulk-form">
      <label>Событие<select id="promo-review-event" class="field select-field"><option value="unknown">Неизвестно</option><option value="admin_block">Блокировка администратором</option><option value="deal_refund">Возврат по сделке</option></select></label>
      <label>Подтверждённая дата события<input id="promo-review-date" class="field" type="date" min="2000-01-01" max="2100-12-31"></label>
      <label>Намеренная правка или возврат по инициативе продавца?<select id="promo-review-exclusion" class="field select-field"><option value="unknown">Неизвестно</option><option value="yes">Да</option><option value="no">Нет, проверено</option></select></label>
      <label>Есть подтверждение оплаты именно этого продвижения?<select id="promo-review-proof" class="field select-field"><option value="unknown">Не подтверждено</option><option value="confirmed">Да, проверено мной</option></select></label>
    </div>
    <button type="button" class="btn btn-quiet" id="promo-review-calculate">Проверить сценарий</button><div class="operation-result" id="promo-review-result" aria-live="polite"></div>
    <p class="muted">Если событие и оплата подтверждены, продавец самостоятельно сверяет доказательства, точные сроки и условия и обращается через официальный процесс. Не провоцируйте блокировки или возвраты.</p>
  </details></section>`;
}

export function bindPromotionRefundReview() {
  const result=document.getElementById("promo-review-result");
  const val=id=>document.getElementById(id)?.value || "";
  document.getElementById("promo-review-calculate")?.addEventListener("click",()=>{
    const now=new Date();
    const today=[now.getFullYear(),String(now.getMonth()+1).padStart(2,"0"),String(now.getDate()).padStart(2,"0")].join("-");
    const r=promotionRefundReview(val("promo-review-event"),val("promo-review-date"),val("promo-review-exclusion"),val("promo-review-proof"),today);
    result.textContent=r.status==="excluded"?"По введённым данным срабатывает исключение из правила. Возмещение не подтверждено."
      :r.status==="unknown"?"Недостаточно проверенных сведений. Уточните событие, дату, оплату и отсутствие исключений."
      :r.status==="window_check"?"30-дневное окно могло истечь. Уточните точную дату и условия у Playerok; право на возврат не подтверждено."
      :`Проверьте возможность ручного обращения. Консервативный ориентир проверки: ${r.review_by}. Условия предусматривают 30-дневное окно; точный срок зависит от подтверждённого события. Размер и право на возмещение не установлены.`;
  });
  ["promo-review-event","promo-review-date","promo-review-exclusion","promo-review-proof"].forEach(id=>{
    const field=document.getElementById(id); const clear=()=>{if(result) result.textContent="";};
    field?.addEventListener("input",clear);field?.addEventListener("change",clear);
  });
}

export function renderTools() {
  const worklist = observedWorklistMarkup(true);
  view.innerHTML = `${pageHeader("Работа с заказами", "Заказы", "Сроки и очередь текущего магазина. Остальные инструменты ниже.")}
    ${worklist ? `<section class="panel">${worklist}</section>` : ""}
    <section class="panel"><div class="section-head"><div class="section-title">Сроки выполнения заказов</div><button id="deadlines-refresh" class="btn btn-quiet">Обновить</button></div><p class="wallet-intro-copy">Сроки рассчитаны только по подтверждённому времени оплаты.</p><div id="deadlines-content"><div class="skeleton skeleton-line" aria-hidden="true"></div><div class="skeleton skeleton-line short" aria-hidden="true"></div><div class="muted">Загружаем активные заказы…</div></div><details class="section-spaced studio-card-details"><summary>Как считаются сроки</summary><p class="wallet-intro-copy">Показываем стандартный ориентир для оплаченных заказов. В исторических данных источник времени оплаты не всегда подтверждён. Фактический срок проверяйте в сделке. Время первого локального сохранения не равно времени оплаты.</p></details></section>
    ${businessRiskMarkup()}
    <details class="panel studio-other-actions" id="tools-reviews-details"><summary class="section-title">Отзывы покупателей</summary><div class="section-head"><button id="seller-reviews-refresh" class="btn btn-quiet">Обновить</button></div><p class="wallet-intro-copy">Отзывы, полученные на Playerok. В обычном режиме следующие страницы подгружаются автоматически при прокрутке; в экономном — только кнопкой.</p><div id="seller-reviews-content"><div class="skeleton skeleton-line" aria-hidden="true"></div><div class="skeleton skeleton-line short" aria-hidden="true"></div></div></details>
    <details class="panel studio-other-actions" id="tools-advanced"><summary class="section-title">Дополнительные инструменты</summary><p class="muted">Расчёты, планирование и разовые проверки.</p>
    <section class="panel"><details><summary class="section-title">Калькулятор Premium и продвижения</summary><p class="muted">Расчёт примерный и ничего не покупает: он помогает оценить комиссию, себестоимость и расходы на продвижение до изменения карточки.</p><div class="bulk-form"><label>Цена товара<input id="premium-price" class="field" type="number" min="1" step="1" value="1000"></label><label>Комиссия<select id="premium-fee" class="field select-field"><option value="10">10%</option><option value="20" selected>20%</option></select></label><label>Себестоимость<input id="premium-cost" class="field" type="number" min="0" step="1" value="0"></label><label>Доп. комиссия вывода, %<input id="premium-withdrawal" class="field" type="number" min="0" max="50" step="0.1" value="0"></label><label>Тариф Premium<select id="premium-enabled" class="field select-field"><option value="false">Без Premium</option><option value="true">С Premium / «Оставить в продаже»</option></select></label><label>Ожидаемые продажи по «Оставить в продаже»<input id="premium-sales" class="field" type="number" min="1" max="100" step="1" value="1"></label><label>Количество поднятий<input id="premium-boosts" class="field" type="number" min="0" max="100" step="1" value="0"></label></div><button id="premium-calculate" class="btn">Рассчитать</button><div id="premium-result" class="operation-result"></div></details></section>
    ${promotionRefundReviewMarkup()}
    ${renderBusinessScenarios()}
    <details class="panel studio-other-actions" id="tools-heatmap-details"><summary class="section-title">Когда чаще происходят продажи</summary><div class="section-head"><label class="wallet-period-label" for="heatmap-days">Период<select id="heatmap-days" class="field select-field"><option value="7">7 дней</option><option value="30" selected>30 дней</option><option value="90">90 дней</option><option value="all">Всё время</option></select></label></div><div id="heatmap-content"><div class="skeleton skeleton-line" aria-hidden="true"></div><div class="skeleton skeleton-line short" aria-hidden="true"></div><div class="muted">Загружаем статистику продаж…</div></div></details>
    <details class="panel studio-other-actions"><summary class="section-title">Проверка текста перед публикацией</summary><p class="muted">Проверьте описание товара или сообщение покупателю на спорные формулировки. Результат — подсказка, а не гарантия модерации.</p><label class="wallet-period-label" for="compliance-kind">Что проверяем<select id="compliance-kind" class="field select-field"><option value="listing">Описание товара</option><option value="message">Сообщение покупателю</option></select></label><textarea id="compliance-text" class="field" rows="5" maxlength="12000" placeholder="Вставьте сюда текст для проверки"></textarea><button id="compliance-check" class="btn">Проверить текст</button><div id="compliance-result" class="operation-result"></div></details>
    ${skuJournalMarkup()}
    ${eventCalendarMarkup()}
    ${reviewQualityMarkup()}
    </details>`;
  state.sellerReviews = []; state.sellerReviewsCursor = null; state.sellerReviewsHasNext = false;
  loadDealDeadlines();
  bindObservedWorklist();
  bindBusinessRisks();
  bindReviewQuality(view, {api, beginRead, esc, number, getConnectionId: () =>
    (state.bootstrap?.dashboard?.connections || []).find(row => row.active)?.id ?? null});
  bindEventCalendar(view, {api, beginRead, esc, getConnectionId: () =>
    (state.bootstrap?.dashboard?.connections || []).find(row => row.active)?.id ?? null});
  bindSkuJournal(view, {api, beginRead, esc, number, getConnectionId: () =>
    (state.bootstrap?.dashboard?.connections || []).find(row => row.active)?.id ?? null});
  // Secondary views make no requests until the seller actually opens them.
  const heatmapDetails = document.getElementById("tools-heatmap-details");
  const reviewsDetails = document.getElementById("tools-reviews-details");
  const heatmapPeriod = document.getElementById("heatmap-days");
  let heatmapLoaded = false, reviewsLoaded = false;
  heatmapDetails?.addEventListener("toggle", () => {
    if (heatmapDetails.isConnected !== false && heatmapDetails.open && !heatmapLoaded) {
      heatmapLoaded = true;
      loadSalesHeatmap(heatmapPeriod.value || "30");
    }
  });
  reviewsDetails?.addEventListener("toggle", () => {
    if (reviewsDetails.isConnected !== false && reviewsDetails.open && !reviewsLoaded) {
      reviewsLoaded = true;
      loadSellerReviews(false);
    }
  });
  document.getElementById("seller-reviews-refresh").addEventListener("click", () => loadSellerReviews(false));
  document.getElementById("deadlines-refresh").addEventListener("click", loadDealDeadlines);
  heatmapPeriod.addEventListener("change", (event) => { if (heatmapDetails?.open) loadSalesHeatmap(event.target.value); });
  enhancePeriodSelect(heatmapPeriod, "Период активности продаж");
  document.getElementById("premium-calculate").addEventListener("click", calculatePremium);
  bindBusinessScenarios();
  bindPromotionRefundReview();
  document.getElementById("compliance-check").addEventListener("click", checkComplianceText);
}
