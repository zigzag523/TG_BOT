/** One manual run, scoped to the current comparison. Leave filters and fee inputs mounted. */
import { api, esc, state } from "../core.js?v=266";

const labels = {
  partial: "Каталог загружен частично", updated: "Обновлено", cached: "Кэш свеж", limited: "Лимит API, повторите позже",
  disconnected: "Не подключён", unsupported: "Нет каталога для этой платформы",
  timeout: "Время ожидания истекло", error: "Ошибка обновления",
  changed: "Магазин изменился", choose: "Не выбрана категория"
};

function showResults(box, rows) {
  const good = rows.filter(row => ["updated", "cached"].includes(row.status)).length;
  const issues = rows.filter(row => ["partial", "error", "timeout", "limited", "choose"].includes(row.status)).length;
  const details = rows.map(row => {
    const time = new Date(row.checked_at).toLocaleTimeString("ru-RU");
    const count = row.total ? ` · ${row.done} из ${row.total} категорий` : "";
    const extra = row.skipped ? ` · за лимитом: ${row.skipped}` : "";
    const target = row.provider === "FoxReload" ? "foxreload" : "resellcodes";
    const link = row.status === "choose" || row.skipped
      ? `<button class="btn btn-quiet" data-pick="${target}">Выбрать категорию</button>` : "";
    return `<div class="metric-row"><strong>${esc(row.provider)}</strong>
      <span>${esc(labels[row.status] || labels.error)}${esc(count + extra)} · ${esc(time)} ${link}</span></div>`;
  }).join("");
  box.innerHTML = `<details class="comparison-diagnostics"><summary>Поставщики: ${good} готовы${issues ? ` · ${issues} требуют внимания` : ""}</summary>${details}</details>`;
  box.querySelectorAll("[data-pick]").forEach(button => button.addEventListener("click", () => {
    const panel = document.getElementById("provider-" + button.dataset.pick);
    if (!panel) return;
    document.getElementById("supplier-tab-connections")?.click();
    panel.open = true;
    panel.scrollIntoView({ block: "start" });
    document.getElementById(button.dataset.pick + "-game")?.focus({ preventScroll: true });
  }));
}

const lastAutomatic = new Map();
const AUTO_INTERVAL_MS = 5 * 60 * 1000;

export function bindPriceRefresh(reload) {
  const button = document.getElementById("provider-refresh-prices");
  const box = document.getElementById("provider-refresh-report");
  const select = document.getElementById("provider-compare-game");
  if (!button || !box || !select) return () => {};
  let running = false, pending = false;
  const compareVisible = () => document.getElementById("provider-comparison-panel")?.hidden === false;
  const run = async (automatic = false) => {
    if (!button.isConnected || (automatic && !compareVisible())) return;
    if (running) { if (automatic) pending = true; return; }
    const game = select.value;
    const value = id => document.getElementById(id)?.value;
    if (automatic && (state.providerComparisonData?.game !== game || !state.providerComparisonData?.item_scope)) return;
    const cacheKey = `${state.providerComparisonData?.shop}:${game}`;
    if (automatic && Date.now() - (lastAutomatic.get(cacheKey) || 0) < AUTO_INTERVAL_MS) return;
    running = true;
    button.disabled = true;
    if (!automatic) select.disabled = true;
    box.textContent = automatic ? "Обновляем цены в фоне. Сохранённые данные остаются доступны." : "Проверяем цены и сроки действия каталогов…";
    try {
      if (state.providerComparisonData?.game !== game) await reload(false);
      const data = state.providerComparisonData;
      if (data?.game !== game || !data.shop || !button.isConnected) {
        box.textContent = "Сначала загрузите сравнение для выбранного магазина.";
        return;
      }
      const body = { game, shop: data.shop };
      if (!automatic && value("foxreload-game") === game && value("foxreload-category"))
        body.fox = value("foxreload-category");
      if (!automatic && value("resellcodes-game") === game && value("resellcodes-category"))
        body.rsc = value("resellcodes-family") + ":" + value("resellcodes-category");
      if (automatic) lastAutomatic.set(cacheKey, Date.now());
      const result = await api("/api/plugins/comparison/refresh", { method: "POST", body, timeoutMs: 55000 });
      if (!button.isConnected || select.value !== result.game || result.shop !== data.shop) return;
      await reload(true);
      if (!button.isConnected || select.value !== result.game || state.providerComparisonData?.shop !== result.shop) return;
      showResults(box, result.results);
    } catch (error) {
      if (button.isConnected && select.value === game) box.textContent = error.message;
    } finally {
      running = false;
      button.disabled = false;
      select.disabled = false;
      if (pending) { pending = false; void run(true); }
    }
  };
  select.addEventListener("change", () => { box.textContent = ""; });
  button.addEventListener("click", () => run(false));
  return () => run(true);
}
