/** Каталоги поставщиков (YuPay, FoxReload, ReSellCodes, G2Bulk) и сравнение закупок.
 *
 * Вынесено из монолитного app.js (P1-05); поведение не менялось.
 */
import { comparisonFilters, filterComparisonPairs, renderReferenceOffers, renderTopupRequirements } from "./supplier_reference.js?v=266";
import { deliveryLabel, regionLabel, topupRouteLabel } from "./supplier_route_label.js?v=266";
import { observeSupplierPrices, priceChangeLabel } from "./supplier_price_history.js?v=266";
import { renderItemPanel, sameProduct } from "./supplier_item.js?v=318";
import { partnerFees, renderRates, supplierCost } from "./supplier_cost.js?v=266";
import { api, beginRead, bindProviderPager, esc, number, providerPage, providerComparePrefs, state, timestamp } from "../core.js?v=266";
import { activationLabel, providerRefreshGuidance } from "./partner_controls.js?v=304";

const yupayV2Games = ["Roblox", "PUBG Mobile", "Mobile Legends", "Free Fire", "Genshin Impact"];
export async function loadYuPayCatalog(forceRefresh = false) {
  const box = document.getElementById("yupay-catalog-box"); if (!box) return;
  const current = beginRead(box);
  const game = state.yupayV2Game ??= "Roblox";
  const refresh = document.getElementById("yupay-refresh"); if (refresh) refresh.disabled = true;
  const params = new URLSearchParams(game ? { game } : {}); if (forceRefresh) params.set("refresh", "1");
  box.innerHTML = `<div class="loader"></div><div class="muted">${forceRefresh ? "Обновляем цены YuPay…" : "Загружаем сохранённый каталог YuPay…"}</div>`;
  try {
    const data = await api(`/api/plugins/yupay/catalog?${params}`);
    if (!current()) return;
    state.yupayCatalog = data;
    renderYuPayCatalog();
    loadSupplierComparison(true);
  } catch (error) { if (current()) box.innerHTML = `<div class="error-panel">${esc(error.message)}</div>`; }
  finally { if (current() && refresh) refresh.disabled = false; }
}

