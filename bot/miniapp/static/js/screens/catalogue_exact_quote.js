/** Signed read-only exact provider quote, distinct from the manual profit estimate. */
import { api, beginRead, esc, state } from "../core.js?v=266";

const ttl = 600000;
const uuid = value => typeof value === "string" && /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/.test(value) &&
  !/^0{8}(?:-0{4}){3}-0{12}$/.test(value);
const minor = n => Number.isSafeInteger(n) && n >= 0;
const activeShop = dashboard => {
  if (dashboard?.can_manage_connections !== true || dashboard.active_connection_status !== "active") return null;
  const active = (dashboard.connections || []).filter(shop => shop.active === true);
  return active.length === 1 && active[0].status === "active" && Number.isSafeInteger(active[0].id) && active[0].id > 0
    ? String(active[0].id) : null;
};

export function exactQuoteSelection(row, dashboard, now = Date.now()) {
  const shop = activeShop(dashboard);
  if (!shop) return {reason:"Выберите подтверждённый магазин. Точная цена доступна владельцу."};
  if (!row || row.status !== "available" || !uuid(row.id) || row.section !== "vouchers" || row.exactVoucher !== true ||
      typeof row.name !== "string" || !row.name.trim() || !usd(row.price) ||
      !/^[a-z]{2,16}$/i.test(row.region || "") || !Number.isFinite(Date.parse(row.loadedAt)) ||
      Date.parse(row.loadedAt) > now || now - Date.parse(row.loadedAt) >= ttl)
    return {reason:"Нет подтверждённого актуального ваучера с точными условиями. Обновите каталог."};
  const body={shop,sku_id:row.id,section:row.section,observed_at:row.loadedAt};
  return {body,fingerprint:JSON.stringify([body,row.snapshotGeneration,row.brandSlug,row.brand,row.name,row.region,row.price])};
}

function secureRequestKey() {
  const crypto = globalThis.crypto || globalThis.window?.crypto;
  if (crypto?.randomUUID) return crypto.randomUUID().replace(/-/g,"");
  if (crypto?.getRandomValues)
    return Array.from(crypto.getRandomValues(new Uint8Array(16)),n=>n.toString(16).padStart(2,"0")).join("");
  return null;
}

// Same selected product, shop and observation reuse the same key on retry,
// including when the card is re-rendered or reopened in this Mini App session.
const requestKeys = new Map();
export function quoteRequest(selection, keys=requestKeys, makeKey=secureRequestKey) {
  if (!selection.body) return {reason:selection.reason};
  let key=keys.get(selection.fingerprint);
  if (!key) {
    key=makeKey();
    if (!/^[a-f0-9]{32}$/i.test(key || "")) return {reason:"Не удалось создать безопасный номер запроса. Откройте Mini App заново."};
    keys.set(selection.fingerprint,key);
    while(keys.size>256)keys.delete(keys.keys().next().value);
  }
  return {body:{...selection.body,request_key:key}};
}
const usd = value => typeof value === "string" && /^[0-9]{1,12}(?:\.[0-9]{1,6})?$/.test(value) && /[1-9]/.test(value);
const rub = n => {
  const raw=String(n).padStart(3,"0");
  return raw.slice(0,-2).replace(/\B(?=(\d{3})+(?!\d))/g," ")+","+raw.slice(-2)+" ₽";
};
const reasonLabels={
  no_scope:"Выберите подтверждённый магазин.",
  connection_missing:"Проверьте подключение магазина.",
  connection_changed:"Подключение изменилось. Обновите каталог.",
  shop_changed:"Магазин изменился. Обновите каталог.",
  sku_unknown:"Точный SKU отсутствует. Обновите каталог.",
  price_stale:"Цена устарела. Обновите каталог.",
  snapshot_unavailable:"Снимок каталога неполный или устарел. Обновите каталог.",
  snapshot_changed:"Каталог изменился. Обновите данные и повторите запрос.",
  availability_unknown:"Наличие товара не подтверждено.",
  voucher_identity_unverified:"Условия выдачи ваучера не подтверждены.",
  operator_missing:"Поставщик пока не настроен сервисом.",
  operator_connection:"Сервисное подключение поставщика недоступно.",
  operator_not_confirmed:"Сервисное подключение поставщика не подтверждено.",
  funding_not_current:"Расходы закупочного сервиса ещё не подтверждены.",
  merchant_order_unresolved:"Сервис проверяет предыдущую операцию поставщика.",
  intent_request_conflict:"Данные товара изменились. Обновите каталог.",
  expired:"Срок действия цены истёк. Повторите запрос.",
};
const invalid = reason => ({html:`<p class="muted">Точная цена недоступна: ${esc(reason)}</p>`,expiry:null});

