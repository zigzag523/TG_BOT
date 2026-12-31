/** Экран «Инструменты».
 *
 * Вынесено из монолитного app.js (P1-05); поведение не менялось.
 */
import { api, beginRead, esc, number, pageHeader, state, view } from "../core.js?v=191";
import { loadDealDeadlines, loadSellerReviews } from "./wallet.js?v=193";
import { bindObservedWorklist, observedWorklistMarkup } from "../deal-worklist.js?v=191";
import { bindReviewQuality, reviewQualityMarkup } from "../review-quality.js?v=191";
import { bindBusinessRisks, businessRiskMarkup } from "../business-risk.js?v=191";
import { bindEventCalendar, eventCalendarMarkup } from "../event-calendar.js?v=191";
import { bindSkuJournal, skuJournalMarkup } from "../sku-review-journal.js?v=191";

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
    <details class="panel studio-other-actions" id="tools-advanced"><summary class="section-title">Дополнительные инструменты</summary><p class="muted">Планирование и разовые проверки.</p>
    ${promotionRefundReviewMarkup()}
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
  // Reviews load only when the seller opens the section.
  const reviewsDetails = document.getElementById("tools-reviews-details");
  let reviewsLoaded = false;
  reviewsDetails?.addEventListener("toggle", () => {
    if (reviewsDetails.isConnected !== false && reviewsDetails.open && !reviewsLoaded) {
      reviewsLoaded = true;
      loadSellerReviews(false);
    }
  });
  document.getElementById("seller-reviews-refresh").addEventListener("click", () => loadSellerReviews(false));
  document.getElementById("deadlines-refresh").addEventListener("click", loadDealDeadlines);
  bindPromotionRefundReview();
}
