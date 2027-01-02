/** Read-only partner catalog controls; the comparison screen owns data refresh. */
import { api, esc, state } from "../core.js?v=266";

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

// Only these documented, fixed catalog-read outcomes are rendered. Never
// interpolate an arbitrary stored code or error body (it may carry private data).
const refreshGuidance = new Map([
  ["provider_auth", "Доступ отклонён. Проверьте действительность ключа и права чтения каталога в кабинете поставщика."],
  ["auth_failed", "Доступ отклонён. Проверьте статус ключа и разрешения аккаунта у поставщика."],
  ["access_denied", "Доступ отклонён. Проверьте разрешения чтения каталога у поставщика."],
  ["provider_forbidden", "Доступ отклонён. Проверьте права чтения и ограничения аккаунта поставщика."],
  ["topix_forbidden", "Topix отклонил доступ. Проверьте Allowed origins, разрешённый IP сервера и статус аккаунта Topix."],
  ["provider_rate_limited", "Лимит запросов. Подождите перед следующим обновлением."],
  ["rate_limited", "Лимит запросов. Подождите перед следующим обновлением."],
  ["provider_not_found", "Игра или каталог не найдены. Проверьте доступные категории у поставщика."],
  ["game_mismatch", "Категория не соответствует выбранной игре. Выберите другую категорию."],
  ["provider_rejected", "Запрос отклонён. Проверьте выбранную игру и категорию."],
  ["request_rejected", "Запрос отклонён. Проверьте выбранную игру и категорию, затем повторите."],
  ["provider_unavailable", "Сервис поставщика временно не отвечает. Повторите обновление позже."],
  ["upstream_error", "Сервис поставщика вернул ошибку. Повторите обновление позже."],
  ["upstream_unavailable", "Сервис поставщика временно недоступен. Повторите обновление позже."],
  ["provider_timeout", "Ответ не получен вовремя. Повторите обновление позже."],
  ["provider_network", "Не удалось установить соединение. Повторите обновление позже."],
  ["network_error", "Не удалось получить ответ. Повторите обновление позже."],
  ["provider_schema", "Формат каталога не распознан. Если ошибка повторится, сообщите в поддержку TG_BOT."],
  ["invalid_response", "Формат ответа не распознан. Если ошибка повторится, сообщите в поддержку TG_BOT."],
  ["invalid_catalog", "Каталог не распознан. Если ошибка повторится, сообщите в поддержку TG_BOT."],
  ["invalid_catalogue", "Каталог не распознан. Если ошибка повторится, сообщите в поддержку TG_BOT."],
  ["invalid_categories", "Список категорий не распознан. Если ошибка повторится, сообщите в поддержку TG_BOT."],
  ["invalid_games", "Список игр не распознан. Если ошибка повторится, сообщите в поддержку TG_BOT."],
  ["invalid_products", "Список товаров не распознан. Если ошибка повторится, сообщите в поддержку TG_BOT."],
  ["invalid_pagination", "Некорректная пагинация каталога. Повторите позже; при повторении обратитесь в поддержку TG_BOT."],
  ["pagination_limit", "Каталог превышает предел загрузки. Выберите более узкую категорию, если доступно."],
  ["response_too_large", "Ответ превышает допустимый размер. Выберите более узкую категорию, если доступно."],
  ["response_limit", "Ответ превышает допустимый размер. Выберите более узкую категорию, если доступно."],
  ["catalog_too_large", "Каталог превышает предел загрузки. Выберите более узкую категорию, если доступно."],
  ["currency_conflict", "Валюта цены не подтверждена. Сверьте каталог; такую цену нельзя считать точной."],
  ["unexpected_redirect", "Неожиданный ответ поставщика. Повторите позже; при повторении обратитесь в поддержку TG_BOT."],
  ["provider_secret_unavailable", "Сохранённый ключ не удалось прочитать. Не удаляйте подключение; обратитесь в поддержку TG_BOT."],
  ["secret_unavailable", "Сохранённый ключ не удалось прочитать. Не удаляйте подключение; обратитесь в поддержку TG_BOT."],
  ["connection_changed", "Подключение изменилось. Откройте раздел заново."],
  ["not_connected", "Сохранённое подключение не найдено. Проверьте подключение в разделе поставщика."],
  ["account_inactive", "Поставщик не подтвердил активный аккаунт. Проверьте его статус в кабинете."],
  ["refresh_cancelled", "Проверка прервана. Повторите обновление каталога."],
  ["refresh_pending", "Проверка ещё не завершена. Дождитесь результата или повторите обновление позже."],
]);

