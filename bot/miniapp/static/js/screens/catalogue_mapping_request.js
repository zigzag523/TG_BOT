/** Seller's exact product request. No purchase, pricing promise or activation. */
import {api,beginRead,esc,state} from "../core.js?v=266";
import {exactQuoteSelection,quoteRequest} from "./catalogue_exact_quote.js?v=314";

const uuid=/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const text=value=>typeof value==="string"&&value===value.trim()&&value.length>0&&value.length<=128&&!/[\u0000-\u001f\u007f]/.test(value);
const ref=/^[A-Za-z0-9_.:-]{1,128}$/;
const keys=new Map();
const allowed=()=>state.bootstrap?.user?.can_request_procurement_mapping===true;

export function mappingRequestMarkup(row){
  if(!allowed()||!exactQuoteSelection(row,state.bootstrap?.dashboard).body)return "";
  return `<details class="comparison-diagnostics procurement-mapping-form" data-voucher-mapping="${esc(row.id)}"><summary>Привязать к моей карточке для автозакупки</summary>
    <p class="muted">Выберите существующую карточку и подтвердите её точный номинал, регион и условия. Владелец проверит совпадение; автозакупка пока выключена.</p>
    <div class="toolbar"><input class="field" type="search" maxlength="128" data-map-search aria-label="Название или ID карточки" placeholder="Найти мою карточку"><button class="btn btn-quiet" type="button" data-map-find>Найти</button></div>
    <div data-map-items></div><div data-map-form></div><div role="status" data-map-result aria-live="polite"></div></details>`;
}

export function mappingRequestBody(row,item,values,dashboard,now=Date.now()){
  const selected=exactQuoteSelection(row,dashboard,now);
  if(!selected.body||!uuid.test(item?.id||"")||values.confirm!==true)return null;
  const normalized={game:values.game,kind:"gift_card",amount:values.amount,unit:values.unit,region:row.region,
    platform:values.platform,fulfillment:"voucher_code",variant:values.variant,terms:values.terms};
  if(!Object.values(normalized).every(text)||!ref.test(values.listing_spec_ref||"")||
     !/^(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{0,5}[1-9])?$/.test(normalized.amount)||!(Number(normalized.amount)>0))return null;
  return {shop:Number(selected.body.shop),item_id:item.id,sku_id:row.id,observed_at:row.loadedAt,product:normalized,
    listing_spec_ref:values.listing_spec_ref,confirm:true};
}

function formMarkup(row,item){
  return `<div class="workflow-step"><strong>${esc(item.name)}</strong><small> · ${esc(item.id)}</small>
    <p>${esc(row.name)} · YuPay · ${esc(row.region)} · ${esc(row.id)}</p>
    <label class="field-label">Игра / бренд<input class="field" maxlength="128" data-map-field="game" value="${esc(row.brand)}"></label>
    <div class="toolbar procurement-form-pair"><label class="field-label">Номинал<input class="field" inputmode="decimal" maxlength="19" data-map-field="amount" placeholder="50"></label><label class="field-label">Единица<input class="field" maxlength="128" data-map-field="unit" placeholder="Robux / USD"></label></div>
    <label class="field-label">Платформа<input class="field" maxlength="128" data-map-field="platform" placeholder="Платформа активации"></label>
    <label class="field-label">Вариант товара<input class="field" maxlength="128" data-map-field="variant" placeholder="Точный вариант по спецификации"></label>
    <label class="field-label">Условия активации<input class="field" maxlength="128" data-map-field="terms" placeholder="Ограничения и условия по спецификации"></label>
    <label class="field-label">ID спецификации или карточки (без ключей)<input class="field" maxlength="128" data-map-field="listing_spec_ref" value="${esc(item.id)}"></label>
    <label class="rub-confirm"><input type="checkbox" data-map-confirm> Подтверждаю, что эти характеристики точные и соответствуют моей карточке и выбранному SKU.</label>
    <button class="btn" type="button" data-map-send>Отправить на проверку</button></div>`;
}

