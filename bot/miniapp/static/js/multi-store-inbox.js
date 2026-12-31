/** Explicit, read-only first-page observations for selected owned stores. */
import { api, beginRead, esc, number, showError, state, timestamp } from "./core.js?v=144";

const states={unavailable:"Нет проверенного активного сеанса",timeout:"Истекло время чтения",
  rate_limited:"Ограничение запросов Playerok",denied:"Playerok не предоставил доступ",error:"Страница не распознана"};
const dealLabels={PAID:"Оплачено",SENT:"Отправлено",CONFIRMED:"Подтверждено",ROLLED_BACK:"Возвращено",CANCELLED:"Отменено",FAILED:"Не выполнено"};
const chatsId=/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
function sortTime(row){const t=Date.parse(row.last_message_at);return Number.isFinite(t)?t:-Infinity;}
function storeOptions(data) {
  return (data?.connections||[]).filter(row=>row?.status==="active"&&Number.isSafeInteger(row.id)&&row.id>0);
}

export function multiStoreInboxCard(data) {
  const shops=storeOptions(data);
  if(data?.multi_store_inbox_available!==true||shops.length<2) return "";
  return `<details class="panel section-spaced"><summary class="section-title">Чаты нескольких магазинов</summary>
    <p class="muted">Выберите 2–3 проверенных магазина. Покажем первые страницы ответа Playerok: до 20 чатов на магазин. Не открываем чат, не помечаем прочитанным, не отправляем сообщения.</p>
    <div id="multi-inbox-selection">${shops.map(row=>`<label class="field-row"><input type="checkbox" data-multi-inbox-store="${row.id}"> ${esc(row.label||"Аккаунт")}</label>`).join("")}</div>
    <div class="action-row"><button type="button" class="btn btn-quiet" id="multi-inbox-read" disabled>Показать выбранные</button></div>
    <label class="field-row"><input id="multi-inbox-unread" type="checkbox"> Только известные непрочитанные</label>
    <div id="multi-inbox-result" aria-live="polite"></div></details>`;
}

export function multiInboxMarkup(data,labels,onlyUnread=false) {
  if(data?.read_only!==true||data.coverage!=="selected_first_pages_only"||!Array.isArray(data.stores)) return "";
  const rows=[];
  const summaries=data.stores.map(shop=>{
    const label=esc(labels.get(shop.connection_id)||"Аккаунт");
    if(shop.status!=="observed") return `<p class="muted"><strong>${label}</strong>: ${esc(states[shop.status]||"Недоступно")}; число чатов неизвестно.</p>`;
    const page=(Array.isArray(shop.items)?shop.items:[]).filter(row=>typeof row.id==="string"&&chatsId.test(row.id));
    for(const row of page) rows.push({...row,connection_id:shop.connection_id,label});
    const known=page.filter(r=>Number.isSafeInteger(r.unread)&&r.unread>0).length;
    const unknown=page.filter(r=>r.unread==null).length;
    return `<p class="muted"><strong>${label}</strong>: показано ${number(page.length)}; известные непрочитанные чаты — ${number(known)}; счётчик неизвестен — ${number(unknown)}. Исключено из ответа: ${number(shop.excluded_count)}. ${shop.observed_at?"Получено: "+esc(timestamp(shop.observed_at))+".":""} ${shop.has_next===true?"Есть следующая страница.":shop.has_next===false?"SDK не указал следующую страницу.":"Наличие следующей страницы неизвестно."}</p>`;
  }).join("");
  const selected=rows.filter(row=>!onlyUnread||(Number.isSafeInteger(row.unread)&&row.unread>0))
    .sort((a,b)=>sortTime(b)-sortTime(a)||a.connection_id-b.connection_id||a.id.localeCompare(b.id));
  return `${summaries}<p class="muted">Только полученные первые страницы; полнота, актуальное общее число непрочитанных и сроки ответа неизвестны. Последнее сообщение — не время ответа продавца. Для действий откройте нужный аккаунт отдельно.</p>
    ${onlyUnread?"<p class='muted'>Неизвестные счётчики исключены из этого фильтра, не приравнены к нулю.</p>":""}
    ${selected.length?selected.map(row=>`<div class="crm-card"><strong>${row.label}</strong><div class="muted">Чат: ${esc(row.id)}</div>
      <div>${row.unread==null?"Непрочитанные: неизвестно":"Непрочитанные: "+number(row.unread)} · последнее сообщение: ${row.last_message_at?esc(timestamp(row.last_message_at)):"неизвестно"}</div>
      <div class="muted">Наблюдаемые статусы сделок продавца: ${(Array.isArray(row.observed_deal_statuses)?row.observed_deal_statuses:[]).filter(v=>dealLabels[v]).map(v=>esc(dealLabels[v])).join(", ")||"нет известных"}</div></div>`).join(""):'<p class="muted">Нет строк для отображения по выбранным страницам и фильтру.</p>'}`;
}

export function bindMultiStoreInbox(data) {
  const button=document.getElementById("multi-inbox-read");
  if(!button) return;
  const choices=document.getElementById("multi-inbox-selection"),output=document.getElementById("multi-inbox-result");
  const unread=document.getElementById("multi-inbox-unread");
  const labels=new Map(storeOptions(data).map(row=>[row.id,row.label]));
  const selected=()=>Array.from(choices.querySelectorAll("input[data-multi-inbox-store]:checked"),el=>Number(el.dataset.multiInboxStore));
  let busy=false,generation=0,last=null;
  const update=()=>{const ids=selected();button.disabled=busy||ids.length<2||ids.length>3;};
  const currentDashboard=()=>state.bootstrap?.dashboard===data;
  choices.addEventListener("change",()=>{generation++;last=null;output.textContent="";update();});
  unread.addEventListener("change",()=>{if(last && currentDashboard())output.innerHTML=multiInboxMarkup(last,labels,unread.checked);});
  button.addEventListener("click",async()=>{
    const ids=selected();
    if(busy||ids.length<2||ids.length>3||new Set(ids).size!==ids.length||ids.some(id=>!labels.has(id)))return;
    busy=true;last=null;const epoch=++generation;const current=beginRead(output);update();output.textContent="Читаем выбранные страницы…";
    try{
      const query=ids.map(id=>"connection_id="+encodeURIComponent(id)).join("&");
      const result=await api("/api/chats/store-preview?"+query);
      if(!current()||!currentDashboard()||epoch!==generation||!Array.isArray(result.selected_connection_ids)
          || result.selected_connection_ids.join(",")!==ids.join(",")||!Array.isArray(result.stores)
          ||result.stores.map(s=>s.connection_id).join(",")!==ids.join(","))return;
      last=result;output.innerHTML=multiInboxMarkup(result,labels,unread.checked);
    }catch(error){if(current()&&currentDashboard()&&epoch===generation)showError(output,error.message);}
    finally{busy=false;if(current()&&currentDashboard())update();}
  });
}
