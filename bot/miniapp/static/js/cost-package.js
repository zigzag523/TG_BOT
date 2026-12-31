/** Scoped local portability: copy JSON or preview pasted package; no apply. */
import { api, beginRead, esc, showError, state } from "./core.js?v=191";

export function costPackageCard(data) {
  const store=data?.connections?.find(row=>row.active);
  if (data?.support_snapshot_available!==true || !(data.features||[]).includes("profit") || store?.status!=="active") return "";
  return `<section class="panel"><details><summary class="section-title">Перенос себестоимости</summary>
    <p class="muted">Только сохранённые значения в рублях и точные ID товаров. Без ключей, сделок, клиентов, названий и склада. До 200 локальных записей; валютные пересчёты, неподтверждённая принадлежность версии и несовпадающая точность пропускаются. Пакет никуда не отправляется автоматически.</p>
    <button type="button" class="btn btn-quiet" id="cost-package-export">Подготовить JSON</button>
    <div id="cost-package-result" aria-live="polite"></div>
    <label>Вставьте JSON-пакет для проверки<textarea id="cost-package-input" class="field" rows="5" maxlength="32768" autocomplete="off" spellcheck="false"></textarea></label>
    <button type="button" id="cost-package-preview" class="btn btn-quiet">Сверить с локальным кэшем</button>
    <div id="cost-package-preview-result" aria-live="polite"></div>
    <p class="muted">Предпросмотр не изменяет себестоимость и не проверяет принадлежность по сети. Отсутствие ID в кэше не означает удаление товара.</p></details></section>`;
}

export function previewMarkup(items) {
  const labels={not_in_cache:"нет сопоставимого локального наблюдения после подключения",unknown_cost:"локальная сумма неизвестна/нет подтверждённой версии",
    no_local_default:"нет сохранённого значения",same:"совпадает",different:"отличается"};
  return `<p class="muted">Сверены локальные записи, не актуальное подтверждение принадлежности. Изменений нет.</p>
    ${items.length?items.map(row=>`<div class="crm-card"><strong>${esc(row.item_id)}</strong>
      <div class="muted">${esc(labels[row.status]||"неизвестно")} · сейчас: ${row.current_cost_rub==null?"неизвестно":esc(row.current_cost_rub)+" ₽"} · в пакете: ${esc(row.proposed_cost_rub)} ₽</div></div>`).join(""):"<p>Пакет пуст.</p>"}`;
}

export function bindCostPackage(data) {
  const exportButton=document.getElementById("cost-package-export");
  if(!exportButton) return;
  const store=data.connections.find(row=>row.active), id=store.id;
  const output=document.getElementById("cost-package-result"), preview=document.getElementById("cost-package-preview-result");
  const input=document.getElementById("cost-package-input"), previewButton=document.getElementById("cost-package-preview");
  const url=`/api/items/cost-package?connection_id=${encodeURIComponent(id)}`;
  const sameStore=()=>state.bootstrap?.dashboard===data && state.bootstrap.dashboard.connections.find(row=>row.active)?.id===id;
  let generation=0;
  input.addEventListener("input",()=>{generation++;preview.textContent="";previewButton.disabled=false;});
  exportButton.addEventListener("click",async()=>{
    const current=beginRead(output);exportButton.disabled=true;output.textContent="Подготавливаем…";
    try {
      const result=await api(url);
      if(!current()||!sameStore()||result.connection_id!==id) return;
      output.innerHTML=`<p class="muted">Включено: ${esc(result.exported)} · пропущено: ${esc(result.omitted)}${result.truncated?" · есть ещё записи, не включённые в пакет":""}.</p>
        <textarea class="field" rows="5" id="cost-package-export-text" readonly aria-label="Подготовленный JSON-пакет"></textarea>
        <button class="btn btn-quiet" type="button" id="cost-package-copy">Скопировать JSON</button><p id="cost-package-copy-status" class="muted"></p>`;
      const field=document.getElementById("cost-package-export-text");
      field.value=JSON.stringify(result.package,null,2);
      document.getElementById("cost-package-copy").addEventListener("click",async()=>{
        const msg=document.getElementById("cost-package-copy-status");
        if(!current()||!sameStore()||field.isConnected===false) return;
        try{ await window.navigator.clipboard.writeText(field.value);if(current()&&sameStore()&&msg?.isConnected) msg.textContent="Скопировано."; }
        catch(_){if(current()&&sameStore()&&field.isConnected!==false){field.focus();field.select();if(msg) msg.textContent="Скопируйте выделенный текст вручную.";}}
      });
    } catch(error){if(current()&&sameStore())showError(output,error.message);}
    finally{if(current()&&sameStore())exportButton.disabled=false;}
  });
  previewButton.addEventListener("click",async()=>{
    const version=++generation, current=beginRead(preview);previewButton.disabled=true;preview.textContent="Сверяем…";
    try{
      const result=await api(url,{method:"POST",body:{package_text:input.value}});
      if(!current()||!sameStore()||version!==generation||result.connection_id!==id||result.read_only!==true) return;
      preview.innerHTML=previewMarkup(result.items||[]);
    }catch(error){if(current()&&sameStore()&&version===generation)showError(preview,error.message);}
    finally{if(current()&&sameStore()&&version===generation)previewButton.disabled=false;}
  });
}