export function providerRefreshGuidance(code) {
  return refreshGuidance.get(code) || "Причина не подтверждена. Повторите обновление позже; если ошибка останется, обратитесь в поддержку TG_BOT.";
}

function currentSnapshot(stats, game, now) {
  const stamp = Date.parse(stats?.last_success_at);
  return stats?.connected === true && stats.loaded === true && stats.sync_status === "ok"
    && stats.snapshot_game === game && Number.isFinite(stamp) && stamp <= now && now - stamp <= 1800000;
}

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

function countryField(value) {
  return `<label class="field-label">Страна активации (необязательно)<input class="field" data-country maxlength="2" autocomplete="off" placeholder="US, DE, KG…" value="${esc(value)}"><small class="muted">Введите код страны и обновите цены. Общая кнопка обновления повторяет сохранённый выбор.</small></label>`;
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
    const game = stats?.action_game || data.game;
    const country = key === "gamesdrop" && data.gamesdrop_country_supported
      ? countryField(stats?.activation_country || "") : "";
    const controls = connected
      ? `${country}<div class="supplier-partner-actions"><button class="btn" data-action="refresh">Обновить цены</button><button class="btn btn-quiet" data-action="disconnect">Отключить</button></div>`
      : `<input class="field" type="password" autocomplete="off" maxlength="512" placeholder="${esc(hints[key])}">${second[key]
          ? key === "topix"
          ? `<label class="field-label">Origin (разрешённый домен Topix)<input class="field" data-secret type="url" autocomplete="off" maxlength="512" placeholder="https://example.org" value="${esc(suggestedOrigin)}"><small class="muted">Добавьте этот же домен в Topix → Config → Allowed origins. Не используйте /app, webhook или адрес api.topix.one.</small></label>`
          : `<input class="field" data-secret type="password" autocomplete="off" maxlength="512" placeholder="${esc(second[key])}">` : ""}${country}<button class="btn" data-action="connect">Сохранить и проверить каталог</button>`;
    return `<details class="supplier-partner-card" data-partner="${esc(key)}"><summary><span><strong>${esc(name)}</strong>
      <small>${esc(partnerSetupStatus(stats, game))}</small></span><span class="tag ${currentSnapshot(stats, game, Date.now()) ? "good" : ""}">${connected ? "Ключ сохранён" : "Подключить"}</span></summary><div class="supplier-partner-body">
      ${documentation[key] ? `<a class="muted" href="${esc(documentation[key])}" target="_blank" rel="noopener noreferrer">Где взять API-ключ</a>` : ""}
      <small>Проверка каталога · ${esc(game)}</small>
      ${connected && stats?.sync_status === "error" ? `<small class="muted">${esc(providerRefreshGuidance(stats.last_error_code))}</small>` : ""}
      ${controls}<span role="status"></span></div></details>`;
  });
  return `<p class="muted">Ключи действуют в текущем магазине. Сохранённый ключ не подтверждает цену, наличие или баланс. Проверка читает каталог без покупок.</p>
    <div class="supplier-partner-list">${rows.join("") || '<div class="empty-state">Нет доступных партнёров.</div>'}</div>
    <details class="comparison-diagnostics"><summary>Условия подключения</summary><p class="muted">Ключ сохраняется для текущего магазина. Снимки цен каждой игры сохраняются отдельно. Интервал для Digiflazz — 15 минут, для остальных — минута. Для Topix нужны зарегистрированный Origin и разрешённый IP сервера. Кроме OGPixelPay, каждый каталог показывает до 10 позиций. Справочные цены можно пересчитать в рубли без участия в рейтинге. Ключи с правом записи ограничивайте в кабинете поставщика.</p></details>`;
}

