/** Two most recent observed native prices, device-local and scoped to the owner/store.
 * No timer, network request, or inferred price; never participates in ranking.
 */
const storageKey = "pa.supplierPriceObservations.v1";
const ttl = 7 * 24 * 60 * 60 * 1000;
const quoteTtl = 30 * 60 * 1000;
const limit = 300;
const validScope = value => /^v1-[a-f0-9]{64}$/.test(value || "");
const validRef = value => /^v1-[a-f0-9]{64}$/.test(value || "");
const currencyOK = value => /^(RUB|USD|USDT|IDR|EUR|KZT)$/.test(value || "");
function canonicalPrice(value) {
  const text = String(value ?? "");
  if (!/^\d{1,13}(?:\.\d{1,12})?$/.test(text) || !(Number(text) > 0)) return null;
  const [whole, fraction = ""] = text.split(".");
  const tail = fraction.replace(/0+$/, "");
  return whole.replace(/^0+(?=\d)/, "") + (tail ? "." + tail : "");
}
function direction(a, b) {
  const [aw, af = ""] = a.split("."), [bw, bf = ""] = b.split(".");
  if (aw.length !== bw.length) return aw.length > bw.length ? "up" : "down";
  const left = aw + af.padEnd(12, "0"), right = bw + bf.padEnd(12, "0");
  return left > right ? "up" : "down";
}
function observedOffer(row, data, now) {
  const stat = data.stats?.[row.provider];
  if (!validRef(row.link_ref) || !stat || stat.sync_status !== "ok" || !(stat.connected || stat.available)
    || row.cache_fresh !== true || row.stock_known !== true || row.available !== true
    || row.preview || row.currency_assumed || !currencyOK(row.currency)) return null;
  const loaded = Date.parse(row.cache_loaded_at);
  const observed = row.partner && row.updated_at ? Date.parse(row.updated_at) : loaded;
  const expires = row.expires_at ? Date.parse(row.expires_at) : Infinity;
  if (!(loaded <= now && observed <= now && now - loaded < quoteTtl
    && now - observed < quoteTtl && expires > now)) return null;
  const price = canonicalPrice(row.price);
  return price ? { ref: row.link_ref, price, currency: row.currency, at: observed } : null;
}
function validRecord(record, now) {
  return record && validScope(record.scope) && validRef(record.ref) && currencyOK(record.currency)
    && typeof record.price === "string" && canonicalPrice(record.price) === record.price && Number.isFinite(record.at)
    && record.at <= now && now - record.at < ttl
    && (record.previous === null || (record.previous && typeof record.previous.price === "string" && canonicalPrice(record.previous.price) === record.previous.price
      && Number.isFinite(record.previous.at) && record.previous.at < record.at));
}
export function observeSupplierPrices(data, now = Date.now(), storage = null) {
  const result = new Map();
  const scope = data.item_scope;
  if (!validScope(scope)) return result;
  try { storage ||= globalThis.window?.localStorage; } catch { return result; }
  if (!storage) return result;
  let saved = [], dirty = false;
  try {
    const raw = JSON.parse(storage.getItem(storageKey) || "[]");
    if (Array.isArray(raw)) {
      saved = raw.slice(0, limit).filter(row => validRecord(row, now));
      dirty = saved.length !== raw.length;
    }
  } catch { /* unavailable device storage */ }
  const keyOf = (row) => row.scope + ":" + row.ref;
  const cache = new Map(saved.map(row => [keyOf(row), row]));
  const observations = [...(data.groups || []).flatMap(group => group.offers || []), ...(data.standalone_offers || [])]
    .map(row => observedOffer(row, data, now)).filter(Boolean);
  for (const quote of observations) {
    const key = scope + ":" + quote.ref;
    let record = cache.get(key);
    if (!record || quote.at > record.at) {
      const previous = record?.currency === quote.currency && now - record.at < ttl
        ? { at: record.at, price: record.price } : null;
      record = { scope, ...quote, previous };
      cache.set(key, record);
      dirty = true;
    }
    // A stale/replayed or conflicting timestamp cannot become a new observation.
    if (record.at !== quote.at || record.price !== quote.price || record.currency !== quote.currency
      || !record.previous || record.previous.price === record.price || now - record.previous.at >= ttl) continue;
    result.set(quote.ref, { previousPrice: record.previous.price, previousAt: record.previous.at,
      currency: quote.currency, direction: direction(record.price, record.previous.price) });
  }
  if (dirty) {
    const records = [...cache.values()].sort((a, b) => b.at - a.at).slice(0, limit);
    try { storage.setItem(storageKey, JSON.stringify(records)); } catch { /* current quote still valid */ }
  }
  return result;
}
export function priceChangeLabel(change) {
  if (!change) return "";
  const when = new Date(change.previousAt).toLocaleString("ru-RU");
  return `Цена ${change.direction === "up" ? "выше" : "ниже"} · предыдущая проверка на этом устройстве: ${change.previousPrice} ${change.currency} (${when})`;
}
