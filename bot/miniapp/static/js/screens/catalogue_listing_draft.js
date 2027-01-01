/** Temporary local preparation for manual Playerok publication. No listing writes or persistent storage. */
import { beginRead, esc } from "../core.js?v=266";
import { mountCatalogueEstimate } from "./catalogue_estimate.js?v=278";

export function listingDraftText(title, description, price) {
  title = String(title || "").trim();
  description = String(description || "").trim();
  price = String(price || "").trim().replace(",", ".");
  if (!title || title.length > 160 || !description || description.length > 3000 ||
      !/^[0-9]{1,8}(?:\.[0-9]{1,2})?$/.test(price) || !/[1-9]/.test(price)) return null;
  return `Название: ${title}\nЦена продажи: ${price} ₽\n\nОписание:\n${description}`;
}

export function mountCatalogueListingDraft(host, row, lookup) {
  if (!host || !row || row.status !== "available") return;
  const current = beginRead(host);
  host.hidden = false;
  const fulfillment = row.section === "topups" ? "Прямое пополнение" : "Подарочная карта / код";
  // The exact supplier reference is private context, never part of the buyer-facing copied text.
  host.innerHTML = `<section class="panel section-spaced"><div class="section-title">Черновик карточки Playerok</div>
    <p class="muted">Локальный черновик. Ничего не публикуется, не закупается и не привязывается автоматически. После подготовки создайте карточку вручную на Playerok, выберите правильную категорию, параметры и собственное фото.</p>
    <details open><summary>Выбранный товар · YuPay</summary><p><strong>${esc(row.brand)} · ${esc(row.name)}</strong></p><p class="muted">SKU: ${esc(row.id)} · регион: ${esc(row.region ?? "не указан")} · ${esc(fulfillment)} · цена поставщика: ${esc(row.price)} USD. Цена продажи задаётся вами; прибыль не рассчитана.</p></details>
    <label class="field-label">Название<input class="field" maxlength="160" data-draft-title value="${esc(row.name)}"></label>
    <label class="field-label">Цена продажи, ₽<input class="field" inputmode="decimal" maxlength="12" placeholder="Введите цену" data-draft-price></label>
    <div data-draft-estimate></div>
    <label class="field-label">Описание<textarea class="field" rows="4" maxlength="3000" placeholder="Введите своими словами проверенные условия, комплектацию, регион и способ получения. Не добавляйте непроверенные обещания." data-draft-description></textarea></label>
    <div class="action-row"><button class="btn" data-draft-prepare>Подготовить текст</button><button class="btn btn-quiet" data-draft-close>Закрыть</button></div>
    <p class="muted" data-draft-note aria-live="polite"></p>
    <div data-draft-output hidden><label class="field-label">Текст для ручного переноса<textarea class="field" rows="6" readonly data-draft-copy-text></textarea></label><button class="btn btn-quiet" data-draft-copy>Скопировать текст</button></div>
    </section>`;
  const get = key => host.querySelector("[data-draft-" + key + "]");
  const title = get("title"), price = get("price"), description = get("description");
  const note = get("note"), output = get("output"), copyText = get("copy-text");
  mountCatalogueEstimate(get("estimate"), row, lookup, price);
  const validate = () => {
    if (!current()) return null;
    const latest = lookup(row.id);
    if (!latest || latest.status !== "available" || latest.brand !== row.brand || latest.name !== row.name ||
        latest.region !== row.region || latest.section !== row.section || latest.price !== row.price) {
      note.textContent = "Данные поставщика изменились или устарели. Сохраните свой текст отдельно и заново выберите проверенный товар.";
      return null;
    }
    const text = listingDraftText(title.value, description.value, price.value);
    if (!text) note.textContent = "Заполните название, описание и положительную цену в рублях (до двух знаков после запятой).";
    return text;
  };
  const prepare = () => {
    const text = validate();
    output.hidden = !text;
    copyText.value = text || "";
    if (text) note.textContent = "Текст готов. Проверьте условия, цену и правила Playerok перед ручной публикацией.";
    return text;
  };
  for (const field of [title, price, description]) field.addEventListener("input", () => {
    output.hidden = true; copyText.value = ""; note.textContent = "";
  });
  get("prepare").addEventListener("click", prepare);
  get("copy").addEventListener("click", async () => {
    const text = prepare();
    if (!text) return;
    try {
      if (!globalThis.navigator?.clipboard?.writeText) throw new Error("clipboard_unavailable");
      await globalThis.navigator.clipboard.writeText(text);
      if (current()) note.textContent = "Текст скопирован. Создайте карточку вручную.";
    } catch {
      if (!current()) return;
      copyText.focus(); copyText.select();
      note.textContent = "Автокопирование недоступно. Выделите и скопируйте текст в поле вручную.";
    }
  });
  get("close").addEventListener("click", () => {
    if (!current()) return;
    host.hidden = true; host.innerHTML = ""; beginRead(host);
  });
}
