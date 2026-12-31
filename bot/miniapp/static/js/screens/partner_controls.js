/** Read-only partner catalog controls; the comparison screen owns data refresh. */
import { api, esc, state } from "../core.js?v=202";

const documentation = {
  ogpixelpay: "https://ogpixelpay.com/partners/wholesale/docs",
  shop2topup: "https://www.shop2topup.com/en/reseller-api/docs/catalog",
  gamesdrop: "https://gamesdrop.io/en/docs/partner-api",
  bulkepin: "https://bulkepin.com/reseller-api",
  gtd: "https://www.gametopupdistribution.com/docs/",
  steamru: "https://docs.steam.ru/",
  topix: "https://topix.one/topix-api-docs.pdf",
  digiflazz: "https://developer.digiflazz.com/api/buyer/daftar-harga/",
  reloadly: "https://docs.reloadly.com/gift-cards",
};

export function partnerSetupStatus(stats, game, now = Date.now()) {
  if (!stats?.connected) return "Не подключён";
  if (stats.last_error_code === "refresh_pending") {
    const age = now - Date.parse(stats.last_attempt_at);
    return age >= 0 && age < 30000 ? "Проверяем каталог" : "Проверка не завершена · обновите каталог";
  }
  if (stats.sync_status === "error") return stats.loaded
    ? "Проверка не прошла · сохранён старый снимок" : "Ключ сохранён · не удалось прочитать каталог";
  if (!stats.loaded || stats.sync_status !== "ok") return "Ключ сохранён · каталог не проверен";
  if (stats.snapshot_game !== game) return "Есть снимок другой игры · обновите выбранную";
  const stamp = Date.parse(stats.last_success_at);
  if (!Number.isFinite(stamp) || stamp > now || now - stamp > 1800000)
    return "Каталог устарел · обновите цены";
  return stats.candidates > 0 ? `Каталог прочитан · ${stats.candidates} предложений`
    : "Каталог прочитан · нет подходящих предложений";
}

export function activationLabel(offer) {
  const country = offer?.activation_country;
  if (!/^[A-Z]{2}$/.test(country || "")) return "";
  const label = { allowed: "разрешена по API", blocked: "заблокирована", unverified: "не подтверждена" };
  return `Активация ${country}: ${label[offer.country_compatibility] || label.unverified}`;
}