export function exactQuoteMarkup(data, body, row, now=Date.now()) {
  if (data?.status !== "preview") {
    return invalid(reasonLabels[data?.reason] || "поставщик или условия расчёта не подтверждены. Повторите запрос позже.");
  }
  const expiry=Number.isSafeInteger(data.expires_at) ? data.expires_at * 1000 : NaN;
  if (data.shop!==body.shop || data.sku_id!==body.sku_id || data.section!==body.section || data.observed_at!==body.observed_at ||
      data.sku_name!==row.name.trim() || data.region!==row.region || data.currency!=="RUB" || data.can_submit!==false ||
      typeof data.preview_id!=="string" || !/^[a-f0-9]{32}$/.test(data.preview_id) || !usd(data.provider_price_usd) ||
      !["base_minor","fee_minor","markup_minor","total_minor"].every(key=>minor(data[key])) ||
      data.base_minor<=0 || !Number.isSafeInteger(data.base_minor+data.fee_minor+data.markup_minor) ||
      data.total_minor!==data.base_minor+data.fee_minor+data.markup_minor || !Number.isFinite(expiry) ||
      expiry<=now || expiry>Date.parse(row.loadedAt)+ttl)
    return invalid("Ответ устарел или не относится к выбранному товару. Обновите каталог.");
  let balance;
  if(data.balance_status==="ready" && minor(data.available_minor) && minor(data.shortfall_minor) &&
      data.shortfall_minor===Math.max(0,data.total_minor-data.available_minor)) {
    balance=`<div class="metric-row"><span>Доступно на счёте TG_BOT</span><strong>${rub(data.available_minor)}</strong></div><div class="metric-row"><span>Не хватает</span><strong>${rub(data.shortfall_minor)}</strong></div>`;
  } else if(data.balance_status==="unfunded" && data.available_minor===null && data.shortfall_minor===null)
    balance='<p class="muted">Счёт TG_BOT не пополнен.</p>';
  else if(data.balance_status==="not_configured" && data.available_minor===null && data.shortfall_minor===null)
    balance='<p class="muted">Счёт TG_BOT не настроен.</p>';
  else balance='<p class="muted">Баланс TG_BOT не подтверждён.</p>';
  return {expiry,html:`<div class="workflow-step"><strong>Подтверждённая цена · только предпросмотр</strong>
    <div class="metric-row"><span>Цена YuPay</span><strong>${esc(data.provider_price_usd)} USD</strong></div>
    <div class="metric-row"><span>Товар в рублях</span><strong>${rub(data.base_minor)}</strong></div>
    <div class="metric-row"><span>Расходы</span><strong>${rub(data.fee_minor)}</strong></div>
    <div class="metric-row"><span>Наценка сервиса</span><strong>${rub(data.markup_minor)}</strong></div>
    <div class="metric-row"><span>Итоговая стоимость закупки</span><strong>${rub(data.total_minor)}</strong></div>
    <p class="muted">Цена действует до ${esc(new Date(expiry).toLocaleString("ru-RU",{dateStyle:"short",timeStyle:"medium"}))}.</p>${balance}
    <p class="muted">Это не заказ и не списание. Ничего не резервируется. Прибыль не гарантирована.</p></div>`};
}

