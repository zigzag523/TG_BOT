/** Presentation-only controls. Native select values and existing change handlers remain authoritative. */
import { tg } from "./core.js?v=144";

export function studioIcon(name) {
  // Only call with internal, constant symbol names.
  return `<svg viewBox="0 0 24 24" aria-hidden="true"><use href="#studio-${name}"></use></svg>`;
}

export function applyStudioTheme(theme) {
  const root = document.documentElement;
  if (!root || !root.dataset) return;
  const light = theme === "light";
  root.dataset.theme = light ? "light" : "dark";
  const color = light ? "#f1f3f5" : "#101114";
  try { window.localStorage.setItem("pa.miniapp.theme", root.dataset.theme); } catch (_) { /* private mode */ }
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", color);
  const button = document.getElementById("theme-toggle");
  if (button) {
    button.setAttribute("aria-label", light ? "Включить тёмную тему" : "Включить светлую тему");
    button.setAttribute("aria-pressed", String(light));
  }
  document.getElementById("studio-theme-icon")?.setAttribute("href", light ? "#studio-moon" : "#studio-sun");
  // An older Telegram client may support only a subset of these methods.
  for (const method of ["setHeaderColor", "setBackgroundColor", "setBottomBarColor"]) {
    try { if (typeof tg?.[method] === "function") tg[method](color); } catch (_) { /* cosmetic only */ }
  }
}

export function initStudioTheme() {
  if (!document.documentElement?.dataset) return;
  applyStudioTheme(document.documentElement.dataset.theme);
  document.getElementById("theme-toggle")?.addEventListener("click", () => {
    applyStudioTheme(document.documentElement.dataset.theme === "light" ? "dark" : "light");
  });
}

let activeTrigger = null;
let activeSelect = null;
let closing = false;

function closePeriodDialog() {
  const dialog = document.getElementById("studio-period-dialog");
  if (!dialog?.open || closing) return;
  closing = true;
  const trigger = activeTrigger;
  const finish = () => {
    dialog.classList.remove("closing");
    if (dialog.open) dialog.close();
    closing = false;
    activeTrigger = null;
    activeSelect = null;
    if (trigger?.isConnected) {
      trigger.setAttribute("aria-expanded", "false");
      trigger.focus();
    }
  };
  if (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) finish();
  else {
    dialog.classList.add("closing");
    window.setTimeout(finish, 160);
  }
}

function openPeriodDialog(select, trigger, label) {
  const dialog = document.getElementById("studio-period-dialog");
  const options = document.getElementById("studio-period-options");
  if (!dialog || !options || closing || dialog.open || !select.isConnected) return;
  activeTrigger = trigger;
  activeSelect = select;
  document.getElementById("studio-period-title").textContent = label;
  options.replaceChildren();
  for (const option of select.options) {
    if (option.hidden || option.disabled) continue;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "studio-period-option";
    const selected = option.value === select.value;
    button.setAttribute("aria-pressed", String(selected));
    const text = document.createElement("span");
    text.textContent = option.textContent;
    const check = document.createElement("span");
    check.className = "studio-period-check";
    check.setAttribute("aria-hidden", "true");
    check.textContent = selected ? "✓" : "";
    button.append(text, check);
    button.addEventListener("click", () => {
      if (closing || activeSelect !== select || !select.isConnected || select.disabled || option.disabled) {
        closePeriodDialog(); return;
      }
      if (select.value !== option.value) {
        select.value = option.value;
        select.dispatchEvent(new Event("change", { bubbles: true }));
      }
      closePeriodDialog();
    });
    options.appendChild(button);
  }
  trigger.setAttribute("aria-expanded", "true");
  dialog.showModal();
  (options.querySelector('[aria-pressed="true"]') || options.querySelector("button"))?.focus();
}

/** Upgrade just the explicitly named period selectors. Old WebViews keep the native control. */
export function enhancePeriodSelect(select, label = "Выберите период") {
  const dialog = document.getElementById("studio-period-dialog");
  if (!select?.options || !select.insertAdjacentElement || typeof dialog?.showModal !== "function" || select.dataset.studioEnhanced) return;
  select.dataset.studioEnhanced = "true";
  const trigger = document.createElement("button");
  trigger.type = "button";
  trigger.className = "studio-period-trigger";
  trigger.setAttribute("aria-haspopup", "dialog");
  trigger.setAttribute("aria-controls", "studio-period-dialog");
  trigger.setAttribute("aria-expanded", "false");
  const sync = () => {
    trigger.innerHTML = studioIcon("calendar") + '<span></span>' + studioIcon("down");
    trigger.querySelector("span").textContent = select.selectedOptions[0]?.textContent || label;
    trigger.setAttribute("aria-label", `${label}: ${select.selectedOptions[0]?.textContent || ""}`);
    trigger.disabled = select.disabled;
  };
  sync();
  select.insertAdjacentElement("afterend", trigger);
  select.hidden = true;
  select.classList.add("studio-native-period");
  select.addEventListener("change", sync);
  trigger.addEventListener("click", () => openPeriodDialog(select, trigger, label));
  if (!dialog.dataset.studioBound) {
    dialog.dataset.studioBound = "true";
    document.getElementById("studio-period-close").addEventListener("click", closePeriodDialog);
    dialog.addEventListener("cancel", (event) => { event.preventDefault(); closePeriodDialog(); });
    dialog.addEventListener("click", (event) => {
      if (event.target === dialog) {
        const rect = dialog.getBoundingClientRect();
        if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) closePeriodDialog();
      }
    });
    dialog.addEventListener("close", () => {
      activeTrigger?.setAttribute("aria-expanded", "false");
      activeTrigger = null; activeSelect = null; closing = false;
    });
  }
}
