/** Browse reference/standalone prices without making them eligible for ranking. */
import { esc, number } from "../core.js?v=202";

export function referenceRegions(data) {
  return Object.values(data.unmatched || {}).flatMap(rows =>
    Array.isArray(rows) ? rows.map(row => row.region).filter(Boolean) : []);
}

export function filterReferenceOffers(data, filters) {
  if (filters.status === "confirmed") return [];
  const search = String(filters.search || "").trim().toLocaleLowerCase();
  const singleField = (value, filter) => !filter || filter === "all"
    || (filter === "unknown" ? !value : value === filter);
  return Object.entries(data.unmatched || {}).filter(([, rows]) => Array.isArray(rows) && rows.length)
    .map(([provider, rows]) => {
      const matches = rows.filter(row => {
        if (!singleField(row.region, filters.region) || !singleField(row.delivery, filters.delivery)
            || !singleField(row.product_type, filters.type)) return false;
        return !search || [provider, data.game, row.title, row.nominal, row.category, row.product_type,
          row.region, row.delivery, row.variant, row.source_id, row.activation_country, row.country_compatibility].join(" ").toLocaleLowerCase().includes(search);
      });
      return { provider, loaded: rows.length, total: Number(data.stats?.[provider]?.unpaired_candidates) || rows.length,
        matches, visible: matches.slice(0, 10) };
    });
}

export function renderReferenceOffers(data, filters, labels) {
  const groups = filterReferenceOffers(data, filters);
  const narrowed = Boolean(filters.search || [filters.region, filters.delivery, filters.type]
    .some(value => value && value !== "all"));
  const hasMatches = groups.some(group => group.matches.length);
  const truncated = groups.some(group => group.total > group.loaded);
  const html = groups.filter(group => group.matches.length)
    .map(({ provider, loaded, total, matches, visible }) => {
      const count = narrowed ? `${number(matches.length)} совпадений из ${number(loaded)}` : number(total);
      const coverage = visible.length < matches.length || loaded < total
        ? `<p class="muted">Показано ${number(visible.length)} из ${number(matches.length)} совпадений в загруженной части. Всего без пары: ${number(total)}. Уточните поиск.</p>` : "";
      return `<details class="comparison-diagnostics"${narrowed ? " open" : ""}><summary>${esc(provider)}: отдельные товары без пары (${count})</summary>${coverage}<ul>${visible.map(row =>
        `<li><strong>${esc(row.title || row.nominal)}</strong> · ${esc(labels.apiPrice(row))} · ${labels.unmatchedPrice(provider, row)} ${esc(labels.priceBasis(row))}${row.basis ? ` · ${esc(row.category)} · ${esc(row.source_id)} · ${esc(labels.stockLabel(row))}` : ""} — ${esc(row.reason)}${row.region ? ` · ${esc(labels.regionLabel(row.region))}` : ""}${row.delivery ? ` · ${esc(labels.deliveryLabel(row.delivery))}` : ""}${labels.activationLabel(row) ? " · " + esc(labels.activationLabel(row)) : ""}</li>`).join("")}</ul></details>`;
    }).join("");
  return { hasMatches, html: html + (narrowed && truncated
    ? '<p class="muted">Поиск охватывает до 40 сохранённых отдельных предложений каждого поставщика, не весь его каталог.</p>' : "") };
}
