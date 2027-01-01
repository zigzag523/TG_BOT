/** Explicit, device-local links. Preview routes are separately opted in on the server. */
import { offerDescription, supplierRouteLabel } from "./supplier_route_label.js?v=266";
import { priceChangeLabel } from "./supplier_price_history.js?v=266";
import { api, esc, state } from "../core.js?v=266";
import { mountPaymentEvidence } from "./procurement_payment_evidence.js?v=314";

const sessions = new WeakMap();
const windowMs = 10 * 60 * 1000;
const rub = value => `${value.toLocaleString("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ₽`;
const date = stamp => Number.isFinite(Date.parse(stamp)) ? new Date(stamp).toLocaleString("ru-RU") : "нет даты";

const compatibilityIssue = item => item.compatibility_status === "conflict"
  ? item.compatibility_reason || "Карточка не соответствует выбранному товару. Выберите подходящую категорию или карточку."
  : "";

export function itemEstimate(item, offer, now = Date.now()) {
  const conflict = compatibilityIssue(item);
  if (conflict) return { issue: conflict };
  const age = now - Date.parse(item.observed);
  if (!(age >= 0 && age < windowMs)) return { issue: "Обновите цену карточки" };
  if (item.status !== "APPROVED" || !Number.isFinite(item.price) || item.price <= 0)
    return { issue: "Нужна активная карточка с ценой продажи" };
  if (![10, 20].includes(item.commission) || !Number.isFinite(item.withdrawal)
      || item.withdrawal < 0 || item.withdrawal >= 100)
    return { issue: "Задайте комиссию продажи и процент вывода в настройках прибыли" };
  if (!offer.eligible || !Number.isFinite(offer.comparablePrice) || offer.comparablePrice <= 0
      || !(offer.priceExpiry > now && offer.rateExpiry > now))
    return { issue: offer.rateIssue || "Проверьте наличие, условия и срок цены" };
  // Withdrawal is charged on seller credit, after the marketplace commission.
  const retained = (1 - item.commission / 100) * (1 - item.withdrawal / 100);
  const full = offer.comparablePrice + item.price * (1 - retained);
  const margin = item.price - full;
  return { full, margin, percent: margin / item.price * 100,
    breakEven: Math.ceil(offer.comparablePrice / retained) };
}

function readLinks(key) {
  try {
    const list = JSON.parse(window.localStorage.getItem(key) || "[]");
    if (Array.isArray(list)) return [...new Set(list.filter(ref => /^v1-[a-f0-9]{64}$/.test(ref)))];
  } catch { /* No persistent storage. */ }
  return [];
}

