-- Операционный центр доступен всем тарифам; он читает только собственные агрегаты.
UPDATE subscriptions
SET enabled_features = json_insert(enabled_features, '$[#]', 'operations_health')
WHERE json_valid(enabled_features)
  AND NOT EXISTS (
      SELECT 1 FROM json_each(subscriptions.enabled_features)
      WHERE value = 'operations_health'
  );
