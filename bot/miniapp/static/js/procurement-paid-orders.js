/** Read-only exact automatic order ledger; no retry, reveal or provider write. */
import {api,beginRead,esc,state} from "./core.js?v=266";
import {rubles,canReadBalance} from "./procurement-balance.js?v=273";
import {canManageOperator} from "./procurement-operator.js?v=292";

const token=/^[A-Za-z0-9_-]{1,128}$/;
const minor=x=>Number.isSafeInteger(x)&&x>=0;
const financial={UNKNOWN:"Средства зарезервированы · исход неизвестен",SUCCESS:"Закупка оплачена",REFUNDED:"Возврат подтверждён",DECLINED:"Отказ без списания"};
const receipt={unknown:"Исход у поставщика неизвестен",pending:"Ожидается результат поставщика",delivered:"Ваучер получен",refunded:"Поставщик подтвердил возврат",declined:"Поставщик отказал"};
const delivery={not_started:"Не начата",sending:"Отправка начата · не повторять",sent:"Сообщение принято API",unknown:"Исход отправки неизвестен · не повторять",blocked:"Выдача заблокирована"};
export function validPaidOrder(o,admin=false){
  return !!o&&token.test(o.order_id||"")&&Number.isSafeInteger(o.shop)&&o.shop>0&&typeof o.item_id==="string"&&
    (admin?o.deal_id===null&&Number.isSafeInteger(o.seller_telegram_id):typeof o.deal_id==="string")&&
    ["game","amount","unit","region"].every(k=>typeof o[k]==="string"&&o[k].length>0)&&o.provider==="yupay_reseller"&&
    Number.isSafeInteger(o.claimed_at)&&o.claimed_at>0&&o.currency==="RUB"&&minor(o.cap_minor)&&o.cap_minor>0&&
    (o.captured_minor===null||minor(o.captured_minor)&&o.captured_minor>0&&o.captured_minor<=o.cap_minor)&&
    minor(o.held_minor)&&o.held_minor<=o.cap_minor&&minor(o.loss_minor)&&o.loss_minor<=o.cap_minor&&
    Object.hasOwn(financial,o.financial_status)&&Object.hasOwn(receipt,o.provider_status)&&Object.hasOwn(delivery,o.delivery_status)&&
    typeof o.buyer_reversed==="boolean"&&o.can_submit===false&&o.can_reveal===false;
}
export function paidOrderMarkup(o,admin=false){
  if(!validPaidOrder(o,admin))return '<p class="muted">Состояние автоматического заказа не подтверждено.</p>';
  return `<article class="workflow-step"><strong>${esc(o.game)} · ${esc(o.amount)} ${esc(o.unit)} · ${esc(o.region)}</strong>
    <div class="metric-row"><span>${esc(financial[o.financial_status])}</span><strong>${rubles(o.captured_minor??o.held_minor)}</strong></div>
    <small>${esc(receipt[o.provider_status])} · Выдача: ${esc(delivery[o.delivery_status])}</small>
    ${o.buyer_reversed?'<p class="muted">Сделка отменена. '+(o.loss_minor?'Расход: '+rubles(o.loss_minor):'Требуется сверка.')+'</p>':""}
    ${admin?'<small>Продавец: '+o.seller_telegram_id+'</small>':'<small>Сделка Playerok: '+esc(o.deal_id)+'</small>'}
    <small>Заказ: ${esc(o.order_id)} · Верхний предел: ${rubles(o.cap_minor)}</small>
    ${o.financial_status==="UNKNOWN"||["sending","unknown"].includes(o.delivery_status)?'<p class="muted">Не создавайте повторный заказ и не отправляйте код повторно до сверки.</p>':""}</article>`;
}
function mount(box,admin){
  if(!box)return;
  const allowed=()=>state.bootstrap?.user?.can_read_procurement_orders===true&&(admin?canManageOperator(state.bootstrap):canReadBalance(state.bootstrap?.dashboard));
  if(!allowed()){box.hidden=true;return;}
  box.hidden=false;
  box.innerHTML=`<summary>${admin?"Автозаказы YuPay · владелец сервиса":"История автозакупок YuPay"}</summary>
    <p class="muted">Журнал списаний и выдачи. Просмотр не запускает закупки.</p>
    <button class="btn btn-quiet" type="button" data-paid-orders-refresh>Обновить</button><div data-paid-orders-list aria-live="polite"></div>`;
  const button=box.querySelector("[data-paid-orders-refresh]"),host=box.querySelector("[data-paid-orders-list]");
  const root=(admin?"/api/admin":"/api")+"/procurement/yupay/paid-orders";
  const refresh=async(cursor=null)=>{
    if(!allowed()||!box.open)return;
    const current=beginRead(box),still=()=>current()&&box.open&&allowed();
    button.disabled=true;host.textContent="Загружаем историю…";
    try{
      const data=await api(root+(cursor?"?cursor="+encodeURIComponent(cursor):""));
      if(!still())return;
      if(!Array.isArray(data?.orders)||data.orders.length>20||!data.orders.every(o=>validPaidOrder(o,admin))||
         typeof data.has_more!=="boolean"||(data.has_more?!token.test(data.next_cursor||""):data.next_cursor!==null))throw Error("invalid");
      host.innerHTML=data.orders.map(o=>paidOrderMarkup(o,admin)).join("")||'<p class="muted">Нет сохранённых автозаказов.</p>';
      if(data.has_more){host.insertAdjacentHTML("beforeend",'<button class="btn btn-quiet" data-paid-orders-next>Более ранние</button>');host.querySelector("[data-paid-orders-next]").onclick=()=>refresh(data.next_cursor);}
      if(cursor){host.insertAdjacentHTML("beforeend",'<button class="btn btn-quiet" data-paid-orders-first>Последние</button>');host.querySelector("[data-paid-orders-first]").onclick=()=>refresh();}
    }catch(_){if(still())host.textContent="Не удалось прочитать журнал автозаказов.";}
    finally{if(current())button.disabled=false;}
  };
  box.ontoggle=()=>{if(box.open)refresh();else{beginRead(box);host.textContent="";button.disabled=false;}};
  button.onclick=()=>refresh();
}
export function mountPaidOrders(){
  mount(document.getElementById("yupay-seller-paid-orders"),false);
  mount(document.getElementById("yupay-owner-paid-orders"),true);
}
