/** Read-only catalogue of exact supplier-specific products. No inferred equivalence or checkout. */
import { api, beginRead, esc, state } from "../core.js?v=266";
import { mountCatalogueListingDraft } from "./catalogue_listing_draft.js?v=278";
import { alternativeControls, mountCatalogueAlternatives } from "./catalogue_alternatives.js?v=318";
import { exactQuoteControls, mountExactQuote } from "./catalogue_exact_quote.js?v=314";
import { mountFoxreloadProducts } from "./foxreload_products.js?v=327";
import { mountG2bulkAccount } from "./g2bulk_account.js?v=327";
import { mountTopixGames } from "./topix_games.js?v=325";
import { mountResellcodesGiftcards } from "./resellcodes_giftcards.js?v=323";
import { mountBulkepinGiftcards } from "./bulkepin_giftcards.js?v=322";
import { mountGtdGiftcards } from "./gtd_giftcards.js?v=321";
import { mountConnectedProducts } from "./connected_products.js?v=329";
import { openCataloguePreview } from "./catalogue_listing_preview.js?v=318";
import { mappingRequestMarkup, mountMappingRequest } from "./catalogue_mapping_request.js?v=315";

const PAGE_SIZE = 20;
export function catalogueRows(data, now = Date.now()) {
  if (data?.catalog_schema_version !== 2 || data?.priority_game !== "catalogue") return [];
  const rows = [];
  // The backend binds its quote to the saved catalogue generation, not just one SKU timestamp.
  const snapshotGeneration = JSON.stringify([data.sync?.status,data.sync?.last_success_at,data.sync?.last_attempt_at,
    (data.brands || []).map(brand=>[brand.section,brand.slug,brand.loaded_at,brand.last_refresh_failed])]);
  for (const brand of data.brands || []) {
    const age = now - Date.parse(brand.loaded_at);
    const current = !data.stale && data.sync?.status !== "error" && !brand.last_refresh_failed &&
      Number.isFinite(age) && age >= 0 && age < 10 * 60 * 1000;
    for (const product of brand.products || []) for (const sku of product.skus || []) {
      const price = typeof sku.price_usd === "string" && /^[0-9]{1,10}(?:\.[0-9]{1,6})?$/.test(sku.price_usd) && /[1-9]/.test(sku.price_usd) ? sku.price_usd : null;
      const status = !current || price === null ? "unknown" : sku.in_stock === false || sku.stock === 0 ? "out" :
        sku.in_stock === true && (sku.stock === null || Number.isInteger(sku.stock) && sku.stock > 0) ? "available" : "unknown";
      rows.push({ id: sku.sku_id, name: sku.name, brand: brand.name, section: brand.section, region: brand.region,
        status, stock: sku.stock, price, loadedAt: brand.loaded_at, brandSlug: brand.slug, snapshotGeneration,
        exactVoucher: brand.section === "vouchers" && brand.category_slug === "gift-cards" &&
          /^[a-z0-9][a-z0-9_-]{0,119}$/.test(brand.slug || "") && !["orders","check"].includes(brand.slug) &&
          product.category_slug === "gift-cards" && product.fulfillment_type === "gift_card_code" &&
          sku.kind === "fixed" && sku.currency === "USD" && sku.sku_code === sku.sku_id &&
          sku.available === true && Array.isArray(sku.required_fields) && sku.required_fields.length === 0 });
    }
  }
  return rows.sort((a,b) => a.brand.localeCompare(b.brand) || a.name.localeCompare(b.name) || a.id.localeCompare(b.id));
}

// /api/plugins returns the current shop roster as {shop, rows}, never an array.
export function cataloguePartnerConnected(roster, provider, dashboard){
  const active=(dashboard?.connections||[]).filter(row=>row.active===true);
  return active.length===1 && active[0].status==="active" && roster?.shop===String(active[0].id) &&
    Array.isArray(roster.rows) && roster.rows.some(row=>row.key===provider && row.connected===true && row.status==="active");
}

