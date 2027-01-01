import { api, beginRead, esc, state } from "../core.js?v=266";

const reasons = new Map([
  ["owner_connection_missing", "Сохранённое подключение YuPay не найдено. Откройте YuPay Reseller в разделе подключений."],
  ["owner_secret_unavailable", "Сохранённое подключение недоступно. Проверьте его в YuPay Reseller и повторите проверку."],
  ["connection_changed", "Подключение изменилось во время проверки. Запустите проверку ещё раз."],
  ["owner_changed", "Доступ владельца изменился. Откройте Mini App заново из Telegram."],
  ["owner_required", "Для проверки нужен доступ владельца. Откройте Mini App заново из Telegram."],
  ["diagnostic_unavailable", "Проверка недоступна. Откройте Mini App заново или попробуйте позже."],
  ["access_denied", "YuPay отклонил доступ. Проверьте статус подключения и разрешения в кабинете YuPay."],
  ["account_unconfirmed", "YuPay не подтвердил активный аккаунт. Проверьте его статус в кабинете YuPay."],
  ["rate_limited", "YuPay ограничил частоту запросов. Подождите и повторите проверку."],
  ["no_exact_sku", "Точный SKU Roblox не подтверждён. Сверьте номиналы в кабинете YuPay."],
  ["stock_or_region_unconfirmed", "Наличие или регион не подтверждены. Сверьте их в кабинете YuPay."],
]);

export const canCheckYuPay = (bootstrap) => bootstrap?.user?.can_check_yupay_roblox_catalog === true;

export const yuPayCheckMarkup = bootstrap => canCheckYuPay(bootstrap) ? `<section id="yupay-check" class="panel section-spaced" aria-label="Проверка каталога Roblox в YuPay">
  <button class="btn btn-quiet" type="button">Проверить каталог YuPay</button>
  <p class="muted">Roblox · проверка сохранённого подключения. Заказ не создаётся, деньги не списываются.</p>
  <div class="operation-result" role="status" aria-live="polite"></div>
</section>` : "";

function value(text) {
  return typeof text === "string" && text.trim() ? esc(text.slice(0, 100)) : "неизвестно";
}

function renderItem(row) {
  const fields = Array.isArray(row.required_fields)
    && row.required_fields.every(field => field === "player_id" || field === "server_id")
    ? row.required_fields.join(", ") || "нет" : "неизвестно";
  const availability = row.in_stock === true ? "в наличии"
    : row.in_stock === false ? "нет в наличии" : "неизвестно";
  const stock = Number.isSafeInteger(row.stock) && row.stock >= 0 ? row.stock : "неизвестно";
  const price = typeof row.price_usd === "string" && /^[0-9]{1,10}(?:\.[0-9]{1,2})?$/.test(row.price_usd)
    ? `${row.price_usd} USD` : "неизвестно";
  const kind = row.section === "topups" ? "Пополнение" : row.section === "vouchers" ? "Подарочная карта" : "Тип неизвестен";
  return `<li><strong>${kind} · ${value(row.denomination)}</strong><br>
    SKU: ${value(row.sku_id)} · Регион: ${value(row.region)}<br>
    Наличие: ${availability} · Остаток: ${stock} · Цена: ${price}<br>
    Обязательные поля: ${esc(fields)}</li>`;
}

export function renderYuPayCheck(data) {
  const scoped = data?.scope === "owner_saved_connection";
  const rows = scoped && Array.isArray(data.items) ? data.items.slice(0, 100).filter(row => row && typeof row === "object") : [];
  const verified = scoped && data.readiness === "catalog_verified" && rows.length > 0;
  const next = verified ? "Сверьте SKU, регион и обязательные поля для нужного номинала."
    : (scoped && reasons.get(data.reason)) || "Попробуйте снова позже. Если результат повторится, сверьте каталог в кабинете YuPay.";
  return `<p><strong>${verified ? "Каталог Roblox подтверждён" : "Результат проверки неизвестен"}</strong></p>
    <p>${next}</p>${rows.length ? `<ul class="yupay-check-items">${rows.map(renderItem).join("")}</ul>` : ""}`;
}

export function mountYuPayCheck(panel) {
  if (!panel || !canCheckYuPay(state.bootstrap)) return;
  const button = panel.querySelector("button");
  const result = panel.querySelector("[role=status]");
  panel.addEventListener("yupay-check-reset", () => {
    beginRead(panel);
    result.textContent = "";
  });
  button.addEventListener("click", async () => {
    if (button.disabled || !canCheckYuPay(state.bootstrap)) return;
    const current = beginRead(panel);
    const visible = () => current() && canCheckYuPay(state.bootstrap);
    button.disabled = true;
    result.textContent = "Проверяем каталог Roblox…";
    try {
      const data = await api("/api/admin/procurement/yupay/roblox-check", {
        method: "POST", body: { action: "check_my_saved_yupay_roblox_catalog_only" },
      });
      if (visible()) result.innerHTML = renderYuPayCheck(data);
    } catch (error) {
      if (visible()) {
        result.textContent = [401, 403].includes(error?.status)
          ? "Доступ к проверке недоступен. Откройте Mini App заново из Telegram."
          : "Не удалось проверить каталог. Проверьте интернет и повторите проверку.";
      }
    } finally {
      button.disabled = false;
    }
  });
}