export function renderYuPayCatalog() {
  const box = document.getElementById("yupay-catalog-box");
  const data = state.yupayCatalog;
  if (!box || !data) return;
  const sync = data.sync || {};
  const coverage = data.partial ? `<div class="muted">Каталог загружен частично. Брендов получено ${esc(data.done)} из ${esc(data.total)}. Пропущено SKU без подтверждения ${esc(data.rejected_skus)}.</div>` : "";
  const syncStatus = sync.status === "error"
    ? `<div class="error-panel">Последнее обновление не удалось. ${esc(providerRefreshGuidance(sync.last_error_code))} Сохранённый снимок не подтверждает актуальные цены.</div>`
    : `<div class="muted">${sync.last_success_at ? `Последняя успешная синхронизация: ${esc(sync.last_success_at)}` : "Каталог получен; время синхронизации не указано."}</div>`;
  const brands = Array.isArray(data.brands) ? data.brands : [];
  const gameSelect = document.getElementById("yupay-game");
  const productSelect = document.getElementById("yupay-product");
  const gameNames = [...new Set(brands.map(brand => String(brand.name || brand.slug || "").trim()).filter(Boolean))].sort((a,b) => a.localeCompare(b));
  if (gameSelect) {
    gameSelect.innerHTML = `<option value="">Все игры (старый каталог)</option>${yupayV2Games.map(name => `<option value="${esc(name)}">${esc(name)}</option>`).join("")}`;
    gameSelect.value = state.yupayV2Game ?? "Roblox";
  }
  const selectedBrands = brands;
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
        stock: sku.in_stock === false ? "нет" : sku.stock != null ? String(sku.stock) : sku.in_stock ? "есть" : "не учитывается",
        kind: brand.section ? `${brand.section === "topups" ? "Пополнение" : "Ваучер"} · ${brand.region || "регион не указан"}` : sku.kind || "—" });
    }
  }
  rows.sort((a,b) => a.game.localeCompare(b.game) || a.product.localeCompare(b.product) || a.sku.localeCompare(b.sku));
  const page = providerPage(rows, "yupay", 30);
  box.innerHTML = `${syncStatus}${coverage}<div class="muted">Игр: ${gameNames.length} · подкатегорий: ${productNames.length} · найдено SKU: ${rows.length}. Цены USD, по твоему аккаунту YuPay.</div><div class="table-wrap"><table><thead><tr><th>Игра</th><th>Товар / подкатегория</th><th>Номинал</th><th>Цена</th><th>Остаток</th><th>Тип</th></tr></thead><tbody>${page.items.map(row => `<tr><td>${esc(row.game)}</td><td>${esc(row.product)}</td><td>${esc(row.sku)}</td><td><strong>${esc(row.price)}</strong></td><td>${esc(row.stock)}</td><td>${esc(row.kind)}</td></tr>`).join("") || `<tr><td colspan="6">Ничего не найдено.</td></tr>`}</tbody></table></div>${page.footer}`;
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
    ? `<div class="error-panel">Обновление не удалось. ${esc(providerRefreshGuidance(sync.last_error_code))} Ниже может быть показан предыдущий снимок.</div>`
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
  if (state.providerComparisonData?.game !== game) state.providerComparisonData = null;
  const itemPanel = document.getElementById("supplier-item-panel");
  if (itemPanel) itemPanel.hidden = true;
  if (!silent) box.innerHTML = `<div class="loader"></div><div class="muted">Сверяем сохранённые каталоги поставщиков…</div>`;
  try {
    const g2bulkCurrency = document.getElementById("provider-g2bulk-currency")?.value || "";
    const query = new URLSearchParams({ game });
    if (["USD", "RUB"].includes(g2bulkCurrency)) query.set("g2bulk_currency", g2bulkCurrency);
    const result = await api(`/api/plugins/comparison?${query.toString()}`);
    if (!box.isConnected || requestId !== state.providerComparisonRequest) return;
    if (result.game !== game) throw new Error("Каталог другой игры");
    state.providerComparisonData = result;
    if (itemPanel) itemPanel.hidden = false;
    renderSupplierComparison();
  } catch (error) {
    if (!box.isConnected || requestId !== state.providerComparisonRequest) return;
    state.providerComparisonData = null;
    box.innerHTML = '<div class="error-panel">Не удалось прочитать каталог. Проверьте сеть и нажмите «Из сохранённых цен». Ключи не изменены.</div>';
  }
}

function sourceReady(row) {
  return row?.sync_status === "ok" && Boolean(row.connected || row.available);
}

