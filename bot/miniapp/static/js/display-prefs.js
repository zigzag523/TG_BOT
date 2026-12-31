// Presentation-only setting. No API, persistent storage, or business settings.
let lowData = false;
export function isLowData() { return lowData; }
export function setLowData(enabled) { lowData = enabled === true; }

export function bindLowDataToggle(checkbox) {
  if (!checkbox) return;
  checkbox.checked = isLowData();
  checkbox.addEventListener("change", () => setLowData(checkbox.checked));
}