const mountedPartnerData = new WeakMap();
const pendingPartnerActions = new WeakMap();
function actionsFor(box) {
  let actions = pendingPartnerActions.get(box);
  if (!actions) pendingPartnerActions.set(box, actions = new Map());
  return actions;
}
function actionKey(data, provider) { return JSON.stringify([data.shop, provider]); }
function markBusy(row, busy) {
  if (busy) row.dataset.busy = "1";
  else delete row.dataset.busy;
  for (const control of row.querySelectorAll?.("input, button") || []) control.disabled = busy;
}
function clearCredentials(row) {
  const token = row.querySelector('input[type="password"]:not([data-secret])');
  const secret = row.querySelector("[data-secret]");
  if (token) token.value = "";
  if (secret) secret.value = "";
}
export function mountPartnerControls(box, data, reloadComparison) {
  const previous = mountedPartnerData.get(box);
  if (previous === data) return;
  const drafts = new Map();
  if (previous?.shop != null && previous.shop === data.shop) {
    for (const row of box.querySelectorAll("[data-partner]")) {
      drafts.set(row.dataset.partner, {
        open: row.open, token: row.querySelector('input[type="password"]:not([data-secret])')?.value || "",
        country: row.querySelector("[data-country]")?.value,
        secret: row.querySelector("[data-secret]")?.value || ""
      });
    }
  }
  box.innerHTML = partnerControls(data);
  for (const row of box.querySelectorAll("[data-partner]")) {
    const draft = drafts.get(row.dataset.partner);
    const pending = actionsFor(box).get(actionKey(data, row.dataset.partner));
    if (pending) markBusy(row, true);
    if (!draft) continue;
    row.open = Boolean(draft.open);
    const token = row.querySelector('input[type="password"]:not([data-secret])');
    const secret = row.querySelector("[data-secret]");
    const country = row.querySelector("[data-country]");
    if (country && draft.country != null) country.value = draft.country;
    if (token) token.value = draft.token;
    if (secret) secret.value = draft.secret;
    if (pending?.saved) clearCredentials(row);
  }
  mountedPartnerData.set(box, data);
  bindPartners(box, data, reloadComparison);
}

export function bindPartners(box, data, reloadComparison) {
  box.querySelectorAll("[data-partner]").forEach(row => {
    row.addEventListener("click", async event => {
      const action = event.target.dataset.action;
      const actions = actionsFor(box);
      const key = actionKey(data, row.dataset.partner);
      if (!action || row.dataset.busy || actions.has(key)) return;
      const status = row.querySelector("[role=status]");
      if (action === "disconnect" && !window.confirm("Отключить поставщика и удалить сохранённый ключ? Для нового подключения потребуется ввести его заново.")) return;
      const input = row.querySelector("input");
      const secret = row.querySelector("[data-secret]");
      const provider = row.dataset.partner;
      const game = data.stats?.[data.partners?.[provider]]?.action_game || data.game;
      const body = { action, provider, game, shop: data.shop };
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
      const pending = { saved: false };
      actions.set(key, pending);
      markBusy(row, true);
      const currentRow = () => {
        if (mountedPartnerData.get(box)?.shop !== data.shop) return null;
        return [...box.querySelectorAll("[data-partner]")].find(candidate => candidate.dataset.partner === body.provider);
      };
      const sameShop = () => data.management
        ? box.isConnected && mountedPartnerData.get(box)?.shop === data.shop
        : state.providerComparisonData?.shop === data.shop;
      status.textContent = "Подождите…";
      let saved = false;
      try {
        await api("/api/plugins/comparison/catalog", { method: "POST", body });
        if (action === "connect") {
          saved = true;
          pending.saved = true;
          input.value = "";
          if (secret) secret.value = "";
          // A same-shop comparison response may have replaced the form while
          // Save was pending. Clear the active draft, not just the detached row.
          const active = currentRow();
          if (active) clearCredentials(active);
          if (!sameShop()) return;
          if (data.management || state.providerComparisonData?.game === data.game) {
            status.textContent = "Ключ сохранён. Читаем каталог…";
            if (active) active.querySelector("[role=status]").textContent = status.textContent;
            await api("/api/plugins/comparison/catalog", { method: "POST",
              body: { action: "refresh", provider: body.provider, game: body.game, shop: body.shop,
                ...(countryCode !== null ? { country_code: countryCode } : {}) } });
          }
        }
        if (!sameShop()) return;
        await reloadComparison(true);
        if (!sameShop()) return;
        const panel = [...box.querySelectorAll("[data-partner]")].find(candidate => candidate.dataset.partner === body.provider);
        if (panel) panel.open = true;
      } catch (error) {
        status.textContent = saved ? "Ключ сохранён. Не удалось проверить каталог."
          : action === "refresh" ? "Обновление не удалось. Смотрите состояние сохранённого каталога." : error.message;
        const active = currentRow();
        if (active) active.querySelector("[role=status]").textContent = status.textContent;
        if ((saved || action === "refresh") && sameShop()) {
          await reloadComparison(true);
          const panel = sameShop() && [...box.querySelectorAll("[data-partner]")].find(candidate => candidate.dataset.partner === body.provider);
          if (panel) panel.open = true;
        }
      } finally {
        actions.delete(key);
        markBusy(row, false);
        const active = currentRow();
        if (active && active !== row) markBusy(active, false);
      }
    });
  });
}

