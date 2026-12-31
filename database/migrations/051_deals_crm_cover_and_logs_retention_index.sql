-- Покрывающий индекс для агрегации Buyer CRM и индекс для глобальной ретенции журналов.
CREATE INDEX IF NOT EXISTS idx_deals_crm_cover
    ON deals(user_id, connection_id, buyer_id, category, price, paid_at, success_at, created_at);
CREATE INDEX IF NOT EXISTS idx_logs_created
    ON operation_logs(created_at);
