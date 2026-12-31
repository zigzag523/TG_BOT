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
