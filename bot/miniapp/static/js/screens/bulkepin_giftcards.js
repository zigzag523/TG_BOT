/** Bulk Epin giftcard read-only browse; no purchase, quote or comparison authority. */
import { api, beginRead, esc, state } from "../core.js?v=266";

const ownShop=()=>{
  const dash=state.bootstrap?.dashboard;
  const active=(dash?.connections||[]).filter(row=>row.active===true);
  return dash?.can_manage_connections===true && dash.active_connection_status==="active" &&
    active.length===1 && active[0].status==="active" && Number.isSafeInteger(active[0].id) && active[0].id>0 ? String(active[0].id):null;
};
const sku=id=>typeof id==="string" && /^[a-zA-Z0-9_.-]{1,56}$/.test(id);
const price=(value,currency)=>currency==="USD" && typeof value==="string" && /^[0-9]{1,12}(?:\.[0-9]{1,8})?$/.test(value) && /[1-9]/.test(value)
  ? "Справочно: "+esc(value)+" USD":"Цена неизвестна";
const availability=value=>value===true?"Поставщик сообщает наличие":value===false?"Нет в наличии":"Наличие неизвестно";
const valid=(data,body)=>data?.shop===body.shop && data.provider==="bulkepin" && data.page===Number(body.page) &&
  data.page_size===20 && data.can_submit===false && data.coverage_complete===false && Array.isArray(data.products) && data.products.length<=20;
export function bulkepinGiftcardMarkup(data,body){
  if(!valid(data,body))return '<p class="muted">Ответ не относится к выбранному магазину или странице.</p>';
  const products=data.products.filter(row=>sku(row.product_id)&&row.can_submit===false);
  const detail=body.product_id && data.detail?.product_id===body.product_id && data.detail.can_submit===false &&
    products.some(row=>row.product_id===body.product_id) && Array.isArray(data.detail.variants) && data.detail.variants.length<=100 ? data.detail:null;
  const rows=products.map(row=>`<article class="provider-offer-card"><div class="provider-offer-head"><strong>${esc(row.title)}</strong><span>${price(row.from_price_usd,row.currency)}</span></div><p class="muted">${esc(row.region||"Регион неизвестен")} · ${availability(row.reported_availability)} · ${esc(row.observed_at||"Дата неизвестна")}</p><button class="btn btn-quiet" data-bulkepin-product="${row.product_id}">Варианты</button></article>`).join("");
  const variants=detail?detail.variants.filter(row=>sku(row.variant_id)&&row.product_id===detail.product_id&&row.can_submit===false).map(row=>`<div class="metric-row"><span>${esc(row.title)}<br><small>${esc(row.region||"Регион неизвестен")} · ${availability(row.reported_availability)} · ${esc(row.observed_at||"Дата неизвестна")}</small></span><strong>${price(row.supplier_price_usd,row.currency)}</strong></div>`).join(""):"";
  return `<p class="muted">Каталог Bulk Epin: страница ${data.page}. Каталог неполный; цены аккаунта в USD справочные, не сумма покупки. Номинал и способ выдачи не подтверждены.${data.limit_hit?" Достигнут предел страниц.":""}${data.omitted_on_page>0?" Часть позиций не показана.":""}</p>${rows||'<p class="muted">На странице нет подтверждённых позиций.</p>'}${detail?`<section><strong>${esc(detail.title)} — варианты</strong>${detail.partial?'<p class="muted">Варианты показаны не полностью.</p>':""}${variants||'<p class="muted">Варианты недоступны.</p>'}</section>`:body.product_id?'<p class="muted">Выбранный товар недоступен.</p>':""}`;
}

export function mountBulkepinGiftcards(host,connected,openConnections){
  if(!host)return;
  beginRead(host);
  if(state.bootstrap?.user?.can_read_bulkepin_giftcards!==true || !ownShop()){host.textContent="";return;}
  if(!connected){
    host.innerHTML='<details><summary>Подарочные карты Bulk Epin</summary><p class="muted">Подключите Bulk Epin для просмотра каталога.</p><button class="btn btn-quiet" data-bulkepin-connect>Подключения</button></details>';
    host.querySelector("[data-bulkepin-connect]")?.addEventListener("click",openConnections);return;
  }
  host.innerHTML='<details><summary class="section-title">Подарочные карты Bulk Epin</summary><p class="muted">Только просмотр, без закупок.</p><div class="toolbar"><input type="search" maxlength="120" aria-label="Поиск подарочных карт Bulk Epin" class="field" data-bulkepin-search><button class="btn btn-quiet" data-bulkepin-load>Показать</button></div><div data-bulkepin-result aria-live="polite"></div><div class="provider-pagination"><button class="btn btn-quiet" data-bulkepin-prev disabled>Назад</button><button class="btn btn-quiet" data-bulkepin-next disabled>Далее</button></div></details>';
  const get=k=>host.querySelector("[data-bulkepin-"+k+"]");
  const search=get("search"),button=get("load"),result=get("result"),prev=get("prev"),next=get("next");
  if(!search||!button||!result||!prev||!next)return;
  let page=1;
  const clear=()=>{beginRead(host);page=1;result.textContent="";button.disabled=false;prev.disabled=next.disabled=true;};
  async function load(product){
    const body={shop:ownShop(),page:String(page),search:search.value.trim()};
    if(product)body.product_id=product;
    const current=beginRead(host);
    if(!body.shop || state.bootstrap?.user?.can_read_bulkepin_giftcards!==true){clear();return;}
    const same=()=>current()&&state.bootstrap?.user?.can_read_bulkepin_giftcards===true&&body.shop===ownShop()&&body.page===String(page)&&body.search===search.value.trim();
    button.disabled=prev.disabled=next.disabled=true;result.textContent="Читаем каталог Bulk Epin…";
    try{
      const data=await api("/api/plugins/catalogue/bulkepin/giftcards?"+new URLSearchParams(body));
      if(!same())return;
      result.innerHTML=bulkepinGiftcardMarkup(data,body);
      if(valid(data,body)){prev.disabled=page===1;next.disabled=data.has_more!==true;}
      for(const control of result.querySelectorAll("[data-bulkepin-product]"))control.addEventListener("click",()=>{if(same()&&sku(control.dataset.bulkepinProduct))void load(control.dataset.bulkepinProduct);});
    }catch{if(same())result.textContent="Каталог Bulk Epin недоступен. Проверьте подключение и повторите.";}
    finally{if(same())button.disabled=false;}
  }
  search.addEventListener("input",clear);
  button.addEventListener("click",()=>{page=1;void load();});
  prev.addEventListener("click",()=>{if(page>1){page--;void load();}});
  next.addEventListener("click",()=>{if(!next.disabled){page++;void load();}});
  host.querySelector("details")?.addEventListener("toggle",event=>{if(!event.currentTarget.open)clear();});
}
