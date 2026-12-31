/** Экран «Инструменты».
 *
 * Вынесено из монолитного app.js (P1-05); поведение не менялось.
 */
import { pageHeader, state, view } from "../core.js?v=144";
import { calculatePremium, checkComplianceText, loadDealDeadlines, loadSalesHeatmap, loadSellerReviews } from "./wallet.js?v=148";

import { enhancePeriodSelect } from "../studio.js?v=147";
import { bindObservedWorklist, observedWorklistMarkup } from "../deal-worklist.js?v=1";

export function renderTools() {
  view.innerHTML = `${pageHeader("Инструменты продавца", "Помощники продавца", "Дополнительные инструменты для ежедневной работы: сроки заказов, расчёты, продажи и проверка текста.")}
    <section class="panel"><div class="section-head"><div class="section-title">Сроки выполнения заказов</div><button id="deadlines-refresh" class="btn btn-quiet">Обновить</button></div><p class="wallet-intro-copy">Показываем стандартный ориентир для оплаченных заказов. В исторических данных источник времени оплаты не всегда подтверждён. Фактический срок проверяйте в сделке. Время первого локального сохранения не равно времени оплаты.</p><div id="deadlines-content"><div class="skeleton skeleton-line" aria-hidden="true"></div><div class="skeleton skeleton-line short" aria-hidden="true"></div><div class="muted">Загружаем активные заказы…</div></div>${observedWorklistMarkup()}</section>
    <section class="panel"><details><summary class="section-title">Калькулятор Premium и продвижения</summary><p class="muted">Расчёт примерный и ничего не покупает: он помогает оценить комиссию, себестоимость и расходы на продвижение до изменения карточки.</p><div class="bulk-form"><label>Цена товара<input id="premium-price" class="field" type="number" min="1" step="1" value="1000"></label><label>Комиссия<select id="premium-fee" class="field select-field"><option value="10">10%</option><option value="20" selected>20%</option></select></label><label>Себестоимость<input id="premium-cost" class="field" type="number" min="0" step="1" value="0"></label><label>Доп. комиссия вывода, %<input id="premium-withdrawal" class="field" type="number" min="0" max="50" step="0.1" value="0"></label><label>Тариф Premium<select id="premium-enabled" class="field select-field"><option value="false">Без Premium</option><option value="true">С Premium / «Оставить в продаже»</option></select></label><label>Ожидаемые продажи по «Оставить в продаже»<input id="premium-sales" class="field" type="number" min="1" max="100" step="1" value="1"></label><label>Количество поднятий<input id="premium-boosts" class="field" type="number" min="0" max="100" step="1" value="0"></label></div><button id="premium-calculate" class="btn">Рассчитать</button><div id="premium-result" class="operation-result"></div></details></section>
    <section class="panel"><div class="section-head"><div class="section-title">Когда чаще происходят продажи</div><label class="wallet-period-label" for="heatmap-days">Период<select id="heatmap-days" class="field select-field"><option value="7">7 дней</option><option value="30" selected>30 дней</option><option value="90">90 дней</option><option value="all">Всё время</option></select></label></div><div id="heatmap-content"><div class="skeleton skeleton-line" aria-hidden="true"></div><div class="skeleton skeleton-line short" aria-hidden="true"></div><div class="muted">Загружаем статистику продаж…</div></div></section>
    <section class="panel"><div class="section-title">Проверка текста перед публикацией</div><p class="muted">Проверьте описание товара или сообщение покупателю на спорные формулировки. Результат — подсказка, а не гарантия модерации.</p><label class="wallet-period-label" for="compliance-kind">Что проверяем<select id="compliance-kind" class="field select-field"><option value="listing">Описание товара</option><option value="message">Сообщение покупателю</option></select></label><textarea id="compliance-text" class="field" rows="5" maxlength="12000" placeholder="Вставьте сюда текст для проверки"></textarea><button id="compliance-check" class="btn">Проверить текст</button><div id="compliance-result" class="operation-result"></div></section>
    <section class="panel"><div class="section-head"><div class="section-title">Отзывы покупателей</div><button id="seller-reviews-refresh" class="btn btn-quiet">Обновить</button></div><p class="wallet-intro-copy">Отзывы, полученные на Playerok. В обычном режиме следующие страницы подгружаются автоматически при прокрутке; в экономном — только кнопкой.</p><div id="seller-reviews-content"><div class="skeleton skeleton-line" aria-hidden="true"></div><div class="skeleton skeleton-line short" aria-hidden="true"></div></div></section>`;
  state.sellerReviews = []; state.sellerReviewsCursor = null; state.sellerReviewsHasNext = false;
  loadDealDeadlines();
  bindObservedWorklist();
  loadSalesHeatmap("30");
  loadSellerReviews(false);
  document.getElementById("seller-reviews-refresh").addEventListener("click", () => loadSellerReviews(false));
  document.getElementById("deadlines-refresh").addEventListener("click", loadDealDeadlines);
  const heatmapPeriod = document.getElementById("heatmap-days");
  heatmapPeriod.addEventListener("change", (event) => loadSalesHeatmap(event.target.value));
  enhancePeriodSelect(heatmapPeriod, "Период активности продаж");
  document.getElementById("premium-calculate").addEventListener("click", calculatePremium);
  document.getElementById("compliance-check").addEventListener("click", checkComplianceText);
}
