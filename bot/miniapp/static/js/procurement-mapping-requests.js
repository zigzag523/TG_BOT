/** Seller and owner mapping request history; identity verification only. */
import {api,beginRead,esc,state} from "./core.js?v=266";
import {canManageOperator} from "./procurement-operator.js?v=292";
import {ruleFormMarkup,bindRuleForm,mountRuleHistory} from "./procurement-rule-setup.js?v=328";

const root="/api/procurement/mapping-requests";
const adminRoot="/api/admin/procurement/mapping-requests";
const id=/^[a-f0-9]{32}$/;
const revision=/^[a-f0-9]{64}$/;
const ref=/^[A-Za-z0-9_.:-]{1,128}$/;
const labels={pending:"Ожидает проверки",approved:"Совпадение проверено",declined:"Отклонено",withdrawn:"Отозвано",
  expired:"Истёк срок",mapping_unavailable:"Срок или условия привязки изменились"};
const productLabels={game:"Игра",amount:"Номинал",unit:"Единица",region:"Регион",platform:"Платформа",variant:"Вариант",terms:"Условия"};

export function validMappingRequest(row){
  return row?.can_submit===false&&id.test(row.request_id||"")&&revision.test(row.revision||"")&&Object.hasOwn(labels,row.status)
    && Number.isSafeInteger(row.shop)&&typeof row.item_id==="string"&&typeof row.sku_id==="string"&&typeof row.sku_name==="string"
    && typeof row.listing_spec_ref==="string"&&typeof row.can_withdraw==="boolean"&&typeof row.can_review==="boolean"&&typeof row.can_revoke==="boolean"
    && row.product?.kind==="gift_card"&&row.product?.fulfillment==="voucher_code"
    && Object.keys(productLabels).every(key=>typeof row.product[key]==="string"&&row.product[key].length<=128);
}

export function mappingDecision(row,kind,values={}){
  if(!validMappingRequest(row)||values.confirm!==true)return null;
  const body={request_id:row.request_id,revision:row.revision,confirm:true};
  if(kind==="revoke"&&row.can_revoke)return body;
  if(row.status!=="pending")return null;
  if(kind==="withdraw"&&row.can_withdraw)return body;
  if(kind==="decline"&&row.can_review)return body;
  if(kind==="approve"&&row.can_review&&["supplier_spec_ref","provider_authority_ref","distribution_authority_ref"].every(key=>ref.test(values[key]||""))
      && Number.isSafeInteger(values.ttl_days)&&values.ttl_days>=1&&values.ttl_days<=30)
    return {...body,supplier_spec_ref:values.supplier_spec_ref,provider_authority_ref:values.provider_authority_ref,
      distribution_authority_ref:values.distribution_authority_ref,ttl_days:values.ttl_days};
  return null;
}
export function mappingHistoryCard(row,admin,rows=[]){
  if(!validMappingRequest(row))return "<p>Неподтверждённый ответ.</p>";
  return `<article class="workflow-step" data-mapping-request="${esc(row.request_id)}"><strong>${esc(row.sku_name)} · ${esc(labels[row.status])}</strong>
    ${admin&&Number.isSafeInteger(row.seller_telegram_id)?'<p>Продавец: '+row.seller_telegram_id+'</p>':""}
    <small>Карточка: ${esc(row.item_id)} · SKU: ${esc(row.sku_id)}</small>
    <details><summary>Точная спецификация</summary>
    ${Object.entries(productLabels).map(([key,label])=>`<div class="metric-row"><span>${esc(label)}</span><strong>${esc(row.product[key])}</strong></div>`).join("")}
    <p class="muted">Спецификация продавца: ${esc(row.listing_spec_ref)}</p></details>
    ${row.status==="approved"?'<p class="muted">Привязка проверена. Можно сохранить выключенное правило; автозакупка ещё не активирована.</p>':""}
    ${admin&&row.can_review&&row.status==="pending"?`<label class="field-label">ID спецификации поставщика<input class="field" maxlength="128" data-map-review-field="supplier_spec_ref" autocomplete="off"></label>
      <label class="field-label">ID разрешения поставщика<input class="field" maxlength="128" data-map-review-field="provider_authority_ref" autocomplete="off"></label>
      <label class="field-label">ID права распространения<input class="field" maxlength="128" data-map-review-field="distribution_authority_ref" autocomplete="off"></label>
      <label class="field-label">Срок проверки, дней<input type="number" min="1" max="30" value="7" class="field" data-map-review-field="ttl_days"></label>
      <label class="rub-confirm"><input type="checkbox" data-map-review-confirm> Проверил точную спецификацию, условия выдачи и разрешения.</label>
      <button type="button" class="btn" data-map-decision="approve">Подтвердить совпадение</button>
      <button type="button" class="btn btn-quiet" data-map-decision="decline">Отклонить запрос</button>`:""}
    ${!admin&&row.can_withdraw&&row.status==="pending"?'<button type="button" class="btn btn-quiet" data-map-decision="withdraw">Отозвать запрос</button>':""}
    ${!admin?ruleFormMarkup(row,rows):""}
    ${row.can_revoke?'<button type="button" class="btn btn-quiet" data-map-decision="revoke">Отозвать привязку</button>':""}
    <div data-map-decision-result role="status"></div></article>`;
}