function createSession(panel, data, redraw, reload) {
  const session = { data, item: null, links: [], request: 0 };
  panel.innerHTML = `<details><summary>Моя карточка · закупка и маржа</summary>
    <p class="muted">Найдите товар в локальном каталоге. При выборе проверим владельца и цену в Playerok.
    Привязки хранятся на устройстве. Разрешённые для расчёта SKU сохраняются в магазине для этой карточки и игры.</p>
    <div class="toolbar"><input class="field" maxlength="128" aria-label="Название или ID карточки" placeholder="Название или ID карточки">
    <button class="btn btn-quiet" data-search>Найти мои товары</button></div>
    <div data-results></div><div role="status"></div><div data-estimate></div><div data-payment-evidence hidden></div></details>`;
  const status = panel.querySelector("[role=status]");
  const results = panel.querySelector("[data-results]");
  const current = ticket => state.providerComparisonData === session.data && panel.isConnected
    && sessions.get(panel) === session && ticket === session.request;

  session.verify = async (item_id, refresh, changes) => {
    const ticket = ++session.request;
    session.item = null;
    session.paymentItem = null;
    const paymentHost = panel.querySelector("[data-payment-evidence]");
    if (paymentHost) { paymentHost.hidden = true; paymentHost.innerHTML = ""; }
    session.links = [];
    panel.querySelector("[data-estimate]").innerHTML = "";
    status.textContent = refresh ? "Обновляем один каталог…" : "Проверяем карточку…";
    if (changes) status.textContent = "Проверяем карточку и сохраняем маршруты…";
    try {
      const item = await api("/api/plugins/comparison/item", { method: "POST", timeoutMs: 60000,
        body: { scope: data.item_scope, game: data.game, item_id, refresh, ...changes } });
      if (!current(ticket) || item.scope !== data.item_scope || item.item_id !== item_id) return;
      if (refresh || changes || item.routes?.length) {
        const previous = session.data;
        await reload(true);
        if (!current(ticket)) return;
        if (previous === session.data) throw new Error("Обновите сравнение.");
      }
      session.item = item;
      session.key = `pa.supplierLinks.v1.${item.version}.${data.game}`;
      session.links = [...new Set([...readLinks(session.key), ...(item.routes || [])])];
      status.textContent = item.limited ? "Лимит обновления. Показан сохранённый снимок."
        : changes ? "Маршруты для расчёта сохранены." : "";
      redraw();
    } catch (error) {
      if (current(ticket)) status.textContent = error.message;
    }
  };

  panel.querySelector("[data-search]").onclick = async () => {
    const q = panel.querySelector("input").value.trim();
    if (q.length < 2) { status.textContent = "Введите минимум два символа."; return; }
    const ticket = ++session.request;
    status.textContent = "Поиск…";
    results.innerHTML = "";
    session.item = null;
    session.paymentItem = null;
    const paymentHost = panel.querySelector("[data-payment-evidence]");
    if (paymentHost) { paymentHost.hidden = true; paymentHost.innerHTML = ""; }
    panel.querySelector("[data-estimate]").innerHTML = "";
    try {
      const found = await api(`/api/items/cached-search?${new URLSearchParams({ q, connection_id: data.shop })}`);
      if (!current(ticket) || String(found.connection_id) !== data.shop) return;
      status.textContent = found.items.length ? "" : "Нет карточек. Обновите свой каталог товаров.";
      results.innerHTML = found.items.map((row, i) => `<button class="btn btn-quiet" data-item="${i}">
        ${esc(row.name)} · ${esc(row.id)}</button>`).join("");
      results.querySelectorAll("button").forEach(button => {
        button.onclick = () => session.verify(found.items[button.dataset.item].id);
      });
    } catch (error) {
      if (current(ticket)) status.textContent = error.message;
    }
  };
  session.save = refs => {
    try {
      window.localStorage.setItem(session.key, JSON.stringify(refs));
      session.links = refs;
      status.textContent = "";
      redraw();
    } catch { status.textContent = "Не удалось сохранить привязку на устройстве."; }
  };
  return session;
}

export function sameProduct(offers, voucher) {
  if (new Set(offers.map(row => row.provider)).size !== offers.length) return false;
  const fields = ["game", "product_type", "unit", "quantity", "region", "delivery"];
  if (!voucher) fields.push("platform");
  return fields.every(key => offers[0][key] && offers.every(row => row[key] === offers[0][key]))
    && offers.every(row => row.variant === offers[0].variant && row.platform === offers[0].platform
      && row.stock_mode !== "on_demand" && !row.preview && !row.currency_assumed && (!row.activation_country || row.country_compatibility === "allowed") && row.country_compatibility !== "blocked");
}

function routeIssue(entry, data, item, now) {
  const conflict = compatibilityIssue(item);
  if (conflict) return conflict;
  if (!entry) return "SKU исчез или изменился";
  const { offer, pair } = entry;
  const stats = data.stats[offer.provider];
  if (!stats?.connected) return "Нет активного подключения поставщика";
  if (stats.sync_status !== "ok" || offer.cache_refresh_failed) return "Обновите каталог поставщика";
  if (!offer.stock_known) return "Остаток неизвестен";
  if (!offer.available) return "Нет в наличии";
  if (!offer.fresh) return "Цена устарела или срок неизвестен";
  if ((!pair.standalone && !pair.identity_confirmed) || !sameProduct([offer], data.vouchers))
    return "Проверьте платформу, регион, выдачу и условия SKU";
  return itemEstimate(item, offer, now).issue || "";
}

