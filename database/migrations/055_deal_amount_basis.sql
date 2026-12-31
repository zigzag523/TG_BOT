-- A 052 price + transaction_fee pair already proves gross. A bare old price
-- has no reliable basis. Do not infer one from its value or current settings.
ALTER TABLE deals ADD COLUMN amount_basis TEXT CHECK(amount_basis IN ('net', 'gross'));
