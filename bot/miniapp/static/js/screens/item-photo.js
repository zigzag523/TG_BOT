import { esc } from "../core.js?v=265";
import { isLowData } from "../display-prefs.js?v=265";

export function productPhotoUrl(item) {
  const url = item.photo_url;
  const safe = typeof url === "string" && url.length <= 2048 &&
    /^https:\/\/(?:[a-z0-9-]+\.)*playerok\.com\/[^\s\\<>"'\x00-\x1f\x7f]+$/i.test(url);
  return safe ? url : null;
}
export function productPhoto(url) {
  return `<img data-item-photo loading="lazy" decoding="async" alt="" referrerpolicy="no-referrer" style="position:absolute;inset:0;width:100%;height:100%;object-fit:cover;background:var(--surface)" src="${esc(url)}">`;
}
export function watchPhoto(image) {
  image.addEventListener("error", () => image.remove(), { once: true });
  if (image.complete && !image.naturalWidth) image.remove();
}
export function productMark(item) {
  const initials = esc(String(item.name || "Т").trim().slice(0, 2).toLocaleUpperCase("ru-RU"));
  const url = productPhotoUrl(item);
  return `<span class="studio-product-mark" aria-hidden="true" style="position:relative;overflow:hidden">${initials}${url && !isLowData() ? productPhoto(url) : ""}</span>`;
}

