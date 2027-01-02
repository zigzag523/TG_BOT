/** Existing connected-source cached products; no upstream refresh or order action. */
import { api, beginRead, esc, state } from "../core.js?v=266";

const games=["Roblox","PUBG Mobile","Mobile Legends","Free Fire","Genshin Impact","Steam","PSN","Xbox","Nintendo eShop","Apple iTunes","Google Play"];
const statuses={available:"В наличии",out:"Нет в наличии",unknown:"Наличие неизвестно",reference:"Справочные цены"};
const providers=new Set(["YuPay","ReSellCodes","FoxReload","Topix","Game TopUp Distribution","Bulk Epin","G2Bulk"]);
const reasons={exact_equivalence_unverified:"Название не подтверждает точный номинал, состав, регион или аналог; только справочная цена.",public_reference:"Публичный источник; не подключён для закупки",identity_or_terms_unverified:"Условия или точный SKU не подтверждены",price_or_currency_unverified:"Цена или валюта неизвестны",price_stale:"Цена устарела",activation_unverified:"Страна активации не подтверждена",stock_unverified:"Остаток неизвестен",out_of_stock:"Нет в наличии"};
const coverageReasons={loaded_brand_reference:"Бренды YuPay из сохранённого каталога; сопоставление не подтверждено",not_loaded_or_unverified:"Бренд не загружен или точный SKU не подтверждён",game_not_supported:"Игра не поддерживается",public_reference:"Публичные данные",not_connected:"Не подключён",snapshot_unverified:"Снимок не подтверждён",game_limited_cache:"Только сохранённые данные выбранной игры"};
const ownShop=dashboard=>{
  if(dashboard?.can_manage_connections!==true || dashboard.active_connection_status!=="active")return null;
  const active=(dashboard.connections||[]).filter(s=>s.active===true);
  return active.length===1 && active[0].status==="active" && Number.isSafeInteger(active[0].id) && active[0].id>0?String(active[0].id):null;
};
const count=n=>Number.isSafeInteger(n)&&n>=0?n:0;
const validScope=(data,body)=>data?.shop===body.shop && data.game===body.game && data.page===body.page && data.page_size===20 &&
  data.coverage_complete===false && data.can_submit===false && Array.isArray(data.rows) && data.rows.length<=20 && Array.isArray(data.coverage);

// The backend reports only peers observed in this saved snapshot. It does
// not yet attest current peer availability or comparable landed costs.
function validatedPeers(row, coverage, actual) {
  const peer = row?.peer_comparison;
  if (!actual || !peer) return null;
  if (peer.coverage !== "observed_only" || peer.coverage_complete !== false || peer.can_rank !== false
      || !Number.isSafeInteger(peer.peer_count) || peer.peer_count < 0 || peer.peer_count > providers.size - 1
      || !Array.isArray(peer.connected_exact_peers) || peer.connected_exact_peers.length !== peer.peer_count)
    return null;
  const names = new Set(), refs = new Set();
  const validRef = value => typeof value === "string" && /^v1-[a-f0-9]{64}$/.test(value);
  for (const alternative of peer.connected_exact_peers) {
    if (!alternative || !providers.has(alternative.provider) || alternative.provider === "G2Bulk" || alternative.provider === row.provider
        || !coverage.some(c => c.provider === alternative.provider && c.credential_verified === true && c.connected === true && c.public !== true)
        || !validRef(alternative.source_ref) || alternative.source_ref === row.source_ref
        || names.has(alternative.provider) || refs.has(alternative.source_ref)) return null;
    names.add(alternative.provider);
    refs.add(alternative.source_ref);
  }
  if (peer.peer_count > 0 && (peer.reason !== "landed_cost_unverified" || !validRef(row.source_ref))) return null;
  return peer.connected_exact_peers;
}

export function connectedPeerSummary(row, coverage, actual) {
  if (!actual || !row?.peer_comparison) return "";
  const peers = validatedPeers(row, coverage, actual);
  const unknown = "Сопоставление предложений пока не подтверждено.";
  if (!peers) return unknown;
  if (peers.length > 0)
    return "В этом снимке: точных аналогов у подключённых поставщиков — " + peers.length + ". Итоговая стоимость не подтверждена.";
  if (row.peer_comparison.reason === "no_confirmed_exact_peer") return "В этом снимке точные аналоги не подтверждены.";
  if (row.peer_comparison.reason === "ambiguous_peer_group") return "В этом снимке несколько неоднозначных совпадений; сопоставление не подтверждено.";
  return unknown;
}

