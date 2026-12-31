/** Browse reference/standalone prices without making them eligible for ranking. */
import { topupGameCode, topupRouteLabel } from "./supplier_route_label.js?v=258";
import { esc, number } from "../core.js?v=202";

const topupFieldLabels = new Map([
  ["userid", "ID игрока"], ["serverid", "ID сервера"], ["charname", "имя персонажа"]
]);

export function renderTopupRequirements(provider, row, vouchers) {
  if (provider !== "G2Bulk" || vouchers || row.product_type === "gift_card" || row.delivery !== "direct_topup") return "";
  const info = row.topup_info;
  if (!Array.isArray(info?.fields) || !info.fields.length || !info.fields.every(key => topupFieldLabels.has(key))) {
    return '<div class="compare-offer-sub">Требования к пополнению не подтверждены.</div>';
  }
  const fields = info.fields.map(key => topupFieldLabels.get(key)).join(", ");
  const note = typeof info.notes === "string" ? info.notes.trim().slice(0, 240) : "";
  return `<div class="compare-offer-sub">Для пополнения нужны: ${fields}.</div>
    ${note ? `<div class="compare-offer-sub">Примечание поставщика: ${esc(note)}</div>` : ""}`;
}

export function referenceRegions(data) {
  return Object.values(data.unmatched || {}).flatMap(rows =>
    Array.isArray(rows) ? rows.map(row => row.region).filter(Boolean) : []);
}

// Use structured catalogue metadata, never guess quantities from names or prices.
export function quantityKey(row) {
  return row.quantity != null && String(row.quantity).trim() && row.unit
    ? JSON.stringify([String(row.unit), String(row.quantity)]) : "";
}
export function offerMatches(row, filters) {
  const singleField = (value, filter) => !filter || filter === "all"
    || (filter === "unknown" ? !value : value === filter);
  const stock = row.stock_mode === "on_demand" ? "on_demand"
    : !row.stock_known ? "unknown" : row.available ? "available" : "out";
  if (!singleField(row.region, filters.region) || !singleField(row.delivery, filters.delivery)
      || !singleField(row.product_type, filters.type) || !singleField(row.provider, filters.provider)
      || !singleField(quantityKey(row), filters.quantity)
      || (filters.stock && filters.stock !== "all" && stock !== filters.stock)) return false;
  const search = String(filters.search || "").trim().toLocaleLowerCase();
  return !search || [row.provider, row.game, row.title, row.nominal, row.category, row.product_type,
    row.region, row.delivery, row.variant, row.source_id, topupGameCode(row), row.activation_country, row.country_compatibility]
    .join(" ").toLocaleLowerCase().includes(search);
}
export function filterReferenceOffers(data, filters) {
  if (filters.status === "confirmed") return [];
  return Object.entries(data.unmatched || {}).filter(([, rows]) => Array.isArray(rows) && rows.length)
    .map(([provider, rows]) => {
      const matches = rows.filter(row => offerMatches({...row, provider, game: data.game}, filters));
      return { provider, loaded: rows.length, total: Number(data.stats?.[provider]?.unpaired_candidates) || rows.length,
        matches, visible: matches.slice(0, 10) };
    });
}

export function renderReferenceOffers(data, filters, labels) {
  const groups = filterReferenceOffers(data, filters);
  const narrowed = Boolean(filters.search || [filters.region, filters.delivery, filters.type, filters.quantity, filters.provider, filters.stock]
    .some(value => value && value !== "all"));
  const hasMatches = groups.some(group => group.matches.length);
  const truncated = groups.some(group => group.total > group.loaded);
  const previewReason = row => row.preview && typeof row.reason === "string" ? row.reason.trim() : "";
  const explain = row => {
    if (!row.region) return "Уточните регион у поставщика.";
    if (!row.delivery) return "Уточните способ выдачи.";
    if (row.country_compatibility === "blocked") return "Выберите другую страну активации.";
    if (!row.stock_known || !row.available) return "Уточните наличие у поставщика.";
    if (previewReason(row)) return previewReason(row);
    return "Нет проверенной пары. Сверьте условия у поставщика.";
  };
  const html = groups.filter(group => group.matches.length)
    .map(({ provider, loaded, total, matches, visible }) => {
      const count = narrowed ? `${number(matches.length)} совпадений из ${number(loaded)}` : number(total);
      const coverage = visible.length < matches.length || loaded < total
        ? `<p class="muted">Показано ${number(visible.length)} из ${number(matches.length)} совпадений в загруженной части. Всего без пары: ${number(total)}. Уточните поиск.</p>` : "";
      return `<details class="comparison-diagnostics" open><summary>${esc(provider)} · справочно (${count})</summary>${coverage}<div class="comparison-reference-list">${visible.map(row => {
        const route = topupRouteLabel({ ...row, provider });
        return `<article class="comparison-reference-row"><div><strong>${esc(row.title || row.nominal)}</strong><div class="compare-offer-meta">${esc(labels.regionLabel(row.region))} · ${esc(labels.deliveryLabel(row.delivery))} · ${esc(labels.stockLabel(row))}</div><div class="compare-offer-sub">${esc(explain(row))}</div>${previewReason(row) && previewReason(row) !== explain(row) ? `<div class="compare-offer-sub">${esc(previewReason(row))}</div>` : ""}${route ? `<div class="compare-offer-sub">${esc(route)}</div>` : ""}${renderTopupRequirements(provider, row, data.vouchers)}</div><div class="reference-price">${labels.referenceTotal(provider, row)}<div class="compare-offer-sub">${esc(labels.apiPrice(row))}</div></div><details class="compare-reasons"><summary>Детали цены</summary><div class="compare-offer-sub">${labels.unmatchedPrice(provider, row)} · ${esc(labels.priceBasis(row))}${!previewReason(row) && row.reason ? " · " + esc(row.reason) : ""}${row.category ? " · " + esc(row.category) : ""}${row.source_id && !route ? " · SKU: " + esc(row.source_id) : ""}${labels.activationLabel(row) ? " · " + esc(labels.activationLabel(row)) : ""}</div></details></article>`; }).join("")}</div></details>`;
    }).join("");
  return { hasMatches, html: html + (narrowed && truncated
    ? '<p class="muted">Поиск охватывает до 40 сохранённых отдельных предложений каждого поставщика, не весь его каталог.</p>' : "") };
}

