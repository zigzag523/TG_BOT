/** Explicit, read-only own-deal diagnostic; no item search or purchase. */
import { api, beginRead, esc, state } from "../core.js?v=266";

const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const fields = [
  ["exact_own_out","Собственная исходящая сделка"],
  ["exact_own_out_paid","Сделка сейчас в статусе PAID"],
  ["has_explicit_paid_at","Дата оплаты в сделке"],
  ["has_explicit_currency","Валюта операции RUB"],
  ["has_transaction_id","ID транзакции"],
  ["has_transaction_amount","Сумма транзакции"],
  ["has_transaction_operation_sell","Операция продажи SELL"],
  ["has_transaction_status","Статус транзакции известен"],
  ["transaction_status_confirmed","Транзакция подтверждена"],
  ["has_explicit_seller_id","Явный ID продавца в сделке"],
  ["has_explicit_single_quantity","Обычная, не количественная карточка"],
  ["item_sale_exact_join","Точное совпадение в списке продаж"],
  ["item_sale_explicit_paid_at","Дата оплаты в списке продаж"]
];

const probeMessages={
  admission_timeout:"Не удалось дождаться свободного слота чтения списка продаж. Повторите позже.",
  read_timeout:"Чтение списка продаж не завершилось за отведённое время. Повторите позже.",
  rejected:"Playerok отклонил запрос списка продаж.",
  invalid_response:"Формат списка продаж не подтверждён.",
  not_found:"В проверенной странице продаж нет строк.",
  no_exact_match:"В проверенной странице нет единственного точного совпадения сделки.",
  unavailable:"Список продаж временно недоступен. Сведения о самой сделке сохранены в результате проверки.",
  forbidden:"Playerok ограничил доступ к списку продаж. Сведения о самой сделке получены.",
  rate_limited:"Playerok ограничил частоту запросов к списку продаж. Повторите позже."
};
const listingOwnerMessages={
  unavailable:"Отдельная карточка временно недоступна.",
  forbidden:"Playerok ограничил чтение карточки.",
  rate_limited:"Playerok ограничил частоту чтения карточки.",
  no_exact_match:"Точная собственная карточка не подтверждена.",
  invalid_response:"Формат карточки не подтверждён.",
  missing_owner:"ID владельца в карточке не указан."
};
const transactionFields=[
  ["transaction_detail_exact_join","Точное совпадение транзакции"],
  ["transaction_detail_owner_match","Аккаунт транзакции совпадает"],
  ["transaction_detail_fee_present","Комиссия указана в транзакции"],
  ["transaction_detail_explicit_currency","Валюта RUB указана явно в деталях"]
];
const transactionMessages={
  not_checked:"Дополнительная проверка транзакции недоступна.",
  unavailable:"Детали транзакции временно недоступны. Сведения о сделке сохранены.",
  forbidden:"Playerok ограничил доступ к деталям транзакции.",
  rate_limited:"Playerok ограничил частоту чтения деталей транзакции.",
  no_exact_match:"Детали транзакции не совпали с собственным заказом.",
  invalid_response:"Формат деталей транзакции не подтверждён."
};

const errorMessages={
  paid_evidence_deal_unavailable:"Playerok не ответил на запрос сделки. Повторите позже.",
  paid_evidence_scope_unverified:"Не удалось подтвердить собственную сделку в активном магазине. Проверьте выбранный аккаунт.",
  playerok_operation_forbidden:"Playerok запретил чтение сделки для подключённого аккаунта.",
  playerok_key_rejected:"Playerok отклонил авторизацию. Проверьте подключение аккаунта.",
  playerok_connection_required:"Проверенное подключение Playerok недоступно. Проверьте статус аккаунта.",
  playerok_rate_limited:"Playerok ограничил частоту запросов. Повторите позже.",
  access_denied:"Нет права на проверку сделки в этом магазине.",
  request_timeout:"Проверка заняла слишком много времени. Повторите позже."
};
const statusLabels={PENDING:"Ожидает оплаты",PAID:"Оплачена",SENT:"Отправлена",CONFIRMED:"Подтверждена",ROLLED_BACK:"Возвращена",FAILED:"Неуспешна",UNKNOWN:"Неизвестен"};

