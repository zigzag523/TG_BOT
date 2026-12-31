/** Opaque notification link reader; server identity and scope are authoritative. */
const valid = /^[A-Za-z0-9_-]{24}$/;
const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({
  "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"
})[c]);

export function takeNotificationRef(win) {
  try {
    const url = new URL(win.location.href);
    const refs = url.searchParams.getAll("tg_ref");
    if (!refs.length) return null;
    url.searchParams.delete("tg_ref");
    try { win.history.replaceState(win.history.state, "", url.href); } catch (_) { /* optional */ }
    return refs.length === 1 && valid.test(refs[0]) ? refs[0] : null;
  } catch (_) { return null; }
}

const unavailable = '<section class="panel"><div class="section-title">Сделка из уведомления</div><p class="muted">Ссылка больше недоступна. Откройте нужный магазин в панели.</p></section>';

export function notificationTargetCard(payload) {
  if (!payload?.available || payload.kind !== "deal" || !Number.isSafeInteger(payload.connection_id) ||
      payload.connection_id <= 0 || typeof payload.item_name !== "string" ||
      typeof payload.deal_id !== "string") return unavailable;
  const statuses = {PAID:"Оплачена", SENT:"Товар передан", CONFIRMED:"Подтверждена", ROLLED_BACK:"Возврат", FAILED:"Неуспешная"};
  return `<section class="panel" aria-label="Сделка из уведомления"><div class="section-title">Сделка из уведомления</div>
    <p><strong>${esc(payload.item_name || "Без названия")}</strong></p>
    <p>Магазин: ${esc(payload.store_label || "—")} · Статус: ${esc(statuses[payload.status] || payload.status || "—")}</p>
    <p class="muted">Сделка: ${esc(payload.deal_id)}. Локальная история, только просмотр. Выбранный магазин не изменён.</p></section>`;
}

export async function loadNotificationTarget(ref, query, current, show) {
  if (!valid.test(ref || "")) return;
  let data;
  try { data = await query(`/api/notification-target?ref=${encodeURIComponent(ref)}`); }
  catch (_) { data = null; }
  if (current()) show(notificationTargetCard(data));
}
