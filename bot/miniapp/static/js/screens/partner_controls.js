/** Read-only partner catalog controls; the comparison screen owns data refresh. */
import { api, esc } from "../core.js?v=191";

export function partnerControls(data) {
  const hints = { ogpixelpay: "Read-only ключ", shop2topup: "KEY_ID.KEY_SECRET", gamesdrop: "Shop Token",
    bulkepin: "API Key", gtd: "GTD API Key", steamru: "X-Reseller-Key",
    topix: "API Key", digiflazz: "Username", reloadly: "Client ID" };
  const second = { steamru: "API Secret", topix: "Origin · https://example.org",
    digiflazz: "API Key", reloadly: "Client Secret" };
  const rows = Object.entries(data.partners || {}).map(([key, name]) => {
    const connected = data.stats[name]?.connected;
    const controls = connected
      ? '<button class="btn" data-action="refresh">Обновить цены</button><button class="btn btn-quiet" data-action="disconnect">Отключить</button>'
      : `<input class="field" type="password" autocomplete="off" maxlength="512" placeholder="${esc(hints[key])}">${second[key]
          ? `<input class="field" data-secret type="${key === "topix" ? "url" : "password"}" autocomplete="off" maxlength="512" placeholder="${esc(second[key])}">` : ""}<button class="btn" data-action="connect">Сохранить ключ</button>`;
    return `<div class="toolbar" data-partner="${esc(key)}"><strong>${esc(name)}</strong>${controls}<span role="status"></span></div>`;
  });
  return `<details class="comparison-diagnostics"><summary>Каталоги партнёров · только чтение</summary>
    <p class="muted">Ключ сохраняется для текущего магазина без проверки. Ручное обновление заменяет снимок выбранной игрой. Интервал для Digiflazz — 15 минут, для остальных — минута. Для Topix нужны зарегистрированный Origin и разрешённый IP сервера. Кроме OGPixelPay, каждый каталог показывает до 10 позиций. Справочные цены можно пересчитать в рубли без участия в рейтинге.</p>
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
      if (input) {
        body.token = input.value.trim();
        input.value = "";
        const secret = row.querySelector("[data-secret]");
        if (secret) {
          body.api_secret = secret.value.trim();
          secret.value = "";
        }
      }
      row.dataset.busy = "1";
      status.textContent = "Подождите…";
      try {
        await api("/api/plugins/comparison/catalog", { method: "POST", body });
        await reloadComparison(true);
        const panel = box.querySelector("[data-partner]")?.closest("details");
        if (panel) panel.open = true;
      } catch (error) {
        status.textContent = error.message;
      } finally {
        delete row.dataset.busy;
      }
    });
  });
}

