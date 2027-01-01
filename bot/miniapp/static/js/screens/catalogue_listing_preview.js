/** Resolve a catalogue UUID only against a current, exact, connected comparison offer. */
import { sameProduct, focusCatalogueOffer } from "./supplier_item.js?v=314";
import { state } from "../core.js?v=266";

const voucherGames = new Set(["Steam", "PSN", "Xbox", "Nintendo eShop", "Apple iTunes", "Google Play"]);
const uuid = value => typeof value === "string" && /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(value);
function decimal(value) {
  if (typeof value !== "string" || !/^[0-9]{1,12}(?:\.[0-9]{1,6})?$/.test(value)) return null;
  const [whole, fraction = ""] = value.split(".");
  const integral = whole.replace(/^0+(?=\d)/, "");
  const cents = fraction.replace(/0+$/, "");
  return cents ? integral + "." + cents : integral;
}
const fresh = (stamp, now) => Number.isFinite(Date.parse(stamp)) && Date.parse(stamp) <= now && now - Date.parse(stamp) < 600000;

export function cataloguePreviewOffer(row, data, dashboard, now = Date.now()) {
  if (!row || row.status !== "available" || !uuid(row.id) || !fresh(row.loadedAt, now))
    return { reason: "Товар или его наличие не подтверждены. Обновите каталог." };
  if (row.section !== "vouchers")
    return { reason: "Для этого товара платформа или условия выдачи пока не подтверждены. Доступен ручной черновик." };
  const active = (dashboard?.connections || []).filter(shop => shop.active === true);
  if (active.length !== 1 || active[0].status !== "active" || !data?.item_scope || String(active[0].id) !== data.shop)
    return { reason: "Выберите свой подтверждённый магазин и обновите сравнение." };
  if (!voucherGames.has(data.game) || data.vouchers !== true || data.stats?.YuPay?.connected !== true ||
      data.stats.YuPay.sync_status !== "ok")
    return { reason: "Откройте сравнение нужной платформы и обновите сохранённый каталог YuPay." };
  const entries = (data.groups || []).flatMap(group => (group.offers || []).map(offer => ({ offer, exact: group.identity_confirmed === true })));
  for (const offer of data.standalone_offers || []) entries.push({offer, exact: true});
  const matches = entries.filter(({offer}) => offer.provider === "YuPay" && uuid(offer.source_id) && offer.source_id.toLowerCase() === row.id.toLowerCase());
  if (matches.length !== 1) return { reason: "Точный SKU не найден в текущем сравнении. Выберите нужную платформу и обновите цены." };
  const {offer, exact} = matches[0];
  // Platform voucher regions are ISO country codes. Don't guess a country from
  // a title, currency or a non-country region. No mobile platform inference.
  if (!exact || offer.game !== data.game || offer.category_slug !== "gift-cards" || offer.delivery !== "gift_card_code" ||
      !/^[a-z]{2}$/i.test(row.region || "") || row.region.toUpperCase() !== offer.region ||
      offer.title !== row.name || String(offer.category || "").split(" · ")[0] !== row.brand ||
      offer.currency !== "USD" || !decimal(row.price) || decimal(row.price) !== decimal(offer.price) ||
      offer.cache_fresh !== true || !fresh(offer.cache_loaded_at, now) || offer.cache_refresh_failed ||
      offer.credential_unverified || offer.stock_known !== true || offer.available !== true ||
      !/^v1-[a-f0-9]{64}$/.test(offer.link_ref || "") || !sameProduct([offer], true))
    return { reason: "Предложение изменилось или условия SKU не подтверждены. Обновите сравнение; черновик остаётся доступен." };
  return { ref: offer.link_ref, game: data.game };
}

export function openCataloguePreview(row) {
  const data = state.providerComparisonData;
  const selection = cataloguePreviewOffer(row, data, state.bootstrap?.dashboard);
  const select = document.getElementById("provider-compare-game");
  const comparison = select?.closest?.("details");
  if (comparison) comparison.open = true;
  if (!selection.ref) return selection.reason;
  const panel = document.getElementById("supplier-item-panel");
  if (!panel || !focusCatalogueOffer(data, selection.ref))
    return "Обновите сравнение, затем выберите точный товар снова.";
  panel.scrollIntoView?.({block:"nearest"});
  return "Выберите свою карточку в открытом расчёте. Автоматическая закупка отключена.";
}
