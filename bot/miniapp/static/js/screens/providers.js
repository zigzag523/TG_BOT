/** Каталоги поставщиков (YuPay, FoxReload, ReSellCodes, G2Bulk) и сравнение закупок.
 *
 * Вынесено из монолитного app.js (P1-05); поведение не менялось.
 */
import { referenceRegions, renderReferenceOffers, offerMatches, quantityKey } from "./supplier_reference.js?v=221";
import { observeSupplierPrices, priceChangeLabel } from "./supplier_price_history.js?v=221";
import { renderItemPanel } from "./supplier_item.js?v=221";
import { partnerFees, renderRates, supplierCost } from "./supplier_cost.js?v=221";
import { api, bindProviderPager, esc, number, providerPage, providerComparePrefs, state } from "../core.js?v=202";
import { activationLabel, bindPartners, partnerControls, mountPartnerControls } from "./partner_controls.js?v=223";

export async function loadYuPayCatalog(forceRefresh = false) {
  const box = document.getElementById("yupay-catalog-box"); if (!box) return;
  box.innerHTML = `<div class="loader"></div><div class="muted">${forceRefresh ? "Обновляем цены YuPay…" : "Загружаем сохранённый каталог YuPay…"}</div>`;
  try {
    const data = await api(`/api/plugins/yupay/catalog${forceRefresh ? "?refresh=1" : ""}`);
    state.yupayCatalog = data;
    renderYuPayCatalog();
    loadSupplierComparison(true);
  } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

export function renderYuPayCatalog() {
  const box = document.getElementById("yupay-catalog-box");
  const data = state.yupayCatalog;
  if (!box || !data) return;
  const sync = data.sync || {};
  const syncStatus = sync.status === "error"
    ? `<div class="error-panel">Последнее обновление не удалось (${esc(sync.last_error_code || "ошибка API")}). Показаны сохранённые цены последней успешной синхронизации.</div>`
    : `<div class="muted">${sync.last_success_at ? `Последняя успешная синхронизация: ${esc(sync.last_success_at)}` : "Каталог получен; время синхронизации не указано."}</div>`;
  const brands = Array.isArray(data.brands) ? data.brands : [];
  const gameSelect = document.getElementById("yupay-game");
  const productSelect = document.getElementById("yupay-product");
  const gameNames = [...new Set(brands.map(brand => String(brand.name || brand.slug || "").trim()).filter(Boolean))].sort((a,b) => a.localeCompare(b));
  if (gameSelect) {
    const wanted = state.yupayGame && gameNames.includes(state.yupayGame) ? state.yupayGame : "";
    state.yupayGame = wanted;
    gameSelect.innerHTML = `<option value="">Все игры</option>${gameNames.map(name => `<option value="${esc(name)}">${esc(name)}</option>`).join("")}`;
    gameSelect.value = wanted;
  }
  const selectedBrands = state.yupayGame ? brands.filter(brand => String(brand.name || brand.slug || "") === state.yupayGame) : brands;
  const products = [];
  for (const brand of selectedBrands) for (const product of (brand.products || [])) {
    products.push({ brand, product, key: `${brand.name || brand.slug}::${product.name || product.slug || ""}` });
  }
  const productNames = [...new Set(products.map(row => String(row.product.name || row.product.slug || "").trim()).filter(Boolean))].sort((a,b) => a.localeCompare(b));
  if (productSelect) {
    const wanted = state.yupayProduct && productNames.includes(state.yupayProduct) ? state.yupayProduct : "";
    state.yupayProduct = wanted;
    productSelect.disabled = !productNames.length;
    productSelect.innerHTML = `<option value="">Все подкатегории</option>${productNames.map(name => `<option value="${esc(name)}">${esc(name)}</option>`).join("")}`;
    productSelect.value = wanted;
  }
  const needle = (document.getElementById("yupay-filter")?.value || "").trim().toLocaleLowerCase();
  const rows = [];
  for (const { brand, product } of products) {
    const productName = String(product.name || product.slug || "");
    if (state.yupayProduct && productName !== state.yupayProduct) continue;
    for (const sku of (product.skus || [])) {
      const searchable = [brand.name, brand.slug, product.name, product.slug, sku.name, sku.sku_code, sku.kind].join(" ").toLocaleLowerCase();
      if (needle && !searchable.includes(needle)) continue;
      rows.push({ game: brand.name || brand.slug, product: product.name || product.slug, sku: sku.name || sku.sku_code,
        price: sku.price_usd != null ? `$${sku.price_usd}` : sku.unit_price_usd != null ? `$${sku.unit_price_usd} / ${sku.unit || "ед."}` : "—",
        stock: sku.stock == null ? "не учитывается" : String(sku.stock), kind: sku.kind || "—" });
    }
  }
  rows.sort((a,b) => a.game.localeCompare(b.game) || a.product.localeCompare(b.product) || a.sku.localeCompare(b.sku));
  const page = providerPage(rows, "yupay", 30);
  box.innerHTML = `${syncStatus}<div class="muted">Игр: ${gameNames.length} · подкатегорий: ${productNames.length} · найдено SKU: ${rows.length}. Цены USD, по твоему аккаунту YuPay.</div><div class="table-wrap"><table><thead><tr><th>Игра</th><th>Товар / подкатегория</th><th>Номинал</th><th>Цена</th><th>Остаток</th><th>Тип</th></tr></thead><tbody>${page.items.map(row => `<tr><td>${esc(row.game)}</td><td>${esc(row.product)}</td><td>${esc(row.sku)}</td><td><strong>${esc(row.price)}</strong></td><td>${esc(row.stock)}</td><td>${esc(row.kind)}</td></tr>`).join("") || `<tr><td colspan="6">Ничего не найдено.</td></tr>`}</tbody></table></div>${page.footer}`;
  bindProviderPager(box, "yupay", page, renderYuPayCatalog);
}

export async function loadFoxReloadCategories(forceRefresh = false) {
  const box = document.getElementById("foxreload-catalog-box");
  const game = document.getElementById("foxreload-game")?.value;
  const select = document.getElementById("foxreload-category");
  const refresh = document.getElementById("foxreload-refresh");
  if (!box || !game || !select) return;
  state.foxreloadCategory = null;
  state.foxreloadCatalog = null;
  box.innerHTML = `<div class="loader"></div><div class="muted">Загружаем категории ${esc(game)}…</div>`;
  select.disabled = true;
  select.innerHTML = `<option value="">Загружаем категории…</option>`;
  if (refresh) refresh.disabled = true;
  try {
    const query = new URLSearchParams({ game });
    if (forceRefresh) query.set("refresh", "1");
    const data = await api(`/api/plugins/foxreload/catalog?${query.toString()}`);
    state.foxreloadCategories = Array.isArray(data.categories) ? data.categories : [];
    if (!state.foxreloadCategories.length) {
      select.innerHTML = `<option value="">Категории не найдены</option>`;
      box.innerHTML = `<div class="muted">FoxReload не вернул доступные категории для ${esc(game)}.</div>`;
      return;
    }
    select.innerHTML = `<option value="">Выбери подкатегорию…</option>${state.foxreloadCategories.map(category => `<option value="${esc(category.id)}">${esc(category.path || category.name)}</option>`).join("")}`;
    select.disabled = false;
    box.innerHTML = `<div class="metric-row"><span>Игра</span><strong>${esc(game)}</strong></div><div class="metric-row"><span>Категорий</span><strong>${number(state.foxreloadCategories.length)}</strong></div><div class="muted">Выбери подкатегорию, чтобы загрузить только её товары и актуальные цены.</div>`;
  } catch (error) {
    select.innerHTML = `<option value="">Ошибка загрузки</option>`;
    box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`;
  } finally {
    if (refresh) refresh.disabled = !game;
  }
}

export async function loadFoxReloadCatalog(forceRefresh = false) {
  const box = document.getElementById("foxreload-catalog-box");
  const categoryId = state.foxreloadCategory || document.getElementById("foxreload-category")?.value;
  const refresh = document.getElementById("foxreload-refresh");
  if (!box || !categoryId) return;
  box.innerHTML = `<div class="loader"></div><div class="muted">Загружаем товары выбранной категории FoxReload…</div>`;
  if (refresh) refresh.disabled = true;
  try {
    const query = forceRefresh ? "?refresh=1" : "";
    state.foxreloadCatalog = await api(`/api/plugins/foxreload/catalog/${encodeURIComponent(categoryId)}/products${query}`);
    const rows = (state.foxreloadCatalog.products || []).map(product => ({ ...product, _pa_category_id: categoryId }));
    const seen = new Set(state.foxreloadLoadedProducts.map(row => `${row._pa_category_id}:${row.id || row.slug}`));
    for (const row of rows) if (!seen.has(`${row._pa_category_id}:${row.id || row.slug}`)) state.foxreloadLoadedProducts.push(row);
    renderFoxReloadCatalog();
    loadSupplierComparison(true);
  } catch (error) {
    box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`;
  } finally {
    if (refresh) refresh.disabled = false;
  }
}

export function renderFoxReloadCatalog() {
  const box = document.getElementById("foxreload-catalog-box"), data = state.foxreloadCatalog;
  if (!box || !data) return;
  const sync = data.sync || {};
  const syncStatus = sync.status === "error"
    ? `<div class="error-panel">Обновление не удалось (${esc(sync.last_error_code || "ошибка API")}). Ниже может быть показан предыдущий снимок.</div>`
    : `<div class="muted">${sync.last_success_at ? `Последняя успешная синхронизация: ${esc(sync.last_success_at)}` : "Каталог получен."}</div>`;
  const needle = (document.getElementById("foxreload-filter")?.value || "").trim().toLocaleLowerCase();
  const rows = (data.products || []).filter(product => {
    const searchable = [product._pa_game, product._pa_category, product.name, product.slug, product.deliveryType,
      JSON.stringify(product.attributes || {}), product.description].join(" ").toLocaleLowerCase();
    return !needle || searchable.includes(needle);
  });
  const page = providerPage(rows, "foxreload", 30);
  const stockText = value => value == null ? "неизвестно" : String(value);
  box.innerHTML = `${syncStatus}<div class="muted">Товаров: ${rows.length} из ${esc(data.product_count ?? rows.length)} · валюта запроса RUB. Регион / режим должны быть явно указаны в категории или атрибутах.</div><div class="table-wrap"><table><thead><tr><th>Игра</th><th>Товар / подкатегория</th><th>Цена</th><th>Остаток</th><th>Выдача</th><th>Атрибуты</th></tr></thead><tbody>${page.items.map(product => {
    const attrs = product.attributes && typeof product.attributes === "object" ? JSON.stringify(product.attributes, null, 2) : "—";
    const price = product.price == null ? "—" : `${product.price} ${product.currency || "RUB"}`;
    return `<tr><td>${esc(product._pa_game || "—")}</td><td>${esc(product.name || product.slug || product.id || "—")}<br><span class="muted">${esc(product._pa_category || "")}</span></td><td><strong>${esc(price)}</strong></td><td>${esc(stockText(product.quantity))}</td><td>${esc(product.deliveryType || "—")}</td><td><details class="provider-attrs"><summary>Поля товара</summary><pre>${esc(attrs)}</pre></details></td></tr>`;
  }).join("") || `<tr><td colspan="6">Ничего не найдено. Возможно, поставщик не открыл нужные категории этому аккаунту.</td></tr>`}</tbody></table></div>${page.footer}`;
  bindProviderPager(box, "foxreload", page, renderFoxReloadCatalog);
}

export async function loadReSellCodesCategories(forceRefresh = false) {
  const box = document.getElementById("resellcodes-catalog-box");
  const game = document.getElementById("resellcodes-game")?.value;
  const family = document.getElementById("resellcodes-family")?.value || "topups";
  const select = document.getElementById("resellcodes-category");
  const refresh = document.getElementById("resellcodes-refresh");
  if (!box || !game || !select) return;
  state.resellcodesCategory = null;
  state.resellcodesOffers = null;
  state.resellcodesCategories = [];
  box.innerHTML = `<div class="loader"></div><div class="muted">Загружаем только категории ${esc(game)}…</div>`;
  select.disabled = true;
  select.innerHTML = `<option value="">Загружаем категории…</option>`;
  if (refresh) refresh.disabled = true;
  try {
    const query = new URLSearchParams({ game, family });
    if (forceRefresh) query.set("refresh", "1");
    const data = await api(`/api/plugins/resellcodes/catalog?${query.toString()}`);
    state.resellcodesCategories = Array.isArray(data.categories) ? data.categories : [];
    state.resellcodesOffers = null;
    state.resellcodesCategory = null;
    if (!state.resellcodesCategories.length) {
      select.innerHTML = `<option value="">Категории не найдены</option>`;
      box.innerHTML = `<div class="muted">У ReSellCodes не найдено доступных категорий для ${esc(game)}. Проверь доступ к каталогу в кабинете поставщика.</div>`;
      return;
    }
    select.innerHTML = `<option value="">Выбери регион / режим выдачи…</option>${state.resellcodesCategories.map(category => {
      const label = [category.name, category.region, category.variant].filter(Boolean).join(" · ");
      return `<option value="${esc(category.category_id)}">${esc(label)}</option>`;
    }).join("")}`;
    select.disabled = false;
    box.innerHTML = `<div class="metric-row"><span>Игра</span><strong>${esc(game)}</strong></div><div class="metric-row"><span>Подкатегорий</span><strong>${number(state.resellcodesCategories.length)}</strong></div><div class="muted">Выбери подкатегорию, чтобы загрузить её номиналы и персональные цены USD. Регионы и Auto/Fast остаются раздельными.</div>`;
  } catch (error) {
    select.innerHTML = `<option value="">Ошибка загрузки категорий</option>`;
    box.innerHTML = `<div class="error-panel">${esc(error.message)}<br><span class="muted">Проверь /me (кнопка «Профиль»), баланс и лимиты API. Каталог загружается по одной выбранной игре, а не целиком.</span></div>`;
  } finally {
    if (refresh) refresh.disabled = !game;
  }
}

export async function loadReSellCodesOffers(forceRefresh = false) {
  const box = document.getElementById("resellcodes-catalog-box");
  const categoryId = state.resellcodesCategory || document.getElementById("resellcodes-category")?.value;
  const family = document.getElementById("resellcodes-family")?.value || "topups";
  const refresh = document.getElementById("resellcodes-refresh");
  if (!box || !categoryId) return;
  box.innerHTML = `<div class="loader"></div><div class="muted">Загружаем номиналы выбранной подкатегории…</div>`;
  if (refresh) refresh.disabled = true;
  try {
    const query = new URLSearchParams({ family });
    if (forceRefresh) query.set("refresh", "1");
    state.resellcodesOffers = await api(`/api/plugins/resellcodes/catalog/${encodeURIComponent(categoryId)}/offers?${query.toString()}`);
    const category = state.resellcodesOffers.category || {};
    const offers = (state.resellcodesOffers.offers || []).map(offer => ({ ...offer, category, family }));
    const seen = new Set(state.resellcodesLoadedOffers.map(row => `${row.family}:${row.category?.category_id}:${row.offer_id}`));
    for (const offer of offers) {
      const key = `${offer.family}:${offer.category?.category_id}:${offer.offer_id}`;
      if (!seen.has(key)) state.resellcodesLoadedOffers.push(offer);
    }
    renderReSellCodesCatalog();
    loadSupplierComparison(true);
  } catch (error) {
    box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`;
  } finally {
    if (refresh) refresh.disabled = false;
  }
}

export function renderReSellCodesCatalog() {
  const box = document.getElementById("resellcodes-catalog-box"), data = state.resellcodesOffers;
  if (!box || !data) return;
  const allRows = Array.isArray(data.offers) ? data.offers : [];
  const category = data.category || {};
  const needle = (document.getElementById("resellcodes-offers-search")?.value ?? state.resellcodesOffersSearch).trim().toLocaleLowerCase();
  state.resellcodesOffersSearch = needle;
  const rows = allRows.filter(offer => [offer.name, offer.offer_id, offer.price_usd, offer.region, offer.variant]
    .join(" ").toLocaleLowerCase().includes(needle));
  const page = providerPage(rows, "resellcodes-offers", 25);
  box.innerHTML = `<div class="metric-row"><span><strong>${esc(category.game || "Roblox")}</strong><br><span class="muted">${esc(category.name || category.category_id || "Категория")}</span></span><span class="tag good">${esc(category.region || "Регион в API не указан")} · ${esc(category.variant || category.fulfillment_type || "—")}</span></div><div class="muted">Номиналов: ${number(rows.length)} из ${number(allRows.length)} · валюта USD · способ выдачи: ${esc(category.fulfillment_type || "—")}</div>${data.stale ? `<div class="error-panel">Показан предыдущий снимок: последнее обновление завершилось ошибкой.</div>` : ""}<div class="comparison-filterbar"><label class="field-label">Поиск по номиналу или ID<input id="resellcodes-offers-search" class="field" maxlength="80" value="${esc(needle)}" placeholder="60 UC, 325 Diamonds…"></label><button class="btn btn-quiet" id="resellcodes-offers-apply">Найти</button></div><div class="provider-offer-list">${page.items.map(offer => `<article class="provider-offer-card"><div class="provider-offer-head"><strong>${esc(offer.name || "Номинал без названия")}</strong><strong class="provider-offer-price">$${esc(offer.price_usd ?? "—")}</strong></div><div class="provider-offer-meta"><span>Остаток: ${offer.stock == null ? "неизвестен" : esc(offer.stock)}</span><span>ID: ${esc(offer.offer_id || "—")}</span></div></article>`).join("") || `<div class="empty-state">По этому поиску номиналы не найдены.</div>`}</div>${page.footer}<div class="muted">Покупки не выполняются — каталог доступен только для чтения.</div>`;
  document.getElementById("resellcodes-offers-apply")?.addEventListener("click", () => {
    state.resellcodesOffersSearch = document.getElementById("resellcodes-offers-search")?.value.trim() || "";
    state.providerPages["resellcodes-offers"] = 1;
    renderReSellCodesCatalog();
  });
  document.getElementById("resellcodes-offers-search")?.addEventListener("keydown", event => {
    if (event.key === "Enter") { event.preventDefault(); document.getElementById("resellcodes-offers-apply")?.click(); }
  });
  bindProviderPager(box, "resellcodes-offers", page, renderReSellCodesCatalog);
}

export function normalizeProviderGame(value) {
  const text = String(value || "").toLocaleLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
  if (text.includes("pubg mobile") || text === "pubgm") return "PUBG Mobile";
  if (text.includes("mobile legends") || text === "mlbb") return "Mobile Legends";
  if (text.includes("free fire") || text.includes("freefire")) return "Free Fire";
  if (text.includes("roblox")) return "Roblox";
  if (text.includes("genshin")) return "Genshin Impact";
  return "";
}

export function parseProviderNominal(value) {
  const text = String(value || "").toLocaleLowerCase().replace(/,/g, ".");
  const match = text.match(/(\d+(?:\.\d+)?)\s*(uc|diamonds?|gems?|robux|genesis\s*crystals?|crystals?)(?![a-z])/i)
    || text.match(/(uc|diamonds?|gems?|robux|genesis\s*crystals?|crystals?)\s*(\d+(?:\.\d+)?)/i);
  if (!match) return null;
  const valuePart = /^\d/.test(match[1]) ? match[1] : match[2];
  const unitPart = /^\d/.test(match[1]) ? match[2] : match[1];
  const unit = unitPart.replace(/\s+/g, "").replace(/diamonds?/, "diamond").replace(/gems?/, "gem").replace(/crystals?/, "crystal");
  return `${String(Number(valuePart))}:${unit}`;
}

export function detectProviderRegion(value) {
  const text = String(value || "").toLocaleLowerCase();
  const aliases = [
    ["GLOBAL", /\b(global|worldwide|global server)\b/],
    ["EUROPE", /\b(europe|european|eu)\b/],
    ["TURKEY", /\b(turkey|turkiye|tr)\b/],
    ["USA", /\b(usa|united states|us)\b/],
    ["RUSSIA", /\b(russia|russian|ru)\b/],
    ["CIS", /\b(cis|sng)\b/],
    ["ASIA", /\b(asia|sea|southeast asia)\b/],
    ["MENA", /\b(mena|middle east|uae)\b/]
  ];
  const found = aliases.filter(([, pattern]) => pattern.test(text)).map(([name]) => name);
  return found.length === 1 ? found[0] : null;
}

export function detectProviderVariant(value) {
  const text = String(value || "").toLocaleLowerCase();
  if (/\bauto\b/.test(text)) return "auto";
  if (/\bfast\b/.test(text)) return "fast";
  return null;
}

export function addComparisonCandidate(target, item) {
  const game = normalizeProviderGame(item.game);
  const nominal = parseProviderNominal(item.nominal);
  const region = detectProviderRegion(item.regionText);
  const fulfillment = item.fulfillment || null;
  const variant = fulfillment === "gift_card_code" ? "not_applicable" : detectProviderVariant(item.variantText);
  const price = Number(item.price);
  const currency = String(item.currency || "").toUpperCase();
  const stock = item.stock;
  const stockText = String(stock ?? "").toLocaleLowerCase();
  const stockKnown = stock !== null && stock !== undefined && stock !== "";
  const explicitlyUnavailable = stock === false || (stockKnown && Number.isFinite(Number(stock)) && Number(stock) <= 0)
    || ["out_of_stock", "unavailable", "false", "нет", "нет в наличии"].includes(stockText);
  const available = stock === true || (stockKnown && Number.isFinite(Number(stock)) && Number(stock) > 0)
    || ["in_stock", "available", "true", "есть", "в наличии"].includes(stockText);
  if (!game || !nominal || explicitlyUnavailable || !Number.isFinite(price) || price <= 0
      || !["USD", "RUB"].includes(currency)) return;
  const key = [game, nominal].join("|");
  if (!target.has(key)) target.set(key, { game, nominal, offers: [] });
  target.get(key).offers.push({ provider: item.provider, price, currency, title: item.title || item.nominal,
    region, fulfillment, variant, stockKnown, available });
}

export function collectComparisonGroups(selectedGame) {
  const groups = new Map();
  for (const row of state.resellcodesLoadedOffers || []) {
    const category = row.category || {};
    if (category.game !== selectedGame) continue;
    addComparisonCandidate(groups, {
      provider: "ReSellCodes", game: category.game, nominal: row.name,
      regionText: `${category.region || ""} ${category.name || ""}`, variantText: category.variant,
      fulfillment: category.fulfillment_type, price: row.price_usd, currency: "USD", stock: row.stock, title: row.name
    });
  }
  for (const product of (state.foxreloadLoadedProducts || [])) {
    if (normalizeProviderGame(product._pa_game) !== selectedGame) continue;
    const attrs = product.attributes && typeof product.attributes === "object" ? JSON.stringify(product.attributes) : "";
    const meta = `${product._pa_category || ""} ${attrs}`;
    const delivery = String(product.deliveryType || "").toLocaleLowerCase();
    const fulfillment = /top.?up|direct|player.?id/.test(delivery) ? "direct_topup"
      : /gift.?card/.test(delivery) ? "gift_card_code" : null;
    addComparisonCandidate(groups, { provider: "FoxReload", game: product._pa_game,
      nominal: `${product.name || ""} ${product.description || ""} ${attrs}`,
      regionText: meta, variantText: meta, fulfillment,
      price: product.price, currency: product.currency || "RUB", stock: product.quantity, title: product.name });
  }
  const yupay = state.yupayCatalog;
  for (const brand of (yupay?.brands || [])) for (const product of (brand.products || [])) for (const sku of (product.skus || [])) {
    const gameName = brand.name || brand.slug || "";
    if (normalizeProviderGame(gameName) !== selectedGame) continue;
    const meta = [brand.region, brand.slug, product.region, product.slug, sku.region, sku.kind, sku.name].filter(Boolean).join(" ");
    const kind = String(sku.kind || "").toLocaleLowerCase();
    const fulfillment = /gift.?card/.test(kind) ? "gift_card_code" : /top.?up|direct/.test(kind) ? "direct_topup" : null;
    addComparisonCandidate(groups, { provider: "YuPay", game: gameName,
      nominal: `${sku.name || sku.sku_code || ""} ${product.name || ""}`,
      regionText: meta, variantText: meta, fulfillment,
      price: sku.price_usd ?? sku.unit_price_usd, currency: "USD", stock: sku.stock, title: sku.name || sku.sku_code });
  }
  return groups;
}

export function saveProviderComparePrefs() {
  const read = (id, fallback, max = 100000) => {
    const value = Number(document.getElementById(id)?.value);
    return Number.isFinite(value) && value >= 0 ? Math.min(max, value) : fallback;
  };
  const prefs = {
    fees: { resell: read("provider-resellcodes-fee", 0, 1000), fox: read("provider-foxreload-fee", 0, 1000), yupay: read("provider-yupay-fee", 0, 1000), g2bulk: read("provider-g2bulk-fee", 0, 1000) },
    fixed: { resell: read("provider-resellcodes-fixed", 0), fox: read("provider-foxreload-fixed", 0), yupay: read("provider-yupay-fixed", 0), g2bulk: read("provider-g2bulk-fixed", 0) },
    g2bulkCurrency: ["USD", "RUB"].includes(document.getElementById("provider-g2bulk-currency")?.value) ? document.getElementById("provider-g2bulk-currency").value : "" };
  for (const key of Object.keys(partnerFees)) {
    prefs.fees[key] = read("provider-" + key + "-fee", 0, 1000);
    prefs.fixed[key] = read("provider-" + key + "-fixed", 0);
  }
  Object.assign(providerComparePrefs, prefs);
  try { window.localStorage.setItem("pa.providerComparePrefs", JSON.stringify(prefs)); } catch (_) { /* Storage may be disabled in Telegram WebView. */ }
}

export async function loadSupplierComparison(silent = false) {
  const box = document.getElementById("provider-comparison-result");
  if (!box) return;
  const game = document.getElementById("provider-compare-game")?.value || "PUBG Mobile";
  const requestId = ++state.providerComparisonRequest;
  const itemPanel = document.getElementById("supplier-item-panel");
  if (itemPanel) itemPanel.hidden = true;
  if (!silent) box.innerHTML = `<div class="loader"></div><div class="muted">Сверяем сохранённые каталоги поставщиков…</div>`;
  try {
    const g2bulkCurrency = document.getElementById("provider-g2bulk-currency")?.value || "";
    const query = new URLSearchParams({ game });
    if (["USD", "RUB"].includes(g2bulkCurrency)) query.set("g2bulk_currency", g2bulkCurrency);
    const result = await api(`/api/plugins/comparison?${query.toString()}`);
    if (requestId !== state.providerComparisonRequest) return;
    state.providerComparisonData = result;
    if (itemPanel) itemPanel.hidden = false;
    renderSupplierComparison();
  } catch (error) {
    if (requestId !== state.providerComparisonRequest) return;
    const partnerHost = document.getElementById("supplier-partner-controls");
    if (partnerHost && !partnerHost.querySelector("[data-partner]"))
      partnerHost.innerHTML = `<div class="error-panel">Не удалось получить состояние партнёров: ${esc(error.message)}. Сохранённые ключи не изменены.</div>`;
    if (!silent) box.innerHTML = `<div class="error-panel">Не удалось получить результаты сравнения: ${esc(error.message)}</div>`;
    else box.innerHTML = `<div class="muted">Сравнение пока недоступно: ${esc(error.message)}</div>`;
  }
}

let comparisonExpiryTimer;

export function renderSupplierComparison() {
  const box = document.getElementById("provider-comparison-result");
  const data = state.providerComparisonData;
  if (!box || !data) return;
  const game = document.getElementById("provider-compare-game")?.value || data.game || "PUBG Mobile";
  const feePercent = {
    ReSellCodes: Math.max(0, Math.min(1000, Number(document.getElementById("provider-resellcodes-fee")?.value || 0))),
    FoxReload: Math.max(0, Math.min(1000, Number(document.getElementById("provider-foxreload-fee")?.value || 0))),
    YuPay: Math.max(0, Math.min(1000, Number(document.getElementById("provider-yupay-fee")?.value || 0))),
    G2Bulk: Math.max(0, Math.min(1000, Number(document.getElementById("provider-g2bulk-fee")?.value || 0)))
  };
  const fixedRub = {
    ReSellCodes: Math.max(0, Number(document.getElementById("provider-resellcodes-fixed")?.value || 0)),
    FoxReload: Math.max(0, Number(document.getElementById("provider-foxreload-fixed")?.value || 0)),
    YuPay: Math.max(0, Number(document.getElementById("provider-yupay-fixed")?.value || 0)),
    G2Bulk: Math.max(0, Number(document.getElementById("provider-g2bulk-fixed")?.value || 0))
  };
  for (const [key, name] of Object.entries({ ...partnerFees, ...data.partners })) {
    feePercent[name] = Math.max(0, Math.min(1000, Number(document.getElementById(`provider-${key}-fee`)?.value || 0)));
    fixedRub[name] = Math.max(0, Number(document.getElementById(`provider-${key}-fixed`)?.value || 0));
  }
  const rub = value => `${Number(value || 0).toLocaleString("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ₽`;
  const apiPrice = offer => offer.currency === "?" ? `${offer.price} · валюта неизвестна` : `${Number(offer.price).toLocaleString("ru-RU", { maximumFractionDigits: 10 })} ${offer.currency}`;
  const priceBasis = offer => {
    const label = { offers: "Цена предложения", fixed: "Цена фиксированного пакета",
      topix: "Прайс Topix · обновляется трижды в сутки",
      digiflazz: "Прайс Digiflazz · задержка до 15 минут",
      reloadly: "Сумма плательщика по каталогу · без расчёта скидки и сборов",
      variant: "Справочная цена варианта", quote: "Котировка" }[offer.basis];
    if (!label) return "";
    const date = offer.basis === "quote"
      ? (Date.parse(offer.expires_at) > Date.now() ? `до ${offer.expires_at}` : "срок истёк")
      : `на ${offer.cache_loaded_at}`;
    return `${label}${offer.supplier_type ? " · " + offer.supplier_type : ""} · ${date} · вне рейтинга`;
  };
  const deliveryLabel = value => ({ direct_topup: "Прямое пополнение", login_topup: "Пополнение по логину",
    redeem_code: "Код активации", gift_card_code: "Подарочная карта", esim: "eSIM-код",
    banking_card: "Банковская карта", banking_card_topup: "Пополнение банковской карты" }[value] || value || "Не указан");
  const regionLabel = value => ({ GLOBAL: "Глобальный", EUROPE: "Европа", TURKEY: "Турция", USA: "США",
    RUSSIA: "Россия", CIS: "СНГ", ASIA: "Азия", SEA: "Юго-Восточная Азия", MENA: "Ближний Восток и Северная Африка",
    MIDDLE_EAST: "Ближний Восток", UAE: "ОАЭ", EU: "Евросоюз", LATAM: "Латинская Америка",
    NORTH_AMERICA: "Северная Америка", SOUTH_AMERICA: "Южная Америка" }[value] || value || "Не подтверждён");
  const stockLabel = offer => {
    if (offer.stock_mode === "on_demand") return "Пополнение формируется поставщиком по запросу";
    if (!offer.stock_known) return "Остаток неизвестен";
    if (!offer.available) return "Нет в наличии";
    const numeric = Number(offer.stock_value);
    return offer.stock_value && Number.isFinite(numeric) && numeric > 0
      ? `В наличии · ${numeric.toLocaleString("ru-RU")} шт.` : "В наличии";
  };

  const problems = new Set();
  const allPairs = [];
  const now = Date.now();
  const observations = observeSupplierPrices(data, now);
  let nextExpiry = Infinity;
  renderRates(data, renderSupplierComparison, now);
  const calculate = offer => {
    const result = supplierCost(offer, feePercent[offer.provider], fixedRub[offer.provider], now);
    if (result.rateIssue) problems.add(result.rateIssue);
    for (const expiry of [result.priceExpiry, result.rateExpiry, Date.parse(offer.expires_at)]) {
      if (expiry > now) nextExpiry = Math.min(nextExpiry, expiry);
    }
    return { ...result, priceChange: observations.get(offer.link_ref) };
  };
  for (const group of (data.groups || [])) {
    const offers = (group.offers || []).map(calculate);
    if (offers.length < 2) continue;
    const rankable = group.confirmed === true && group.prices_fresh === true
      && offers.every(offer => {
        const stats = data.stats?.[offer.provider];
        return offer.eligible && (!stats || (stats.sync_status === "ok" && (stats.connected || stats.available)));
      }) ? offers.slice() : [];
    rankable.sort((a, b) => a.comparablePrice - b.comparablePrice);
    const identityConfirmed = Boolean(group.identity_confirmed ?? group.confirmed);
    const best = identityConfirmed && rankable.length >= 2 ? rankable[0] : null;
    const high = best ? rankable[rankable.length - 1] : null;
    const orderedOffers = offers.slice().sort((a, b) => {
      if (!identityConfirmed) return a.provider.localeCompare(b.provider);
      const ar = rankable.indexOf(a), br = rankable.indexOf(b);
      if (ar >= 0 && br >= 0) return ar - br;
      if (ar >= 0) return -1;
      if (br >= 0) return 1;
      return a.provider.localeCompare(b.provider);
    });
    allPairs.push({ ...group, offers: orderedOffers, best, high,
      identityConfirmed,
      // Never display a cheapest supplier or savings for a nominal-only
      // candidate whose region/fulfilment (or declared Auto/Fast mode) is unknown.
      priceComparable: Boolean(identityConfirmed && best && high),
      confirmed: Boolean(group.confirmed && identityConfirmed && best && high),
      savingRub: identityConfirmed && best && high ? high.comparablePrice - best.comparablePrice : 0,
      savingPercent: best && high && high.comparablePrice > 0
        ? (high.comparablePrice - best.comparablePrice) / high.comparablePrice * 100 : 0 });
  }

  const itemPairs = [...allPairs, ...(data.standalone_offers || []).map(row => {
    const offer = calculate(row);
    return { game: offer.game, nominal: offer.nominal, offers: [offer],
      confirmed: offer.eligible, standalone: true };
  })];
  nextExpiry = Math.min(nextExpiry, renderItemPanel(data, itemPairs, renderSupplierComparison, loadSupplierComparison, now));
  const confirmedPairs = allPairs.filter(pair => pair.confirmed && pair.priceComparable);
  const previewPairs = allPairs.filter(pair => !pair.confirmed);
  const metadataIncompletePairs = allPairs.filter(pair => !pair.identityConfirmed);
  const rankedPairs = confirmedPairs;
  const estimatedBasket = rankedPairs.reduce((sum, pair) => sum + pair.best.comparablePrice, 0);
  const winnerCounts = (rows) => rows.reduce((acc, pair) => {
    acc[pair.best.provider] = (acc[pair.best.provider] || 0) + 1;
    return acc;
  }, {});
  const confirmedWins = winnerCounts(confirmedPairs);
  const countWinners = (counts) => Object.entries(counts).sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  const overallLeader = countWinners(confirmedWins)[0];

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
  const filters = {search, status: statusFilter, type: typeFilter,
    delivery: deliveryFilter, region: state.providerComparisonRegion || "all",
    quantity: options("provider-comparison-quantity", "providerComparisonQuantity", sortedQuantities, "Все номиналы"),
    provider: options("provider-comparison-provider", "providerComparisonProvider", providers, "Все поставщики"),
    stock: state.providerComparisonStock || "all"};
  const visiblePairs = allPairs.filter(pair => {
    return !(statusFilter === "confirmed" && !pair.confirmed)
      && !(statusFilter === "preview" && pair.confirmed);
  }).map(pair => {
    const offers = pair.offers.filter(offer => offerMatches({...pair, ...offer}, filters));
    // Do not present the original group's winner or savings as a filtered result.
    return offers.length === pair.offers.length ? pair
      : {...pair, offers, filtered: true, priceComparable: false};
  }).filter(pair => pair.offers.length);
  const pageSize = 15;
  const pageCount = Math.max(1, Math.ceil(visiblePairs.length / pageSize));
  state.providerComparisonPage = Math.max(1, Math.min(state.providerComparisonPage, pageCount));
  const pageRows = visiblePairs.slice((state.providerComparisonPage - 1) * pageSize, state.providerComparisonPage * pageSize);

  const stats = data.stats || {};
  const providerCard = (name) => {
    const row = stats[name] || {};
    const status = row.sync_status === "error" ? "Последнее обновление завершилось ошибкой"
      : row.loaded ? "Есть сохранённый каталог"
      : row.available ? "Публичный каталог ещё не загружен"
      : row.connected ? "Подключён · каталог не загружен"
      : "Не подключён";
    const error = row.sync_status === "error" ? ` · ${esc(row.last_error_code || "ошибка API")}` : "";
    const samples = row.unparsed_samples || [];
    const recognizedUnits = Array.isArray(row.recognized_units) && row.recognized_units.length
      ? `<div class="muted">Распознаны типы: ${row.recognized_units.map(esc).join(", ")}</div>` : "";
    const samplesHtml = samples.length ? `<details class="compare-reasons"><summary>Что не удалось распознать (${samples.length})</summary><ul>${samples.map(value => `<li>${esc(value)}</li>`).join("")}</ul></details>` : "";
    const excluded = row.excluded_reason ? `<div class="muted">${esc(row.excluded_reason)}</div>` : "";
    const hint = name === "FoxReload" && row.categories > 0 && row.offer_categories === 0
      ? "Категории получены. Выбери подкатегории в панели FoxReload и загрузи товары."
      : name === "G2Bulk" && row.raw_offers > 0 && row.missing_currency > 0
        ? "Публичный каталог загружен, но API не указал валюту цены. Можно выбрать её вручную выше; такие сравнения останутся предварительными."
        : row.connected && !row.loaded ? "Подключение есть, но снимок каталога ещё не сохранён. Открой поставщика и загрузи подкатегории/предложения."
        : "";
    return `<div class="compare-provider-stat"><div class="compare-provider-stat-head"><strong>${esc(name)}</strong><span class="tag ${row.loaded ? "good" : "warn"}">${status}</span></div>${hint ? `<div class="muted">${esc(hint)}</div>` : ""}${recognizedUnits}<div class="compare-provider-stat-grid"><span>Категории<strong>${number(row.categories || 0)}</strong></span><span>Загружены предложения<strong>${number(row.offer_categories || 0)}</strong></span><span>Строки API<strong>${number(row.raw_offers || 0)}</strong></span><span>Распознано SKU<strong>${number(row.candidates || 0)}</strong></span><span>Не распознано<strong>${number(row.unparsed_denomination || 0)}</strong></span><span>Нет валюты<strong>${number(row.missing_currency || 0)}</strong></span><span>Цена зависит от суммы/количества<strong>${number(row.variable_price_skus || 0)}</strong></span><span>Без пары<strong>${number(row.unpaired_candidates || 0)}</strong></span></div>${error ? `<div class="muted">${error}</div>` : ""}${excluded}${samplesHtml}${row.last_success_at ? `<div class="muted">Последняя успешная загрузка: ${esc(row.last_success_at)}</div>` : ""}</div>`;
  };

  const pairCard = (pair) => {
    const offerCards = pair.offers.map(offer => {
      const isBest = pair.identityConfirmed && pair.priceComparable && pair.best
        && offer.provider === pair.best.provider && offer.comparablePrice === pair.best.comparablePrice;
      const priceCaption = offer.basis ? priceBasis(offer) : isBest || pair.confirmed ? "Расчётная цена с учётом текущих курса и расходов" : "Цена для справки — совместимость пока не подтверждена";
      const skuKindLabel = ({ fixed: "фиксированная цена", unit: "цена за единицу", amount: "цена за сумму" }[String(offer.sku_kind || "").toLowerCase()] || offer.sku_kind);
      return `<div class="compare-offer ${isBest ? "compare-offer-best" : ""}"><div class="compare-offer-top"><strong>${esc(offer.provider)}</strong><div class="compare-offer-price">${offer.rateIssue ? esc(apiPrice(offer)) : rub(offer.comparablePrice)}</div></div><div class="compare-offer-title">${esc(offer.title || pair.nominal)}</div><div class="compare-offer-meta">${esc(regionLabel(offer.region))} · ${esc(deliveryLabel(offer.delivery))} · ${esc(stockLabel(offer))}${offer.variant ? " · " + esc(offer.variant.toUpperCase()) : ""}</div>${isBest ? '<span class="tag good">Мин. цена</span>' : ""}${offer.currency_assumed ? '<span class="tag warn">Валюта задана вручную</span>' : ""}<details class="compare-offer-details"><summary>Детали цены</summary><div class="compare-offer-sub">${esc(priceCaption)} · ${offer.rateIssue ? esc(offer.rateIssue) : `API ${esc(apiPrice(offer))} · после пересчёта ${rub(offer.priceRub)} · расходы ${rub(offer.feeRub)}`}</div>${offer.category ? `<div class="compare-offer-sub">Категория: ${esc(offer.category)}</div>` : ""}${offer.category_slug ? `<div class="compare-offer-sub">Раздел API: ${esc(offer.category_slug)}</div>` : ""}${offer.priceChange ? `<div class="compare-offer-sub">${esc(priceChangeLabel(offer.priceChange))}</div>` : ""}${offer.platform ? `<div class="compare-offer-sub">Платформа: ${esc(offer.platform)}</div>` : ""}${activationLabel(offer) ? `<div class="compare-offer-sub">${esc(activationLabel(offer))}</div>` : ""}${offer.raw_delivery ? `<div class="compare-offer-sub">Поле выдачи: ${esc(offer.raw_delivery)}</div>` : ""}${offer.delivery_evidence ? `<div class="compare-offer-sub">${esc(offer.delivery_evidence)}</div>` : ""}${skuKindLabel ? `<div class="compare-offer-sub">Модель цены: ${esc(skuKindLabel)} (не способ выдачи)</div>` : ""}${offer.updated_at ? `<div class="compare-offer-sub">Обновлено: ${esc(offer.updated_at)}</div>` : ""}<div class="compare-offer-sub">${offer.cache_loaded_at ? "Снимок: " + esc(offer.cache_loaded_at) : "Время снимка неизвестно"}</div>${offer.source_id ? `<div class="compare-offer-sub">SKU: ${esc(offer.source_id)}</div>` : ""}</details></div>`;
    }).join("");
    const stateTag = pair.confirmed ? `<span class="tag good">Подтверждено</span>`
      : pair.identityConfirmed ? `<span class="tag warn">Нужно проверить цену</span>`
        : `<span class="tag warn">Не сопоставлено</span>`;
    const best = pair.filtered
      ? '<div class="compare-best-line compare-best-unknown"><span>Показаны предложения по фильтру. Победитель скрыт.</span></div>'
      : !pair.identityConfirmed
      ? '<div class="compare-best-line compare-best-unknown"><strong>Цены справочные</strong><span>Регион или способ выдачи не подтверждены. Победителя нет.</span></div>'

      : !pair.priceComparable
        ? `<div class="compare-best-line compare-best-unknown"><strong>${esc(pair.offers.find(row => row.rateIssue)?.rateIssue
          || (pair.offers.some(row => !row.fresh) ? "Обновите цены поставщиков · срок снимка 30 минут или до истечения котировки"
            : "Проверьте наличие и подтверждение условий у поставщиков"))}</strong></div>`
        : `<div class="compare-best-line"><span>Минимальная полная себестоимость</span><strong>${rub(pair.best.comparablePrice)}</strong><span class="muted">${esc(pair.best.provider)}</span></div>`;
    const saving = pair.priceComparable && pair.identityConfirmed
      ? `<div class="compare-saving">Разница между сравнимыми ценами: <strong>${rub(pair.savingRub)}</strong> (${pair.savingPercent.toFixed(1)}%)</div>` : "";
    const reasons = (pair.reasons || []).length
      ? `<details class="compare-reasons"><summary>Что ещё требуется проверить</summary><ul>${pair.reasons.map(reason => `<li>${esc(reason)}</li>`).join("")}</ul></details>` : "";
    const typeLabel = ({ currency: "Игровая валюта", gift_card: "Подарочная карта", pass: "Пропуск / подписка" }[pair.product_type] || "Цифровой товар");
    const groupMeta = [pair.region ? regionLabel(pair.region) : "Регион не подтверждён",
      pair.delivery ? deliveryLabel(pair.delivery) : "Способ выдачи не подтверждён"].join(" · ");
    return `<article class="comparison-card"><div class="comparison-card-head"><div><div class="comparison-sku">${esc(pair.nominal)}</div><div class="muted">${esc(pair.game)} · ${esc(typeLabel)}</div><div class="compare-offer-sub">${esc(groupMeta)}</div></div>${stateTag}</div>${best}${saving}<div class="compare-offers-grid">${offerCards}</div>${reasons}</article>`;
  };

  const conclusion = overallLeader
    ? `<section class="comparison-conclusion"><div class="comparison-conclusion-title">Итог по ${esc(game)}</div><div class="comparison-conclusion-main">По ${confirmedPairs.length} подтверждённым SKU самая низкая полная себестоимость чаще всего у <strong>${esc(overallLeader[0])}</strong> — ${overallLeader[1]} побед.</div><div class="comparison-conclusion-sub">Расчётная корзина: по одной позиции каждого SKU — ${rub(confirmedPairs.reduce((sum, pair) => sum + pair.best.comparablePrice, 0))}. Предварительная экономия относительно более дорогой сопоставленной цены: ${rub(confirmedPairs.reduce((sum, pair) => sum + pair.savingRub, 0))}.</div>${previewPairs.length ? `<div class="comparison-conclusion-sub">Ещё ${previewPairs.length} SKU имеют только предварительный результат и не учитываются в подтверждённом итоге.</div>` : ""}</section>`
    : metadataIncompletePairs.length
        ? `<section class="comparison-conclusion comparison-conclusion-empty"><div class="comparison-conclusion-title">Итог по ${esc(game)}</div><div class="comparison-conclusion-main">Найдены одинаковые номиналы, но достоверного победителя пока нет.</div><div class="comparison-conclusion-sub">${number(metadataIncompletePairs.length)} групп отложены: минимум у одного поставщика не подтверждены регион или тип выдачи${metadataIncompletePairs.some(pair => (pair.offers || []).some(offer => offer.variant)) ? ", либо режим Auto/Fast" : ""}. Цены показаны отдельно для справки; минимальная себестоимость и экономия по этим группам не рассчитываются.</div></section>`
        : `<section class="comparison-conclusion comparison-conclusion-empty"><div class="comparison-conclusion-title">Итог по ${esc(game)}</div><div class="comparison-conclusion-main">Пока нельзя определить более дешёвого поставщика.</div><div class="comparison-conclusion-sub">Найдено ${number(data.candidate_count || 0)} распознанных товаров; групп с одинаковым типом товара и номиналом: ${number(allPairs.length)}. Код активации, прямое пополнение, разные регионы и разные типы товара не объединяются. См. причины у каждого поставщика в диагностике ниже.</div></section>`;

  const summary = `<div class="kpi-grid comparison-kpis"><div class="metric"><span>Групп одинакового SKU</span><strong>${number(allPairs.length)}</strong></div><div class="metric"><span>Условия подтверждены</span><strong>${number(confirmedPairs.length)}</strong></div><div class="metric"><span>Нужна проверка региона/выдачи</span><strong>${number(metadataIncompletePairs.length)}</strong></div><div class="metric"><span>Сравнимая корзина</span><strong>${rankedPairs.length ? rub(estimatedBasket) : "—"}</strong></div></div>`;
  const diagnostics = `<details class="comparison-diagnostics"><summary>Диагностика поставщиков</summary><div class="comparison-diagnostics-grid">${providerCard("ReSellCodes")}${providerCard("FoxReload")}${providerCard("YuPay")}${providerCard("G2Bulk")}${Object.values(data.partners || {}).map(providerCard).join("")}${providerCard("KOSell Rentals")}</div></details>`;
  const unmatchedPrice = (provider, row) => {
    if (data.vouchers) return `Справочно · ${esc(row.category)}`;
    const cost = calculate({ ...row, provider });
    return cost.rateIssue ? esc(cost.rateIssue) : `${rub(cost.comparablePrice)} с расходами ${rub(cost.feeRub)}`;
  };
  const referenceTotal = (provider, row) => {
    const cost = calculate({...row, provider});
    return !cost.rateIssue && Number.isFinite(cost.comparablePrice)
      ? esc(rub(cost.comparablePrice)) : "—";
  };
  const reference = renderReferenceOffers(data, filters, { apiPrice, unmatchedPrice, referenceTotal, priceBasis, stockLabel, regionLabel, deliveryLabel, activationLabel });
  const pager = visiblePairs.length > pageSize ? `<div class="provider-pagination"><button class="btn btn-quiet" id="provider-comparison-prev" ${state.providerComparisonPage <= 1 ? "disabled" : ""}>Назад</button><span class="muted">Страница ${state.providerComparisonPage} из ${pageCount} · показано ${number(visiblePairs.length)} SKU</span><button class="btn btn-quiet" id="provider-comparison-next" ${state.providerComparisonPage >= pageCount ? "disabled" : ""}>Далее</button></div>` : `<div class="muted">Позиций в результате: ${number(visiblePairs.length)}.</div>`;
  const typeName = (value) => ({ currency: "Игровая валюта", gift_card: "Подарочные карты", pass: "Пропуски / подписки" }[value] || "Цифровые товары");
  const regionName = (value) => value ? regionLabel(value) : "Регион не подтверждён";
  const deliveryName = (value) => value ? deliveryLabel(value) : "Способ выдачи не подтверждён";
  const groupValue = (pair) => {
    switch (document.getElementById("provider-comparison-group")?.value || "none") {
      case "type_region_delivery": return `${typeName(pair.product_type)} · ${regionName(pair.region)} · ${deliveryName(pair.delivery)}`;
      case "region_delivery": return `${regionName(pair.region)} · ${deliveryName(pair.delivery)}`;
      case "region": return regionName(pair.region);
      case "delivery": return deliveryName(pair.delivery);
      case "variant": return pair.offers.every(offer => offer.variant && offer.variant === pair.offers[0].variant)
        ? pair.offers[0].variant.toUpperCase() : "Режим Auto/Fast не подтверждён";
      default: return "Все сопоставленные товары";
    }
  };
  const groupsForPage = new Map();
  for (const pair of pageRows) {
    const key = groupValue(pair);
    if (!groupsForPage.has(key)) groupsForPage.set(key, []);
    groupsForPage.get(key).push(pair);
  }
  const list = pageRows.length ? [...groupsForPage.entries()].map(([label, rows]) =>
    `<section class="comparison-result-group"><div class="comparison-result-group-title"><strong>${esc(label)}</strong><span class="tag">${number(rows.length)} SKU</span></div>${rows.map(pairCard).join("")}</section>`).join("")
    : `<div class="empty-state">${reference.hasMatches ? "Сопоставленных пар нет. Справочные предложения ниже." : "По выбранному фильтру совпадений нет. Измени поиск или тип результата."}</div>`;
  const pubgUnits = data.game === "PUBG Mobile" ? (data.recognized_units || []) : [];
  const pubgCatalogWarning = data.game === "PUBG Mobile" && pubgUnits.length
    ? `<div class="${pubgUnits.includes("UC") ? "muted" : "error-panel"}">${pubgUnits.includes("UC")
        ? `В сохранённых каталогах распознаны: ${pubgUnits.map(esc).join(", ")}. UC и WOW Coins разделяются как разные товары.`
        : `В сохранённых каталогах PUBG сейчас распознаны только: ${pubgUnits.map(esc).join(", ")}. UC не найдено. Это не означает, что UC = WOW Coins: проверь обновление категорий/каталогов поставщиков. Несопоставленные и неясные позиции показаны в диагностике.`}</div>` : "";
  const partnerHost = document.getElementById("supplier-partner-controls");
  if (partnerHost) mountPartnerControls(partnerHost, data, loadSupplierComparison);
  const partnersInline = partnerHost ? "" : partnerControls(data);
  const sources = data.vouchers
    ? `<p class="muted">Обновите G2Bulk и подключённый YuPay; в ReSellCodes выберите страну → Подарочные карты. Наличие платформы зависит от каталога аккаунта. Сравниваются только коды одной страны, валюты и номинала. Валюта закупки указана отдельно. Цены Reloadly справочные: без подтверждения наличия и итоговых расходов.</p>${Object.keys(data.partners || {}).length ? partnersInline : ""}`
    : partnersInline;
  box.innerHTML = `${sources}<details class="comparison-overview"><summary>Сводка всего каталога · ${number(confirmedPairs.length)} подтверждено</summary>${summary}${conclusion}${pubgCatalogWarning}</details>${problems.size ? `<div class="error-panel">${[...problems].map(esc).join(" · ")}</div>` : ""}<div class="section-head"><div class="section-title">Предложения</div><div class="section-note">${number(visiblePairs.length)} групп</div></div>${list}${pager}${reference.html}${diagnostics}<div class="muted comparison-footnote">Курс и расходы применяются локально. Совпадение по названию и номиналу само по себе не считается сравнением: для ценовой пары обязательны одинаковые подтверждённые регион и способ выдачи; если поставщик указывает Auto/Fast, режим тоже должен совпадать. Для неполных данных показываются отдельные цены без победителя и расчёта экономии. Каталоги читаются из пользовательского SQLite-кэша; покупки не выполняются.</div>`;
  if (!partnerHost) bindPartners(box, data, loadSupplierComparison);
  clearTimeout(comparisonExpiryTimer);
  if (Number.isFinite(nextExpiry)) {
    comparisonExpiryTimer = setTimeout(() => {
      if (box.isConnected && state.providerComparisonData === data) renderSupplierComparison();
    }, nextExpiry - now + 50);
  }
  document.getElementById("provider-comparison-prev")?.addEventListener("click", () => {
    state.providerComparisonPage = Math.max(1, state.providerComparisonPage - 1); renderSupplierComparison();
  });
  document.getElementById("provider-comparison-next")?.addEventListener("click", () => {
    state.providerComparisonPage += 1; renderSupplierComparison();
  });
}

export async function loadG2BulkCatalog(forceRefresh = false) {
  const box = document.getElementById("g2bulk-catalog-box"); if (!box) return;
  box.innerHTML = `<div class="loader"></div><div class="muted">${forceRefresh ? "Обновляем публичный каталог G2Bulk…" : "Загружаем сохранённый каталог G2Bulk…"}</div>`;
  try {
    state.g2bulkCatalog = await api(`/api/plugins/g2bulk/catalog${forceRefresh ? "?refresh=1" : ""}`);
    renderG2BulkCatalog();
  } catch (error) { box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
}

export function renderG2BulkCatalog() {
  const box = document.getElementById("g2bulk-catalog-box"), data = state.g2bulkCatalog;
  if (!box || !data) return;
  const sync = data.sync || {};
  const syncStatus = sync.status === "error"
    ? `<div class="error-panel">Обновление не удалось (${esc(sync.last_error_code || "ошибка API")}). Может отображаться предыдущий снимок.</div>`
    : `<div class="muted">${sync.last_success_at ? `Обновлено: ${esc(sync.last_success_at)}` : "Каталог получен."}${data.refresh_limited ? " · повторное обновление доступно позже" : ""}</div>`;
  const needle = (document.getElementById("g2bulk-filter")?.value || "").trim().toLocaleLowerCase();
  const rows = [];
  for (const game of (data.games || [])) for (const sku of (game.catalogues || [])) {
    const searchable = [game.target_game, game.name, game.code, sku.name, sku.id, "прямое пополнение"].join(" ").toLocaleLowerCase();
    if (!needle || searchable.includes(needle)) rows.push({ gameName: game.name || game.target_game, gameCode: game.code, skuName: sku.name || sku.id, price: sku.amount, currency: sku.currency || game.currency || data.currency, stock: sku.stock, delivery: "Прямое пополнение" });
  }
  for (const product of (data.products || [])) {
    const category = product.category_title || product.category_name || "Категория G2Bulk";
    const gameName = normalizeProviderGame(category) || product.game || "Другие товары";
    if (!gameName) continue;
    const searchable = [gameName, category, product.title, product.description, "код ваучер"].join(" ").toLocaleLowerCase();
    if (!needle || searchable.includes(needle)) rows.push({ gameName, gameCode: category, skuName: product.title || product.name || product.id, price: product.unit_price ?? product.price ?? product.amount, currency: product.currency || data.products_currency || data.currency, stock: product.stock, delivery: "Каталог ваучеров / кодов" });
  }
  const page = providerPage(rows, "g2bulk", 30);
  const categoryDetails = (data.categories || []).filter(row => row && (row.title || row.name))
    .map(row => `<li>${esc(row.title || row.name)} · ${number(row.product_count || 0)} товаров</li>`).join("");
  const categoryBlock = categoryDetails ? `<details class="comparison-diagnostics"><summary>Категории и подкатегории G2Bulk (${number(data.category_count || data.categories.length)})</summary><ul>${categoryDetails}</ul></details>` : "";
  box.innerHTML = `${syncStatus}<div class="muted">Категории: ${number(data.category_count ?? (data.categories || []).length)} · игровые каталоги: ${esc(data.game_count ?? data.games?.length ?? 0)} · номиналы: ${number((data.games || []).reduce((sum, game) => sum + (game.catalogues || []).length, 0))} · ваучеры/товары: ${number(data.product_count ?? (data.products || []).length)}. Валюта цены отображается только из API или явно заданного допущения. В ваучерах API отдаёт остаток; в игровом каталоге номиналов остаток и регион могут отсутствовать.</div>${categoryBlock}<div class="table-wrap"><table><thead><tr><th>Игра / категория</th><th>Товар</th><th>Тип выдачи</th><th>Цена по API</th><th>Остаток</th></tr></thead><tbody>${page.items.map((row) => `<tr><td>${esc(row.gameName)}<br><span class="muted">${esc(row.gameCode || "")}</span></td><td>${esc(row.skuName || "—")}</td><td>${esc(row.delivery)}</td><td><strong>${esc(row.price ?? "—")}</strong><br><span class="muted">${esc(row.currency || "валюта не указана")}</span></td><td>${esc(row.stock ?? "не указан")}</td></tr>`).join("") || `<tr><td colspan="5">Для целевых игр товары не найдены.</td></tr>`}</tbody></table></div>${page.footer}`;
  bindProviderPager(box, "g2bulk", page, renderG2BulkCatalog);
}
