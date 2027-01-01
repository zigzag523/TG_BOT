import { api, beginRead, esc, state } from "./core.js?v=266";

const movement = new Map([
  ["credit", ["Зачисление", "В доступные средства"]],
  ["hold", ["Резервирование", "Из доступных в резерв"]],
  ["capture", ["Списание", "Из резерва в расходы"]],
  ["release", ["Снятие резерва", "Вернулось в доступные средства"]],
]);

export function balanceConnection(dashboard) {
  if (dashboard?.can_manage_connections !== true || dashboard.active_connection_status !== "active") return null;
  const selected = dashboard.connections?.filter(row => row.active === true) || [];
  const id = selected[0]?.id;
  return selected.length === 1 && selected[0].status === "active" && Number.isSafeInteger(id) && id > 0 ? id : null;
}

export function rubles(minor) {
  const digits = String(minor).padStart(3, "0");
  const whole = digits.slice(0, -2).replace(/\B(?=(\d{3})+(?!\d))/g, " ");
  return `${whole},${digits.slice(-2)} ₽`;
}

function validSnapshot(data) {
  return data?.status === "ready" && data.currency === "RUB"
    && [data.available_minor, data.reserved_minor, data.spent_minor].every(n => Number.isSafeInteger(n) && n >= 0)
    && Array.isArray(data.history) && data.history.length > 0 && data.history.length <= 50
    && typeof data.has_more === "boolean" && (!data.has_more || data.history.length === 50)
    && data.history.every(row => movement.has(row?.kind) && Number.isSafeInteger(row.amount_minor)
      && row.amount_minor > 0 && typeof row.recorded_at === "string" && Number.isFinite(Date.parse(row.recorded_at)));
}

export function balanceMarkup(data) {
  if (data?.status === "not_configured") return "<strong>Счёт не настроен</strong>";
  if (data?.status === "unfunded") return "<strong>Счёт не пополнен</strong>";
  if (!validSnapshot(data)) return "<strong>Баланс не подтверждён</strong>";
  const entries = data.history.map(row => {
    const [title, note] = movement.get(row.kind);
    const time = new Date(row.recorded_at).toLocaleString("ru-RU", { dateStyle: "short", timeStyle: "short", timeZone: "UTC" });
    return `<li><div><b>${title}</b><small>${note}</small></div>
      <div><b>${rubles(row.amount_minor)}</b><small>${esc(time)} UTC</small></div></li>`;
  }).join("");
  return `<div class="rub-totals">
    <div><small>Доступно</small><strong>${rubles(data.available_minor)}</strong></div>
    <div><small>В резерве</small><strong>${rubles(data.reserved_minor)}</strong></div>
    <div><small>Потрачено</small><strong>${rubles(data.spent_minor)}</strong></div></div>
    <details><summary>История TG_BOT · ${data.history.length}</summary>
    ${data.has_more ? '<p class="muted">Показаны последние 50 операций. В балансе учтены и более ранние записи.</p>' : ""}
    <ol>${entries}</ol></details>`;
}

export function mountBalance() {
  const root = document.getElementById("rub-account");
  if (!root) return;
  const id = balanceConnection(state.bootstrap?.dashboard);
  if (!id) return;
  root.hidden = false;
  root.innerHTML = `<div class="section-head"><h2 class="section-title">TG_BOT · RUB</h2>
    <button type="button" class="btn btn-quiet" aria-label="Обновить баланс TG_BOT">Обновить</button></div>
    <p class="muted">Общий счёт закупок для всех ваших магазинов</p><div aria-live="polite"></div>`;
  const box = root.lastElementChild;
  const button = root.querySelector("button");
  async function refresh() {
    if (balanceConnection(state.bootstrap?.dashboard) !== id) return;
    const current = beginRead(box);
    button.disabled = true;
    box.textContent = "Проверяем баланс…";
    try {
      const data = await api(`/api/procurement/balance?connection_id=${id}`);
      if (current()) box.innerHTML = balanceMarkup(data);
    } catch (error) {
      if (current()) box.textContent = error.status === 403
        ? "Счёт доступен владельцу активного магазина." : "Баланс не подтверждён. Повторите запрос.";
    } finally {
      if (current()) button.disabled = false;
    }
  }
  button.addEventListener("click", refresh);
  refresh();
}
