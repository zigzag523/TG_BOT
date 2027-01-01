import { api, beginRead, esc, state } from "./core.js?v=266";

const BASE = "/api/admin/procurement/yupay/";
export const canManageOperator = bootstrap => bootstrap?.user?.can_check_yupay_roblox_catalog === true;
const MONEY = /^\d{1,13}(?:[.,]\d{1,2})?$/;
const USD = /^\d{1,12}(?:\.\d{1,12})?$/;
const REV = /^[a-f0-9]{64}$/;

function minor(value) {
  if (typeof value !== "string" || !MONEY.test(value)) return null;
  const [whole, fraction = ""] = value.replace(",", ".").split(".");
  const result = Number(whole + fraction.padEnd(2, "0"));
  return Number.isSafeInteger(result) ? result : null;
}

export function validOperatorProfile(profile) {
  return profile?.scope === "owner_saved_connection" && profile.can_submit === false
    && profile.currency === "USD" && typeof profile.merchant_id === "string"
    && profile.merchant_id.length > 0 && profile.merchant_id.length <= 128
    && typeof profile.balance_usd === "string" && USD.test(profile.balance_usd)
    && Number.isSafeInteger(profile.observed_at) && profile.observed_at > 0
    && typeof profile.profile_revision === "string" && REV.test(profile.profile_revision);
}

export function fundingRequest(profile, input, now = Math.floor(Date.now() / 1000)) {
  if (!validOperatorProfile(profile) || !(now >= profile.observed_at && now - profile.observed_at <= 300)) return null;
  const { receipt, funded, paid, supplier, supplierPercent, markup, markupPercent, hours } = input;
  const usd = typeof funded === "string" ? funded.replace(",", ".") : "";
  const paidMinor = minor(paid), supplierMinor = minor(supplier), markupMinor = minor(markup);
  const supplierBps = minor(supplierPercent), markupBps = minor(markupPercent);
  if (typeof receipt !== "string" || !/^[A-Za-z0-9_-]{1,128}$/.test(receipt)
      || !USD.test(usd) || Number(usd) <= 0 || paidMinor == null || paidMinor <= 0
      || [supplierMinor, markupMinor, supplierBps, markupBps].some(x => x == null)
      || supplierBps > 10000 || markupBps > 10000
      || !/^[1-9]\d{0,2}$/.test(hours) || Number(hours) > 168) return null;
  return Object.freeze({ receipt_id: receipt, funded_usd: usd, paid_rub_minor: paidMinor,
    supplier_minor: supplierMinor, supplier_bps: supplierBps, markup_minor: markupMinor, markup_bps: markupBps,
    expires_at: now + Number(hours) * 3600,
    attestation: "external_funding_received_and_checked_full_deposit",
    profile_observed_at: profile.observed_at, profile_revision: profile.profile_revision });
}

export function fundingStatus(profile) {
  const labels = {
    not_configured:"Себестоимость ещё не подтверждена.",
    operator_changed:"Подключение сменилось. Подтвердите новый остаток.",
    expired:"Подтверждение себестоимости истекло.",
    order_unresolved:"Есть заказ с неподтверждённым исходом. Сначала завершите сверку.",
    balance_unreconciled:"Остаток не совпадает с журналом. Сверьте внешние операции.",
  };
  const policy = profile?.funding_policy;
  if (profile?.funding_status === "owner_attested" && typeof policy?.fx_rub_per_usd === "string"
      && /^\d{1,14}(?:\.\d{1,10})?$/.test(policy.fx_rub_per_usd)
      && Number.isSafeInteger(policy.expires_at) && policy.expires_at > profile.observed_at) {
    return `Себестоимость по подтверждённому владельцем чеку: ${policy.fx_rub_per_usd} ₽/USD, срок до ${new Date(policy.expires_at * 1000).toLocaleString("ru-RU")}.`;
  }
  return labels[profile?.funding_status] || "Себестоимость не подтверждена.";
}

const form = () => `<p class="muted">Внесите данные уже состоявшегося внешнего пополнения. Это фиксирует себестоимость USD, не переводит деньги и не пополняет счёт продавца.</p>
  <label>Номер чека (без банковских реквизитов)<input class="field" name="receipt" autocomplete="off" spellcheck="false"></label>
  <label>Получено, USD<input class="field" name="funded" inputmode="decimal" placeholder="0.00"></label>
  <label>Фактически уплачено, ₽ (включая комиссии пополнения)<input class="field" name="paid" inputmode="decimal" placeholder="0,00"></label>
  <label>Доп. комиссия поставщика, ₽<input class="field" name="supplier" inputmode="decimal" value="0"></label>
  <label>Доп. комиссия поставщика, %<input class="field" name="supplierPercent" inputmode="decimal" value="0"></label>
  <label>Наценка за заказ, ₽<input class="field" name="markup" inputmode="decimal" value="0"></label>
  <label>Наценка, %<input class="field" name="markupPercent" inputmode="decimal" value="0"></label>
  <label>Срок действия расчёта, часов (1–168)<input class="field" name="hours" inputmode="numeric" value="24"></label>
  <label class="rub-confirm"><input type="checkbox" data-attest-confirm>Подтверждаю проверенный чек и то, что он покрывает весь текущий остаток USD в указанном аккаунте.</label>
  <button type="button" class="btn" data-attest disabled>Записать себестоимость</button>`;

