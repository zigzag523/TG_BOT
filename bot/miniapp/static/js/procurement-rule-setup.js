/** Configurable seller rule drafts, never an activation control. */
import {api,beginRead,esc,state} from "./core.js?v=266";
import {rubles} from "./procurement-balance.js?v=273";
import {canManageOperator} from "./procurement-operator.js?v=292";
import {quoteRequest} from "./screens/catalogue_exact_quote.js?v=314";

const id=/^[a-f0-9]{32}$/;
const rev=/^[a-f0-9]{64}$/;
const ref=/^[A-Za-z0-9_.:-]{1,128}$/;
const keys=new Map();
const root="/api/procurement/rules";
const adminRoot="/api/admin/procurement/rules";
const states={draft_disabled:"Черновик выключен",awaiting_owner:"Ожидает проверки",reviewed_disabled:"Проверено · выключено",unavailable:"Условия изменились"};

function minor(value,zero=false){
  const s=typeof value==="string"?value.trim().replace(",","."):"";
  if(!/^(?:0|[1-9][0-9]{0,10})(?:\.[0-9]{1,2})?$/.test(s))return null;
  const parts=s.split(".");
  const result=Number(parts[0])*100+Number((parts[1]||"").padEnd(2,"0"));
  return Number.isSafeInteger(result)&&(zero?result>=0:result>0)?result:null;
}
const integer=value=>typeof value==="string"&&/^[1-9][0-9]{0,5}$/.test(value)?Number(value):null;
export function ruleTerms(values){
  const terms={max_minor:minor(values.max_rub),min_profit_minor:minor(values.min_profit_rub,true),
    daily_minor:minor(values.daily_rub),daily_count:integer(values.daily_count),
    max_paid_age_seconds:integer(values.age_hours)===null?null:integer(values.age_hours)*3600,fallback:"STOP"};
  return Object.entries(terms).every(([key,v])=>key==="fallback"||Number.isSafeInteger(v))&&terms.max_paid_age_seconds<=7*86400?terms:null;
}
function currentShop(){
  const d=state.bootstrap?.dashboard;
  if(d?.can_manage_connections!==true||d.active_connection_status!=="active")return null;
  const rows=(d.connections||[]).filter(row=>row.active===true&&row.status==="active");
  return rows.length===1&&Number.isSafeInteger(rows[0].id)?rows[0].id:null;
}
function canDraft(mapping){
  return state.bootstrap?.user?.can_request_procurement_mapping===true&&mapping?.status==="approved"&&mapping.can_submit===false
    && id.test(mapping.mapping_id||"")&&id.test(mapping.request_id||"")&&rev.test(mapping.revision||"")&&currentShop()===mapping.shop;
}
const productKeys=["game","kind","amount","unit","region","platform","fulfillment","variant","terms"];
const sameProduct=(a,b)=>!!a&&!!b&&productKeys.every(k=>typeof a[k]==="string"&&a[k]===b[k]);
export function equivalentMappings(mapping,rows=[]){
  if(!canDraft(mapping)||!Array.isArray(rows))return [];
  const seen=new Set([mapping.sku_id]);
  return rows.filter(row=>{
    if(!canDraft(row)||row.mapping_id===mapping.mapping_id||row.request_id===mapping.request_id||
       row.item_id!==mapping.item_id||row.shop!==mapping.shop||!sameProduct(row.product,mapping.product)||
       typeof row.sku_id!=="string"||!row.sku_id||seen.has(row.sku_id))return false;
    seen.add(row.sku_id);return true;
  });
}
export function ruleFormMarkup(mapping,rows=[]){
  if(!canDraft(mapping))return "";
  const alternatives=equivalentMappings(mapping,rows);
  return `<details class="comparison-diagnostics procurement-rule-form" data-rule-draft><summary>Настроить условия автозакупки</summary>
    <p class="muted">Сохраняется выключенное правило для этой карточки. Закупка допустима только после подтверждённой оплаты и отдельного включения.</p>
    <div class="toolbar procurement-form-pair"><label class="field-label">Макс. цена закупки, ₽<input class="field" data-rule-field="max_rub" inputmode="decimal"></label><label class="field-label">Мин. прибыль, ₽<input class="field" data-rule-field="min_profit_rub" inputmode="decimal" value="0"></label></div>
    <div class="toolbar procurement-form-pair"><label class="field-label">Бюджет в сутки, ₽<input class="field" data-rule-field="daily_rub" inputmode="decimal"></label><label class="field-label">Заказов в сутки<input class="field" data-rule-field="daily_count" inputmode="numeric"></label></div>
    <label class="field-label">Макс. возраст оплаты, ч<input class="field" data-rule-field="age_hours" inputmode="numeric" value="24"></label>
    ${alternatives.length?`<fieldset class="comparison-diagnostics"><legend>Другие проверенные варианты этой карточки</legend>
      <p class="muted">Выберите до пяти дополнительных вариантов из загруженных привязок.</p>
      ${alternatives.map(x=>`<label class="rub-confirm"><input type="checkbox" data-rule-alternative="${esc(x.mapping_id)}"> ${esc(x.sku_name||x.sku_id)}</label>`).join("")}</fieldset>`:""}
    <p class="muted">Правило сравнивает только одобренные точные варианты. При неясном исходе операция остановится. Пока без закупок.</p>
    <label class="rub-confirm"><input type="checkbox" data-rule-confirm> Согласен с указанными условиями выключенного правила.</label>
    <button type="button" class="btn" data-rule-save>Сохранить выключенное правило</button><div role="status" data-rule-result></div></details>`;
}
export function bindRuleForm(card,mapping,outerCurrent,rows=[]){
  const host=card.querySelector("[data-rule-draft]");
  if(!host)return;
  const button=host.querySelector("[data-rule-save]");
  const result=host.querySelector("[data-rule-result]");
  const check=host.querySelector("[data-rule-confirm]");
  const inputs=host.querySelectorAll("[data-rule-field]");
  const value=()=>Object.fromEntries(Array.from(inputs,input=>[input.dataset.ruleField,input.value]));
  host.ontoggle=()=>{if(!host.open){beginRead(host);result.textContent="";button.disabled=false;}};
  button.onclick=async()=>{
    const terms=ruleTerms(value());
    if(!outerCurrent()||!canDraft(mapping)||!terms||!check.checked){result.textContent="Укажите условия и подтвердите выключенное правило.";return;}
    const chosen=Array.from(host.querySelectorAll("[data-rule-alternative]:checked"),input=>input.dataset.ruleAlternative);
    const allowed=equivalentMappings(mapping,rows);
    const selected=chosen.map(id=>allowed.find(row=>row.mapping_id===id));
    if(chosen.length>5||new Set(chosen).size!==chosen.length||selected.some(row=>!row)){
      result.textContent="Выберите не более пяти других подтверждённых вариантов.";return;
    }
    const body={mapping_request_id:mapping.request_id,mapping_revision:mapping.revision,mapping_id:mapping.mapping_id,terms,confirm:true};
    if(selected.length)body.alternatives=selected.sort((a,b)=>a.mapping_id.localeCompare(b.mapping_id)).map(row=>({
      mapping_request_id:row.request_id,mapping_revision:row.revision,mapping_id:row.mapping_id
    }));
    const request=quoteRequest({body,fingerprint:JSON.stringify(body)},keys);
    if(!request.body){result.textContent=request.reason;return;}
    const current=beginRead(host);
    const still=()=>outerCurrent()&&current()&&host.open&&canDraft(mapping);
    button.disabled=true;result.textContent="Сохраняем без включения и списания…";
    try{
      const response=await api(root,{method:"POST",body:request.body});
      if(!still())return;
      if(response?.can_submit!==false||response.state!=="disabled"||!id.test(response.rule_id||"")||!rev.test(response.revision||""))throw Error("invalid");
      result.textContent="Условия сохранены. Ожидается проверка владельцем. Автозакупка выключена.";
    }catch(_){if(still())result.textContent="Сохранение не подтверждено. Проверьте список правил; повторите те же условия при необходимости.";}
    finally{if(still())button.disabled=false;}
  };
}
export function validRule(row){
  return row?.can_submit===false&&id.test(row.rule_id||"")&&rev.test(row.revision||"")&&Object.hasOwn(states,row.status)
    && Number.isSafeInteger(row.version)&&Number.isSafeInteger(row.shop)&&typeof row.item_id==="string"
    && Array.isArray(row.sku_ids)&&row.sku_ids.length>=1&&row.sku_ids.every(x=>typeof x==="string")
    && typeof row.can_review==="boolean"&&typeof row.product?.game==="string"&&typeof row.product?.amount==="string"&&typeof row.product?.unit==="string"
    && ["max_minor","min_profit_minor","daily_minor","daily_count","max_paid_age_seconds"].every(k=>Number.isSafeInteger(row.terms?.[k])&&row.terms[k]>=0);
}
export function reviewRuleBody(row,checked,reviewReference){
  return validRule(row)&&row.status==="awaiting_owner"&&row.can_review&&checked===true&&ref.test(reviewReference||"")
    ? {rule_id:row.rule_id,revision:row.revision,review_reference:reviewReference,confirm:true}:null;
}
export function ruleCard(row,admin){
  if(!validRule(row))return "<p>Неподтверждённое правило.</p>";
  return `<article class="workflow-step" data-auto-rule="${esc(row.rule_id)}"><strong>${esc(row.product.game)} · ${esc(row.product.amount)} ${esc(row.product.unit)}</strong>
    <p>${esc(states[row.status])} · версия ${row.version}</p>
    ${admin&&Number.isSafeInteger(row.seller_telegram_id)?"<small>Продавец: "+row.seller_telegram_id+"</small>":""}
    <small>Карточка: ${esc(row.item_id)} · Вариантов: ${row.sku_ids.length}</small>
    <details><summary>Точные SKU</summary><small>${esc(row.sku_ids.join(", "))}</small></details>
    <div class="metric-row"><span>Макс. закупка</span><strong>${rubles(row.terms.max_minor)}</strong></div>
    <div class="metric-row"><span>Мин. прибыль</span><strong>${rubles(row.terms.min_profit_minor)}</strong></div>
    <div class="metric-row"><span>В сутки</span><strong>${rubles(row.terms.daily_minor)} · ${row.terms.daily_count} заказ(ов)</strong></div>
    <p class="muted">Макс. возраст оплаты: ${row.terms.max_paid_age_seconds/3600} ч. Автозакупка выключена.</p>
    ${admin&&row.can_review&&row.status==="awaiting_owner"?`<label class="field-label">ID проверки условий<input class="field" maxlength="128" data-rule-review-ref autocomplete="off"></label>
      <label class="rub-confirm"><input type="checkbox" data-rule-review-confirm> Проверил точные условия. Подтверждение не запускает закупку.</label>
      <button type="button" class="btn" data-rule-review>Подтвердить условия</button>`:""}
    ${!admin&&row.status==="reviewed_disabled"&&currentShop()===row.shop?'<button type="button" class="btn btn-quiet" data-rule-readiness>Проверить цену и баланс</button><div data-rule-readiness-result role="status"></div>':""}
    <div data-rule-review-result role="status"></div></article>`;
}
export function readinessMarkup(data,row,now=Math.floor(Date.now()/1000)){
  const number=x=>Number.isSafeInteger(x)&&x>=0;
  const validForecast=(f,cost)=>f===null||!!f&&f.estimate_only===true&&f.can_submit===false&&
    ["planned_sale_minor","commission_minor","withdrawal_minor","net_minor","sale_bps","withdrawal_bps","observed_at"].every(k=>number(f[k]))&&
    f.planned_sale_minor>0&&f.sale_bps<10000&&f.withdrawal_bps<10000&&f.observed_at<=now&&now-f.observed_at<=60&&
    Number.isSafeInteger(f.profit_minor)&&f.net_minor===f.planned_sale_minor-f.commission_minor-f.withdrawal_minor&&
    f.profit_minor===f.net_minor-cost&&f.min_profit_ok===(f.profit_minor>=row.terms.min_profit_minor);
  if(!validRule(row)||data?.rule_id!==row.rule_id||data.revision!==row.revision||data.shop!==row.shop||
    data.currency!=="RUB"||data.can_submit!==false||data.payment_verified!==false||data.profit_minor!==null||
    !["offers_checked","no_available_offer"].includes(data.status)||!Array.isArray(data.offers)||data.offers.length>32||
    !data.offers.every(x=>x.provider==="yupay_reseller"&&row.sku_ids.includes(x.sku_id)&&
      number(x.total_minor)&&x.total_minor>0&&typeof x.budget_ok==="boolean"&&number(x.expires_at)&&x.expires_at>now&&validForecast(x.forecast,x.total_minor))||
    (data.budget!==null&&(!data.budget||!["available_minor","used_minor","used_count","daily_minor","daily_count"].every(k=>number(data.budget[k])))))
    return '<p class="muted">Сведения устарели или не относятся к выбранному правилу. Проверьте заново.</p>';
  const signed=x=>x<0?"−"+rubles(-x):rubles(x);
  const rows=data.offers.map(x=>{
    const f=x.forecast;
    const forecast=f?`<div class="metric-row"><span>Оценка прибыли<br><small>${f.min_profit_ok?"Соответствует минимуму":"Ниже заданного минимума"}</small></span><strong>${signed(f.profit_minor)}</strong></div>
      <p class="muted">Цена карточки ${rubles(f.planned_sale_minor)} · Продажа ${f.sale_bps/100}% (${rubles(f.commission_minor)}) · Вывод ${f.withdrawal_bps/100}% (${rubles(f.withdrawal_minor)}). Только прогноз по текущим настройкам.</p>`:
      '<p class="muted">Оценка прибыли недоступна: нет цены карточки или заданных комиссий.</p>';
    return `<div class="metric-row"><span>YuPay · стоимость закупки<br><small>${x.budget_ok?"В пределах бюджета":"Недостаточно бюджета или средств"}</small></span><strong>${rubles(x.total_minor)}</strong></div>`+forecast;
  }).join("");
  const balance=data.budget?`<div class="metric-row"><span>Доступно в TG_BOT</span><strong>${rubles(data.budget.available_minor)}</strong></div><p class="muted">За UTC-сутки: ${rubles(data.budget.used_minor)} из ${rubles(data.budget.daily_minor)} · ${data.budget.used_count} из ${data.budget.daily_count} заказов.</p>`:'<p class="muted">Баланс или дневной бюджет не подтверждён.</p>';
  const until=Math.min(now+60,...data.offers.map(x=>Math.min(x.expires_at,x.forecast?x.forecast.observed_at+60:x.expires_at)));
  const stamp=new Date(until*1000).toLocaleTimeString("ru-RU");
  return '<p class="muted">Снимок проверки, не гарантия цены или остатка. Перепроверьте до '+esc(stamp)+'.</p>'+
    (rows||'<p>Нет доступных подтверждённых предложений.</p>')+balance+
    '<p class="muted">Оплата ещё не проверена, прибыль по сделке неизвестна. Автозакупка выключена, деньги не списаны.</p>';
}
function bindReadiness(card,row,still){
  const button=card.querySelector("[data-rule-readiness]");
  if(!button)return;
  const host=card.querySelector("[data-rule-readiness-result]");
  button.onclick=async()=>{
    if(!still()||!card.isConnected||currentShop()!==row.shop||button.disabled)return;
    const current=beginRead(host);
    const valid=()=>still()&&current()&&card.isConnected&&currentShop()===row.shop;
    button.disabled=true;host.textContent="Проверяем актуальную цену и бюджет…";
    try{
      const data=await api(root+"/"+encodeURIComponent(row.rule_id)+"/readiness?revision="+encodeURIComponent(row.revision));
      if(valid()){
        const now=Math.floor(Date.now()/1000);
        host.innerHTML=readinessMarkup(data,row,now);
        const offers=Array.isArray(data?.offers)?data.offers:[];
        const deadlines=offers.flatMap(x=>[x?.expires_at,x?.forecast?.observed_at===undefined?null:x.forecast.observed_at+60])
          .filter(x=>Number.isSafeInteger(x)&&x>=0);
        const until=Math.min(now+60,...deadlines);
        setTimeout(()=>{if(valid())host.textContent="Сведения устарели. Проверьте цену и баланс заново.";},
          Math.max(0,until*1000-Date.now()));
      }
    }catch(_){if(valid())host.textContent="Не удалось проверить цену и баланс. Проверьте подключение, условия и финансирование поставщика.";}
    finally{if(valid())button.disabled=false;}
  };
}
function bindReview(card,row,refresh,still){
  const button=card.querySelector("[data-rule-review]");
  if(!button)return;
  const reviewRef=card.querySelector("[data-rule-review-ref]");
  const check=card.querySelector("[data-rule-review-confirm]");
  const result=card.querySelector("[data-rule-review-result]");
  button.onclick=async()=>{
    if(!still()||button.disabled)return;
    const body=reviewRuleBody(row,check.checked,reviewRef.value.trim());
    if(!body){result.textContent="Подтвердите условия и ID проверки.";return;}
    button.disabled=true;result.textContent="Проверяем без запуска закупки…";
    try{
      const response=await api(adminRoot+"/review",{method:"POST",body});
      if(!still()||!card.isConnected)return;
      if(response?.state!=="disabled"||response.can_submit!==false||response.rule_id!==row.rule_id)throw Error("invalid");
      await refresh();
    }catch(_){if(still()&&card.isConnected)result.textContent="Проверка не подтверждена. Обновите список.";}
    finally{if(still()&&card.isConnected)button.disabled=false;}
  };
}
function mount(box,admin){
  if(!box)return;
  const allowed=()=>state.bootstrap?.user?.can_read_procurement_orders===true&&(!admin||canManageOperator(state.bootstrap));
  if(!allowed()){box.hidden=true;return;}
  box.hidden=false;
  box.innerHTML=`<summary>${admin?"Правила на проверку · владелец сервиса":"Мои правила автозакупки"}</summary>
    <p class="muted">Все правила выключены до проверки реальной оплаты и отдельного включения.</p>
    <button class="btn btn-quiet" type="button" data-rules-refresh>Обновить</button><div data-rules-list aria-live="polite"></div>`;
  const button=box.querySelector("[data-rules-refresh]");
  const list=box.querySelector("[data-rules-list]");
  const refresh=async(cursor=null)=>{
    if(!box.open||!allowed())return;
    const current=beginRead(box);
    const still=()=>current()&&box.open&&allowed();
    button.disabled=true;list.textContent="Читаем правила…";
    try{
      const data=await api((admin?adminRoot:root)+(cursor?"?cursor="+encodeURIComponent(cursor):""));
      if(!still())return;
      if(!Array.isArray(data?.rules)||data.rules.length>20||!data.rules.every(validRule)||typeof data.has_more!=="boolean"||
          (data.has_more?!id.test(data.next_cursor||""):data.next_cursor!==null))throw Error("invalid");
      list.innerHTML=data.rules.map(row=>ruleCard(row,admin)).join("")||"<p>Нет сохранённых правил.</p>";
      if(data.has_more){
        list.insertAdjacentHTML("beforeend",'<button class="btn btn-quiet" data-rules-next>Более ранние</button>');
        list.querySelector("[data-rules-next]").onclick=()=>refresh(data.next_cursor);
      }
      if(cursor){
        list.insertAdjacentHTML("beforeend",'<button class="btn btn-quiet" data-rules-first>Последние</button>');
        list.querySelector("[data-rules-first]").onclick=()=>refresh();
      }
      Array.from(list.querySelectorAll("[data-auto-rule]")).forEach((card,i)=>{bindReview(card,data.rules[i],refresh,still);if(!admin)bindReadiness(card,data.rules[i],still);});
    }catch(_){if(still())list.textContent="Не удалось прочитать правила.";}
    finally{if(current())button.disabled=false;}
  };
  box.ontoggle=()=>{if(box.open)refresh();else{beginRead(box);list.textContent="";button.disabled=false;}};
  button.onclick=()=>refresh();
}
export function mountRuleHistory(){
  mount(document.getElementById("procurement-seller-rules"),false);
  mount(document.getElementById("procurement-owner-rules"),true);
}
