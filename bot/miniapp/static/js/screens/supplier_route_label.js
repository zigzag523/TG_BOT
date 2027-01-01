// Display metadata only. The original source_id and link_ref identify offers.
const isG2BulkTopup = row => row.provider === "G2Bulk" && row.catalog_family === "topups";

export function topupGameCode(row) {
  return isG2BulkTopup(row) && typeof row.catalog_id === "string"
    && /^[A-Za-z0-9._-]{1,100}$/.test(row.catalog_id) ? row.catalog_id : "";
}

export function topupRouteLabel(row) {
  if (!isG2BulkTopup(row)) return "";
  const code = topupGameCode(row);
  return code ? `Код игры: ${code}` : "Код игры не подтверждён";
}

export function supplierRouteLabel(row, skuPrefix = "") {
  return topupRouteLabel(row) || (row.source_id ? skuPrefix + row.source_id : "");
}

export const deliveryLabel = value => ({ direct_topup: "Прямое пополнение", login_topup: "Пополнение по логину",
    redeem_code: "Код активации", gift_card_code: "Подарочная карта", esim: "eSIM-код",
    banking_card: "Банковская карта", banking_card_topup: "Пополнение банковской карты" }[value] || value || "Не указан");
export const regionLabel = value => ({ GLOBAL: "Глобальный", EUROPE: "Европа", TURKEY: "Турция", USA: "США",
    RUSSIA: "Россия", CIS: "СНГ", ASIA: "Азия", SEA: "Юго-Восточная Азия", MENA: "Ближний Восток и Северная Африка",
    MIDDLE_EAST: "Ближний Восток", UAE: "ОАЭ", EU: "Евросоюз", LATAM: "Латинская Америка",
    NORTH_AMERICA: "Северная Америка", SOUTH_AMERICA: "Южная Америка" }[value] || value || "Не подтверждён");

export function offerDescription(offer) {
  const platform = offer.platform === "mobile" ? "Для телефона" : offer.platform;
  return [offer.region ? regionLabel(offer.region) : "Регион не подтверждён",
    deliveryLabel(offer.delivery), platform || "платформу проверить", offer.variant].filter(Boolean).join(" · ");
}
