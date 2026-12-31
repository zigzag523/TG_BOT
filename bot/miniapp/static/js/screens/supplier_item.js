/** Explicit, device-local links. Only opaque versioned references are persisted. */
import { supplierRouteLabel } from "./supplier_route_label.js?v=258";
import { priceChangeLabel } from "./supplier_price_history.js?v=221";
import { api, esc, state } from "../core.js?v=202";

const sessions = new WeakMap();
const windowMs = 10 * 60 * 1000;
const rub = value => `${value.toLocaleString("ru-RU", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ₽`;
const date = stamp => Number.isFinite(Date.parse(stamp)) ? new Date(stamp).toLocaleString("ru-RU") : "нет даты";

export function itemEstimate(item, offer, now = Date.now()) {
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
  panel.innerHTML = `<details><summary>Моя карточка · оценка маржи</summary>
    <p class="muted">Найдите товар в локальном каталоге. При выборе проверим владельца и цену в Playerok.
    Привязки сохраняются на этом устройстве.</p>
    <div class="toolbar"><input class="field" maxlength="128" placeholder="Название или ID карточки">
    <button class="btn btn-quiet" data-search>Найти мои товары</button></div>
    <div data-results></div><div role="status"></div><div data-estimate></div></details>`;
  const status = panel.querySelector("[role=status]");
  const results = panel.querySelector("[data-results]");
  const current = ticket => state.providerComparisonData === session.data && panel.isConnected
    && sessions.get(panel) === session && ticket === session.request;

  session.verify = async (item_id, refresh) => {
    const ticket = ++session.request;
    session.item = null;
    session.links = [];
    panel.querySelector("[data-estimate]").innerHTML = "";
    status.textContent = refresh ? "Обновляем один каталог…" : "Проверяем карточку…";
    try {
      const item = await api("/api/plugins/comparison/item", { method: "POST", timeoutMs: 60000,
        body: { scope: data.item_scope, game: data.game, item_id, refresh } });
      if (!current(ticket) || item.scope !== data.item_scope || item.item_id !== item_id) return;
      if (refresh) {
        const previous = session.data;
        await reload(true);
        if (!current(ticket)) return;
        if (previous === session.data) throw new Error("Обновите сравнение.");
      }
      session.item = item;
      session.key = `pa.supplierLinks.v1.${item.version}.${data.game}`;
      session.links = readLinks(session.key);
      status.textContent = item.limited ? "Лимит обновления. Показан сохранённый снимок." : "";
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

function rulePreview(item, selected) {
  const candidates = selected.map(entry => {
    if (!entry) return "<li>Связанный товар недоступен. Проверьте привязку.</li>";
    const { offer, pair } = entry;
    const delivery = { direct_topup: "Прямое пополнение", login_topup: "По логину",
      redeem_code: "Код активации", gift_card_code: "Подарочная карта" };
    const kind = { currency: "Игровая валюта", gift_card: "Подарочная карта", pass: "Подписка" };
    const route = supplierRouteLabel(offer, "SKU ");
    return `<li>${esc([pair.game, kind[offer.product_type] || offer.product_type, offer.title,
      offer.quantity + " " + offer.unit, offer.region, offer.platform || "Уточните платформу",
      delivery[offer.delivery] || offer.delivery, offer.variant].filter(Boolean).join(" · "))}
      <br>${esc(offer.provider)}${route ? " · " + esc(route) : ""}</li>`;
  }).join("");
  return `<details class="comparison-diagnostics"><summary>Автозакупка · недоступна</summary>
    <p>Карточка Playerok · ${esc(item.item_id)}. Привязки ниже используются только для оценки маржи.</p>
    ${candidates ? `<ul>${candidates}</ul>` : "<p>Сначала сопоставьте карточку с точным товаром.</p>"}
    <p>Для правила потребуются подтверждённые условия, разрешённый поставщик и SKU, лимит цены и отдельное включение для этой карточки. Источник по умолчанию — общий, личный только по явному выбору.</p>
    <p>Закупка возможна только после проверки оплаты связанной сделки. Правило не создано.</p>
  </details>`;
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
  const compatible = selected.every(e => e && e.pair === selected[0].pair);
  const options = entries.filter(({ pair, offer }) => compatible && (!links.length || pair === selected[0].pair)
    && !links.includes(offer.link_ref) && pair.confirmed && offer.eligible
    && active(offer));
  section.innerHTML = `<h3>${esc(item.title)}</h3><p class="muted">${esc(item.item_id)} · ${date(item.observed)}
    · Продажа ${item.price > 0 ? rub(item.price) : "неизвестна"} · Комиссия ${item.commission ?? "?"}% · Вывод ${item.withdrawal ?? "?"}%
    <button class="btn btn-quiet" data-verify>Проверить заново</button></p>
    <p class="muted">Цена карточки действует для оценки 10 минут. Полная себестоимость включает закупку,
    комиссию продажи и вывод с суммы после комиссии. Порог округлён вверх до целого рубля.</p>
    <p>Подтвердите вручную, что номинал, регион, платформа и выдача совпадают с карточкой.</p>
    ${options.length && expiry > now ? `<select class="field"><option value="">Выберите точный SKU</option>
      ${options.map(({ pair, offer }, i) => `<option value="${i}">${esc([offer.provider, supplierRouteLabel(offer),
        pair.game, pair.nominal, offer.title, offer.region, offer.platform || "платформу проверить",
        offer.delivery, offer.variant, offer.price + " " + offer.currency, pair.standalone ? "Нет сравнимого аналога" : ""].filter(Boolean).join(" · "))}</option>`).join("")}
      </select><button class="btn" data-link>Подтверждаю совпадение и привязываю</button>`
      : !links.length ? '<div class="muted">Нужны свежая карточка, подтверждённый SKU с ID и действующие курсы.</div>' : ""}
    ${rulePreview(item, selected)}
    ${selected.map((entry, i) => {
      const offer = entry?.offer;
      const estimate = compatible && entry?.pair.confirmed && active(offer)
        ? itemEstimate(item, offer, now) : { issue: "Проверьте SKU и условия. Привязка не подтверждена." };
      return `<div class="workflow-step"><strong>${offer ? esc([offer.provider, supplierRouteLabel(offer), offer.title,
        offer.region, offer.delivery, offer.platform, offer.variant].filter(Boolean).join(" · ")) : "SKU исчез или изменился"}</strong>
        ${offer ? `<div>${esc(offer.price)} ${esc(offer.currency)} · ${date(offer.cache_loaded_at)}
          · ${!offer.stock_known ? "остаток неизвестен" : offer.available ? "в наличии" : "нет в наличии"}</div>
          ${entry.pair.standalone ? '<p class="muted">Нет сравнимого аналога. Это оценка одного предложения, а не лучший поставщик.</p>' : ""}
          ${offer.priceChange ? `<div class="muted">${esc(priceChangeLabel(offer.priceChange))}</div>` : ""}` : ""}
        ${estimate.issue ? `<p class="muted">Нужно проверить · ${esc(offer?.rateIssue || estimate.issue)}</p>`
          : `<div>Закупка с расходами ${rub(offer.comparablePrice)} · Полная себестоимость ${rub(estimate.full)}</div>
            <strong>Оценочная маржа ${rub(estimate.margin)} (${estimate.percent.toFixed(2)}%)</strong>
            <div>Безубыточность от ${rub(estimate.breakEven)} за товар</div>`}
        ${offer && (data.stats[offer.provider]?.connected || data.stats[offer.provider]?.available) ? `<button class="btn btn-quiet" data-refresh="${i}">Обновить этот каталог</button>` : ""}
        <button class="btn btn-quiet" data-remove="${i}">Отвязать</button></div>`;
    }).join("")}`;
  section.querySelector("[data-verify]").onclick = () => session.verify(item.item_id);
  const link = section.querySelector("[data-link]");
  if (link) link.onclick = () => {
    const index = section.querySelector("select").value;
    if (index === "" || !options[index]) return;
    const { offer } = options[index];
    if (Date.now() >= Math.min(expiry, offer.priceExpiry, offer.rateExpiry)) { redraw(); return; }
    session.save([...links, offer.link_ref]);
  };
  section.querySelectorAll("[data-remove]").forEach(button => {
    button.onclick = () => session.save(links.filter((_, i) => i !== Number(button.dataset.remove)));
  });
  section.querySelectorAll("[data-refresh]").forEach(button => {
    button.onclick = () => session.verify(item.item_id, links[button.dataset.refresh]);
  });
  return expiry > now ? expiry : Infinity;
}
