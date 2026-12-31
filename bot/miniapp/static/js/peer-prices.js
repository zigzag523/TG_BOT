/** Compare stored price observations for seller-selected linked peers. No API or writes. */
import { esc, money, timestamp } from "./core.js?v=144";

const MAX_AGE_MS = 30 * 60 * 1000;
const id = value => typeof value === "string" && value.length >= 1 && value.length <= 128
  && value === value.trim() && !/\s|[\x00-\x1f\x7f]/u.test(value) ? value : null;
const price = value => typeof value === "number" && Number.isSafeInteger(value)
  && value >= 1 && value <= 1000000000 ? value : null;

function utcTime(value) {
  if (typeof value !== "string" || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(value)) return null;
  const t = Date.parse(value);
  return Number.isFinite(t) && new Date(t).toISOString().replace(".000Z","Z") === value ? t : null;
}

export function linkedPeerGroups(rows, asOf) {
  const now = utcTime(asOf), groups = new Map();
  if (!Array.isArray(rows) || rows.length > 60 || now === null) return [];
  for (const row of rows) {
    const own = id(row?.rule?.own_item_id), peer = id(row?.item_id);
    if (!own || !peer) continue;
    if (!groups.has(own)) groups.set(own,{own,label:typeof row.rule.own_item_name==="string" && row.rule.own_item_name
      ? row.rule.own_item_name.slice(0,180) : own, rows:[]});
    const observed = utcTime(row.last_checked_at), amount = price(row.last_price);
    const reason = own.toLowerCase() === peer.toLowerCase() ? "own" : row.enabled !== true ? "disabled"
      : observed === null || observed > now ? "unknown" : now-observed > MAX_AGE_MS ? "older"
      : amount === null ? "unknown" : null;
    groups.get(own).rows.push({peer,label:typeof row.label==="string" && row.label ? row.label.slice(0,140) : peer,
      amount, observedAt: observed===null ? null : row.last_checked_at, floor:price(row.rule.min_price), reason});
  }
  return [...groups.values()].map(group=>{
    const counts = new Map();
    for (const row of group.rows) counts.set(row.peer.toLowerCase(),(counts.get(row.peer.toLowerCase())||0)+1);
    const rows = group.rows.map(row=>counts.get(row.peer.toLowerCase())>1 ? {...row,reason:"duplicate"} : row);
    return {...group,rows};
  });
}

export function peerPriceSummary(group, chosen, confirmed) {
  if (confirmed !== true || !group || !Array.isArray(chosen) || new Set(chosen).size!==chosen.length || chosen.length<3) return null;
  const ids = new Set(chosen);
  const selected = group.rows.filter(row=>row.reason===null && ids.has(row.peer));
  if (selected.length !== chosen.length || selected.some(row=>price(row.amount)===null)) return null;
  const amounts = selected.map(row=>row.amount).sort((a,b)=>a-b);
  const middle = Math.floor(amounts.length/2);
  const median = amounts.length%2 ? amounts[middle] : (amounts[middle-1]+amounts[middle])/2;
  const floors = selected.map(row=>row.floor);
  return {count:amounts.length,min:amounts[0],max:amounts.at(-1),median,
    configuredFloor:floors.every(value=>price(value)!==null) ? Math.max(...floors) : null};
}

const reasons={own:"совпадает с вашей карточкой",disabled:"наблюдение на паузе",unknown:"цена или время неизвестны",
  older:"запись старше 30 минут",duplicate:"повторяющийся ID"};

export function peerPriceCard(groups, asOf) {
  if (!groups.length) return '<p class="muted">Нет доступных связок с собственными карточками или время снимка неизвестно.</p>';
  return `<details class="panel section-spaced"><summary class="section-title">Сравнить цены связанных карточек</summary>
    <p class="muted">Только уже сохранённые наблюдения (до 60 строк), не весь рынок. Сравнение на момент загрузки: ${esc(timestamp(asOf))}. Допускаются сохранённые записи не старше 30 минут на тот момент. Цена могла измениться; единицы, регион, вариант и доступность товара автоматически не подтверждены. Исключается только совпадение ID выбранной своей карточки: принадлежность других карточек продавцу не проверяется по полному каталогу.</p>
    <label>Моя карточка<select class="field select-field" id="peer-price-own">${groups.map((g,i)=>`<option value="${i}">${esc(g.label)} · ${g.rows.length} связок</option>`).join("")}</select></label>
    <div id="peer-price-rows"></div><label class="field-row"><input id="peer-price-confirm" type="checkbox"> Я проверил, что выбранные варианты, регионы и единицы сопоставимы.</label>
    <button type="button" class="btn btn-quiet" id="peer-price-calculate">Сравнить выбранные</button><div id="peer-price-result" aria-live="polite"></div></details>`;
}

export function bindPeerPrices(data, box) {
  if (!box) return;
  const groups = linkedPeerGroups(data?.items,data?.comparison_as_of);
  box.innerHTML = peerPriceCard(groups,data?.comparison_as_of);
  if (!groups.length) return;
  const own = document.getElementById("peer-price-own"), rows = document.getElementById("peer-price-rows");
  const confirm = document.getElementById("peer-price-confirm"), result = document.getElementById("peer-price-result");
  const current = ()=>groups[Number(own.value)];
  const invalidate = ()=>{result.textContent="";confirm.checked=false;};
  const paint = ()=>{
    invalidate();
    rows.innerHTML=(current()?.rows||[]).map((row,i)=>`<label class="crm-card field-row">
      <input type="checkbox" data-peer-choice="${i}" ${row.reason!==null?"disabled":""}>
      <span><strong>${esc(row.label)}</strong><span class="muted"> · ${row.amount===null?"цена неизвестна":money(row.amount)} · ${esc(timestamp(row.observedAt))}${row.reason!==null?" · "+esc(reasons[row.reason]||"неизвестно"):""}</span></span>
    </label>`).join("");
  };
  own.addEventListener("change",paint);
  rows.addEventListener("change",invalidate);
  confirm.addEventListener("change",()=>{result.textContent="";});
  document.getElementById("peer-price-calculate").addEventListener("click",()=>{
    const group=current();
    const chosen=Array.from(rows.querySelectorAll("input[data-peer-choice]:checked"),el=>group?.rows[Number(el.dataset.peerChoice)]?.peer);
    const summary=peerPriceSummary(group,chosen,confirm.checked);
    if(!summary){result.textContent="Выберите минимум три разных подходящих карточки и проверьте сопоставимость.";return;}
    result.innerHTML=`<div class="crm-card"><strong>Выбранные наблюдения: ${summary.count}</strong>
      <p>Диапазон: ${money(summary.min)} – ${money(summary.max)} · медиана: ${money(summary.median)}.</p>
      <p class="muted">${summary.configuredFloor===null?"Не все настроенные минимумы известны.":"Наибольший настроенный минимум выбранных правил: "+money(summary.configuredFloor)+"."} Это не себестоимость и не расчёт прибыли. Сравнение условное, цену не меняет.</p></div>`;
  });
  paint();
}
