/** Effective rates are entered explicitly. Undated legacy rate values are never used. */
import { esc } from "../core.js?v=264";

const storageKey = "pa.supplierRates.v1";
const currencies = ["USD", "USDT", "IDR", "EUR", "KZT"];
const lifetime = 24 * 60 * 60 * 1000;
export const partnerFees = {
  ogpixelpay: "OGPixelPay", shop2topup: "SHOP2TOPUP", gamesdrop: "GamesDrop", bulkepin: "Bulk Epin",
  steamru: "Steam.ru", gtd: "Game TopUp Distribution", topix: "Topix", digiflazz: "Digiflazz", reloadly: "Reloadly",
};

export function readRates() {
  try {
    const saved = JSON.parse(window.localStorage.getItem(storageKey) || "{}");
    return Object.fromEntries(currencies.filter(code => saved[code]?.source === "manual").map(code => [code, saved[code]]));
  } catch { return {}; }
}
const rates = readRates();
let savedLocally = true;

export function setRate(code, value, now = Date.now()) {
  if (!currencies.includes(code)) return;
  if (Number.isFinite(value) && value > 0) rates[code] = { value, enteredAt: now, source: "manual" };
  else delete rates[code];
  try {
    window.localStorage.setItem(storageKey, JSON.stringify(rates));
    savedLocally = true;
  } catch { savedLocally = false; }
}

function getRate(code, entries, now) {
  if (code === "RUB") return { value: 1, expiry: Infinity };
  if (!currencies.includes(code)) return { issue: `Пересчёт ${code} не поддерживается` };
  const entry = entries[code];
  if (entry?.source !== "manual" || !Number.isFinite(entry.value) || entry.value <= 0
      || !Number.isFinite(entry.enteredAt) || entry.enteredAt > now) return { issue: `Нужен курс ${code} → RUB` };
  const expiry = entry.enteredAt + lifetime;
  if (expiry <= now) return { issue: `Подтвердите курс ${code} заново` };
  return { value: entry.value, expiry };
}

export function renderRates(data, refresh, now) {
  const panel = document.getElementById("supplier-rate-controls");
  if (!panel) return;
  const used = new Set();
  for (const group of data.groups || []) for (const row of group.offers || []) used.add(row.currency);
  for (const row of data.standalone_offers || []) used.add(row.currency);
  for (const rows of Object.values(data.unmatched || {})) for (const row of rows) used.add(row.currency);
  const codes = currencies.filter(code => used.has(code));
  if (panel.dataset.codes !== codes.join(",")) {
    panel.dataset.codes = codes.join(",");
    panel.innerHTML = codes.length ? `<details class="comparison-diagnostics" ${codes.some(code => getRate(code, rates, now).issue) ? "open" : ""}>
      <summary>Фактические курсы пополнения</summary>
      <p class="muted">Введите, сколько рублей обошлась одна единица валюты. Курс действует 24 часа. Сборы, уже включённые в курс, повторно не добавляйте.</p>
      <div class="bulk-form">${codes.map(code => `<div><label class="field-label">₽ за 1 ${code}
        <input id="provider-${code.toLowerCase()}-rub-rate" class="field" type="number" step="any" min="0"
          value="${esc(rates[code]?.value ?? "")}" placeholder="Введите курс"></label>
        <button class="btn btn-quiet" data-rate="${code}">Подтвердить курс</button>
        <div class="muted" data-status="${code}" role="status"></div></div>`).join("")}</div></details>` : "";
    for (const code of codes) {
      const field = document.getElementById(`provider-${code.toLowerCase()}-rub-rate`);
      field.addEventListener("input", () => {
        setRate(code, null);
        refresh();
      });
      panel.querySelector(`[data-rate="${code}"]`).addEventListener("click", () => {
        setRate(code, field.valueAsNumber);
        refresh();
      });
    }
  }
  if (codes.length) {
    const summary = panel.querySelector("summary");
    if (summary) summary.textContent = codes.some(code => getRate(code, rates, now).issue)
      ? "Курс валют · требуется ввод или подтверждение" : "Курс валют · подтверждён";
  }
  for (const code of codes) {
    const { issue } = getRate(code, rates, now);
    const stamp = rates[code]?.enteredAt;
    panel.querySelector(`[data-status="${code}"]`).textContent = [
      issue, Number.isFinite(stamp) && `Введён вручную · ${new Date(stamp).toLocaleString("ru-RU")}`,
      !savedLocally && "Локальное сохранение недоступно",
    ].filter(Boolean).join(" · ");
  }
}

// Prices are per SKU. Apply only extra expenses, then round the total to kopecks.
export function supplierCost(offer, percent = 0, fixed = 0, now = Date.now(), entries = rates) {
  const rate = getRate(offer.currency, entries, now);
  const loaded = Date.parse(offer.cache_loaded_at);
  const observed = offer.partner && offer.updated_at ? Date.parse(offer.updated_at) : loaded;
  const priceExpiry = Math.min(loaded + 1800000, observed + 1800000,
    offer.expires_at ? Date.parse(offer.expires_at) : Infinity);
  const fresh = loaded <= now && observed <= now && priceExpiry > now && offer.cache_fresh === true;
  const priceRub = Number(offer.price) * rate.value;
  const total = Math.round(priceRub * (100 + percent) + fixed * 100) / 100;
  const issue = rate.issue || (!(priceRub > 0 && Number.isFinite(total) && total > 0
    && percent >= 0 && fixed >= 0) ? "Проверьте цену и расходы" : "");
  return { ...offer, priceRub, comparablePrice: issue ? null : total, feeRub: total - priceRub,
    rateIssue: issue, priceExpiry, rateExpiry: rate.expiry, fresh,
    eligible: !issue && fresh && offer.stock_known === true && offer.available === true
      && !offer.preview && !offer.currency_assumed };
}