export function exactQuoteControls(row, dashboard) {
  if (!exactQuoteSelection(row,dashboard).body) return row?.section==="vouchers"
    ? `<p class="muted">${esc(exactQuoteSelection(row,dashboard).reason)}</p>` : "";
  return `<div data-catalogue-quote="${esc(row.id)}"><button type="button" class="btn btn-quiet" data-quote-load>Получить точную цену</button><div data-quote-result role="status" aria-live="polite"></div></div>`;
}
// An explicitly acknowledged quote creates an intent only; never submits.
export function prepareQuoteBody(data, body, row, now=Date.now()) {
  if (!exactQuoteMarkup(data,body,row,now).expiry || data.balance_status!=="ready" ||
      !minor(data.available_minor) || data.available_minor<data.total_minor ||
      data.shortfall_minor!==0 || !/^[a-f0-9]{32}$/i.test(body.request_key||"")) return null;
  return {...body,preview_id:data.preview_id,expected_total_minor:data.total_minor,confirm:true};
}
function bindPrepare(result,data,body,row,stillCurrent) {
  if (!prepareQuoteBody(data,body,row)) return;
  result.insertAdjacentHTML("beforeend",`<div class="workflow-step"><label class="rub-confirm"><input type="checkbox" data-prepare-check> Подтверждаю точный товар и сумму ${rub(data.total_minor)}</label>
    <button type="button" class="btn" data-prepare-order disabled>Подготовить заказ YuPay</button>
    <p class="muted">Заказ сначала проверит владелец сервиса. Сейчас ничего не списывается.</p><div data-prepare-status role="status"></div></div>`);
  const check=result.querySelector("[data-prepare-check]"), button=result.querySelector("[data-prepare-order]"), output=result.querySelector("[data-prepare-status]");
  check.onchange=()=>{button.disabled=!check.checked;};
  button.onclick=async()=>{
    const payload=prepareQuoteBody(data,body,row);
    if (!check.checked || button.disabled || !payload || !stillCurrent()) return;
    button.disabled=true;check.disabled=true;output.textContent="Сохраняем заказ без списания…";
    try {
      const order=await api("/api/procurement/yupay/orders/prepare",{method:"POST",body:payload});
      if (!stillCurrent()) return;
      if (!/^[a-f0-9]{32}$/.test(order?.order_id||"") || order.total_minor!==data.total_minor ||
          !/^[a-f0-9]{64}$/.test(order.fingerprint||"")) throw Error("invalid response");
      output.textContent="Заказ сохранён. Откройте «Закупки» → «Заказы» → «Мои заказы YuPay» для проверки и оплаты.";
    } catch(error) {
      if (stillCurrent()) output.textContent="Не удалось подтвердить сохранение. Проверьте «Мои заказы YuPay» во вкладке «Заказы»; не создавайте повторный заказ вслепую.";
    }
  };
}

export function mountExactQuote(host, lookup, keys=requestKeys) {
  const button=host.querySelector("[data-quote-load]"), result=host.querySelector("[data-quote-result]");
  if (!button || !result) return;
  let timer;
  const reset=()=>{clearTimeout(timer);beginRead(host);button.disabled=false;result.textContent="";};
  host.closest?.("details")?.addEventListener("toggle",event=>{if(!event.currentTarget.open)reset();});
  button.addEventListener("click",async()=>{
    reset();
    const row=lookup(host.dataset.catalogueQuote), selection=exactQuoteSelection(row,state.bootstrap?.dashboard);
    const current=beginRead(host);
    const {body,reason}=quoteRequest(selection,keys);
    if(!body){result.textContent=reason;return;}
    const stillCurrent=()=>current() && exactQuoteSelection(lookup(host.dataset.catalogueQuote),state.bootstrap?.dashboard).fingerprint===selection.fingerprint;
    button.disabled=true;result.textContent="Получаем точную цену без покупки…";
    try {
      const data=await api("/api/procurement/yupay/preview",{method:"POST",body});
      if(!stillCurrent()) {
        if(current())result.textContent="Товар, магазин или снимок изменились. Повторите после обновления.";
        return;
      }
      const {html,expiry}=exactQuoteMarkup(data,body,row);
      result.innerHTML=html;
      if(expiry)bindPrepare(result,data,body,row,stillCurrent);
      if(expiry)timer=setTimeout(()=>{if(current())result.textContent=exactQuoteSelection(lookup(host.dataset.catalogueQuote),state.bootstrap?.dashboard).body
          ? "Срок действия цены истёк. Повторите запрос." : "Каталог устарел. Обновите данные, чтобы получить новую цену.";},
        Math.max(20,Math.min(expiry,Date.parse(row.loadedAt)+ttl)-Date.now()+20));
    }catch(error){
      if(stillCurrent())result.textContent=error?.status===403
        ? "Точная цена доступна владельцу подтверждённого магазина."
        : "Не удалось получить точную цену. Повторите запрос. Ничего не закупалось и не списывалось.";
      else if(current())result.textContent="Товар или магазин изменились. Обновите каталог.";
    }finally{if(current())button.disabled=false;}
  });
}