export function comparisonFilters(data, allPairs, state, game, regionLabel) {
  const search = String(state.providerComparisonSearch || "").trim().toLocaleLowerCase();
  const statusFilter = state.providerComparisonStatus || "all";
  const typeFilter = state.providerComparisonType || "all";
  const deliveryFilter = state.providerComparisonDelivery || "all";
  const selector = document.getElementById("provider-comparison-region");
  if (selector?.options) {
    selector.dataset.game = game;
    const regions = [...new Set([...allPairs.flatMap(pair => pair.offers.map(offer => offer.region)), ...referenceRegions(data)]
      .filter(code => code && code !== "all" && code !== "unknown"))].sort();
    selector.innerHTML = data.vouchers
      ? '<option value="all">Все страны</option><option value="unknown">Не указан</option>' + regions.map(code => `<option>${esc(code)}</option>`).join("")
      : '<option value="all">Все регионы</option><option value="unknown">Не указан</option>' +
        regions.map(code => `<option value="${esc(code)}">${esc(regionLabel(code))}</option>`).join("");
    const retained = state.providerComparisonRegion || "all";
    selector.value = ["all", "unknown", ...regions].includes(retained) ? retained : (state.providerComparisonRegion = "all");
  }
  const rowCatalog = [
    ...allPairs.flatMap(pair => pair.offers.map(offer => ({...pair, ...offer}))),
    ...Object.entries(data.unmatched || {}).flatMap(([provider, rows]) =>
      (Array.isArray(rows) ? rows : []).map(row => ({...row, provider})))
  ];
  const options = (id, stateKey, values, label) => {
    const control = document.getElementById(id);
    const selected = state[stateKey] || "all";
    if (!control?.options) return selected;
    control.innerHTML = '<option value="all">' + esc(label) + '</option>' +
      [...values].map(([key, name]) => `<option value="${esc(key)}">${esc(name)}</option>`).join("");
    control.value = selected;
    if (selected !== "all" && !values.has(selected)) control.value = state[stateKey] = "all";
    return control.value || "all";
  };
  const quantities = new Map();
  for (const row of rowCatalog) {
    const key = quantityKey(row);
    if (key) quantities.set(key, row.nominal || `${row.quantity} ${row.unit}`);
  }
  const sortedQuantities = new Map([...quantities].sort(([a, x], [b, y]) =>
    x.localeCompare(y, "ru", {numeric: true})));
  if (rowCatalog.some(row => !quantityKey(row))) sortedQuantities.set("unknown", "Не указан");
  const providers = new Map([...new Set(rowCatalog.map(row => row.provider).filter(Boolean))].sort().map(name => [name, name]));
  return {search, status: statusFilter, type: typeFilter,
    delivery: deliveryFilter, region: state.providerComparisonRegion || "all",
    quantity: options("provider-comparison-quantity", "providerComparisonQuantity", sortedQuantities, "Все"),
    provider: options("provider-comparison-provider", "providerComparisonProvider", providers, "Все поставщики"),
    stock: state.providerComparisonStock || "all"};
}

export function filterComparisonPairs(allPairs, filters) {
  return allPairs.filter(pair => {
    return !(filters.status === "confirmed" && !pair.confirmed)
      && !(filters.status === "preview" && pair.confirmed);
  }).map(pair => {
    const offers = pair.offers.filter(offer => offerMatches({...pair, ...offer}, filters));
    // Do not present the original group's winner or savings as a filtered result.
    return offers.length === pair.offers.length ? pair
      : {...pair, offers, filtered: true, priceComparable: false};
  }).filter(pair => pair.offers.length);
}
