/** Seller-declared calendar; explicit local reads/edits, never fetch source or infer demand. */
export function eventCalendarMarkup() {
  return `<section class="panel"><div class="section-title">Календарь событий продавца</div>
    <p class="muted">Ваши ручные записи по собственному ассортименту. Источник не проверяется сервисом; ссылки не открываются. Даты календарные UTC, не точное время релиза. Никакого прогноза спроса, уведомлений или автоматических действий.</p>
    <button type="button" id="event-calendar-read" class="btn btn-quiet">Открыть / обновить календарь</button>
    <div id="event-calendar-panel" aria-live="polite"></div></section>`;
}

function valid(data, cid) {
  return data?.connection_id === cid && data.coverage === "manual_only" && data.forecast === null
    && typeof data.snapshot_stamp === "string" && /^[0-9a-f]{64}$/.test(data.snapshot_stamp)
    && typeof data.today_utc === "string" && Array.isArray(data.slots) && data.slots.length === 30
    && data.slots.every((row, index) => row?.slot === index+1 && Number.isSafeInteger(row.revision)
      && row.revision >= 0 && (row.event === null || (row.event.source_status === "seller_declared_unverified"
        && ["title", "category", "event_date", "source_url", "relevance"].every(k => typeof row.event[k] === "string"))));
}

export function renderEventCalendar(data, esc) {
  const events = data.slots.filter(slot => slot.event).sort((a,b) =>
    a.event.event_date.localeCompare(b.event.event_date));
  return `<p class="muted">На ${esc(data.today_utc)} UTC. Записей ${events.length} / 30. Это не подтверждённый календарь внешней площадки.</p>
    ${events.map(row => `<article class="crm-card"><strong>${esc(row.event.title)}</strong>
      <p class="muted">${esc(row.event.event_date)} · Категория продавца: ${esc(row.event.category)} · ${row.event.relevance === "past" ? "Дата прошла" : row.event.relevance === "today" ? "Сегодня" : row.event.relevance === "upcoming" ? "Предстоит" : "Дата неизвестна"}</p>
      <p class="muted">Указанный вами источник (не проверен): ${esc(row.event.source_url)} · Изменено локально: ${esc(row.event.updated_at || "неизвестно")}</p>
      ${["today","upcoming"].includes(row.event.relevance) ? '<p class="muted">Перед событием вручную проверьте актуальность источника, соответствие своего ассортимента, остаток, себестоимость и возможность исполнения заказов. Не доказательство изменения спроса.</p>' : ""}
      <button type="button" class="btn btn-quiet" data-calendar-edit="${row.slot}">Изменить</button>
      <button type="button" class="btn btn-quiet" data-calendar-clear="${row.slot}">Убрать из календаря</button></article>`).join("")}
    ${events.length === 30 ? '<p class="muted">Лимит записей. Измените или уберите существующую.</p>' : ""}
    <div class="section-spaced"><p id="event-calendar-form-title" class="section-title">Новое событие</p>
      <label>Название<input id="event-calendar-title" maxlength="80" class="field"></label>
      <label>Моя категория / игра<input id="event-calendar-category" maxlength="80" class="field"></label>
      <label>Дата UTC<input id="event-calendar-date" type="date" min="${esc(data.today_utc)}" class="field"></label>
      <label>Публичный HTTPS-источник (без параметров и личных данных)<input id="event-calendar-source" maxlength="200" inputmode="url" class="field"></label>
      <button type="button" id="event-calendar-save" class="btn">Сохранить локальную запись</button>
      <button type="button" id="event-calendar-new" class="btn btn-quiet">Новая запись / сброс</button>
      <div id="event-calendar-status" class="muted" role="status"></div></div>`;
}

export function bindEventCalendar(root, {api, beginRead, getConnectionId, esc}) {
  const open = root.querySelector("#event-calendar-read"), panel = root.querySelector("#event-calendar-panel");
  if (!open || !panel) return;
  let writing = false;
  function mount(data, cid, previous) {
    if (!previous()) return;
    const stamp=beginRead(panel), current=()=>stamp()&&getConnectionId()===cid;
    panel.innerHTML = renderEventCalendar(data, esc);
    const get = name => panel.querySelector("#event-calendar-"+name);
    const title=get("title"), category=get("category"), day=get("date"), source=get("source");
    const status=get("status"), save=get("save"), reset=get("new"), formTitle=get("form-title");
    let selected = null;
    const controls = [save, reset, title, category, day, source,
      ...panel.querySelectorAll("[data-calendar-edit],[data-calendar-clear]")];
    function newEntry() {
      if (!current() || writing) return;
      selected=null;
      title.value=category.value=day.value=source.value="";
      formTitle.textContent="Новое событие";
      status.textContent="";
    }
    reset.addEventListener("click",newEntry);
    panel.querySelectorAll("[data-calendar-edit]").forEach(button=>button.addEventListener("click",()=>{
      if (!current() || writing) return;
      const row=data.slots.find(x=>x.slot===Number(button.dataset.calendarEdit));
      if (!row?.event) return;
      selected=row;
      title.value=row.event.title;category.value=row.event.category;day.value=row.event.event_date;source.value=row.event.source_url;
      formTitle.textContent="Изменить событие";
      status.textContent="";
      title.scrollIntoView?.({block:"nearest"});
    }));
    async function change(row, event) {
      if (!current() || writing || !row) return;
      writing=true; controls.forEach(node=>{node.disabled=true;}); open.disabled=true;
      status.textContent="Сохраняем локальную запись…";
      try {
        const result=await api(`/api/seller/calendar?connection_id=${cid}`,{method:"POST",body:{slot:row.slot,revision:row.revision,event,snapshot_stamp:data.snapshot_stamp}});
        if (!current()) return;
        if (!valid(result,cid)) throw new Error("invalid response");
        writing=false;
        mount(result,cid,current);
      } catch {
        if (current()) status.textContent="Не удалось сохранить. Проверьте поля, дату и источник; обновите календарь перед повтором.";
      } finally {
        writing=false; controls.forEach(node=>{node.disabled=false;}); open.disabled=false;
      }
    }
    save.addEventListener("click",()=>{
      const slot=selected || data.slots.find(row=>row.event===null);
      if (!slot) {status.textContent="Лимит записей, выберите существующую.";return;}
      void change(slot,{title:title.value,category:category.value,event_date:day.value,source_url:source.value});
    });
    panel.querySelectorAll("[data-calendar-clear]").forEach(button=>button.addEventListener("click",()=>{
      const row=data.slots.find(x=>x.slot===Number(button.dataset.calendarClear));
      if (row?.event) void change(row,null);
    }));
  }
  open.addEventListener("click",async()=>{
    if (writing) return;
    const cid=getConnectionId();
    const read=beginRead(panel);
    const current=()=>read()&&getConnectionId()===cid;
    if (!Number.isSafeInteger(cid)||cid<=0) {panel.textContent="Выберите магазин.";return;}
    panel.textContent="Читаем локальный календарь…";
    try {
      const data=await api(`/api/seller/calendar?connection_id=${cid}`);
      if (!current()) return;
      if (!valid(data,cid)) throw new Error("invalid response");
      mount(data,cid,current);
    } catch {
      if (current()) panel.textContent="Календарь недоступен для текущего магазина.";
    }
  });
}