// Topix expects a registered HTTPS origin, not a URL path or a webhook secret.
export function normalizeTopixOrigin(value) {
  const raw = String(value || "").trim();
  const match = /^(?:https:\/\/)?([a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+)\/?$/.exec(raw);
  return match ? `https://${match[1].toLowerCase()}` : "";
}

export function partnerControls(data) {
  const hints = { ogpixelpay: "Read-only ключ", shop2topup: "KEY_ID.KEY_SECRET", gamesdrop: "Shop Token",
    bulkepin: "API Key", gtd: "GTD API Key", steamru: "X-Reseller-Key",
    topix: "API Key", digiflazz: "Username", reloadly: "Client ID" };
  const second = { steamru: "API Secret", topix: "Origin · https://example.org",
    digiflazz: "API Key", reloadly: "Client Secret" };
  const suggestedOrigin = normalizeTopixOrigin(window.location?.origin);
  const rows = Object.entries(data.partners || {}).sort((a,b) => Number(Boolean(data.stats?.[b[1]]?.connected))-Number(Boolean(data.stats?.[a[1]]?.connected))).map(([key, name]) => {
    const stats = data.stats?.[name];
    const connected = stats?.connected;
    const country = key === "gamesdrop" && data.gamesdrop_country_supported
      ? `<label class="field-label">Страна активации (необязательно)<input class="field" data-country maxlength="2" autocomplete="off" placeholder="US, DE, KG…" value="${esc(stats?.activation_country || "")}"><small class="muted">Введите код страны и обновите цены. Общая кнопка обновления повторяет сохранённый выбор.</small></label>` : "";
    const controls = connected
      ? `${country}<div class="supplier-partner-actions"><button class="btn" data-action="refresh">Обновить цены</button><button class="btn btn-quiet" data-action="disconnect">Отключить</button></div>`
      : `<input class="field" type="password" autocomplete="off" maxlength="512" placeholder="${esc(hints[key])}">${second[key]
          ? key === "topix"
          ? `<label class="field-label">Origin (разрешённый домен Topix)<input class="field" data-secret type="url" autocomplete="off" maxlength="512" placeholder="https://example.org" value="${esc(suggestedOrigin)}"><small class="muted">Добавьте этот же домен в Topix → Config → Allowed origins. Не используйте /app, webhook или адрес api.topix.one.</small></label>`
          : `<input class="field" data-secret type="password" autocomplete="off" maxlength="512" placeholder="${esc(second[key])}">` : ""}${country}<button class="btn" data-action="connect">Сохранить и проверить каталог</button>`;
    return `<details class="supplier-partner-card" data-partner="${esc(key)}"><summary><span><strong>${esc(name)}</strong>
      <small>${esc(partnerSetupStatus(stats, data.game))}</small></span><span class="tag ${connected && stats?.sync_status === "ok" && stats?.snapshot_game === data.game && stats?.loaded ? "good" : ""}">${connected ? "Ключ сохранён" : "Подключить"}</span></summary><div class="supplier-partner-body">
      ${documentation[key] ? `<a class="muted" href="${esc(documentation[key])}" target="_blank" rel="noopener noreferrer">Где взять API-ключ</a>` : ""}
      ${controls}<span role="status"></span></div></details>`;
  });
  return `<p class="muted">Каталог выбранной игры: ${esc(data.game || "")}. Проверка не покупает товары.</p>
    <div class="supplier-partner-list">${rows.join("") || '<div class="empty-state">Нет доступных партнёров.</div>'}</div>
    <details class="comparison-diagnostics"><summary>Условия подключения</summary><p class="muted">Ключ сохраняется для текущего магазина. Снимки цен каждой игры сохраняются отдельно. Интервал для Digiflazz — 15 минут, для остальных — минута. Для Topix нужны зарегистрированный Origin и разрешённый IP сервера. Кроме OGPixelPay, каждый каталог показывает до 10 позиций. Справочные цены можно пересчитать в рубли без участия в рейтинге. Ключи с правом записи ограничивайте в кабинете поставщика.</p></details>`;
}

const mountedPartnerData = new WeakMap();
export function mountPartnerControls(box, data, reloadComparison) {
  const previous = mountedPartnerData.get(box);
  if (previous === data) return;
  const drafts = new Map();
  if (previous?.shop != null && previous.shop === data.shop) {
    for (const row of box.querySelectorAll("[data-partner]")) {
      drafts.set(row.dataset.partner, {
        open: row.open, token: row.querySelector('input[type="password"]:not([data-secret])')?.value || "",
        secret: row.querySelector("[data-secret]")?.value || ""
      });
    }
  }
  box.innerHTML = partnerControls(data);
  for (const row of box.querySelectorAll("[data-partner]")) {
    const draft = drafts.get(row.dataset.partner);
    if (!draft) continue;
    row.open = Boolean(draft.open);
    const token = row.querySelector('input[type="password"]:not([data-secret])');
    const secret = row.querySelector("[data-secret]");
    if (token) token.value = draft.token;
    if (secret) secret.value = draft.secret;
  }
  mountedPartnerData.set(box, data);
  bindPartners(box, data, reloadComparison);
}

export function bindPartners(box, data, reloadComparison) {
  box.querySelectorAll("[data-partner]").forEach(row => {
    row.addEventListener("click", async event => {
      const action = event.target.dataset.action;
      if (!action || row.dataset.busy) return;
      const status = row.querySelector("[role=status]");
      if (action === "disconnect" && !window.confirm("Отключить поставщика и удалить сохранённый ключ? Для нового подключения потребуется ввести его заново.")) return;
      const input = row.querySelector("input");
      const secret = row.querySelector("[data-secret]");
      const body = { action, provider: row.dataset.partner, game: data.game, shop: data.shop };
      const countryInput = body.provider === "gamesdrop" && data.gamesdrop_country_supported
        ? row.querySelector("[data-country]") : null;
      const countryCode = countryInput && action !== "disconnect" ? countryInput.value.trim().toUpperCase() : null;
      if (countryCode !== null && !/^(?:[A-Z]{2})?$/.test(countryCode)) {
        status.textContent = "Введите двухбуквенный код страны.";
        return;
      }
      if (action === "refresh" && countryCode !== null) body.country_code = countryCode;
      if (action === "connect" && input) {
        if (!input.value.trim() || (secret && !secret.value.trim())) {
          status.textContent = "Введите обязательные данные подключения.";
          return;
        }
        body.token = input.value.trim();
        if (!/^[!-~]+$/.test(body.token) || (body.provider !== "digiflazz" && body.token.length < 8)) {
          status.textContent = "Проверьте API-ключ: без пробелов, не менее 8 символов (кроме имени Digiflazz).";
          return;
        }
        if (secret) body.api_secret = secret.value.trim();
        if (body.provider === "topix") {
          const origin = normalizeTopixOrigin(body.api_secret);
          if (!origin) {
            status.textContent = "Origin должен быть разрешённым HTTPS-доменом без пути, например https://example.org.";
            return;
          }
          body.api_secret = origin;
        }
      }
      row.dataset.busy = "1";
      status.textContent = "Подождите…";
      let saved = false;
      try {
        await api("/api/plugins/comparison/catalog", { method: "POST", body });
        if (action === "connect") {
          saved = true;
          input.value = "";
          if (secret) secret.value = "";
          // The user explicitly requested save and check. Do not pass credentials
          // twice or start a second request if the selected shop/game has changed.
          if (!row.isConnected || state.providerComparisonData?.shop !== data.shop
              || state.providerComparisonData?.game !== data.game) return;
          status.textContent = "Ключ сохранён. Читаем каталог…";
          await api("/api/plugins/comparison/catalog", { method: "POST",
            body: { action: "refresh", provider: body.provider, game: body.game, shop: body.shop,
              ...(countryCode !== null ? { country_code: countryCode } : {}) } });
        }
        await reloadComparison(true);
        const panel = [...box.querySelectorAll("[data-partner]")].find(candidate => candidate.dataset.partner === body.provider);
        if (panel) panel.open = true;
      } catch (error) {
        status.textContent = saved ? "Ключ сохранён. Не удалось проверить каталог." : error.message;
        if (saved && row.isConnected && state.providerComparisonData?.shop === data.shop
            && state.providerComparisonData?.game === data.game) {
          await reloadComparison(true);
          const panel = [...box.querySelectorAll("[data-partner]")].find(candidate => candidate.dataset.partner === body.provider);
          if (panel) panel.open = true;
        }
      } finally {
        delete row.dataset.busy;
      }
    });
  });
}

