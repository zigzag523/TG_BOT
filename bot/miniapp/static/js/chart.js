/** Read-only, touch-friendly bar charts; every label and metric comes from the API. */
import { esc } from "./core.js?v=191";

export function renderInteractiveBars(rows, hours = false) {
  if (!rows.length) return "";
  const max = Math.max(1, ...rows.map(row => row.value));
  return `<div class="chart-bars chart-bars-interactive ${hours ? "chart-bars-hours" : ""}">${rows.map((row,index) => {
    const height = Math.max(3, Math.round(row.value / max * 100));
    return `<button type="button" class="chart-bar-wrap" data-chart-index="${index}" aria-pressed="false" aria-label="${esc(row.detail)}"><span class="chart-bar" style="height:${height}%"></span><span class="chart-label">${esc(row.label)}</span></button>`;
  }).join("")}</div><div class="plot-detail" data-chart-detail aria-live="polite">Нажмите на столбец, чтобы увидеть данные.${hours ? " Листайте часы вправо." : ""}</div>`;
}

export function bindInteractiveBars(container, rows) {
  if (!container) return;
  const buttons = Array.from(container.querySelectorAll("[data-chart-index]"));
  const detail = container.querySelector("[data-chart-detail]");
  buttons.forEach(button => button.addEventListener("click", () => {
    const row = rows[Number(button.dataset.chartIndex)];
    if (!row) return;
    buttons.forEach(other => other.setAttribute("aria-pressed", String(button === other)));
    if (detail) detail.textContent = row.detail;
  }));
}
