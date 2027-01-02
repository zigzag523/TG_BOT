/** Normal signed checkout order history. No action is sent without a click. */
import {api,beginRead,esc,state} from "./core.js?v=266";
import {rubles,canReadBalance,mountBalance} from "./procurement-balance.js?v=273";
import {canManageOperator} from "./procurement-operator.js?v=292";
import {mountPaidOrders} from "./procurement-paid-orders.js?v=326";
import {mountMappingHistory} from "./procurement-mapping-requests.js?v=324";
import {mountOrderPaymentEvidence,closeOrderPaymentEvidence} from "./screens/procurement_payment_evidence.js?v=320";

const root="/api/procurement/yupay/orders", adminRoot="/api/admin/procurement/yupay/orders";
const id=/^[a-f0-9]{32}$/, rev=/^[a-f0-9]{64}$/, ref=/^[A-Za-z0-9_-]{1,128}$/;
const labels={AWAITING_REVIEW:"Ожидает проверки владельцем",READY:"Цена и заказ проверены",EXPIRED:"Срок или условия изменились",
  UNKNOWN:"Исход неизвестен · требуется сверка",SUCCESS:"Оплачено · ваучер получен",DECLINED:"Отказ без списания",REFUNDED:"Возврат подтверждён",BUYER_REVERSED:"Сделка отменена · требуется проверка"};
const blocks={disabled:"Реальные закупки отключены владельцем сервиса.",insufficient_balance:"Недостаточно средств на счёте TG_BOT.",balance_unverified:"Баланс не подтверждён.",shop_or_grant_changed:"Выберите исходный магазин и проверьте права."};
const minor=n=>Number.isSafeInteger(n)&&n>=0;

export function validOrder(o) {
  return !!o && id.test(o.order_id) && rev.test(o.fingerprint) && typeof o.sku_name==="string" && o.sku_name.length>0 &&
    typeof o.region==="string" && typeof o.sku_id==="string" && typeof o.provider_price_usd==="string" && /^[0-9]{1,12}(?:\.[0-9]{1,6})?$/.test(o.provider_price_usd) && o.currency==="RUB" && minor(o.total_minor) && o.total_minor>0 &&
    (o.actual_minor===null || minor(o.actual_minor) && o.actual_minor<=o.total_minor) &&
    Number.isSafeInteger(o.expires_at) && Object.hasOwn(labels,o.status) &&
    ["can_submit","can_reconcile","can_reveal","can_review","live_enabled"].every(k=>typeof o[k]==="boolean");
}
export function orderAction(o,kind,confirmed,refs={}) {
  if(!validOrder(o)||confirmed!==true) return null;
  const flags={submit:o.can_submit&&o.live_enabled&&o.status==="READY",reconcile:o.can_reconcile&&o.status==="UNKNOWN",
    reveal:o.can_reveal&&o.status==="SUCCESS",review:o.can_review&&o.status==="AWAITING_REVIEW"};
  if(!flags[kind])return null;
  const body={order_id:o.order_id,fingerprint:o.fingerprint,confirm:true};
  if(kind==="review"){
    if(!ref.test(refs.provider||"")||!ref.test(refs.distribution||""))return null;
    body.provider_authority_ref=refs.provider;body.distribution_authority_ref=refs.distribution;
  }
  return body;
}

