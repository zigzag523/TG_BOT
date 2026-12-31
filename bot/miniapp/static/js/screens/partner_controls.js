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

export function partnerControls(data) {
  const hints = { ogpixelpay: "Read-only ключ", shop2topup: "KEY_ID.KEY_SECRET", gamesdrop: "Shop Token",
    bulkepin: "API Key", gtd: "GTD API Key", steamru: "X-Reseller-Key",
    topix: "API Key", digiflazz: "Username", reloadly: "Client ID" };
  const second = { steamru: "API Secret", topix: "Origin · https://example.org",
    digiflazz: "API Key", reloadly: "Client Secret" };
  const rows = Object.entries(data.partners || {}).map(([key, name]) => {
    const stats = data.stats[name];
    const connected = stats?.connected;
    const country = key === "gamesdrop" && data.gamesdrop_country_supported
      ? `<label class="field-label">Страна активации (необязательно)<input class="field" data-country maxlength="2" autocomplete="off" placeholder="US, DE, KG…" value="${esc(stats?.activation_country || "")}"><small class="muted">Введите код страны и обновите цены. Общая кнопка обновления повторяет сохранённый выбор.</small></label>` : "";
    const controls = connected
      ? `${country}<button class="btn" data-action="refresh">Обновить цены</button><button class="btn btn-quiet" data-action="disconnect">Отключить</button>`
      : `<input class="field" type="password" autocomplete="off" maxlength="512" placeholder="${esc(hints[key])}">${second[key]
          ? `<input class="field" data-secret type="${key === "topix" ? "url" : "password"}" autocomplete="off" maxlength="512" placeholder="${esc(second[key])}">` : ""}${country}<button class="btn" data-action="connect">Сохранить и проверить каталог</button>`;
    return `<div class="toolbar" data-partner="${esc(key)}"><strong>${esc(name)}</strong>
      <span class="muted">${esc(partnerSetupStatus(stats, data.game))}</span>
      ${documentation[key] ? `<a class="muted" href="${esc(documentation[key])}" target="_blank" rel="noopener noreferrer">Где взять API-ключ</a>` : ""}
      ${controls}<span role="status"></span></div>`;
  });
  return `<details class="comparison-diagnostics"><summary>Каталоги партнёров · только чтение</summary>
    <p class="muted">Ключ сохраняется для текущего магазина. Проверка читает только каталог, ничего не покупает. Снимки цен каждой игры сохраняются отдельно. Интервал для Digiflazz — 15 минут, для остальных — минута. Для Topix нужны зарегистрированный Origin и разрешённый IP сервера. Кроме OGPixelPay, каждый каталог показывает до 10 позиций. Справочные цены можно пересчитать в рубли без участия в рейтинге.</p>
    ${rows.join("")}</details>`;
}

export function bindPartners(box, data, reloadComparison) {
  box.querySelectorAll("[data-partner]").forEach(row => {
    row.addEventListener("click", async event => {
      const action = event.target.dataset.action;
      if (!action || row.dataset.busy) return;
      const status = row.querySelector("[role=status]");
      const input = row.querySelector("input");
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
        const secret = row.querySelector("[data-secret]");
        if (!input.value.trim() || (secret && !secret.value.trim())) {
          status.textContent = "Введите обязательные данные подключения.";
          return;
        }
        body.token = input.value.trim();
        input.value = "";
        if (secret) {
          body.api_secret = secret.value.trim();
          secret.value = "";
        }
      }
      row.dataset.busy = "1";
      status.textContent = "Подождите…";
      let saved = false;
      try {
        await api("/api/plugins/comparison/catalog", { method: "POST", body });
        if (action === "connect") {
          saved = true;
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
        const panel = box.querySelector("[data-partner]")?.closest("details");
        if (panel) panel.open = true;
      } catch (error) {
        status.textContent = saved ? "Ключ сохранён. Не удалось проверить каталог." : error.message;
        if (saved && row.isConnected && state.providerComparisonData?.shop === data.shop
            && state.providerComparisonData?.game === data.game) {
          await reloadComparison(true);
          const panel = box.querySelector("[data-partner]")?.closest("details");
          if (panel) panel.open = true;
        }
      } finally {
        delete row.dataset.busy;
      }
    });
  });
}