function bindDecision(card,row,admin,refresh,still){
  const result=card.querySelector("[data-map-decision-result]");
  for(const button of card.querySelectorAll("[data-map-decision]"))button.onclick=async()=>{
    if(!still()||button.disabled)return;
    const kind=button.dataset.mapDecision;
    const check=card.querySelector("[data-map-review-confirm]");
    const values=Object.fromEntries(Array.from(card.querySelectorAll("[data-map-review-field]"),field=>[field.dataset.mapReviewField,field.value.trim()]));
    const payload=mappingDecision(row,kind,{...values,ttl_days:Number(values.ttl_days),confirm:kind==="approve"?check?.checked===true:true});
    if(!payload){result.textContent="Подтвердите точные условия и заполните ссылки-идентификаторы документов.";return;}
    button.disabled=true;result.textContent="Проверяем привязку…";
    try{
      const response=await api((admin?adminRoot:root)+"/"+kind,{method:"POST",body:payload});
      if(!still()||!card.isConnected)return;
      if(!validMappingRequest(response)||response.request_id!==row.request_id)throw Error("invalid");
      await refresh();
    }catch(_){
      if(still()&&card.isConnected)result.textContent="Решение не подтверждено. Обновите список; покупок не было.";
    }finally{if(still()&&card.isConnected)button.disabled=false;}
  };
}

function mount(box,admin){
  if(!box)return;
  const allowed=()=>state.bootstrap?.user?.can_read_procurement_orders===true&&(!admin||canManageOperator(state.bootstrap));
  if(!allowed()){box.hidden=true;return;}
  box.hidden=false;
  box.innerHTML=`<summary>${admin?"Привязки на проверку · владелец сервиса":"Мои привязки"}</summary><p class="muted">Проверка соответствия карточки и SKU. Без оплаты.</p>
    <button class="btn btn-quiet" type="button" data-map-list-refresh>Обновить</button><div data-map-list aria-live="polite"></div>`;
  const list=box.querySelector("[data-map-list]");
  const button=box.querySelector("[data-map-list-refresh]");
  const refresh=async(cursor=null)=>{
    if(!box.open||!allowed())return;
    const current=beginRead(box);
    const still=()=>current()&&box.open&&allowed();
    button.disabled=true;list.textContent="Читаем запросы…";
    try{
      const data=await api((admin?adminRoot:root)+(cursor?"?cursor="+encodeURIComponent(cursor):""));
      if(!still())return;
      if(!Array.isArray(data?.requests)||data.requests.length>20||!data.requests.every(validMappingRequest)||
         typeof data.has_more!=="boolean"||(data.has_more?!id.test(data.next_cursor||""):data.next_cursor!==null))throw Error("invalid");
      list.innerHTML=data.requests.map(row=>mappingHistoryCard(row,admin,data.requests)).join("")||"<p>Нет запросов на привязку.</p>";
      if(data.has_more){
        list.insertAdjacentHTML("beforeend",'<button class="btn btn-quiet" data-map-next>Более ранние</button>');
        list.querySelector("[data-map-next]").onclick=()=>refresh(data.next_cursor);
      }
      if(cursor){
        list.insertAdjacentHTML("beforeend",'<button class="btn btn-quiet" data-map-first>Последние</button>');
        list.querySelector("[data-map-first]").onclick=()=>refresh();
      }
      Array.from(list.querySelectorAll("[data-mapping-request]")).forEach((card,i)=>{bindDecision(card,data.requests[i],admin,refresh,still);if(!admin)bindRuleForm(card,data.requests[i],still,data.requests);});
    }catch(_){if(still())list.textContent="Не удалось прочитать запросы. Повторите позже.";}
    finally{if(current())button.disabled=false;}
  };
  box.ontoggle=()=>{if(box.open)refresh();else{beginRead(box);list.textContent="";button.disabled=false;}};
  button.onclick=()=>refresh();
}

export function mountMappingHistory(){
  mount(document.getElementById("procurement-seller-mappings"),false);
  mount(document.getElementById("procurement-owner-mappings"),true);
  mountRuleHistory();
}