export function connectedPeerOffersMarkup(row, coverage, actual, now=Date.now()) {
  const peers = validatedPeers(row, coverage, actual);
  if (!peers?.length) return "";
  const offers = [...peers].sort((a,b) => a.provider.localeCompare(b.provider)).map(peer => {
    const stamp = Date.parse(peer.observed_at);
    const title = typeof peer.title === "string" && peer.title.trim() && peer.title.length <= 240 ? peer.title : null;
    const price = typeof peer.price === "string" && /^[0-9]{1,12}(?:\.[0-9]{1,10})?$/.test(peer.price)
      && /[1-9]/.test(peer.price) && typeof peer.currency === "string" && /^[A-Z]{3,8}$/.test(peer.currency)
      && Number.isFinite(stamp) && stamp <= now ? peer.price + " " + peer.currency : null;
    if (!title || !price) return "";
    return `<div class="metric-row"><span>${esc(peer.provider)} · ${esc(title)}<br><small class="muted">Снимок: ${esc(new Date(stamp).toISOString())}</small></span><strong>${esc(price)}</strong></div>`;
  }).filter(Boolean);
  return offers.length ? `<details><summary>Цены точных аналогов · ${offers.length}</summary>${offers.join("")}<p class="muted">Сохранённые цены без комиссий и конвертации. Не подтверждают наличие сейчас или итоговую стоимость.</p></details>` : "";
}

export function connectedProductMarkup(data,body,now=Date.now()){
  if(!validScope(data,body))return '<p class="muted">Ответ не относится к выбранному магазину и игре. Повторите запрос.</p>';
  const coverage=data.coverage.filter(row=>providers.has(row.provider));
  const rows=data.rows.filter(row=>providers.has(row.provider)&&row.game===body.game&&row.can_submit===false&&Object.hasOwn(statuses,row.status)&&row.status===body.status);
  const available=row=>row.status==="available" && row.connected===true && row.public===false && row.stable_sku===true &&
    coverage.some(c=>c.provider===row.provider&&c.credential_verified===true&&c.connected===true) &&
    Number.isFinite(Date.parse(row.observed_at))&&Date.parse(row.observed_at)<=now&&now-Date.parse(row.observed_at)<600000;
  const card=row=>{
    const actual=available(row), stamp=Date.parse(row.observed_at), ref=row.public===true||row.status==="reference"||!Number.isFinite(stamp)||stamp>now||now-stamp>=600000||!actual&&row.status==="available";
    const label=actual?statuses.available:ref?statuses.reference:statuses[row.status];
    const price=typeof row.price==="string"&&/^[0-9]{1,12}(?:\.[0-9]{1,10})?$/.test(row.price)&&typeof row.currency==="string"&&/^[A-Z]{3,8}$/.test(row.currency)
      ?(ref?"Справочно: ":"")+esc(row.price)+" "+esc(row.currency):"Цена неизвестна";
    const peers=connectedPeerSummary(row,coverage,actual);
    return `<article class="provider-offer-card"><div class="provider-offer-head"><strong>${esc(row.title||"Товар")}</strong><strong>${price}</strong></div><div class="provider-offer-meta"><span>${esc(row.provider)}</span><span>${esc(label)}</span><span>${esc(row.region||"Регион неизвестен")}</span><span>${esc(row.fulfillment||"Выдача неизвестна")}</span></div>${peers?`<small class="muted">${esc(peers)}</small>`:""}${connectedPeerOffersMarkup(row,coverage,actual,now)}<details><summary>Условия и источник</summary><p class="muted">SKU: ${esc(row.sku_id||"не подтверждён")} · категория: ${esc(row.category||"не указана")} · платформа: ${esc(row.platform||"не указана")} · данные: ${esc(row.observed_at||"неизвестно")}</p><p class="muted">${esc(reasons[row.reason]||(ref?"Покупка не подтверждена.":"Только сохранённая цена; не гарантия покупки."))}</p></details></article>`;
  };
  const privateRows=rows.filter(r=>r.public===false&&r.connected===true&&coverage.some(c=>c.provider===r.provider&&c.connected===true&&c.credential_verified===true)),publicRows=rows.filter(r=>r.public===true);
  const coverageHtml=coverage.map(c=>`<div class="metric-row"><span>${esc(c.provider)}<br><small class="muted">${esc(coverageReasons[c.reason]||"Покрытие неизвестно")} · ${esc(c.source_observed_at||"нет даты")}</small></span><strong>${count(c.projected)}${c.truncated?' · неполно':''}</strong></div>${c.truncated?`<p class="muted">Не показано в текущей проекции: ${count(c.projection_gap)}; ограничение справочных строк: ${count(c.reference_cap_omitted)}.</p>`:""}`).join("");
  return `<p class="muted">${body.game==="loaded"||body.game.startsWith("loaded:")?"Сохранённые бренды YuPay; сравнение с другими поставщиками пока не подтверждено. Выберите статус «Справочные цены».":"Сохранённые данные только по выбранной игре."} Каталог неполный, найдено ${count(data.matched_loaded)}.</p><div class="provider-offer-list">${privateRows.map(card).join("")}</div>${publicRows.length?`<details><summary>Публичные справочные предложения · ${publicRows.length}</summary><div class="provider-offer-list">${publicRows.map(card).join("")}</div></details>`:""}${!rows.length?'<p class="muted">Подходящих загруженных товаров нет. Выберите другой статус или игру.</p>':""}<details><summary>Покрытие поставщиков</summary>${coverageHtml}</details>`;
}

const mountedCleanup=new WeakMap();