export function paymentEvidenceMarkup(report) {
  if (report?.can_submit !== false || !Object.hasOwn(statusLabels,report.deal_status) || !fields.every(([key]) => typeof report[key] === "boolean"))
    return '<p role="alert">Ответ проверки неполный. Автозакупка не разрешена.</p>';
  return '<div class="metric-row"><span>Статус сделки</span><strong>'+esc(statusLabels[report.deal_status])+'</strong></div><div class="muted">Признаки в ответе API, не разрешение на закупку. Прошлые сделки не считаются новым заказом.</div>' +
    fields.map(([key,label]) => `<div class="metric-row"><span>${esc(label)}</span><strong class="${report[key] ? "good" : "muted"}">${report[key] ? "Есть" : "Не подтверждено"}</strong></div>`).join("") +
    (Object.hasOwn(probeMessages,report.item_sale_probe) ? '<p role="status">'+esc(probeMessages[report.item_sale_probe])+'</p>' : "") +
    (report.item_sale_coverage_partial === true ? '<p class="muted">Проверена только первая страница продаж (до 20 строк). Остальная история не проверена.</p>' : "") +
    (typeof report.listing_owner_exact_match==="boolean" && report.listing_owner_probe!=="not_checked" ?
      '<div class="metric-row"><span>Владелец точной карточки совпадает</span><strong class="'+(report.listing_owner_exact_match?"good":"muted")+'">'+(report.listing_owner_exact_match?"Есть":"Не подтверждено")+'</strong></div>'+
      (Object.hasOwn(listingOwnerMessages,report.listing_owner_probe)?'<p role="status">'+esc(listingOwnerMessages[report.listing_owner_probe])+'</p>':"") : "") +
    (transactionFields.every(([key])=>typeof report[key]==="boolean")?
      ('<details><summary>Дополнительная сверка транзакции</summary>'+
       transactionFields.map(([key,label])=>`<div class="metric-row"><span>${esc(label)}</span><strong class="${report[key]?"good":"muted"}">${report[key]?"Есть":"Не подтверждено"}</strong></div>`).join("")+
       (Object.hasOwn(transactionMessages,report.transaction_detail_probe)?'<p role="status">'+esc(transactionMessages[report.transaction_detail_probe])+'</p>':"")+
       '<p class="muted">Даже совпадение ID и суммы не заменяет явное доказательство времени оплаты и валюты.</p></details>'):"") +
    '<p><strong>Автозакупка отключена.</strong> Списаний и выдачи не было.</p>';
}

function selectedShop() {
  const rows = state.bootstrap?.dashboard?.connections || [];
  const active = rows.filter(row => row.active === true && row.status === "active");
  return active.length === 1 && Number.isSafeInteger(active[0].id) ? active[0].id : null;
}

export function parseDealId(value){
  const raw=typeof value==="string"?value.trim():"";
  if(uuid.test(raw.toLowerCase()))return raw.toLowerCase();
  try{
    const url=new URL(raw);
    if(url.protocol!=="https:"||url.hostname!=="playerok.com"||url.port||url.username||url.password)return null;
    const match=url.pathname.match(/^\/deal\/([0-9a-f-]+)\/?$/i);
    if(match&&uuid.test(match[1].toLowerCase()))return match[1].toLowerCase();
  }catch(_){return null;}
  return null;
}

export function mountPaymentEvidence(host, shop, itemId=null, scopeCurrent=()=>true) {
  if(!host)return;
  beginRead(host);
  const allowed = () => state.bootstrap?.user?.can_check_procurement_payment === true
    && Number.isSafeInteger(shop) && shop>0 && selectedShop() === shop && scopeCurrent() && (itemId===null || uuid.test(itemId));
  host.hidden = !allowed();
  host.innerHTML = "";
  if (host.hidden) return;
  host.innerHTML = `<details class="comparison-diagnostics"><summary>Проверка оплаты для автозакупки</summary>
    <p class="muted">Вставьте ссылку или ID своей сделки Playerok. Карточку определим автоматически. Это только проверка данных, без покупки.</p>
    <label class="field-label">Ссылка или ID сделки<input class="field" maxlength="160" autocomplete="off" spellcheck="false" data-payment-deal placeholder="https://playerok.com/deal/…"></label>
    <button class="btn btn-quiet" type="button" data-payment-check>Проверить сведения</button>
    <div role="status" data-payment-result aria-live="polite"></div></details>`;
  const input = host.querySelector("[data-payment-deal]");
  const button = host.querySelector("[data-payment-check]");
  const result = host.querySelector("[data-payment-result]");
  const reset=()=>{beginRead(host);button.disabled=false;result.textContent="";};
  input.oninput = reset;
  const details=host.querySelector("details");
  if(details)details.ontoggle=()=>{if(!details.open){input.value="";reset();}};
  button.onclick = async () => {
    const dealId = parseDealId(input.value);
    if (!allowed() || !dealId) { result.textContent = "Вставьте ссылку Playerok или точный ID своей сделки."; return; }
    const current = beginRead(host);
    button.disabled = true;
    result.textContent = "Читаем сведения об оплате…";
    try {
      const report = await api("/api/procurement/evidence/payment", {method:"POST",timeoutMs:20000,body:{shop,deal_id:dealId,...(itemId===null?{}:{item_id:itemId})}});
      if (!current() || !allowed() || parseDealId(input.value) !== dealId) return;
      result.innerHTML = paymentEvidenceMarkup(report);
    } catch (error) {
      if (current() && allowed()) {
        const message=Object.hasOwn(errorMessages,error?.code)?errorMessages[error.code]:
          "Не удалось связаться с Mini App или прочитать ответ. Повторите позже.";
        result.textContent=message+" Списаний не было.";
      }
    } finally {
      if (current() && allowed()) button.disabled = false;
    }
  };
}


export function mountOrderPaymentEvidence(){
  const host=document.getElementById("procurement-payment-evidence");
  if(host)mountPaymentEvidence(host,selectedShop());
}
export function closeOrderPaymentEvidence(){
  const host=document.getElementById("procurement-payment-evidence");
  const details=host?.querySelector("details");
  if(details){details.open=false;details.ontoggle?.();}
}