function rulePreview(item, routes, data, now) {
  if (compatibilityIssue(item)) return `<div class="workflow-step" role="status"><strong>Расчёт недоступен</strong>
    <p>Выберите подходящую карточку или товар в закупках. Существующие маршруты можно исключить.</p></div>`;
  const ready = routes.filter(entry => !routeIssue(entry, data, item, now));
  const compatible = ready.length && ready.every(e => e.pair === ready[0].pair)
    && sameProduct(ready.map(e => e.offer), data.vouchers);
  const best = compatible && ready.sort((a, b) => a.offer.comparablePrice - b.offer.comparablePrice)[0].offer;
  const estimate = best && itemEstimate(item, best, now);
  return `<div class="workflow-step" role="status"><strong>Предпросмотр закупки · доступно ${compatible ? ready.length : 0} из ${routes.length}</strong>
    ${best ? `<p>${ready.length > 1 ? "Минимальная цена" : "Единственный вариант"} · ${esc(best.provider)} · ${esc(supplierRouteLabel(best, "SKU "))} · ${esc(best.title)}</p>
      <div class="preview-conditions">${esc(offerDescription(best))}</div>
      <div class="preview-total"><span>Товар и расходы</span><strong>${rub(best.comparablePrice)}</strong></div>
      <div class="muted">Товар ${rub(best.priceRub)} + расходы ${rub(best.feeRub)}</div>
      <div class="preview-total"><span>С комиссией продажи и выводом</span><strong>${rub(estimate.full)}</strong></div>
      <div class="preview-total"><span>Оценочная маржа</span><strong>${rub(estimate.margin)}</strong></div>
      ${estimate.margin <= 0 ? "<strong>Нет прибыли при текущей цене продажи</strong>" : ""}`
      : !routes.length ? "<p>Привяжите SKU и разрешите его для расчёта.</p>"
      : ready.length ? "<p>Маршруты больше не совпадают. Проверьте привязки.</p>"
      : "<p>Нет доступных маршрутов. Причины указаны ниже.</p>"}
    <p class="muted">Только расчёт по сохранённым ценам. Автозакупка и выдача отключены. Для запуска нужны проверка оплаты сделки, лимиты, защита от повторного списания и подтверждение результата у поставщика.</p></div>`;
}

/** Open the existing verified seller-item workflow for one exact catalogue ref. */
export function focusCatalogueOffer(data, ref) {
  const panel = document.getElementById("supplier-item-panel");
  const session = panel && sessions.get(panel);
  if (!session || session.data !== data || state.providerComparisonData !== data ||
      !/^v1-[a-f0-9]{64}$/.test(ref)) return false;
  session.preferredRef = ref;
  session.request++;
  session.item = null;
  session.paymentItem = null;
  const paymentHost = panel.querySelector("[data-payment-evidence]");
  if (paymentHost) { paymentHost.hidden = true; paymentHost.innerHTML = ""; }
  session.links = [];
  panel.querySelector("[data-results]").innerHTML = "";
  panel.querySelector("[data-estimate]").innerHTML = "";
  panel.querySelector("[role=status]").textContent = "Выберите свою карточку для предварительного расчёта по выбранному SKU.";
  const details = panel.querySelector("details");
  if (details) details.open = true;
  panel.querySelector("input")?.focus?.();
  return true;
}

