import { api, beginRead, esc, state } from "../core.js?v=202";

const errors = {
  400: "Проверьте название игры или ID приложения Steam.",
  401: "Откройте мини-приложение заново в Telegram.",
  403: "У вас нет доступа к этому каталогу.",
  404: "Игра больше не найдена. Выполните поиск заново.",
  409: "Проверьте выбранный магазин и сохранённое подключение Steam.ru.",
  429: "Слишком много запросов. Повторите позже.",
  502: "Каталог поставщика временно недоступен. Повторите позже."
};
const sources = {
  g2bulk: { provider: "g2bulk", family: "gifts" },
  steamru: { provider: "steamru", family: "gifts" },
  "steamru-keys": { provider: "steamru", family: "keys" }
};
const shopId = () => state.bootstrap?.dashboard?.connections?.find(row => row.active)?.id;
const timeLabel = value => {
  const date = Date.parse(value);
  return Number.isFinite(date) ? new Date(date).toLocaleString("ru-RU") : "неизвестно";
};
const availability = game => game.available === true ? "Доступно по данным каталога"
  : game.available === false ? "Недоступно по данным каталога" : "Наличие неизвестно";

export function mountSteamGifts(host) {
  if (!host) return;
  host.innerHTML = `<summary>Игры Steam · подарки и ключи</summary>
    <p class="muted">Справочные цены, не окончательная стоимость заказа. Источники и виды товара не сравниваются автоматически. Покупки недоступны. Пустой поиск покажет каталог.</p>
    <form class="bulk-form">
      <label class="field-label">Каталог<select class="field" name="provider">
        <option value="g2bulk">G2Bulk · подарки игр</option>
        <option value="steamru">Steam.ru · подарки игр</option>
        <option value="steamru-keys">Steam.ru · ключи активации</option>
      </select></label>
      <label class="field-label">Игра или ID Steam<input type="search" class="field" name="query" maxlength="80"></label>
      <button class="btn">Загрузить каталог</button>
    </form>
    <div class="operation-result" data-gifts-status role="status"></div>
    <div data-gifts-editions></div><div data-gifts-results></div>`;
  const form = host.querySelector("form");
  const { provider, query } = form.elements;
  const status = host.querySelector("[data-gifts-status]");
  const results = host.querySelector("[data-gifts-results]");
  const editions = host.querySelector("[data-gifts-editions]");
  const reset = () => {
    beginRead(host);
    status.textContent = "";
    results.replaceChildren();
    editions.replaceChildren();
  };
  host.addEventListener("steam-gifts-reset", reset);
  host.addEventListener("toggle", () => { if (!host.open) reset(); });
  form.addEventListener("input", reset);
  provider.addEventListener("change", reset);

  async function requestPage(params, appid, paint) {
    const latest = beginRead(host);
    const selected = provider.value;
    const source = sources[selected];
    if (!source) return;
    const shop = shopId();
    const search = query.value;
    const current = () => latest() && host.open && state.active === "plugins"
      && !host.closest("#provider-comparison-panel")?.hidden && shopId() === shop
      && provider.value === selected && query.value === search;
    if (source.provider === "steamru") {
      if (shop == null) {
        status.textContent = "Выберите магазин с сохранённым подключением Steam.ru.";
        return;
      }
      params.set("shop", shop);
    }
    status.textContent = "Загружаем каталог…";
    try {
      const path = `/api/plugins/${source.provider}/steam-${source.family}${appid ? "/" + appid : ""}`;
      const serialized = params.toString();
      const data = await api(path + (serialized ? "?" + serialized : ""));
      if (!current()) return;
      status.textContent = "";
      if ((source.provider === "steamru" && data.provider !== "steamru") ||
          (source.family === "keys" && data.family !== "keys") ||
          (source.family === "gifts" && data.family === "keys")) throw new Error("invalid source");
      paint(data, source);
    } catch (error) {
      if (current()) status.textContent = errors[error.status] || "Каталог недоступен. Повторите позже.";
    }
  }

  function keyCards(variants) {
    const countries = values => Array.isArray(values) && values.length ? esc(values.join(", ")) : "не указаны";
    return variants.map(row => `<article class="procurement-row">
      <strong>${esc(row.name)} · ID ${esc(row.option_id)}</strong>
      <div>${({game:"Игра", edition:"Издание", dlc:"Дополнение (DLC)"})[row.content_kind] || "Тип неизвестен"} · ${esc(row.platform || "Платформа неизвестна")}</div>
      <div>${esc(row.region || "Регион неизвестен")} · страны: ${countries(row.countries)}</div>
      <div>Исключения: ${row.excluded_countries == null ? "не указаны" : row.excluded_countries.length ? countries(row.excluded_countries) : "нет в данных поставщика"}</div>
      <div>Остаток по API: ${row.stock == null ? "неизвестен" : esc(row.stock)} · количество: ${esc(row.min_quantity ?? "—")}–${esc(row.max_quantity ?? "—")}</div>
      <strong>${esc(row.indicative_price)} USD</strong>
      <div class="muted">Страны справочные; активация на конкретном аккаунте не подтверждена.</div></article>`).join("") || "<p>Нет данных о ключах.</p>";
  }

  function detail(game) {
    editions.replaceChildren();
    void requestPage(new URLSearchParams(), game.appid, (data, source) => {
      const keys = source.family === "keys";
      if (data.game?.appid !== game.appid || data.currency !== "USD" || data.orderable !== false ||
          !Array.isArray(keys ? data.variants : data.editions)) {
        throw new Error("invalid detail");
      }
      editions.innerHTML = `<h3>${esc(data.game.name)}</h3>
        <p>${availability(data.game)}. Цены справочные, в USD.</p>
        <p class="muted">Проверка цены у поставщика: ${timeLabel(data.prices_checked_at)}.
          Получение данных: ${timeLabel(data.fetched_at)}.</p>`
        + (keys ? keyCards(data.variants) : data.editions.map(edition => `<article class="procurement-row">
          <strong>${esc(edition.name)} · ID ${esc(edition.edition_id ?? edition.sub_id)}</strong>
          ${edition.regions.map(region => `<div class="metric-row">
            <span>${esc(region.region)}${region.countries?.length ? " · " + esc(region.countries.join(", ")) : ""}</span>
            <strong>${esc(region.indicative_price)} USD</strong></div>`).join("")}</article>`).join("")
          || "<p>Нет данных об изданиях.</p>");
      editions.scrollIntoView({ block: "nearest" });
    });
  }

  function list(page) {
    reset();
    const params = new URLSearchParams({ page, limit: 24 });
    if (query.value.trim()) params.set("search", query.value.trim());
    void requestPage(params, null, data => {
      if (!Array.isArray(data.games) || data.page !== page) throw new Error("invalid list");
      const games = data.games.filter(game => Number.isInteger(game.appid) && game.appid > 0 && game.appid <= 4294967295);
      results.innerHTML = `<p class="muted">Страница ${page} · получение данных: ${timeLabel(data.fetched_at)}</p>`
        + (games.map((game, index) => `<article class="procurement-row">
          <button class="btn btn-quiet" type="button" data-game="${index}">${esc(game.name)} · ${game.appid}</button>
          <div class="muted">${availability(game)}</div></article>`).join("") || "<p>Игры не найдены.</p>")
        + `<div class="supplier-nav-actions">
          <button class="btn btn-quiet" type="button" data-prev ${page <= 1 ? "disabled" : ""}>Назад</button>
          <button class="btn btn-quiet" type="button" data-next ${!data.has_more || page >= 1000 ? "disabled" : ""}>Далее</button>
        </div>`;
      results.querySelectorAll("[data-game]").forEach(button => {
        button.onclick = () => detail(games[Number(button.dataset.game)]);
      });
      results.querySelector("[data-prev]").onclick = () => list(page - 1);
      results.querySelector("[data-next]").onclick = () => list(page + 1);
    });
  }

  form.onsubmit = event => {
    event.preventDefault();
    list(1);
  };
}
