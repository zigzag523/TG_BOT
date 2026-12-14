-- Необязательный лимит выдач по шаблону автовыдачи: NULL — без лимита; 0 — выдача по товару остановлена.
ALTER TABLE customer_delivery_items ADD COLUMN stock_left INTEGER CHECK (stock_left IS NULL OR stock_left >= 0);
