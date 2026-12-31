/** Browse reference/standalone prices without making them eligible for ranking. */
import { esc, number } from "../core.js?v=202";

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
    row.region, row.delivery, row.variant, row.source_id, row.activation_country, row.country_compatibility]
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
  const html = groups.filter(group => group.matches.length)
    .map(({ provider, loaded, total, matches, visible }) => {
      const count = narrowed ? `${number(matches.length)} совпадений из ${number(loaded)}` : number(total);
      const coverage = visible.length < matches.length || loaded < total
        ? `<p class="muted">Показано ${number(visible.length)} из ${number(matches.length)} совпадений в загруженной части. Всего без пары: ${number(total)}. Уточните поиск.</p>` : "";
      return `<details class="comparison-diagnostics" open><summary>${esc(provider)} · отдельные цены (${count})</summary>${coverage}<div class="comparison-reference-list">${visible.map(row =>
        `<article class="comparison-reference-row"><div><strong>${esc(row.title || row.nominal)}</strong><div class="compare-offer-meta">${esc(labels.regionLabel(row.region))} · ${esc(labels.deliveryLabel(row.delivery))} · ${esc(labels.stockLabel(row))}</div></div><div class="reference-price">${labels.referenceTotal(provider, row)}<div class="compare-offer-sub">${esc(labels.apiPrice(row))}</div></div><details class="compare-reasons"><summary>Детали цены</summary><div class="compare-offer-sub">${labels.unmatchedPrice(provider, row)} · ${esc(labels.priceBasis(row))} · ${esc(row.reason)}${row.category ? " · " + esc(row.category) : ""}${row.source_id ? " · SKU: " + esc(row.source_id) : ""}${labels.activationLabel(row) ? " · " + esc(labels.activationLabel(row)) : ""}</div></details></article>`).join("")}</div></details>`;
    }).join("");
  return { hasMatches, html: html + (narrowed && truncated
    ? '<p class="muted">Поиск охватывает до 40 сохранённых отдельных предложений каждого поставщика, не весь его каталог.</p>' : "") };
}
