/** Presentation-only controls. Native select values and existing change handlers remain authoritative. */
import { state, tg } from "./core.js?v=144";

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
const selectControls = new WeakMap();
const selectDisabled = select => Boolean(select.disabled || select.matches?.(":disabled"));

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
  if (!dialog || !options || closing || dialog.open || !select.isConnected || selectDisabled(select)) return;
  activeTrigger = trigger;
  activeSelect = select;
  document.getElementById("studio-period-title").textContent = label;
  options.replaceChildren();
  const choices = Array.from(select.options).filter(option =>
    !option.hidden && !option.disabled && !option.closest?.("optgroup")?.disabled);
  const rendered = [];
  let status = null;
  if (choices.length > 10 || choices.length === 0) {
    status = document.createElement("p");
    status.className = "muted";
    status.setAttribute("role", "status");
    status.setAttribute("aria-live", "polite");
    status.textContent = choices.length ? "" : "Нет доступных вариантов.";
    status.hidden = choices.length > 0;
  }
  if (choices.length > 10) {
    const search = document.createElement("input");
    search.type = "search";
    search.className = "field studio-select-search";
    search.placeholder = "Найти вариант";
    search.setAttribute("aria-label", "Найти вариант");
    search.addEventListener("input", () => {
      const query = search.value.trim().toLocaleLowerCase("ru");
      let matches = 0;
      for (const [label,button] of rendered) {
        button.hidden = !label.toLocaleLowerCase("ru").includes(query);
        if (!button.hidden) matches++;
      }
      status.textContent = matches ? "" : "Ничего не найдено. Измените запрос.";
      status.hidden = matches > 0;
    });
    options.appendChild(search);
  }
  if (status) options.appendChild(status);
  for (const option of choices) {
    // The displayed label and value are a snapshot. Async catalog updates
    // must not allow a tap on the old label to select a new value.
    const shownLabel = option.textContent, shownValue = option.value;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "studio-period-option";
    const selected = shownValue === select.value;
    button.setAttribute("aria-pressed", String(selected));
    const text = document.createElement("span");
    text.textContent = shownLabel;
    const check = document.createElement("span");
    check.className = "studio-period-check";
    check.setAttribute("aria-hidden", "true");
    check.textContent = selected ? "✓" : "";
    button.append(text, check);
    button.addEventListener("click", () => {
      if (closing || activeSelect !== select || !select.isConnected || selectDisabled(select) ||
          button.hidden || option.hidden || option.disabled || option.closest?.("optgroup")?.disabled ||
          option.value !== shownValue || option.textContent !== shownLabel ||
          !Array.from(select.options).includes(option)) {
        closePeriodDialog(); return;
      }
      if (select.value !== shownValue) {
        select.value = shownValue;
        select.dispatchEvent(new Event("change", { bubbles: true }));
      }
      closePeriodDialog();
    });
    rendered.push([shownLabel,button]);
    options.appendChild(button);
  }
  trigger.setAttribute("aria-expanded", "true");
  dialog.showModal();
  (options.querySelector('[aria-pressed="true"]') || options.querySelector("button")
    || document.getElementById("studio-period-close"))?.focus();
}

/** Keep the actual select and its existing form/change logic. Native fallback for old WebViews. */
export function enhancePeriodSelect(select, label = "Выберите период", generic = false) {
  const dialog = document.getElementById("studio-period-dialog");
  if (!select?.options || !select.insertAdjacentElement || typeof dialog?.showModal !== "function" ||
      select.dataset.studioEnhanced || select.hidden || select.multiple || select.required || Number(select.size) > 1) return;
  select.dataset.studioEnhanced = "true";
  const trigger = document.createElement("button");
  trigger.type = "button";
  trigger.className = generic ? "studio-period-trigger studio-value-trigger" : "studio-period-trigger";
  if (generic && select.classList.contains?.("competitor-wide")) trigger.classList.add("competitor-wide");
  trigger.setAttribute("aria-haspopup", "dialog");
  trigger.setAttribute("aria-controls", "studio-period-dialog");
  trigger.setAttribute("aria-expanded", "false");
  trigger.innerHTML = (generic ? "" : studioIcon("calendar")) + '<span></span>' + studioIcon("down");
  const caption = trigger.querySelector("span");
  const sync = () => {
    const text = select.selectedOptions[0]?.textContent || label;
    if (caption.textContent !== text) {
      caption.textContent = text;
      trigger.setAttribute("aria-label", `${label}: ${text}`);
    }
    const disabled = selectDisabled(select);
    if (trigger.disabled !== disabled) trigger.disabled = disabled;
  };
  sync();
  select.insertAdjacentElement("afterend", trigger);
  select.hidden = true;
  select.classList.add("studio-native-period");
  selectControls.set(select, sync);
  select.addEventListener("change", sync);
  trigger.addEventListener("click", () => { sync(); openPeriodDialog(select, trigger, label); });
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

function selectLabel(select) {
  const explicit = select.getAttribute("aria-label");
  if (explicit) return explicit;
  const label = select.labels?.[0];
  if (label?.cloneNode) {
    const copy = label.cloneNode(true);
    copy.querySelectorAll("select, input, button").forEach(node => node.remove());
    const text = copy.textContent.trim();
    if (text) return text;
  }
  const placeholder = Array.from(select.options).find(option => !option.value);
  return placeholder?.textContent?.trim() || "Выберите значение";
}

/** Dynamic async forms: new selects and server-loaded options are refreshed in one observer pass. */
export function initStudioSelects(container) {
  if (!container || typeof MutationObserver === "undefined") return;
  const refresh = () => {
    // The supplier/plugin screen is intentionally left as-is.
    if (activeSelect && (!activeSelect.isConnected || selectDisabled(activeSelect))) closePeriodDialog();
    if (state.active === "plugins") return;
    for (const select of container.querySelectorAll("select")) {
      const sync = selectControls.get(select);
      if (sync) sync();
      else if (!select.hidden && !select.multiple && !select.required && Number(select.size) <= 1)
        enhancePeriodSelect(select, selectLabel(select), true);
    }
  };
  const observer = new MutationObserver(refresh);
  observer.observe(container, {childList:true,subtree:true,characterData:true,attributes:true,
    attributeFilter:["disabled","selected","value","hidden"]});
  container.addEventListener("change", refresh);
  refresh();
}