export function orderMarkup(o,admin=false) {
  if(!validOrder(o))return '<p class="muted">Состояние заказа не подтверждено.</p>';
  const can=(k)=>orderAction(o,k,true,k==="review"?{provider:"x",distribution:"x"}:{})!==null;
  let controls="";
  if(admin&&can("review"))controls=`<label>Код документа о правах поставщика<input class="field" data-provider-ref autocomplete="off" maxlength="128"></label>
    <label>Код документа о праве распространения<input class="field" data-distribution-ref autocomplete="off" maxlength="128"></label>
    <label class="rub-confirm"><input type="checkbox" data-order-confirm> Проверил разрешения для этого точного товара и суммы</label>
    <button type="button" class="btn" data-order-action="review" disabled>Одобрить заказ</button>`;
  if(!admin&&can("submit"))controls=`<label class="rub-confirm"><input type="checkbox" data-order-confirm> Разрешаю закупку и резерв до ${rubles(o.total_minor)}</label>
    <button type="button" class="btn" data-order-action="submit" disabled>Оплатить со счёта TG_BOT</button>`;
  if(!admin&&can("reconcile"))controls='<button type="button" class="btn btn-quiet" data-order-action="reconcile">Проверить исход у YuPay</button>';
  if(!admin&&can("reveal"))controls='<button type="button" class="btn btn-quiet" data-order-action="reveal">Показать мой ваучер</button>';
  return `<article class="workflow-step" data-order="${esc(o.order_id)}"><strong>${esc(o.sku_name)} · ${esc(o.region)}</strong>
    <div class="metric-row"><span>${esc(labels[o.status])}</span><strong>${rubles(o.actual_minor??o.total_minor)}</strong></div>
    ${admin&&Number.isSafeInteger(o.seller_telegram_id)?`<small>Продавец: ${o.seller_telegram_id}</small>`:""}
    <small>Заказ: ${esc(o.order_id)} · SKU: ${esc(o.sku_id)}</small><small>Цена поставщика: ${esc(o.provider_price_usd)} USD${admin&&typeof o.merchant_id==="string"?" · Оператор: "+esc(o.merchant_id):""}</small>${!admin&&o.status==="READY"&&Object.hasOwn(blocks,o.submit_block_reason)?'<p class="muted">'+esc(blocks[o.submit_block_reason])+'</p>':""}
    ${o.status==="UNKNOWN"?'<p class="muted">Не создавайте повторный заказ, пока не подтверждён исход.</p>':""}
    ${controls}<div data-order-result role="status" aria-live="polite"></div></article>`;
}

function bindOrder(card,o,admin,refresh,stillCurrent) {
  const button=card.querySelector("[data-order-action]"),out=card.querySelector("[data-order-result]");
  if(!button||!out)return;
  const kind=button.dataset.orderAction,check=card.querySelector("[data-order-confirm]");
  const provider=card.querySelector("[data-provider-ref]"),distribution=card.querySelector("[data-distribution-ref]");
  const body=()=>orderAction(o,kind,check?check.checked:true,{provider:provider?.value.trim(),distribution:distribution?.value.trim()});
  const update=()=>{button.disabled=!body();};
  if(check)check.onchange=update;
  if(provider)provider.oninput=update;
  if(distribution)distribution.oninput=update;
  button.onclick=async()=>{
    const payload=body();
    if(!payload||button.disabled||!card.isConnected||!stillCurrent())return;
    button.disabled=true;if(check)check.disabled=true;
    out.textContent="Проверяем…";
    try{
      const response=await api((admin?adminRoot:root)+"/"+kind,{method:"POST",body:payload});
      if(!card.isConnected||!stillCurrent())return;
      if(kind==="reveal"){
        if(response?.order_id!==o.order_id||typeof response.code!=="string"||!response.code.length)throw Error("invalid");
        out.textContent=response.code; // never HTML, clipboard, localStorage or logs
      }else{
        if(!validOrder(response)||response.order_id!==o.order_id)throw Error("invalid");
        if(!admin&&(kind==="submit"||kind==="reconcile"))mountBalance();
        await refresh();
      }
    }catch(error){
      if(card.isConnected&&stillCurrent())out.textContent="Исход не подтверждён. Обновите список и проверьте состояние заказа перед любым повтором.";
    }
  };
}