export function mountProcurementCatalogue(host,data,openConnections){
  const roster=data?.partner_management,dashboard=state.bootstrap?.dashboard;
  const connected=key=>(data?.plugins||[]).some(row=>row.key===key&&row.connected===true&&row.status==="active");
  const partner=key=>cataloguePartnerConnected(roster,key,dashboard);
  mountProductCatalogue(host,(data?.plugins||[]).some(row=>row.key==="yupay_reseller"&&row.connected===true),openConnections,
    partner("gtd"),partner("bulkepin"),connected("resellcodes_rest"),partner("topix"),connected("foxreload_rest"));
}

export function mountProductCatalogue(host, connected, openConnections, gtdConnected = false, bulkepinConnected = false, resellcodesConnected = false, topixConnected = false, foxreloadConnected = false) {
  if (!host) return;
  if (!connected) {
    host.innerHTML = '<div data-connected-products></div><p class="muted">Подключите YuPay, чтобы увидеть его реальные товары.</p><button class="btn btn-quiet" data-catalogue-connect>Подключения</button><div data-foxreload-products></div><div data-topix-games></div><div data-resellcodes-giftcards></div><div data-bulkepin-giftcards></div><div data-gtd-giftcards></div><div data-g2bulk-account></div>';
    host.querySelector("[data-catalogue-connect]")?.addEventListener("click", openConnections);
    mountConnectedProducts(host.querySelector("[data-connected-products]"));
    mountGtdGiftcards(host.querySelector("[data-gtd-giftcards]"), gtdConnected, openConnections);
    mountBulkepinGiftcards(host.querySelector("[data-bulkepin-giftcards]"), bulkepinConnected, openConnections);
    mountResellcodesGiftcards(host.querySelector("[data-resellcodes-giftcards]"), resellcodesConnected, openConnections);
    mountTopixGames(host.querySelector("[data-topix-games]"), topixConnected, openConnections);
    mountFoxreloadProducts(host.querySelector("[data-foxreload-products]"), foxreloadConnected, openConnections);
    mountG2bulkAccount(host.querySelector("[data-g2bulk-account]"));
    return;
  }
  host.innerHTML = '<div class="section-title">Каталог товаров</div><p class="muted">Подключённый каталог YuPay · только чтение. Откройте товар для точного сравнения подключённых источников.</p><div class="toolbar"><input class="field" type="search" maxlength="100" placeholder="Поиск товара или бренда" aria-label="Поиск товара" data-catalogue-search><button class="btn btn-quiet" data-catalogue-load>Обновить / загрузить ещё</button></div><label class="field-label"><select class="field" aria-label="Наличие" data-catalogue-status><option value="available">Доступные товары</option><option value="out">Нет в наличии</option><option value="unknown">Наличие неизвестно</option><option value="all">Все загруженные</option></select></label><div data-catalogue-preview-note aria-live="polite" class="muted"></div><div data-catalogue-listing-draft hidden></div><div data-catalogue-result aria-live="polite"></div><div data-connected-products></div><div data-foxreload-products></div><div data-topix-games></div><div data-resellcodes-giftcards></div><div data-bulkepin-giftcards></div><div data-gtd-giftcards></div><div data-g2bulk-account></div>';
  mountConnectedProducts(host.querySelector("[data-connected-products]"));
  mountGtdGiftcards(host.querySelector("[data-gtd-giftcards]"), gtdConnected, openConnections);
  mountBulkepinGiftcards(host.querySelector("[data-bulkepin-giftcards]"), bulkepinConnected, openConnections);
  mountResellcodesGiftcards(host.querySelector("[data-resellcodes-giftcards]"), resellcodesConnected, openConnections);
  mountTopixGames(host.querySelector("[data-topix-games]"), topixConnected, openConnections);
  mountFoxreloadProducts(host.querySelector("[data-foxreload-products]"), foxreloadConnected, openConnections);
  mountG2bulkAccount(host.querySelector("[data-g2bulk-account]"));
  const search = host.querySelector("[data-catalogue-search]");
  const status = host.querySelector("[data-catalogue-status]");
  const button = host.querySelector("[data-catalogue-load]");
  const result = host.querySelector("[data-catalogue-result]");
  const draftHost = host.querySelector("[data-catalogue-listing-draft]");
  const previewNote = host.querySelector("[data-catalogue-preview-note]");
  let data, page = 1, expiryTimer, draftSku;
  function render() {
    if (!data || host.isConnected === false) return;
    clearTimeout(expiryTimer);
    const query = search.value.trim().toLocaleLowerCase();
    const all = catalogueRows(data);
    const idCounts = new Map();
    for (const row of all) idCounts.set(row.id,(idCounts.get(row.id)||0)+1);
    const rows = all.filter(row => (status.value === "all" || status.value === row.status) &&
      [row.brand,row.name,row.region,row.id].join(" ").toLocaleLowerCase().includes(query));
    const pages = Math.max(1, Math.ceil(rows.length / PAGE_SIZE));
    page = Math.min(page, pages);
    const partial = data.partial || data.details_status === "unavailable" || data.limit_hit || data.stale || data.sync?.status === "error" || all.some(row => row.status === "unknown");
    result.innerHTML = `<p class="muted">${partial ? "Данные неполные или требуют обновления" : "Загружен весь доступный каталог"} · Бренды ${esc(data.done ?? "—")} из ${esc(data.total ?? "—")} · неподтверждённых SKU: ${esc(data.rejected_skus ?? "—")} · пропущенных брендов: ${esc(data.rejected_brands ?? "—")}</p>${data.limit_hit ? '<p class="muted">Достигнут лимит снимка. Каталог не полный.</p>' : ""}
      ${data.details_status === "unavailable" ? '<p class="muted">Не удалось обновить ни одну карточку бренда. При следующей загрузке проверим остальные.</p>' : ""}
      <p class="muted">Найдено: ${rows.length} из ${all.length} загруженных товаров.</p>
      <div class="provider-offer-list">${rows.slice((page-1)*PAGE_SIZE,page*PAGE_SIZE).map(row => `<article class="provider-offer-card"><div class="provider-offer-head"><strong>${esc(row.name)}</strong><strong>${row.price === null ? "Цена неизвестна" : (row.status === "unknown" ? "Справочно: " : "") + esc(row.price) + " USD"}</strong></div><div class="provider-offer-meta"><span>${esc(row.brand)}</span><span>${row.section === "topups" ? "Пополнение" : "Подарочная карта"}</span><span>Регион: ${esc(row.region ?? "не указан")}</span></div><details><summary>Предложения · YuPay · ${row.status === "available" ? "В наличии" : row.status === "out" ? "Нет в наличии" : "Наличие не подтверждено"}</summary><p class="muted">SKU: ${esc(row.id)} · остаток: ${esc(row.stock ?? "не учитывается")} · данные: ${esc(row.loadedAt)}. Цена поставщика без пересчёта комиссий; не означает возможность заказа.</p>${row.status === "available" ? `${idCounts.get(row.id)===1 ? exactQuoteControls(row,state.bootstrap?.dashboard)+mappingRequestMarkup(row) : '<p class="muted">Точный SKU неоднозначен. Обновите каталог.</p>'}${alternativeControls(row)}<button type="button" class="btn btn-quiet" data-catalogue-draft="${esc(row.id)}">Подготовить черновик</button> <button type="button" class="btn btn-quiet" data-catalogue-estimate="${esc(row.id)}">Оценить прибыль</button>${row.section === "vouchers" ? ` <button type="button" class="btn btn-quiet" data-catalogue-preview="${esc(row.id)}">Найти мою карточку для расчёта</button>` : '<p class="muted">Платформа и условия для расчёта пока не подтверждены.</p>'}` : ""}</details></article>`).join("") || '<p class="muted">В загруженной части каталога нет подходящих товаров. Проверьте фильтр или загрузите ещё.</p>'}</div>
      <div class="provider-pagination"><button class="btn btn-quiet" data-catalogue-prev ${page===1?"disabled":""}>Назад</button><span>${page} / ${pages}</span><button class="btn btn-quiet" data-catalogue-next ${page===pages?"disabled":""}>Далее</button></div>`;
    for (const panel of result.querySelectorAll?.("[data-catalogue-alternatives]") || [])
      mountCatalogueAlternatives(panel,id=>catalogueRows(data).find(row=>row.id===id));
    for (const panel of result.querySelectorAll?.("[data-catalogue-quote]") || [])
      mountExactQuote(panel,id=>{
        const matches=catalogueRows(data).filter(row=>row.id===id);
        return matches.length===1 ? matches[0] : null;
      });
    for (const panel of result.querySelectorAll?.("[data-voucher-mapping]") || [])
      mountMappingRequest(panel,id=>{
        const matches=catalogueRows(data).filter(row=>row.id===id);
        return matches.length===1 ? matches[0] : null;
      });
    const openDraft = (id, estimateOpen = false) => {
      const lookup = id => catalogueRows(data).find(row => row.id === id);
      const row = lookup(id);
      if (row?.status !== "available" || !draftHost) return;
      if (!draftHost.hidden && draftSku !== id) {
        const note = draftHost.querySelector("[data-draft-note]");
        if (note) note.textContent = "Черновик уже открыт. Закройте его, прежде чем выбрать другой товар.";
        draftHost.scrollIntoView?.({block:"nearest"}); return;
      }
      if (draftHost.hidden) {
        draftSku = id;
        mountCatalogueListingDraft(draftHost,row,lookup);
      }
      if (estimateOpen) {
        const estimate = draftHost.querySelector("[data-draft-estimate]");
        const details = estimate?.querySelector("details");
        if (details) details.open = true;
        estimate?.scrollIntoView?.({block:"nearest"});
      } else draftHost.scrollIntoView?.({block:"nearest"});
    };
    for (const button of result.querySelectorAll?.("[data-catalogue-draft]") || [])
      button.addEventListener("click", () => openDraft(button.dataset.catalogueDraft));
    for (const button of result.querySelectorAll?.("[data-catalogue-estimate]") || [])
      button.addEventListener("click", () => openDraft(button.dataset.catalogueEstimate,true));
    for (const button of result.querySelectorAll?.("[data-catalogue-preview]") || []) {
      button.addEventListener("click", () => {
        const row = catalogueRows(data).find(row => row.id === button.dataset.cataloguePreview);
        if (previewNote) previewNote.textContent = openCataloguePreview(row);
      });
    }
    result.querySelector("[data-catalogue-prev]")?.addEventListener("click", () => {page--; render();});
    result.querySelector("[data-catalogue-next]")?.addEventListener("click", () => {page++; render();});
    const expiry = Math.min(...all.filter(row => row.status !== "unknown")
      .map(row => Date.parse(row.loadedAt) + 10 * 60 * 1000));
    if (Number.isFinite(expiry)) expiryTimer = setTimeout(render, Math.max(20, expiry - Date.now() + 20));
  }
  async function load(refresh) {
    clearTimeout(expiryTimer);
    data = undefined;
    const current = beginRead(host);
    button.disabled = true;
    result.textContent = "Загружаем товары…";
    try {
      const next = await api("/api/plugins/yupay/catalog?game=catalogue" + (refresh ? "&refresh=1" : ""));
      if (!current()) return;
      data = next;
      page = 1; render();
    } catch (error) {
      if (current()) { data = undefined; result.textContent = "Каталог недоступен: " + error.message; }
    } finally { if (current()) button.disabled = false; }
  }
  search.addEventListener("input", () => {page=1; render();});
  status.addEventListener("change", () => {page=1; render();});
  button.addEventListener("click", () => load(true));
  void load(false);
}
