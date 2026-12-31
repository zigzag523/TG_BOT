/** One manual run, scoped to the current comparison. Leave filters and fee inputs mounted. */
import { api, esc, state } from "../core.js?v=202";

const labels = {
  updated: "Обновлено", cached: "Кэш свеж", limited: "Лимит API, повторите позже",
  disconnected: "Не подключён", unsupported: "Нет каталога для этой платформы",
  timeout: "Время ожидания истекло", error: "Ошибка обновления",
  changed: "Магазин изменился", choose: "Не выбрана категория"
};

function showResults(box, rows) {
  box.innerHTML = rows.map(row => {
    const time = new Date(row.checked_at).toLocaleTimeString("ru-RU");
    const count = row.total ? ` · ${row.done} из ${row.total} категорий` : "";
    const extra = row.skipped ? ` · за лимитом: ${row.skipped}` : "";
    const target = row.provider === "FoxReload" ? "foxreload" : "resellcodes";
    const link = row.status === "choose" || row.skipped
      ? `<button class="btn btn-quiet" data-pick="${target}">Выбрать категорию</button>` : "";
    return `<div class="metric-row"><strong>${esc(row.provider)}</strong>
      <span>${esc(labels[row.status] || labels.error)}${esc(count + extra)} · ${esc(time)} ${link}</span></div>`;
  }).join("");
  box.querySelectorAll("[data-pick]").forEach(button => button.addEventListener("click", () => {
    const panel = document.getElementById("provider-" + button.dataset.pick);
    if (!panel) return;
    panel.open = true;
    panel.scrollIntoView({ block: "start" });
    document.getElementById(button.dataset.pick + "-game")?.focus({ preventScroll: true });
  }));
}

export function bindPriceRefresh(reload) {
  const button = document.getElementById("provider-refresh-prices");
  const box = document.getElementById("provider-refresh-report");
  const select = document.getElementById("provider-compare-game");
  if (!button || !box || !select) return;
  select.addEventListener("change", () => { box.textContent = ""; });
  button.addEventListener("click", async () => {
    if (button.disabled) return;
    const game = select.value;
    const value = id => document.getElementById(id)?.value;
    button.disabled = true;
    select.disabled = true;
    box.textContent = "Проверяем цены и сроки действия каталогов…";
    try {
      if (state.providerComparisonData?.game !== game) await reload(false);
      const data = state.providerComparisonData;
      if (data?.game !== game || !data.shop || !button.isConnected) {
        box.textContent = "Сначала загрузите сравнение для выбранного магазина.";
        return;
      }
      const body = { game, shop: data.shop };
      if (value("foxreload-game") === game && value("foxreload-category"))
        body.fox = value("foxreload-category");
      if (value("resellcodes-game") === game && value("resellcodes-category"))
        body.rsc = value("resellcodes-family") + ":" + value("resellcodes-category");
      const result = await api("/api/plugins/comparison/refresh", { method: "POST", body, timeoutMs: 55000 });
      if (!button.isConnected || select.value !== result.game || result.shop !== data.shop) return;
      showResults(box, result.results);
      await reload(false);
    } catch (error) {
      box.textContent = error.message;
    } finally {
      button.disabled = false;
      select.disabled = false;
    }
  });
}
