/** Account catalogue reference only; no purchase or cross-source match. */
import { api, beginRead, esc, state } from "../core.js?v=266";
const id=value=>typeof value==="string"&&/^[A-Za-z0-9._-]{1,120}$/.test(value)&&!value.includes("..");
const cursor=value=>typeof value==="string"&&value.length>0&&value.length<=512&&!/[\x00-\x1f\x7f]/.test(value);
const shop=()=>{
  const dash=state.bootstrap?.dashboard, active=(dash?.connections||[]).filter(row=>row.active===true);
  return dash?.can_manage_connections===true&&dash.active_connection_status==="active"&&active.length===1&&
    active[0].status==="active"&&Number.isSafeInteger(active[0].id)&&active[0].id>0?String(active[0].id):null;
};
const capable=()=>state.bootstrap?.user?.can_read_foxreload_products===true;
const valid=(data,request)=>data?.shop===request.shop&&data.provider==="foxreload_rest"&&data.can_submit===false&&
  data.coverage_complete===false&&data.category_cursor===(request.category_cursor||null)&&Array.isArray(data.categories)&&data.categories.length<=20;
const detailFor=(data,request)=>request.category_id&&data.detail?.category_id===request.category_id&&
  data.detail.product_cursor===(request.product_cursor||null)&&data.detail.can_submit===false&&data.detail.coverage_complete===false&&
  data.categories.some(row=>row.category_id===request.category_id)&&Array.isArray(data.detail.products)&&data.detail.products.length<=20?data.detail:null;
const price=row=>row.currency==="RUB"&&typeof row.supplier_price_rub==="string"&&/^[0-9]{1,13}(?:\.[0-9]{1,6})?$/.test(row.supplier_price_rub)&&/[1-9]/.test(row.supplier_price_rub)?`Справочно: ${esc(row.supplier_price_rub)} RUB`:"Цена неизвестна";
const stock=row=>Number.isSafeInteger(row.stock)&&row.stock>=0?`Остаток: ${row.stock}`:"Наличие неизвестно";
export function foxreloadProductMarkup(data,request){
  if(!valid(data,request))return '<p class="muted">Ответ не относится к выбранному магазину или странице.</p>';
  const detail=detailFor(data,request);
  const categories=data.categories.filter(row=>id(row.category_id)).map(row=>`<button class="btn btn-quiet" data-fox-category="${row.category_id}">${esc(row.title)}</button>`).join("");
  const products=detail?detail.products.filter(row=>id(row.product_id)&&row.can_submit===false&&row.price_basis==="account_reference").map(row=>`<article class="provider-offer-card"><strong>${esc(row.title)}</strong><div>${price(row)}</div><small>${stock(row)} · ${esc(row.observed_at||"Дата неизвестна")}</small></article>`).join(""):"";
  return `<p class="muted">Каталог FoxReload показан частями. Цены аккаунта справочные; номинал, регион и способ выдачи не подтверждены.${data.omitted>0?" Часть категорий не отображена.":""}</p><div class="toolbar">${categories||"Нет категорий на странице."}</div>${detail?`<section>${products||"Нет товаров на странице."}${detail.omitted>0?"<p>Часть товаров не отображена.</p>":""}</section>`:request.category_id?'<p class="muted">Категория недоступна.</p>':""}`;
}
export function mountFoxreloadProducts(host,connected,openConnections){
  if(!host)return;
  beginRead(host);
  if(!capable()||!shop()){host.textContent="";return;}
  if(!connected){host.innerHTML='<details><summary>Каталог FoxReload</summary><p>Подключите FoxReload для просмотра товаров.</p><button class="btn btn-quiet" data-fox-connect>Подключения</button></details>';host.querySelector("[data-fox-connect]")?.addEventListener("click",openConnections);return;}
  host.innerHTML='<details><summary class="section-title">Каталог FoxReload</summary><p class="muted">Только просмотр. Без закупок.</p><button class="btn btn-quiet" data-fox-first>Показать категории</button><div data-fox-result aria-live="polite"></div><div class="provider-pagination"><button class="btn btn-quiet" data-fox-next disabled>Следующие категории</button><button class="btn btn-quiet" data-fox-more disabled>Следующие товары</button></div></details>';
  const get=name=>host.querySelector(`[data-fox-${name}]`),first=get("first"),result=get("result"),next=get("next"),more=get("more");
  if(!first||!result||!next||!more)return;
  let request=null, data=null;
  const clear=()=>{beginRead(host);request=data=null;first.disabled=false;next.disabled=more.disabled=true;result.textContent="";};
  async function load(params={}){
    request={shop:shop(),...params};data=null;
    const selected=request;
    const current=beginRead(host);
    const same=()=>current()&&request===selected&&capable()&&shop()===selected.shop;
    if(!selected.shop||!capable()){clear();return;}
    first.disabled=next.disabled=more.disabled=true;result.textContent="Читаем каталог FoxReload…";
    try{
      const response=await api("/api/plugins/catalogue/foxreload/products?"+new URLSearchParams(selected));
      if(!same())return;
      result.innerHTML=foxreloadProductMarkup(response,selected);
      if(!valid(response,selected))return;
      data=response;
      next.disabled=!(response.has_more===true&&cursor(response.next_cursor));
      const detail=detailFor(response,selected);
      more.disabled=!(detail?.has_more===true&&cursor(detail.next_cursor));
      for(const control of result.querySelectorAll("[data-fox-category]"))control.addEventListener("click",()=>{
        if(same()&&id(control.dataset.foxCategory))void load({...(selected.category_cursor?{category_cursor:selected.category_cursor}:{}),category_id:control.dataset.foxCategory});
      });
    }catch{if(same())result.textContent="Каталог FoxReload недоступен: проверьте подключение, разрешения API и повторите. Неполный ответ не означает отсутствие товаров.";}
    finally{if(same())first.disabled=false;}
  }
  first.addEventListener("click",()=>void load());
  next.addEventListener("click",()=>{if(!next.disabled&&data&&request?.shop===shop())void load({category_cursor:data.next_cursor});});
  more.addEventListener("click",()=>{if(!more.disabled&&data&&request?.shop===shop())void load({...(request.category_cursor?{category_cursor:request.category_cursor}:{}),category_id:request.category_id,product_cursor:data.detail.next_cursor});});
  host.querySelector("details")?.addEventListener("toggle",event=>{if(!event.currentTarget.open)clear();});
}
