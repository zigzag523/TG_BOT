import { api, esc, state } from "./core.js?v=266";
import { rubles } from "./procurement-balance.js?v=268";

export function canCredit(bootstrap) {
  return bootstrap?.user?.can_manual_procurement_credit === true;
}

export function creditRequest(seller, amount, payment) {
  const parts = /^(\d{1,14})(?:[.,](\d{1,2}))?$/.exec(amount);
  const minor = parts && Number(parts[1] + (parts[2] || "").padEnd(2, "0"));
  if (!/^[1-9]\d{0,15}$/.test(seller) || !Number.isSafeInteger(Number(seller))
    || !Number.isSafeInteger(minor) || minor < 1 || !/^[A-Z0-9][A-Z0-9._-]{0,95}$/.test(payment)) return null;
  return Object.freeze({ seller_telegram_id: Number(seller), amount_minor: minor, currency: "RUB",
    payment_id: payment, attestation: "external_payment_received_and_checked" });
}

const outcomes = new Map([
  ["recorded", "Зачисление записано."],
  ["already_recorded", "Платёж уже учтён. Повторного зачисления нет."],
  [400, "Проверьте реквизиты и наличие активного магазина у продавца."],
  [401, "Подпись недействительна. Откройте приложение заново из Telegram."],
  [403, "Доступ запрещён. Проверьте права и источник запроса."],
  [404, "Ручное зачисление отключено."],
  [409, "Конфликт номера платежа. Нужна ручная сверка. Не меняйте номер."],
  ["unknown", "Исход неизвестен. Проверьте журнал. Повтор возможен только с теми же данными и номером."],
  ["pending", "Ожидаем подтверждение сервера…"],
]);

// One signed WebView. Preserve a pending/uncertain request across screen changes, never in storage.
let attempt = null;

function review(body) {
  return `<dl><dt>Telegram ID продавца</dt><dd>${body.seller_telegram_id}</dd>
    <dt>Сумма · RUB</dt><dd>${rubles(body.amount_minor)}</dd>
    <dt>Номер платежа</dt><dd>${esc(body.payment_id)}</dd></dl>`;
}

function confirmation(label) {
  return `<label class="rub-confirm"><input type="checkbox">Проверил поступление и получателя</label>
    <button type="button" class="btn" data-credit-submit disabled>${label}</button>`;
}

export async function submitAttestation(send, body, retry) {
  try {
    const result = await send("/api/admin/procurement/credit", { method: "POST", body });
    if (["recorded", "already_recorded"].includes(result.status)
        && Number.isSafeInteger(result.entry_id) && result.entry_id > 0) return result.status;
  } catch (error) {
    // A rejection on retry cannot prove that the initial request failed.
    if (error?.status === 409 || (!retry && [400, 401, 403, 404].includes(error?.status))) return error.status;
  }
  return "unknown";
}

function bindConfirm(box, body, retry, unchanged = () => true) {
  const check = box.querySelector("input");
  const submit = box.querySelector("button");
  check.onchange = () => { submit.disabled = !check.checked; };
  submit.onclick = async () => {
    if (!unchanged() || !box.isConnected || !canCredit(state.bootstrap) || !check.checked || submit.disabled) return;
    if (retry ? attempt?.status !== "unknown" || attempt.body !== body : attempt !== null) return;
    submit.disabled = true;
    attempt = { body, status: "pending" };
    mountCredit();
    const status = await submitAttestation(api, body, retry);
    attempt = { body, status };
    mountCredit();
  };
}

function edit(box, previous) {
  box.innerHTML = `<p class="muted">Сверьте внешнюю выписку, получателя, продавца, сумму и валюту. Сервис только записывает ваше подтверждение.</p>
    <label>Telegram ID продавца<input class="field" inputmode="numeric" autocomplete="off" value="${previous?.seller_telegram_id || ""}"></label>
    <label>Сумма в рублях<input class="field" inputmode="decimal" autocomplete="off" placeholder="0,00" value="${previous ? rubles(previous.amount_minor).replace(/[  ₽]/g, "") : ""}"></label>
    <label>Номер платежа из выписки<input class="field" autocomplete="off" autocapitalize="none" spellcheck="false" value="${esc(previous?.payment_id || "")}"></label>
    <small>Используйте уникальный номер без изменений, включая начальные нули. Не вводите данные карты или секреты.</small>
    <button class="btn btn-quiet" type="button">Проверить реквизиты</button>
    <div aria-live="polite"></div>`;
  const [seller, amount, payment] = box.querySelectorAll("input");
  const preview = box.lastElementChild;
  for (const input of [seller, amount, payment]) input.oninput = input.onchange = () => preview.replaceChildren();
  box.querySelector("button").onclick = () => {
    const body = creditRequest(seller.value, amount.value, payment.value);
    if (!body) {
      preview.textContent = "Нужны положительный целый ID и сумма от 0,01 ₽ до 90 071 992 547 409,91 ₽ с точностью до копеек. Номер — до 96 знаков A–Z, 0–9, точки, дефисы и подчёркивания. Первый знак — буква или цифра.";
      return;
    }
    preview.innerHTML = review(body) + confirmation("Подтвердить зачисление");
    const original = [seller.value, amount.value, payment.value];
    bindConfirm(preview, body, false, () => [seller, amount, payment].every((input, i) => input.value === original[i]));
    preview.scrollIntoView({ block: "nearest" });
  };
}

export function mountCredit() {
  const panel = document.getElementById("rub-admin");
  if (!panel) return;
  panel.hidden = !canCredit(state.bootstrap);
  if (panel.hidden) {
    panel.innerHTML = "";
    return;
  }
  panel.innerHTML = "<summary>Учесть внешний платёж · TG_BOT</summary><div></div>";
  const box = panel.querySelector("div");
  if (!attempt) return edit(box);
  panel.open = true;
  const { body, status } = attempt;
  box.innerHTML = review(body) + `<p role="status">${outcomes.get(status)}</p>`;
  if (status === "unknown") {
    const retry = document.createElement("div");
    box.append(retry);
    retry.innerHTML = confirmation("Повторить с теми же данными");
    bindConfirm(retry, body, true);
  } else if (status === 400 || typeof status === "string" && status !== "pending") {
    const next = document.createElement("button");
    next.className = "btn btn-quiet";
    next.textContent = status === 400 ? "Исправить реквизиты" : "Другой платёж";
    next.onclick = () => {
      attempt = null;
      edit(box, status === 400 ? body : null);
    };
    box.append(next);
  }
}