export function mountOperatorFunding(panel = document.getElementById("yupay-operator-admin")) {
  if (!panel) return;
  panel.hidden = !canManageOperator(state.bootstrap);
  panel.innerHTML = "";
  if (panel.hidden) return;
  panel.innerHTML = `<summary>YuPay · Баланс поставщика и себестоимость</summary>
    <p class="muted">Отдельный баланс оператора, не деньги продавцов. Покупка не выполняется.</p>
    <button type="button" class="btn btn-quiet" data-profile>Проверить баланс YuPay</button>
    <div data-profile-result aria-live="polite"></div><div data-funding-form></div>
    <p data-funding-status role="status"></p>`;
  const refresh = panel.querySelector("[data-profile]"), output = panel.querySelector("[data-profile-result]");
  const box = panel.querySelector("[data-funding-form]"), status = panel.querySelector("[data-funding-status]");
  const active = () => panel.isConnected && canManageOperator(state.bootstrap);
  let profile = null, busy = false;
  refresh.onclick = async () => {
    if (!active() || busy) return;
    const current = beginRead(panel);
    busy = true; refresh.disabled = true;
    profile = null; box.innerHTML = ""; output.textContent = "Проверяем…"; status.textContent = "";
    try {
      const result = await api(BASE + "operator-profile", { method: "POST", body: { action:"read_my_saved_yupay_operator_profile" } });
      if (!current() || !active()) return;
      if (!validOperatorProfile(result)) throw new Error("profile_invalid");
      profile = result;
      output.innerHTML = `<dl><dt>Аккаунт YuPay</dt><dd>${esc(profile.merchant_id)}</dd>
        <dt>Подтверждённый остаток</dt><dd>${esc(profile.balance_usd)} USD</dd></dl><p>${esc(fundingStatus(profile))}</p><small>Подтверждение действует 5 минут.</small>`;
      box.innerHTML = form();
      const confirmation = box.querySelector("[data-attest-confirm]"), attest = box.querySelector("[data-attest]");
      confirmation.onchange = () => { attest.disabled = !confirmation.checked || busy; };
      attest.onclick = async () => {
        if (!active() || !current() || busy || !confirmation.checked || attest.disabled) return;
        const inputs = [...box.querySelectorAll("input[name]")];
        const body = fundingRequest(profile, Object.fromEntries(inputs.map(x => [x.name,x.value])));
        if (!body) { status.textContent = "Проверьте суммы, номер и срок. Если прошло 5 минут, обновите баланс."; return; }
        busy = true; refresh.disabled = true; attest.disabled = true; confirmation.disabled = true;
        inputs.forEach(x => { x.disabled = true; });
        status.textContent = "Записываем подтверждение…";
        try {
          const saved = await api(BASE+"funding-attest",{method:"POST",body});
          if (!current() || !active()) return;
          if (saved?.merchant_id !== profile.merchant_id || saved?.can_submit !== false
              || saved?.source !== "owner_attested_external_funding"
              || typeof saved.fx_rub_per_usd !== "string" || !/^\d{1,14}(?:\.\d{1,10})?$/.test(saved.fx_rub_per_usd)) throw new Error("funding_invalid");
          status.textContent = `Себестоимость записана: ${saved.fx_rub_per_usd} ₽/USD. Покупки и пополнения не выполнялись.`;
          box.innerHTML = "";
        } catch {
          if (current() && active()) status.textContent = "Не удалось подтвердить запись. Сверьте чек и обновите баланс перед повтором. Деньги не списывались.";
        } finally {
          busy = false; refresh.disabled = false;
          if (current() && active()) {
            // Never automatically retry a mutation after an unknown response.
            confirmation.checked = false; confirmation.disabled = false; attest.disabled = true;
            inputs.forEach(x => { x.disabled = false; });
          }
        }
      };
    } catch {
      if (current() && active()) output.textContent = "Баланс неизвестен. Проверьте подключение YuPay и повторите проверку.";
    } finally { busy = false; refresh.disabled = false; }
  };
}
