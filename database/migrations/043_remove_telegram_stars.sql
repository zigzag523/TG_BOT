-- Telegram Stars subscription billing is not part of the product.
-- Keep migrations 032/033/035 immutable for existing installations, then remove the retired ledger.
DROP TABLE IF EXISTS telegram_star_payments;
