/** Local manual SKU review backlog; observations never prove a result. */
const LABELS = Object.freeze({cost:"Проверить себестоимость",stock:"Проверить остаток",
  card:"Проверить актуальность карточки",parameters:"Проверить необходимые параметры"});

export function skuJournalMarkup() {
  return `<section class="panel"><div class="section-title">План ручной проверки товаров</div>
    <p class="muted">Ваши локальные задачи по точным ID карточек из кэша магазина. Снимки цены и статуса неполны, могут устареть и не доказывают текущую принадлежность или результат изменения. Никаких автоматических действий, расчёта эффекта или спроса.</p>
    <button type="button" id="sku-journal-read" class="btn btn-quiet">Открыть / обновить план</button>
    <div id="sku-journal-panel" aria-live="polite"></div></section>`;
}

function valid(data,cid) {
  return data?.connection_id===cid&&data.coverage==="local_observations_unknown"
    &&typeof data.snapshot_stamp==="string"&&/^[0-9a-f]{64}$/.test(data.snapshot_stamp)
    &&typeof data.today_utc==="string"&&Array.isArray(data.slots)&&data.slots.length===20
    &&data.slots.every((row,i)=>row?.slot===i+1&&Number.isSafeInteger(row.revision)&&row.revision>=0
      &&(row.entry===null||(typeof row.entry.item_id==="string"&&Object.prototype.hasOwnProperty.call(LABELS,row.entry.kind)
        &&["planned","reviewed"].includes(row.entry.state))));
}

export function renderSkuJournal(data,esc,number) {
  const rows=data.slots.filter(row=>row.entry);
  const observation=(label,value)=>value
    ? `<p class="muted">${label}: ${esc(value.at)} UTC · цена (локальное наблюдение): ${value.price==null?"неизвестно":esc(number(value.price))}; статус: ${esc(value.status||"неизвестно")}.</p>`
    : `<p class="muted">${label}: неизвестно. Нет подходящего сохранённого снимка.</p>`;
  return `<p class="muted">Записи ${rows.length}/20. Даты проверки календарные UTC, напоминаний нет. Отметка проверки не означает изменение карточки или выполненную продажу.</p>
    ${rows.map(row=>`<article class="crm-card"><strong>${esc(LABELS[row.entry.kind])}</strong>
      <p class="muted">Карточка ${esc(row.entry.item_id)} · ${row.entry.state==="reviewed"?"Ручная проверка отмечена":"Запланировано"} · дата сверки: ${esc(row.entry.due_on||"не задана")}</p>
      ${observation("Исходное локальное наблюдение",row.entry.baseline)}
      ${observation("Более позднее локальное наблюдение",row.entry.followup)}
      <p class="muted">Разница наблюдений не доказывает эффект вашей проверки. Проверяйте факты в официальном интерфейсе отдельно.</p>
      <button type="button" class="btn btn-quiet" data-sku-review="${row.slot}">Отметить сверку / обновить наблюдение</button>
      <button type="button" class="btn btn-quiet" data-sku-clear="${row.slot}">Убрать локальную задачу</button></article>`).join("")}
    ${rows.length===20?'<p class="muted">Лимит задач. Уберите существующую запись.</p>':""}
    <div class="section-spaced"><div class="section-title">Новая ручная задача</div>
      <label>Точный ID карточки из своего локального кэша<input id="sku-journal-item" class="field" maxlength="128"></label>
      <label>Тип проверки<select id="sku-journal-kind" class="field select-field">${Object.entries(LABELS).map(([key,label])=>`<option value="${key}">${esc(label)}</option>`).join("")}</select></label>
      <label>Дата ручной сверки (необязательно)<input type="date" min="${esc(data.today_utc)}" id="sku-journal-date" class="field"></label>
      <button type="button" id="sku-journal-save" class="btn">Добавить локальную задачу</button>
      <div id="sku-journal-status" class="muted" role="status"></div></div>`;
}

export function bindSkuJournal(root,{api,beginRead,getConnectionId,esc,number}) {
  const open=root.querySelector("#sku-journal-read"), panel=root.querySelector("#sku-journal-panel");
  if (!open||!panel)return;
  let writing=false;
  function mount(data,cid,previous) {
    if(!previous())return;
    const stamp=beginRead(panel);
    const current=()=>stamp()&&getConnectionId()===cid;
    panel.innerHTML=renderSkuJournal(data,esc,number);
    const get=name=>panel.querySelector("#sku-journal-"+name);
    const item=get("item"),kind=get("kind"),day=get("date"),save=get("save"),status=get("status");
    const controls=[item,kind,day,save,...panel.querySelectorAll("[data-sku-review],[data-sku-clear]")];
    async function change(row,operation,entry) {
      if(!current()||writing||!row)return;
      writing=true;open.disabled=true;controls.forEach(node=>{node.disabled=true;});
      status.textContent="Сохраняем локальную задачу…";
      try {
        const result=await api(`/api/seller/sku-review-journal?connection_id=${cid}`,{
          method:"POST",body:{slot:row.slot,revision:row.revision,operation,entry,snapshot_stamp:data.snapshot_stamp}});
        if(!current())return;
        if(!valid(result,cid))throw new Error("invalid result");
        writing=false;mount(result,cid,current);
      } catch {
        if(current())status.textContent="Не удалось изменить задачу. Проверьте точный ID в локальном кэше и актуальность магазина; обновите план перед повтором.";
      } finally {
        writing=false;open.disabled=false;controls.forEach(node=>{node.disabled=false;});
      }
    }
    save.addEventListener("click",()=>{
      const row=data.slots.find(slot=>slot.entry===null);
      if(!row){status.textContent="Лимит задач. Уберите существующую запись.";return;}
      void change(row,"create",{item_id:item.value,kind:kind.value,due_on:day.value||null});
    });
    panel.querySelectorAll("[data-sku-review]").forEach(button=>button.addEventListener("click",()=>{
      const row=data.slots.find(x=>x.slot===Number(button.dataset.skuReview));
      if(row?.entry)void change(row,"review",null);
    }));
    panel.querySelectorAll("[data-sku-clear]").forEach(button=>button.addEventListener("click",()=>{
      const row=data.slots.find(x=>x.slot===Number(button.dataset.skuClear));
      if(row?.entry)void change(row,"clear",null);
    }));
  }
  open.addEventListener("click",async()=>{
    if(writing)return;
    const cid=getConnectionId();
    const read=beginRead(panel);
    const current=()=>read()&&getConnectionId()===cid;
    if(!Number.isSafeInteger(cid)||cid<=0){panel.textContent="Выберите магазин.";return;}
    panel.textContent="Читаем локальный план…";
    try {
      const data=await api(`/api/seller/sku-review-journal?connection_id=${cid}`);
      if(!current())return;
      if(!valid(data,cid))throw new Error("invalid result");
      mount(data,cid,current);
    } catch {
      if(current())panel.textContent="План недоступен для текущего магазина.";
    }
  });
}