export function mountMappingRequest(host,lookup,requestKeys=keys){
  const result=host.querySelector("[data-map-result]");
  const items=host.querySelector("[data-map-items]");
  const form=host.querySelector("[data-map-form]");
  const query=host.querySelector("[data-map-search]");
  const find=host.querySelector("[data-map-find]");
  if(!result||!items||!form||!query||!find)return;
  const rowId=host.dataset.voucherMapping;
  const currentSelection=()=>exactQuoteSelection(lookup(rowId),state.bootstrap?.dashboard);
  const reset=()=>{beginRead(host);items.innerHTML="";form.innerHTML="";result.textContent="";find.disabled=false;};
  host.ontoggle=()=>{if(!host.open)reset();};
  query.oninput=reset;
  find.onclick=async()=>{
    reset();
    const q=query.value.trim();
    const selected=currentSelection();
    if(!allowed()||!selected.body||q.length<2){result.textContent="Выберите актуальный SKU и введите хотя бы два символа.";return;}
    const current=beginRead(host);
    const still=()=>current()&&host.open&&allowed()&&currentSelection().fingerprint===selected.fingerprint;
    find.disabled=true;result.textContent="Ищем собственные карточки…";
    try{
      const data=await api("/api/items/cached-search?"+new URLSearchParams({q,connection_id:selected.body.shop}));
      if(!still())return;
      if(String(data.connection_id)!==selected.body.shop||!Array.isArray(data.items)||data.items.length>50)throw Error("invalid");
      const rows=data.items.filter(item=>uuid.test(item.id||"")&&typeof item.name==="string");
      items.innerHTML=rows.map((item,i)=>`<button class="btn btn-quiet" type="button" data-mapping-item="${i}">${esc(item.name)}</button>`).join("");
      result.textContent=rows.length?"":"Нет сохранённых карточек. Обновите товары.";
      for(const pick of items.querySelectorAll("[data-mapping-item]"))pick.onclick=()=>{
        if(!still())return;
        const item=rows[Number(pick.dataset.mappingItem)];
        if(!item)return;
        form.innerHTML=formMarkup(lookup(rowId),item);
        const send=form.querySelector("[data-map-send]");
        const fields=form.querySelectorAll("[data-map-field]");
        const check=form.querySelector("[data-map-confirm]");
        const value=()=>Object.fromEntries(Array.from(fields,field=>[field.dataset.mapField,field.value.trim()]));
        send.onclick=async()=>{
          if(!still()||send.disabled)return;
          const body=mappingRequestBody(lookup(rowId),item,{...value(),confirm:check.checked},state.bootstrap?.dashboard);
          if(!body){result.textContent="Заполните точные характеристики и подтвердите совпадение.";return;}
          const request=quoteRequest({body,fingerprint:JSON.stringify(body)},requestKeys);
          if(!request.body){result.textContent=request.reason;return;}
          const payload=request.body;
          send.disabled=true;result.textContent="Сохраняем запрос без покупки…";
          try{
            const response=await api("/api/procurement/mapping-requests",{method:"POST",body:payload});
            if(!still()||!form.contains(send))return;
            if(response?.can_submit!==false||response.item_id!==item.id||response.sku_id!==rowId||!/^[a-f0-9]{32}$/.test(response.request_id||""))throw Error("invalid");
            result.textContent="Запрос сохранён. Статус в «Закупки» → «Заказы» → «Мои привязки». Автозакупка выключена.";
            form.innerHTML="";
          }catch(_){
            if(still()&&form.contains(send))result.textContent="Не удалось подтвердить сохранение. Проверьте список привязок или повторите этот же запрос.";
          }finally{
            if(still()&&form.contains(send))send.disabled=false;
          }
        };
      };
    }catch(_){if(still())result.textContent="Карточки недоступны. Проверьте подключение.";}
    finally{if(current())find.disabled=false;}
  };
}