function mount(box,admin) {
  if(!box)return;
  const allowed=()=>state.bootstrap?.user?.can_read_procurement_orders === true && (admin?canManageOperator(state.bootstrap):canReadBalance(state.bootstrap?.dashboard));
  if(!allowed()){box.hidden=true;return;}
  box.hidden=false;
  box.innerHTML=`<summary>${admin?"Проверка заказов YuPay · владелец сервиса":"Мои заказы YuPay"}</summary>
    <div class="section-head"><button type="button" class="btn btn-quiet" data-order-refresh>Обновить заказы</button></div>
    <div data-order-list aria-live="polite"><p class="muted">Откройте список для проверки состояния.</p></div>`;
  const list=box.querySelector("[data-order-list]"),refreshButton=box.querySelector("[data-order-refresh]");
  const refresh=async(cursor=null)=>{
    if(!allowed()||!box.open)return;
    const current=beginRead(box),still=()=>current()&&box.open&&allowed();
    refreshButton.disabled=true;list.textContent="Загружаем заказы…";
    try{
      const response=await api((admin?adminRoot:root)+(cursor?"?cursor="+encodeURIComponent(cursor):""));
      if(!still())return;
      if(!Array.isArray(response?.orders)||response.orders.length>20||typeof response.has_more!=="boolean"||(response.has_more?!id.test(response.next_cursor||""):response.next_cursor!==null)||!response.orders.every(validOrder))throw Error("invalid");
      list.innerHTML=response.orders.map(o=>orderMarkup(o,admin)).join("")||'<p class="muted">Нет сохранённых заказов.</p>';
      if(response.has_more){
        list.insertAdjacentHTML("beforeend",'<button type="button" class="btn btn-quiet" data-order-next>Более ранние заказы</button>');
        list.querySelector("[data-order-next]").onclick=()=>refresh(response.next_cursor);
      }
      if(cursor){
        list.insertAdjacentHTML("beforeend",'<button type="button" class="btn btn-quiet" data-order-first>К последним заказам</button>');
        list.querySelector("[data-order-first]").onclick=()=>refresh();
      }
      const cards=list.querySelectorAll("[data-order]");
      for(const [idx,card] of Array.from(cards).entries())bindOrder(card,response.orders[idx],admin,refresh,still);
    }catch(error){
      if(still())list.textContent=error?.status===404?"Закупки недоступны в этой версии.":"Не удалось получить список. Обновите позже.";
    }finally{if(current())refreshButton.disabled=false;}
  };
  box.ontoggle=()=>{if(box.open)refresh();else{beginRead(box);list.textContent="Откройте список для проверки состояния.";refreshButton.disabled=false;}};
  refreshButton.onclick=()=>refresh();
}
export function mountProcurementOrders(){
  mount(document.getElementById("yupay-seller-orders"),false);
  mount(document.getElementById("yupay-owner-orders"),true);
  mountPaidOrders();
  mountMappingHistory();
  mountOrderPaymentEvidence();
}

export function procurementOrdersMarkup(){
  const note=state.bootstrap?.user?.can_read_procurement_orders===true
    ?"Подготовьте точный заказ YuPay из каталога и проверьте его состояние здесь. Оплата отдельно, после одобрения."
    :"Оформление и история закупок пока недоступны. В каталоге можно сравнить цены.";
  return `<p id="supplier-orders-note">${esc(note)}</p>
    <div id="procurement-payment-evidence" hidden></div>
    <details id="yupay-seller-orders" class="panel rub-panel" hidden></details>
    <details id="yupay-owner-orders" class="panel rub-panel" hidden></details>
    <details id="yupay-seller-paid-orders" class="panel rub-panel" hidden></details>
    <details id="yupay-owner-paid-orders" class="panel rub-panel" hidden></details>
    <details id="procurement-seller-mappings" class="panel rub-panel" hidden></details>
    <details id="procurement-owner-mappings" class="panel rub-panel" hidden></details>
    <details id="procurement-seller-rules" class="panel rub-panel" hidden></details>
    <details id="procurement-owner-rules" class="panel rub-panel" hidden></details>`;
}
export function closeProcurementOrders(){
  closeOrderPaymentEvidence();
  for(const key of ["yupay-seller-orders","yupay-owner-orders","yupay-seller-paid-orders","yupay-owner-paid-orders","procurement-seller-mappings","procurement-owner-mappings","procurement-seller-rules","procurement-owner-rules"]){
    const box=document.getElementById(key);
    if(box){box.open=false;box.ontoggle?.();}
  }
}
