/** Client-only cash plan. All inputs are seller assumptions; no wallet calls. */
import { esc, money } from "./core.js?v=264";

const HORIZONS = new Set([7, 14, 30]);
const MAX_ROWS = 30;
const MAX_MAJOR = 1000000000;

export function planMinor(raw) {
  if (typeof raw !== "string") return null;
  const match = /^(\d{1,10})(?:[.,](\d{1,2}))?$/.exec(raw.trim());
  if (!match) return null;
  const value = Number(match[1]) * 100 + Number((match[2] || "").padEnd(2, "0"));
  return Number.isSafeInteger(value) && value >= 0 && value <= MAX_MAJOR * 100 ? value : null;
}

export function cashPlan({horizon, opening, reserve, flows}) {
  const start = planMinor(opening), floor = planMinor(reserve);
  if (!HORIZONS.has(horizon) || start === null || floor === null ||
      !Array.isArray(flows) || flows.length > MAX_ROWS) return null;
  const days = Array.from({length:horizon}, () => ({income:0, expense:0}));
  for (const row of flows) {
    const amount = planMinor(row?.amount);
    if (!row || !Number.isInteger(row.day) || row.day < 1 || row.day > horizon ||
        !["income","expense"].includes(row.kind) || amount === null || amount === 0) return null;
    days[row.day - 1][row.kind] += amount;
  }
  let base = start, conservative = start;
  let baseLowDay = start < floor ? 0 : null, conservativeLowDay = baseLowDay;
  let baseMin = start, conservativeMin = start;
  const rows = days.map((row, idx) => {
    base += row.income - row.expense;
    conservative -= row.expense;
    const day = idx + 1;
    if (base < floor && baseLowDay === null) baseLowDay = day;
    if (conservative < floor && conservativeLowDay === null) conservativeLowDay = day;
    baseMin = Math.min(baseMin, base); conservativeMin = Math.min(conservativeMin, conservative);
    return {...row, day, base, conservative};
  });
  return {horizon, start, floor, rows,
    base:{end:base, minimum:baseMin, firstBelow:baseLowDay, missing:Math.max(0,floor-baseMin)},
    conservative:{end:conservative, minimum:conservativeMin, firstBelow:conservativeLowDay, missing:Math.max(0,floor-conservativeMin)}};
}

const rub = cents => esc(money(cents / 100));

export function cashPlanCard() {
  return `<details class="panel section-spaced" id="cash-plan"><summary class="section-title">План запаса денег</summary>
    <p class="muted">Проверьте, хватит ли доступных денег на будущие расходы. Вводите только свои оценки в рублях, не сумму замороженных средств. Это ручной сценарий, он не читает баланс, не сохраняет данные и не выводит деньги.</p>
    <form id="cash-plan-form"><div class="bulk-form">
      <label>Доступно на старте, ₽<input id="cash-plan-opening" class="field" inputmode="decimal" autocomplete="off" required placeholder="0"></label>
      <label>Минимальный резерв, ₽<input id="cash-plan-reserve" class="field" inputmode="decimal" autocomplete="off" required placeholder="0"></label>
      <label>Горизонт<select id="cash-plan-horizon" class="field select-field"><option value="7">7 дней</option><option value="14">14 дней</option><option value="30">30 дней</option></select></label>
    </div><div id="cash-plan-rows"></div><div class="action-row section-spaced">
      <button type="button" id="cash-plan-add" class="btn btn-quiet">Добавить поступление или расход</button>
      <button type="submit" class="btn">Рассчитать</button>
    </div><p id="cash-plan-error" class="muted" aria-live="polite"></p></form><div id="cash-plan-result" aria-live="polite"></div></details>`;
}

export function cashPlanResult(result) {
  const describe = (label, scenario) => `<div class="crm-card"><strong>${label}</strong><p>Остаток в конце: ${rub(scenario.end)} · минимум: ${rub(scenario.minimum)}.</p>
    <p class="muted">${scenario.firstBelow === null ? "По введённым данным ниже резерва не опускается."
    : `${scenario.firstBelow === 0 ? "Уже на старте" : "Первое снижение ниже резерва: день " + scenario.firstBelow}. Для сохранения резерва не хватает до ${rub(scenario.missing)}.`}</p></div>`;
  return `${describe("Базовый план (с ожидаемыми поступлениями)",result.base)}
    ${describe("Консервативный план (без будущих поступлений)",result.conservative)}
    <details><summary class="section-title">Расчёт по дням</summary>${result.rows.map(r => `<div class="crm-card"><strong>День ${r.day}</strong><div class="muted">Поступления: ${rub(r.income)} · расходы: ${rub(r.expense)}</div><div>Базовый: ${rub(r.base)} · консервативный: ${rub(r.conservative)}</div></div>`).join("")}</details>
    <p class="muted">Остатки на конец дня. Внутридневной порядок платежей, реальные даты зачисления и разморозки неизвестны. Без ваших вводов прогноз не строится.</p>`;
}

export function bindCashPlan() {
  const form = document.getElementById("cash-plan-form");
  if (!form) return;
  const list = document.getElementById("cash-plan-rows"), add = document.getElementById("cash-plan-add");
  const error = document.getElementById("cash-plan-error"), output = document.getElementById("cash-plan-result");
  let nextId = 0;
  const invalidate = () => { output.textContent = ""; error.textContent = ""; };
  form.addEventListener("input", invalidate);
  form.addEventListener("change", invalidate);
  add.addEventListener("click", () => {
    if (list.children.length >= MAX_ROWS) return;
    const id = ++nextId;
    list.insertAdjacentHTML("beforeend", `<div class="crm-card section-spaced" data-cash-plan-row>
      <div class="bulk-form"><label>День (считая от начала плана)<input class="field" data-cash-day type="number" min="1" max="30" step="1" value="1" required></label>
      <label>Тип<select class="field select-field" data-cash-kind><option value="expense">Расход</option><option value="income">Ожидаемое поступление</option></select></label>
      <label>Сумма, ₽<input class="field" data-cash-amount inputmode="decimal" autocomplete="off" required placeholder="1000"></label></div>
      <button type="button" class="btn btn-quiet" id="cash-plan-remove-${id}">Убрать строку</button></div>`);
    const remove = document.getElementById(`cash-plan-remove-${id}`);
    remove.addEventListener("click", () => { remove.closest("[data-cash-plan-row]").remove(); add.disabled = false; invalidate(); });
    add.disabled = list.children.length >= MAX_ROWS;
    invalidate();
  });
  form.addEventListener("submit", event => {
    event.preventDefault();
    invalidate();
    const result = cashPlan({
      horizon:Number(document.getElementById("cash-plan-horizon").value),
      opening:document.getElementById("cash-plan-opening").value,
      reserve:document.getElementById("cash-plan-reserve").value,
      flows:Array.from(list.querySelectorAll("[data-cash-plan-row]"), row => ({
        day:Number(row.querySelector("[data-cash-day]").value),
        kind:row.querySelector("[data-cash-kind]").value,
        amount:row.querySelector("[data-cash-amount]").value
      }))
    });
    if (!result) { error.textContent = "Проверьте суммы (до двух знаков после запятой), дни внутри выбранного периода и ненулевые суммы строк."; return; }
    output.innerHTML = cashPlanResult(result);
  });
}