// #217 supplies the shop roster independently of the comparison's game.
export async function initRoster(box, payload, reloadComparison) {
  let revision = 0;
  const load = async (response) => {
    const current = ++revision;
    try {
      const { partner_management: roster } = response || await api("/api/plugins");
      let data;
      if (roster) {
        const partners = {}, stats = {};
        for (const row of roster.rows) {
          if (!Object.prototype.hasOwnProperty.call(documentation, row.key) || !row.action_game) continue;
          partners[row.key] = row.title;
          stats[row.title] = { ...row, candidates: row.snapshot_count };
        }
        data = { shop: roster.shop, partners, stats, management: true };
      } else {
        // Pre-#217 servers expose the full BYOK list only in the mobile catalogue.
        const mobile = await api("/api/plugins/comparison?game=PUBG+Mobile");
        data = { ...mobile, management: true };
        if (mobile.partners?.reloadly) {
          const name = mobile.partners.reloadly;
          data.stats[name] = { ...data.stats[name], action_game: "Steam" };
        }
      }
      if (!box.isConnected || current !== revision) return;
      const previous = mountedPartnerData.get(box);
      if (previous && previous.shop !== data.shop) {
        box.textContent = "Магазин изменился. Откройте раздел заново.";
        return;
      }
      const countryDraft = box.querySelector('[data-partner="gamesdrop"] [data-country]')?.value;
      mountPartnerControls(box, data, async () => {
        await Promise.all([load(), reloadComparison(true)]);
      });
      // Activation country belongs to one shop and game. Load it only when
      // opening GamesDrop, without waiting on it to display the full roster.
      const gamesdrop = box.querySelector('[data-partner="gamesdrop"]');
      if (roster && gamesdrop) {
        const enrich = async () => {
          if (!gamesdrop.open) return;
          gamesdrop.removeEventListener("toggle", enrich);
          const name = data.partners.gamesdrop;
          const game = data.stats[name].action_game;
          let source = state.providerComparisonData;
          if (source?.shop !== data.shop || source.game !== game) {
            source = await api("/api/plugins/comparison?game=" + encodeURIComponent(game)).catch(() => null);
          }
          if (current !== revision || !gamesdrop.isConnected || source?.shop !== data.shop
              || source?.game !== game || source.gamesdrop_country_supported !== true) return;
          data.gamesdrop_country_supported = true;
          const country = countryDraft ?? source.stats?.[name]?.activation_country ?? "";
          gamesdrop.querySelector(".supplier-partner-actions, [data-action=connect]").insertAdjacentHTML("beforebegin", countryField(country));
          if (gamesdrop.dataset.busy) markBusy(gamesdrop, true);
        };
        gamesdrop.addEventListener("toggle", enrich);
      }
    } catch {
      if (!box.isConnected || current !== revision) return;
      if (!mountedPartnerData.has(box)) box.textContent = "";
      box.querySelector("[data-roster-retry]")?.remove();
      box.insertAdjacentHTML("afterbegin", '<button class="btn btn-quiet" data-roster-retry>Статус неизвестен · повторить проверку</button>');
      box.querySelector("[data-roster-retry]").onclick = () => load();
    }
  };
  await load(payload);
}
