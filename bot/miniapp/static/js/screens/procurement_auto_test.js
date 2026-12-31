import { api, esc, makeRequestId } from "../core.js?v=202";

const prefix = "/api/procurement/mock/auto/";
const amount = value => Number.isSafeInteger(value) ? `${value} TEST` : "—";
const eventIds = new Map();
function eventIdFor(key) {
  try { return eventIds.get(key) || sessionStorage.getItem("pa.autoTest." + key); }
  catch { return eventIds.get(key); }
}
function saveEventId(key, id) {
  if (id) eventIds.set(key, id);
  else eventIds.delete(key);
  try {
    if (id) sessionStorage.setItem("pa.autoTest." + key, id);
    else sessionStorage.removeItem("pa.autoTest." + key);
  } catch { /* Keep the pending ID while this Mini App remains open. */ }
}
const statuses = {
  UNKNOWN: "Сумма TEST в резерве до сверки.", BLOCKED: "Заказ остановлен проверками",
  SUCCESS: "Подтверждён", DECLINED: "Отклонён", REFUNDED: "Резерв возвращён",
  delivered: "Тестовая выдача подтверждена", delivery_review: "Выдача требует проверки",
  duplicate: "Событие уже обработано", ignored: "Нет действия для этой сделки"
};

export async function mountAutoTest(host, orders, current, shop) {
  const cid = Number(shop);
  if (!(Number.isSafeInteger(cid) && cid > 0)) return;
  async function send(route, body, query) {
    const search = query ? "?" + new URLSearchParams({ connection_id: cid, ...query }) : "";
    const data = await api(prefix + route + search, body && { method: "POST", body });
    if (!current() || data.demo !== true || data.currency !== "TEST" || data.connection_id !== cid) {
      throw new Error("invalid demo response");
    }
    return data;
  }
  const capabilities = await send("capabilities").catch(() => null);
  if (!current() || typeof capabilities?.available !== "boolean" || !Array.isArray(capabilities.items)
      || !["available", "held", "spent"].every(key => Number.isSafeInteger(capabilities.balance?.[key]))) return;

  const items = capabilities.items;
  const canOrder = item => capabilities.available && Array.isArray(item.routes) && item.routes.length > 0;
  const firstAvailable = items.findIndex(canOrder);
  const itemLabel = item => item?.identity?.unit === "points"
    ? `Демо · ${esc(item.identity.amount)} единиц` : esc(item?.product || "Демо-товар");
  host.innerHTML = `<summary>Автозакупка · TEST</summary>
    <p>Демо-магазин · общий источник. Тестовая оплата запускается отдельно.</p>
    <div data-balance></div>
    ${firstAvailable >= 0 ? '<button type="button" data-setup class="btn btn-quiet">Открыть тестовый остаток</button>'
      : '<p>Сейчас нет предложений для автозакупки TEST. Сохранённые заказы доступны для сверки.</p>'}
    ${items.length ? `<label class="field-label">Карточка тестового магазина<select class="field" data-item>
      ${items.map((row, i) => `<option value="${i}" ${i === firstAvailable ? "selected" : ""}>${itemLabel(row)} · ${esc(row.item_id)}${canOrder(row) ? "" : " · нет предложений"}</option>`).join("")}
    </select></label><div data-rule></div>` : ""}
    <div role="status"></div>`;
  orders.innerHTML = `<summary>Автозаказы TEST</summary><div data-auto-history></div><div role="status"></div>`;
  host.hidden = orders.hidden = false;
  const pick = host.querySelector("[data-item]");
  const ruleBox = host.querySelector("[data-rule]");
  const balanceBox = host.querySelector("[data-balance]");
  const actionStatus = host.querySelector("[role=status]");
  const setup = host.querySelector("[data-setup]");
  const orderStatus = orders.querySelector("[role=status]");
  const orderList = orders.querySelector("[data-auto-history]");
  let working = false;
  let ruleTicket = 0;
  let historyTicket = 0;
  function showBalance(balance) {
    balanceBox.innerHTML = `<p><strong>Остаток TEST</strong><br>Доступно ${amount(balance.available)} · в резерве ${amount(balance.held)} · израсходовано ${amount(balance.spent)}</p>
      ${balance.loss ? `<p>Потери в составе расходов · ${amount(balance.loss)}</p>` : ""}`;
    if (setup) setup.hidden = Boolean(balance.available || balance.held || balance.spent || balance.loss);
  }
  showBalance(capabilities.balance);
  async function balance() {
    const data = await send("balance", undefined, {});
    showBalance(data.balance);
  }
  const refreshBalance = () => {
    if (host.open) balance().catch(() => {
      if (!current()) return;
      if (setup) setup.hidden = true;
      balanceBox.textContent = "Баланс TEST недоступен. Откройте автозакупку повторно.";
    });
  };
  host.ontoggle = refreshBalance;
  host.parentElement.addEventListener("test-balance-changed", refreshBalance);
  const failure = "Не удалось подтвердить действие TEST. Обновите данные и проверьте состояние.";
  async function action(button, fn, status = actionStatus) {
    if (!current() || working) return;
    working = true;
    button.disabled = true;
    if (pick) pick.disabled = true;
    status.textContent = "Выполняем действие TEST…";
    try { await fn(); }
    catch { if (current()) status.textContent = failure; }
    finally {
      working = false;
      button.disabled = false;
      if (pick) pick.disabled = false;
      if (current() && status.getClientRects().length) status.scrollIntoView({ block: "nearest" });
    }
  }
  if (setup) setup.onclick = () => action(setup, async () => {
    const data = await send("setup", {});
    showBalance(data.balance);
    actionStatus.textContent = "Тестовый остаток открыт.";
  });

  async function loadHistory() {
    const ticket = ++historyTicket;
    try {
      const data = await send("history", undefined, {});
      if (ticket !== historyTicket) return;
      orderList.replaceChildren();
      if (!data.orders.length) orderList.textContent = "Автозаказов TEST пока нет.";
      for (const row of data.orders) {
        const card = document.createElement("article");
        card.className = "procurement-row";
        const item = items.find(entry => entry.item_id === row.item_id);
        const time = Number.isSafeInteger(row.created_at) ? new Date(row.created_at * 1000).toLocaleString("ru-RU") : "";
        card.innerHTML = `<strong>${item ? itemLabel(item) : esc(row.item_id)} · ${amount(row.total)}</strong>
          ${time ? `<div class="muted">${esc(time)}</div>` : ""}
          <div>${esc(row.provider)} · ${row.result === "UNKNOWN" ? "Нужна сверка" : statuses[row.result] || "Состояние уточняется"}</div>
          <div class="muted">${row.delivered_at ? "Тестовая выдача записана" : row.review ? "Нужна проверка выдачи" : ""}</div>`;
        if (row.result === "UNKNOWN") {
          card.insertAdjacentHTML("beforeend", '<p class="procurement-notice">Резерв сохраняется до сверки. Проверка не создаёт новый заказ.</p><button type="button" class="btn btn-quiet">Сверить автозаказ TEST</button>');
          const button = card.querySelector("button");
          button.onclick = () => action(button, async () => {
            const data = await send("reconcile", { connection_id: cid, deal_id: row.deal_id });
            orderStatus.textContent = statuses[data.status] || "Состояние уточняется.";
            await Promise.allSettled([balance(), loadHistory()]);
          }, orderStatus);
        }
        orderList.append(card);
      }
    } catch { if (current() && ticket === historyTicket) orderList.textContent = "Не удалось загрузить автозаказы TEST. Закройте и снова откройте список."; }
  }
  orders.ontoggle = async () => {
    if (!orders.open) return;
    await loadHistory();
    if (current() && orders.open && orders.getClientRects().length) {
      orderList.querySelector("article")?.scrollIntoView({ block: "nearest" });
    }
  };

  async function loadRule() {
    const ticket = ++ruleTicket;
    const item = items[Number(pick.value)];
    const item_id = item.item_id;
    ruleBox.textContent = "Загружаем правило TEST…";
    try {
      const { rule } = await send("rule", undefined, { item_id });
      if (ticket !== ruleTicket) return;
      paintRule(item, rule);
    } catch { if (current() && ticket === ruleTicket) ruleBox.textContent = "Правило TEST недоступно. Выберите карточку повторно."; }
  }

  function paintRule(item, rule) {
    const key = cid + ":" + item.item_id;
    const scope = { connection_id: cid, item_id: item.item_id };
    const selected = (provider, sku) => rule?.routes?.some(pair => pair[0] === provider && pair[1] === sku);
    const identity = item.identity;
    const terms = { Demo: "Демо", voucher: "Ваучер", GLOBAL: "Все регионы", Web: "Веб",
      code: "Код активации", standard: "Стандартный", fast: "Быстрый", single: "Разовый" };
    const features = [identity.game, identity.kind, identity.region, identity.platform,
      identity.fulfillment, identity.variant, identity.terms].filter(Boolean).map(value => terms[value] || value);
    const hasOffers = canOrder(item);
    ruleBox.innerHTML = `<p class="muted">${esc(features.join(" · "))}</p>
      <strong>${rule ? "Правило TEST включено" : "Правило TEST выключено"}</strong>
      ${hasOffers ? `<form class="bulk-form">
        <fieldset><legend>Разрешённые предложения TEST</legend>${item.routes.map(([provider, sku], i) =>
          `<label class="procurement-choice"><input type="checkbox" name="route" value="${i}" ${selected(provider, sku) ? "checked" : ""}>
          <span>${esc(provider)} · ${esc(sku)}</span>
          <strong>${amount(item.offers?.find(o => o.provider === provider && o.sku === sku)?.total)}</strong></label>`).join("")}</fieldset>
        <label class="field-label procurement-half">На заказ, TEST<input class="field" name="max_minor" inputmode="numeric" type="number" min="1" step="1" required value="${esc(rule?.max_minor)}"></label>
        <label class="field-label procurement-half">На сутки, TEST<input class="field" name="daily_minor" inputmode="numeric" type="number" min="1" step="1" required value="${esc(rule?.daily_minor)}"></label>
        <label class="field-label">Заказов в сутки<input class="field" name="daily_count" type="number" min="1" step="1" required value="${esc(rule?.daily_count)}"></label>
        <label class="field-label">Лимит от выручки после комиссии, %<input class="field" name="net_percent" type="number" min="0.01" max="100" step="0.01" required value="${rule ? rule.net_bps / 100 : 80}"></label>
        <label class="field-label">После подтверждённого отказа или возврата<select class="field" name="fallback">
          <option value="STOP">Остановиться</option><option value="NEXT" ${rule?.fallback === "NEXT" ? "selected" : ""}>Следующий в лимите</option>
        </select></label>
        <label class="procurement-choice"><input type="checkbox" name="consent" required> Разрешаю автозакупку TEST для этой карточки</label>
        <button class="btn">Сохранить правило TEST</button>
      </form>` : '<p>Для этой карточки сейчас нет предложений TEST.</p>'}
      ${rule ? '<button class="btn btn-quiet" data-disable>Выключить правило TEST</button>' : ""}
      ${hasOffers && (rule || eventIdFor(key)) ? '<button class="btn btn-quiet" data-paid>Создать тестовую оплату</button>' : ""}`;
    const disable = ruleBox.querySelector("[data-disable]");
    if (disable) disable.onclick = () => action(disable, async () => {
      await send("rule", { ...scope, enabled: false });
      actionStatus.textContent = "Правило TEST выключено.";
      await loadRule();
    });
    const form = ruleBox.querySelector("form");
    if (!form) return;
    form.onsubmit = event => {
      event.preventDefault();
      const routes = [...form.querySelectorAll('input[name="route"]:checked')].map(input => item.routes[Number(input.value)]);
      if (!routes.length) {
        actionStatus.textContent = "Выберите хотя бы одно предложение TEST.";
        form.querySelector('[name="route"]')?.focus();
        return;
      }
      return action(form.querySelector("button"), async () => {
        await send("rule", { ...scope, enabled: true, consent: form.elements.consent.checked, product: item.product,
          routes, source: "SHARED", fallback: form.elements.fallback.value,
          max_minor: form.elements.max_minor.valueAsNumber, daily_minor: form.elements.daily_minor.valueAsNumber,
          daily_count: form.elements.daily_count.valueAsNumber, net_bps: Math.round(form.elements.net_percent.valueAsNumber * 100) });
        actionStatus.textContent = "Правило TEST сохранено.";
        await loadRule();
      });
    };
    const paid = ruleBox.querySelector("[data-paid]");
    if (!paid) return;
    if (eventIdFor(key)) paid.textContent = "Проверить то же событие TEST";
    paid.onclick = () => {
      if (working || !current()) return;
      const previous = eventIdFor(key);
      if (!window.confirm(previous ? "Повторить отправку того же события TEST?" : "Создать новое событие оплаты TEST для этой карточки?")) return;
      return action(paid, async () => {
        const event_id = previous || makeRequestId();
        saveEventId(key, event_id);
        paid.textContent = "Проверить то же событие TEST";
        let data;
        try { data = await send("paid", { ...scope, event_id }); }
        catch (error) {
          if ([400, 401, 403, 404].includes(error.status)) {
            saveEventId(key, null);
            paid.textContent = "Создать тестовую оплату";
          }
          throw error;
        }
        saveEventId(key, null);
        paid.textContent = "Создать тестовую оплату";
        actionStatus.textContent = statuses[data.status] || "Состояние уточняется в истории TEST.";
        await Promise.allSettled([balance(), loadHistory()]);
      });
    };
  }
  if (pick) {
    pick.onchange = loadRule;
    void loadRule();
  }
}