function offerReason(row, stats, pair) {
  if (row.stock_mode === "on_demand") return "Уточните наличие у поставщика.";
  if (!row.region) return "Уточните регион у поставщика.";
  if (!row.delivery) return "Уточните способ выдачи у поставщика.";
  if (row.country_compatibility === "blocked") return "Активация недоступна. Выберите другую страну.";
  if (row.currency_assumed) return "Валюта задана вручную. Уточните цену у поставщика.";
  if (row.activation_country && row.country_compatibility !== "allowed") return "Уточните страну активации.";
  if (row.preview && typeof row.reason === "string" && row.reason.trim()) return row.reason.trim();
  if (!sourceReady(stats)) return "Проверьте подключение и обновите каталог.";
  if (!row.fresh) return "Цена устарела или срок неизвестен. Обновите цены.";
  if (row.rateIssue) return row.rateIssue + ". Проверьте курс и расходы ниже.";
  if (row.preview) return "Уточните итоговую стоимость у поставщика.";
  if (!row.stock_known || !row.available) return "Уточните наличие у поставщика.";
  if (pair.availableAlone) return "Для сравнения нужен ещё один поставщик.";
  if (!pair.priceComparable && !pair.filtered) return "Проверьте платформу, вариант и условия цены.";
  return "";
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
  const apiPrice = offer => !(Number(offer.price) > 0 && Number.isFinite(Number(offer.price)))
    ? "Цена неизвестна" : !offer.currency || offer.currency === "?" ? `${offer.price} · валюта неизвестна` : `${Number(offer.price).toLocaleString("ru-RU", { maximumFractionDigits: 10 })} ${offer.currency}`;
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
  const stockLabel = offer => {
    if (offer.stock_mode === "on_demand") return "По запросу";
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
    if (!offers.length) continue;
    const rankable = sameProduct(offers, data.vouchers) && group.confirmed === true && group.prices_fresh === true
      && offers.every(offer => {
        const stats = data.stats?.[offer.provider];
        return offer.eligible && sourceReady(stats);
      }) ? offers.slice() : [];
    rankable.sort((a, b) => a.comparablePrice - b.comparablePrice);
    const identityConfirmed = group.identity_confirmed === true;
    const best = identityConfirmed && rankable.length >= 2 ? rankable[0] : null;
    const sorted = best ? rankable : offers.sort((a,b) => a.provider.localeCompare(b.provider));
    allPairs.push({ ...group, offers: sorted, best, identityConfirmed,
      confirmed: Boolean(best), priceComparable: Boolean(best) });
  }

  const singles = (data.standalone_offers || []).map(row => {
    const offer = calculate(row);
    const ready = offer.eligible && sameProduct([offer], data.vouchers) && sourceReady(data.stats?.[offer.provider]);
    return { ...offer, offers: [offer], standalone: true, confirmed: ready, availableAlone: ready };
  });
  const itemPairs = [...allPairs, ...singles];
  nextExpiry = Math.min(nextExpiry, renderItemPanel(data, itemPairs, renderSupplierComparison, loadSupplierComparison, now));
  const filters = comparisonFilters(data, itemPairs, state, game, regionLabel);
  const visiblePairs = filterComparisonPairs(itemPairs, filters);
  const priority = pair => pair.priceComparable ? 0 : pair.availableAlone ? 1 : 2;
  visiblePairs.sort((a,b) => priority(a) - priority(b));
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
    const error = row.sync_status === "error" ? providerRefreshGuidance(row.last_error_code) : "";
    const samples = row.unparsed_samples || [];
    const recognizedUnits = Array.isArray(row.recognized_units) && row.recognized_units.length
      ? `<div class="muted">Распознаны типы: ${row.recognized_units.map(esc).join(", ")}</div>` : "";
    const samplesHtml = samples.length ? `<details class="compare-reasons"><summary>Что не удалось распознать (${samples.length})</summary><ul>${samples.map(value => `<li>${esc(value)}</li>`).join("")}</ul></details>` : "";
    const excluded = row.excluded_reason ? `<div class="muted">${esc(row.excluded_reason)}</div>` : "";
    const hint = name === "FoxReload" && row.categories > 0 && row.offer_categories === 0
      ? "Категории получены. Выбери подкатегории в панели FoxReload и загрузи товары."
      : name === "G2Bulk" && row.raw_offers > 0 && row.missing_currency > 0
        ? "В сохранённых строках нет подтверждённой валюты. Обновите каталог. Для оставшихся неизвестных можно выбрать валюту в разделе «Комиссии и расходы поставщиков»; цены останутся справочными."
        : row.connected && !row.loaded ? "Подключение есть, но снимок каталога ещё не сохранён. Открой поставщика и загрузи подкатегории/предложения."
        : "";
    return `<div class="compare-provider-stat"><div class="compare-provider-stat-head"><strong>${esc(name)}</strong><span class="tag ${row.sync_status === "ok" && row.loaded ? "" : "warn"}">${status}</span></div>${hint ? `<div class="muted">${esc(hint)}</div>` : ""}${recognizedUnits}<div class="compare-provider-stat-grid"><span>Категории<strong>${number(row.categories || 0)}</strong></span><span>Загружены предложения<strong>${number(row.offer_categories || 0)}</strong></span><span>Строки API<strong>${number(row.raw_offers || 0)}</strong></span><span>Распознано SKU<strong>${number(row.candidates || 0)}</strong></span><span>Не распознано<strong>${number(row.unparsed_denomination || 0)}</strong></span><span>Нет валюты<strong>${number(row.missing_currency || 0)}</strong></span><span>Цена зависит от суммы/количества<strong>${number(row.variable_price_skus || 0)}</strong></span><span>Без пары<strong>${number(row.unpaired_candidates || 0)}</strong></span></div>${error ? `<div class="muted">${esc(error)} Сохранённый ключ или снимок не подтверждает актуальную цену, наличие и баланс.</div>` : ""}${excluded}${samplesHtml}${row.last_success_at ? `<div class="muted">Последняя успешная загрузка: ${esc(row.last_success_at)}</div>` : ""}</div>`;
  };

  const pairCard = (pair) => {
    const tied = pair.priceComparable && pair.offers[1].comparablePrice === pair.best.comparablePrice;
    const offerCards = pair.offers.map(offer => {
      const isBest = !tied && pair.identityConfirmed && pair.priceComparable && pair.best
        && offer.provider === pair.best.provider && offer.comparablePrice === pair.best.comparablePrice;
      const priceCaption = offer.basis && !pair.confirmed ? priceBasis(offer) : pair.confirmed ? "Расчётная цена с учётом текущих курса и расходов" : "Цена для справки — совместимость пока не подтверждена";
      const skuKindLabel = ({ fixed: "фиксированная цена", unit: "цена за единицу", amount: "цена за сумму" }[String(offer.sku_kind || "").toLowerCase()] || offer.sku_kind);
      const price = offer.rateIssue ? esc(apiPrice(offer)) : rub(offer.comparablePrice);
      const reason = offerReason(offer, stats[offer.provider], pair);
      const route = topupRouteLabel(offer);
      const extraReason = offer.preview && typeof offer.reason === "string" && offer.reason.trim() !== reason ? offer.reason.trim() : "";
      const terms = [
        ["Регион", offer.region ? regionLabel(offer.region) : "Не подтверждён"],
        ["Выдача", offer.delivery ? deliveryLabel(offer.delivery) : "Не подтверждена"],
        ["Платформа", [offer.platform === "mobile" ? "Для телефона" : offer.platform, offer.variant].filter(Boolean).join(" · ")],
        ["Наличие", stockLabel(offer)],
        ["SKU", !route && offer.source_id],
        ["Цена API", apiPrice(offer)],
        ["После пересчёта", !offer.rateIssue && rub(offer.priceRub)],
        ["Расходы", !offer.rateIssue && Number.isFinite(offer.feeRub) && rub(offer.feeRub)],
      ].filter(([, value]) => value);
      return `<div class="procurement-row ${isBest ? "compare-offer-best" : ""}">
        <div class="compare-offer-top"><strong>${esc(offer.provider)}</strong><div class="compare-offer-price"><small>${pair.confirmed ? "С расходами" : "Справочно"}</small>${price}</div></div>
        <div class="compare-offer-meta">${esc([regionLabel(offer.region), deliveryLabel(offer.delivery), stockLabel(offer)].join(" · "))}</div>
        ${offer.source_id && !route ? `<div class="offer-id">SKU: ${esc(offer.source_id)}</div>` : ""}
        ${reason ? `<div class="procurement-note">${esc(reason)}</div>` : ""}
        ${extraReason ? `<div class="procurement-note">${esc(extraReason)}</div>` : ""}
        ${renderTopupRequirements(offer.provider, offer, data.vouchers)}
        ${route && offer.title && offer.title !== (pair.nominal || pair.title) ? `<div class="compare-offer-sub">${esc(offer.title)}</div>` : ""}
        ${route ? `<div class="compare-offer-sub">${esc(route)}</div>` : ""}
        <details class="compare-offer-details"><summary>Детали цены и условия</summary>
          <dl class="offer-terms">${terms.map(([key, value]) => `<div><dt>${key}</dt><dd>${esc(value)}</dd></div>`).join("")}</dl>
          <div>${esc(offer.title)}</div><div class="compare-offer-sub">${esc(priceCaption)} · ${offer.rateIssue ? esc(offer.rateIssue) : esc(apiPrice(offer))}</div>${offer.category ? `<div class="compare-offer-sub">Категория: ${esc(offer.category)}</div>` : ""}${offer.category_slug ? `<div class="compare-offer-sub">Раздел API: ${esc(offer.category_slug)}</div>` : ""}${offer.priceChange ? `<div class="compare-offer-sub">${esc(priceChangeLabel(offer.priceChange))}</div>` : ""}${activationLabel(offer) ? `<div class="compare-offer-sub">${esc(activationLabel(offer))}</div>` : ""}${offer.raw_delivery ? `<div class="compare-offer-sub">Поле выдачи: ${esc(offer.raw_delivery)}</div>` : ""}${offer.delivery_evidence ? `<div class="compare-offer-sub">${esc(offer.delivery_evidence)}</div>` : ""}${skuKindLabel ? `<div class="compare-offer-sub">Модель цены: ${esc(skuKindLabel)} (не способ выдачи)</div>` : ""}${offer.updated_at ? `<div class="compare-offer-sub">Обновлено: ${timestamp(offer.updated_at)}</div>` : ""}<div class="compare-offer-sub">${offer.cache_loaded_at ? "Снимок: " + timestamp(offer.cache_loaded_at) : "Время снимка неизвестно"}</div></details></div>`;
    });
    const label = pair.priceComparable ? (tied
      ? "Одинаковая минимальная цена" : "Выгоднее по расчёту")
      : pair.availableAlone ? "Доступный вариант" : pair.filtered ? "Показаны предложения по фильтру" : "Справочно";
    const reasons = (pair.reasons || []).length
      ? `<details class="compare-reasons"><summary>Что проверить</summary><ul>${pair.reasons.map(reason => `<li>${esc(reason)}</li>`).join("")}</ul></details>` : "";
    return `<article class="comparison-card">
      <div class="comparison-card-head"><div class="comparison-sku">${esc(pair.nominal || pair.title)} · ${esc(pair.game || game)}</div></div>
      <div class="procurement-label">${label}${pair.priceComparable ? " · из " + offerCards.length : ""}</div>
      ${offerCards[0]}
      ${offerCards.length > 1 ? `<details class="procurement-more"${window.innerWidth >= 1001 ? " open" : ""}><summary>Другие предложения · ${offerCards.length - 1}</summary>${offerCards.slice(1).join("")}</details>` : ""}
      ${reasons}</article>`;
  };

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
  // A standalone item can also occur in the server's bounded unmatched sample.
  const unmatched = Object.fromEntries(Object.entries(data.unmatched || {}).map(([provider, rows]) =>
    [provider, rows.filter(row => !singles.some(single => single.provider === provider && row.source_id
      && single.source_id === row.source_id && single.title === row.title && single.price === row.price
      && single.currency === row.currency && single.region === row.region && single.delivery === row.delivery))]));
  const referenceStats = Object.fromEntries(Object.entries(unmatched).map(([provider, rows]) => {
    const total = stats[provider]?.unpaired_candidates || data.unmatched[provider].length;
    return [provider, { unpaired_candidates: total - data.unmatched[provider].length + rows.length }];
  }));
  const reference = renderReferenceOffers({ ...data, unmatched, stats: referenceStats }, filters, { apiPrice, unmatchedPrice, referenceTotal, priceBasis, stockLabel, regionLabel, deliveryLabel, activationLabel });
  const pager = visiblePairs.length > pageSize ? `<div class="provider-pagination"><button class="btn btn-quiet" id="provider-comparison-prev" ${state.providerComparisonPage <= 1 ? "disabled" : ""}>Назад</button><span class="muted">Страница ${state.providerComparisonPage} из ${pageCount} · показано ${number(visiblePairs.length)} SKU</span><button class="btn btn-quiet" id="provider-comparison-next" ${state.providerComparisonPage >= pageCount ? "disabled" : ""}>Далее</button></div>` : `<div class="muted">Позиций в основном списке: ${number(visiblePairs.length)}.</div>`;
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
  const filtersByGroup = (document.getElementById("provider-comparison-group")?.value || "none") !== "none";
  const groupsForPage = new Map();
  for (const pair of pageRows) {
    const bucket = pair.priceComparable ? "Сравнение" : pair.availableAlone ? "Без пары" : "Требуют проверки";
    const key = filtersByGroup ? bucket + " · " + groupValue(pair) : bucket;
    if (!groupsForPage.has(key)) groupsForPage.set(key, []);
    groupsForPage.get(key).push(pair);
  }
  const list = [...groupsForPage.entries()].map(([label, rows], index) => {
    const cards = rows.map(pairCard);
    const count = cards.length - (index === 0 ? 1 : 0);
    return (index === 0 ? cards.shift() : "") + (count
      ? `<details class="comparison-overview"><summary>${esc(label)} · ещё ${count}</summary>${cards.join("")}</details>` : "");
  }).join("");
  const pubgUnits = data.game === "PUBG Mobile" ? (data.recognized_units || []) : [];
  const pubgCatalogWarning = data.game === "PUBG Mobile" && pubgUnits.length
    ? `<div class="${pubgUnits.includes("UC") ? "muted" : "error-panel"}">${pubgUnits.includes("UC")
        ? `В сохранённых каталогах распознаны: ${pubgUnits.map(esc).join(", ")}. UC и WOW Coins разделяются как разные товары.`
        : `В сохранённых каталогах PUBG сейчас распознаны только: ${pubgUnits.map(esc).join(", ")}. UC не найдено. Это не означает, что UC = WOW Coins: проверь обновление категорий/каталогов поставщиков. Несопоставленные и неясные позиции показаны в диагностике.`}</div>` : "";
  const empty = !list && !reference.hasMatches
    ? (itemPairs.length || Object.values(unmatched).some(rows => rows.length)
      ? "Нет совпадений среди загруженных цен. Сбросьте фильтры или смените игру."
      : "Нет сохранённых цен для этой игры. Обновите цены или проверьте подключения.") : "";
  const failed = Object.values(stats).some(row => row.sync_status === "error" && !row.excluded_reason);
  box.innerHTML = `${failed ? '<div class="procurement-note">Часть источников не ответила. Их цены справочные. Повторите обновление позже.</div>' : ""}
    ${empty ? `<p class="muted">${empty}</p>` : ""}
    ${list}${list ? pager : ""}${list && reference.hasMatches
      ? `<details class="comparison-overview"><summary>Справочные цены без пары</summary>${reference.html}</details>`
      : reference.html}
    <details class="comparison-overview"><summary>Как рассчитаны цены</summary>
    <p class="muted">Сравниваем сохранённые предложения с учётом ваших курсов и расходов. Это оценка себестоимости, покупка недоступна.</p>
    ${[...problems].map(esc).join(" · ")}${pubgCatalogWarning}${diagnostics}</details>`;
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
    ? `<div class="error-panel">Обновление не удалось. ${esc(providerRefreshGuidance(sync.last_error_code))} Может отображаться предыдущий снимок.</div>`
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
