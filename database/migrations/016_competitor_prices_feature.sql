-- Добавляем мониторинг цен пользователям ULTRA со стандартным полным набором функций.
-- Пользовательские списки enabled_features, которые владелец вручную сокращал, не меняем.
UPDATE subscriptions
SET enabled_features = json_insert(enabled_features, '$[#]', 'competitor_prices')
WHERE plan = 'ULTRA'
  AND json_valid(enabled_features)
  AND NOT EXISTS (
      SELECT 1 FROM json_each(subscriptions.enabled_features)
      WHERE value = 'competitor_prices'
  )
  AND 16 = (
      SELECT COUNT(DISTINCT value)
      FROM json_each(subscriptions.enabled_features)
      WHERE value IN (
          'items_list','relist_expired','sales_stats','new_sales','new_messages','autoreply',
          'excel_export','excel_import_listing','edit_items','reconcile','profit','auto_confirm',
          'bulk_manage','automation_repeat','auto_delivery','recreate_items'
      )
  );