export function renderItemPanel(data, pairs, redraw, reload, now) {
  const panel = document.getElementById("supplier-item-panel");
  if (!panel) return Infinity;
  if (!data.item_scope) {
    sessions.delete(panel);
    panel.innerHTML = '<div class="muted">Для расчёта маржи выберите свой подтверждённый магазин.</div>';
    return Infinity;
  }
  let session = sessions.get(panel);
  if (!session || session.data.item_scope !== data.item_scope || session.data.game !== data.game) {
    session = createSession(panel, data, redraw, reload);
    sessions.set(panel, session);
  }
  session.data = data;
  const { item, links } = session;
  if (!item) return Infinity;
  // Keep diagnostic input stable while the price table redraws.
  const paymentHost = panel.querySelector("[data-payment-evidence]");
  const paymentEnabled = state.bootstrap?.user?.can_check_procurement_payment === true;
  if (paymentHost && (session.paymentItem !== item || session.paymentEnabled !== paymentEnabled)) {
    session.paymentItem = item;
    session.paymentEnabled = paymentEnabled;
    mountPaymentEvidence(paymentHost, Number(data.shop), item.item_id, () =>
      panel.isConnected && !panel.hidden && sessions.get(panel) === session && session.item === item
      && state.providerComparisonData === session.data);
  }
  const expiry = Date.parse(item.observed) + windowMs;
  const section = panel.querySelector("[data-estimate]");
  const entries = pairs.flatMap(pair => pair.offers.filter(o => o.link_ref).map(offer => ({ pair, offer })));
  const active = offer => {
    const stats = data.stats[offer.provider];
    return stats?.sync_status === "ok" && (stats.connected === true || stats.available === true);
  };
  const selected = links.map(ref => {
    const hits = entries.filter(e => e.offer.link_ref === ref);
    return hits.length === 1 ? hits[0] : null;
  });
  const allowed = item.routes || [];
  const routes = allowed.map(ref => selected[links.indexOf(ref)]);
  const compatible = selected.every(e => e && e.pair === selected[0].pair);
  const conflict = compatibilityIssue(item);
  const options = entries.filter(({ pair, offer }) => !conflict && compatible && (!links.length || pair === selected[0].pair)
    && !links.includes(offer.link_ref) && offer.eligible && active(offer)
    && (pair.confirmed || (pair.identity_confirmed && sameProduct([offer], data.vouchers))));
  const preferred = session.preferredRef && entries.find(e => e.offer.link_ref === session.preferredRef);
  const preferredIssue = preferred ? routeIssue(preferred, data, item, now) : "Точный SKU больше не доступен в сравнении.";
  const canConfirmPreferred = preferred && !conflict && compatible && (!links.length || preferred.pair === selected[0].pair) &&
    !allowed.includes(preferred.offer.link_ref) && active(preferred.offer) && !preferredIssue && expiry > now;
  section.innerHTML = `<h3>${esc(item.title)}</h3><p class="muted">${esc(item.item_id)} · ${date(item.observed)}
    · Продажа ${item.price > 0 ? rub(item.price) : "неизвестна"} · Комиссия ${item.commission ?? "?"}% · Вывод ${item.withdrawal ?? "?"}%
    <button class="btn btn-quiet" data-verify>Проверить заново</button></p>
    <p class="muted">Цена карточки действует для оценки 10 минут. Полная себестоимость включает закупку,
    комиссию продажи и вывод с суммы после комиссии. Порог округлён вверх до целого рубля.</p>
    ${conflict ? `<p role="alert">${esc(conflict)} Выберите подходящую карточку или товар.</p>`
      : `<p class="muted">${esc(item.compatibility_reason || "Совместимость не подтверждена. Только предварительная оценка.")}</p>
        <p>Проверьте вручную, что номинал, регион, платформа и выдача совпадают с карточкой.</p>`}
    ${session.preferredRef ? `<div class="workflow-step"><strong>SKU из каталога · предварительный расчёт</strong>
      ${preferred ? `<p>${esc(preferred.offer.title)} · ${esc(supplierRouteLabel(preferred.offer, "SKU "))} · ${esc(offerDescription(preferred.offer))}</p>` : ""}
      ${allowed.includes(session.preferredRef) ? '<p>Предложение уже разрешено для расчёта.</p>'
        : canConfirmPreferred ? '<button class="btn" data-preview-confirm>Подтверждаю совпадение · только расчёт</button>'
        : `<p class="muted">${esc(preferredIssue || "Сначала исключите несовместимые маршруты или проверьте текущие цены.")}</p>`}
      <button class="btn btn-quiet" data-preview-clear>Выбрать другой SKU вручную</button></div>`
      : options.length && expiry > now ? `<select class="field" aria-label="Точный SKU поставщика"><option value="">Выберите точный SKU</option>
      ${options.map(({ pair, offer }, i) => `<option value="${i}">${esc([offer.provider, supplierRouteLabel(offer),
        pair.game, pair.nominal, offer.title, offerDescription(offer), offer.price + " " + offer.currency, pair.standalone ? "Нет сравнимого аналога" : ""].filter(Boolean).join(" · "))}</option>`).join("")}
      </select><button class="btn" data-link>Подтверждаю совпадение и привязываю</button>`
      : !conflict && !links.length ? '<div class="muted">Нужны свежая карточка, подтверждённый SKU с ID и действующие курсы.</div>' : ""}
    ${rulePreview(item, routes, data, now)}
    ${selected.map((entry, i) => {
      const offer = entry?.offer;
      const permitted = allowed.includes(links[i]);
      const issue = routeIssue(entry, data, item, now);
      const canEstimate = !conflict && (!issue || (!permitted && compatible && entry?.pair.confirmed && active(offer)));
      const estimate = canEstimate ? itemEstimate(item, offer, now) : { issue };
      return `<div class="workflow-step"><strong>${offer ? esc([offer.provider, supplierRouteLabel(offer), offer.title,
        offerDescription(offer)].filter(Boolean).join(" · ")) : "SKU исчез или изменился"}</strong>
        ${offer ? `<div>${esc(offer.price)} ${esc(offer.currency)} · ${date(offer.cache_loaded_at)}
          · ${!offer.stock_known ? "остаток неизвестен" : offer.available ? "в наличии" : "нет в наличии"}</div>
          ${entry.pair.standalone ? '<p class="muted">Нет сравнимого аналога. Это оценка одного предложения, а не лучший поставщик.</p>' : ""}
          ${offer.priceChange ? `<div class="muted">${esc(priceChangeLabel(offer.priceChange))}</div>` : ""}` : ""}
        ${estimate.issue ? `<p class="muted">Нужно проверить · ${esc(conflict || offer?.rateIssue || estimate.issue)}</p>`
          : `<div>Закупка с расходами ${rub(offer.comparablePrice)} · Полная себестоимость ${rub(estimate.full)}</div>
            <strong class="estimate-margin">Оценочная маржа ${rub(estimate.margin)} (${estimate.percent.toFixed(2)}%)</strong>
            <div>Безубыточность от ${rub(estimate.breakEven)} за товар</div>`}
        ${!conflict && offer && (data.stats[offer.provider]?.connected || data.stats[offer.provider]?.available) ? `<button class="btn btn-quiet" data-refresh="${i}">Обновить этот каталог</button>` : ""}
        ${permitted ? `<button class="btn btn-quiet" data-route="${i}">Исключить из расчёта</button>`
          : `${issue ? (estimate.issue ? "" : `<p class="muted">Для закупки недоступно · ${esc(issue)}</p>`)
            : `<button class="btn" data-route="${i}">Разрешить для расчёта</button>`}
          <button class="btn btn-quiet" data-remove="${i}">Отвязать</button>`}</div>`;
    }).join("")}`;
  section.querySelector("[data-verify]").onclick = () => session.verify(item.item_id);
  if (session.preferredRef) {
    const confirm = section.querySelector("[data-preview-confirm]");
    if (canConfirmPreferred && confirm) confirm.onclick = () => {
      if (state.providerComparisonData !== data || session.data !== data || session.item !== item || sessions.get(panel) !== session ||
          Date.now() >= Math.min(expiry, preferred.offer.priceExpiry, preferred.offer.rateExpiry)) { redraw(); return; }
      return session.verify(item.item_id, undefined, { version: item.version, routes: [...allowed, preferred.offer.link_ref] });
    };
    const clear = section.querySelector("[data-preview-clear]");
    if (clear) clear.onclick = () => { session.preferredRef = null; redraw(); };
  }
  const link = section.querySelector("[data-link]");
  if (link) link.onclick = () => {
    const index = section.querySelector("select").value;
    if (conflict || index === "" || !options[index]) return;
    const { offer } = options[index];
    if (Date.now() >= Math.min(expiry, offer.priceExpiry, offer.rateExpiry)) { redraw(); return; }
    session.save([...links, offer.link_ref]);
  };
  section.querySelectorAll("[data-route]").forEach(button => {
    button.onclick = () => {
      const ref = links[button.dataset.route];
      if (conflict && !allowed.includes(ref)) return;
      const routes = allowed.includes(ref) ? allowed.filter(r => r !== ref) : [...allowed, ref];
      return session.verify(item.item_id, undefined, { version: item.version, routes });
    };
  });
  section.querySelectorAll("[data-remove]").forEach(button => {
    button.onclick = () => session.save(links.filter((_, i) => i !== Number(button.dataset.remove)));
  });
  section.querySelectorAll("[data-refresh]").forEach(button => {
    button.onclick = () => session.verify(item.item_id, links[button.dataset.refresh]);
  });
  return expiry > now ? expiry : Infinity;
}