export function mountConnectedProducts(host){
  if(!host)return;
  mountedCleanup.get(host)?.();
  mountedCleanup.delete(host);
  if(!ownShop(state.bootstrap?.dashboard)){
    host.innerHTML='<p class="muted">Каталог подключённых поставщиков доступен владельцу подтверждённого магазина.</p>';return;
  }
  host.innerHTML=`<details><summary class="section-title">Товары подключённых поставщиков</summary><p class="muted">По сохранённым ценам. Не все товары и не все игры доступны; покупки отключены.</p><div class="toolbar"><label class="field-label">Игра / платформа<select class="field" data-connected-game>${games.map(g=>`<option>${esc(g)}</option>`).join("")}<option value="loaded">Все загруженные бренды YuPay</option></select></label><label class="field-label">Наличие<select class="field" data-connected-status>${Object.entries(statuses).map(([k,v])=>`<option value="${k}">${v}</option>`).join("")}</select></label></div><div class="toolbar"><input type="search" maxlength="100" class="field" aria-label="Поиск товара" placeholder="Название или SKU" data-connected-search><button class="btn btn-quiet" data-connected-load>Показать</button></div><div data-connected-result role="status" aria-live="polite"></div><div class="provider-pagination"><button class="btn btn-quiet" data-connected-prev disabled>Назад</button><span data-connected-page>1</span><button class="btn btn-quiet" data-connected-next disabled>Далее</button></div></details>`;
  const get=k=>host.querySelector("[data-connected-"+k+"]");
  const game=get("game"),status=get("status"),search=get("search"),button=get("load"),result=get("result"),prev=get("prev"),next=get("next"),pageLabel=get("page");
  if(!game||!status||!search||!button||!result||!prev||!next||!pageLabel)return;
  let page=1, expiryTimer;
  const cancel=()=>{clearTimeout(expiryTimer);beginRead(host);};
  mountedCleanup.set(host,cancel);
  const clear=()=>{cancel();result.textContent="";prev.disabled=next.disabled=true;button.disabled=false;page=1;pageLabel.textContent="1";};
  const scope=()=>({shop:ownShop(state.bootstrap?.dashboard),game:game.value,status:status.value,search:search.value.trim(),page});
  async function load(){
    clearTimeout(expiryTimer);
    const body=scope();
    const current=beginRead(host);
    if(!body.shop){clear();result.textContent="Выберите подтверждённый магазин.";return;}
    button.disabled=prev.disabled=next.disabled=true;result.textContent="Читаем сохранённый каталог…";
    const same=()=>current()&&JSON.stringify(scope())===JSON.stringify(body);
    try{
      const data=await api("/api/plugins/catalogue/connected?"+new URLSearchParams(body));
      if(!same())return;
      if(body.game==="loaded" || /^loaded:[a-f0-9]{32}$/.test(body.game)){
        const choices=Array.isArray(data.game_choices)?data.game_choices.filter(c=>typeof c.id==="string"&&/^loaded:[a-f0-9]{32}$/.test(c.id)&&typeof c.title==="string"&&c.title.length<=160&&["topups","vouchers"].includes(c.section)).slice(0,600):[];
        const options=choices.map(c=>`<option value="${c.id}">${esc(c.title)} · ${c.section==="topups"?"пополнение":"код"}</option>`).join("");
        if(validScope(data,body)&&game.innerHTML!==undefined){
          const retained=choices.some(c=>c.id===body.game);
          game.innerHTML=`${games.map(g=>`<option>${esc(g)}</option>`).join("")}<option value="loaded">Все загруженные бренды YuPay</option>${options}`;
          game.value=retained?body.game:"loaded";
          if(!same()){clear();result.textContent="Бренд больше не доступен в текущем снимке; выберите заново.";return;}
        }
      }
      pageLabel.textContent=String(page);
      if(validScope(data,body)){prev.disabled=page===1;next.disabled=data.has_more!==true;
        const renderAndSchedule=()=>{
          if(!same())return;
          const now=Date.now();
          result.innerHTML=connectedProductMarkup(data,body,now);
          const expiry=Math.min(...data.rows.filter(r=>r.status!=="reference").map(r=>Date.parse(r.observed_at)+600000).filter(t=>t>now));
          if(Number.isFinite(expiry))expiryTimer=setTimeout(renderAndSchedule,Math.max(20,expiry-now+20));
        };
        renderAndSchedule();
      }else result.innerHTML=connectedProductMarkup(data,body);
    }catch(error){if(same())result.textContent="Сохранённый каталог недоступен. Повторите запрос; проверьте подключение.";}
    finally{if(current())button.disabled=false;}
  }
  game.addEventListener("change",()=>{if(game.value==="loaded"||game.value.startsWith("loaded:"))status.value="reference";clear();});
  for(const field of [status,search])field.addEventListener(field===search?"input":"change",clear);
  button.addEventListener("click",()=>{page=1;void load();});
  prev.addEventListener("click",()=>{if(page>1){page--;void load();}});
  next.addEventListener("click",()=>{page++;void load();});
  host.querySelector("details")?.addEventListener("toggle",event=>{if(!event.currentTarget.open)clear();});
}
