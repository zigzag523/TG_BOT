/** Connected, exact catalogue alternatives: cached comparison only, no ranking or orders. */
import { api, beginRead, esc, state } from "../core.js?v=266";
import { cataloguePreviewOffer } from "./catalogue_listing_preview.js?v=314";
import { sameProduct } from "./supplier_item.js?v=314";

const games = ["Steam", "PSN", "Xbox", "Nintendo eShop", "Apple iTunes", "Google Play"];
const ttl = 600000;
const activeShop = dashboard => {
  const shops = (dashboard?.connections || []).filter(row => row.active === true);
  return shops.length === 1 && shops[0].status === "active" ? String(shops[0].id) : null;
};
const deadline = offer => Math.min(Date.parse(offer.cache_loaded_at)+ttl,
  offer.expires_at ? Date.parse(offer.expires_at) : Infinity);
function eligible(offer, data, now) {
  const stamp = Date.parse(offer.cache_loaded_at);
  return data.stats?.[offer.provider]?.connected === true && data.stats[offer.provider].sync_status === "ok" &&
    data.stats[offer.provider].available !== true && // public G2Bulk is not a connected purchase source
    offer.cache_fresh === true && !offer.cache_refresh_failed && !offer.credential_unverified &&
    !offer.preview && !offer.currency_assumed && offer.stock_known === true && offer.available === true &&
    /^[0-9]{1,12}(?:\.[0-9]{1,6})?$/.test(offer.price || "") && /[1-9]/.test(offer.price) &&
    typeof offer.price === "string" && /^[A-Z]{3}$/.test(offer.currency || "") &&
    Number.isFinite(stamp) && stamp <= now && deadline(offer) > now &&
    /^v1-[a-f0-9]{64}$/.test(offer.link_ref || "") && sameProduct([offer], true);
}
export function catalogueAlternatives(row, data, dashboard, now = Date.now()) {
  const anchor = cataloguePreviewOffer(row, data, dashboard, now);
  if (!anchor.ref) return {offers:[],reason:anchor.reason};
  const groups = (data.groups || []).filter(group => group.identity_confirmed === true &&
    (group.offers || []).some(offer => offer.link_ref === anchor.ref));
  const anchorOffer = groups.length === 1 ? groups[0].offers.find(offer => offer.link_ref === anchor.ref) :
    (data.standalone_offers || []).find(offer => offer.link_ref === anchor.ref);
  if (!anchorOffer || !eligible(anchorOffer,data,now)) return {offers:[],reason:"Точный источник больше не подтверждён. Обновите сравнение."};
  const alternatives = groups.length === 1 ? groups[0].offers.filter(offer =>
    offer.provider !== anchorOffer.provider && data.stats?.[offer.provider]?.credential_verified === true &&
    eligible(offer,data,now) &&
    sameProduct([anchorOffer,offer],true) && (offer.activation_country || null) === (anchorOffer.activation_country || null)) : [];
  // Ambiguous provider rows are excluded; never choose one by a lower apparent price.
  const unique = alternatives.filter(offer => alternatives.filter(peer => peer.provider === offer.provider).length === 1);
  return {offers:[anchorOffer,...unique.sort((a,b)=>a.provider.localeCompare(b.provider))],
    reason:unique.length ? "" : "Нет сравнимых подключённых альтернатив в сохранённых ценах."};
}
export function alternativeControls(row) {
  if (row.section !== "vouchers") return '<p class="muted">Сравнение недоступно: платформа и точная эквивалентность пока не подтверждены.</p>';
  return `<div data-catalogue-alternatives="${esc(row.id)}"><label class="field-label">Платформа для точного сравнения<select class="field" data-alternative-game><option value="">Выберите платформу</option>${games.map(game=>`<option>${esc(game)}</option>`).join("")}</select></label><button type="button" class="btn btn-quiet" data-alternative-load>Сравнить сохранённые предложения</button><div data-alternative-result role="status" aria-live="polite"></div></div>`;
}
export function mountCatalogueAlternatives(host, lookup) {
  const selector=host.querySelector("[data-alternative-game]"), button=host.querySelector("[data-alternative-load]"), result=host.querySelector("[data-alternative-result]");
  if (!selector || !button || !result) return;
  let timer;
  const reset=()=>{clearTimeout(timer);beginRead(host);result.textContent="";button.disabled=false;};
  selector.addEventListener("change",reset);
  host.closest?.("details")?.addEventListener("toggle",event=>{if(!event.currentTarget.open) reset();});
  button.addEventListener("click",async()=>{
    reset();
    const current=beginRead(host), game=selector.value, row=lookup(host.dataset.catalogueAlternatives), shop=activeShop(state.bootstrap?.dashboard);
    if (!games.includes(game) || row?.status !== "available" || !shop) {
      result.textContent="Выберите платформу, актуальный товар и свой подключённый магазин.";return;
    }
    const sameContext=()=>current() && selector.value===game && activeShop(state.bootstrap?.dashboard)===shop &&
      JSON.stringify(lookup(host.dataset.catalogueAlternatives))===JSON.stringify(row);
    button.disabled=true;result.textContent="Проверяем сохранённые предложения…";
    try {
      const data=await api("/api/plugins/comparison?"+new URLSearchParams({game}));
      if(!sameContext())return;
      if(data.game!==game || data.shop!==shop){result.textContent="Сравнение другого магазина или платформы. Повторите запрос.";return;}
      const {offers,reason}=catalogueAlternatives(row,data,state.bootstrap?.dashboard);
      result.innerHTML=`${reason?`<p class="muted">${esc(reason)}</p>`:""}${offers.length?`<div class="provider-offer-list">${offers.map(offer=>`<div class="metric-row"><span>${esc(offer.provider)}<br><small class="muted">Данные: ${esc(offer.cache_loaded_at)}</small></span><strong>${esc(offer.price)} ${esc(offer.currency)}</strong></div>`).join("")}</div><p class="muted">Цены поставщиков без комиссий и пересчёта валют. Не рейтинг итоговой стоимости, не гарантия покупки.</p>`:""}`;
      if(offers.length) timer=setTimeout(()=>{if(sameContext())result.textContent="Срок актуальности цен истёк. Повторите сравнение.";},
        Math.max(20,Math.min(Date.parse(row.loadedAt)+ttl,...offers.map(deadline))-Date.now()+20));
    }catch(error){if(sameContext())result.textContent="Сравнение недоступно. "+error.message;}
    finally{if(current())button.disabled=false;}
  });
}
