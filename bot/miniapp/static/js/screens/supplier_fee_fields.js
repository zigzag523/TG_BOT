/** Render the existing partner expenses form; comparison logic remains unchanged. */
import { esc, providerComparePrefs } from "../core.js?v=266";
import { partnerFees } from "./supplier_cost.js?v=266";

export function partnerFeeFields() {
  return Object.entries(partnerFees).map(([key, name]) =>
    [["fee", "%", providerComparePrefs.fees, 1000], ["fixed", "₽", providerComparePrefs.fixed, 100000]]
      .map(([kind, unit, values, max]) => `<label class="field-label">${esc(name)} · доп. расходы, ${unit}
        <input id="provider-${key}-${kind}" class="field" type="number" min="0" max="${max}" step="0.01"
          value="${esc(values[key] || 0)}"></label>`).join("")).join("");
}
