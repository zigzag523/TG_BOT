-- Индивидуальный список разрешённых функций на подписке.
ALTER TABLE subscriptions ADD COLUMN enabled_features TEXT NOT NULL DEFAULT '[]'
    CHECK (json_valid(enabled_features));

UPDATE subscriptions SET enabled_features = CASE plan
    WHEN 'START' THEN '["items_list","relist_expired","sales_stats","new_sales","new_messages"]'
    WHEN 'PRO' THEN '["items_list","relist_expired","sales_stats","new_sales","new_messages","autoreply","excel_export","excel_import_listing","edit_items","reconcile","profit","auto_confirm"]'
    WHEN 'ULTRA' THEN '["items_list","relist_expired","sales_stats","new_sales","new_messages","autoreply","excel_export","excel_import_listing","edit_items","reconcile","profit","auto_confirm","bulk_manage","automation_repeat","auto_delivery","recreate_items"]'
    ELSE '[]' END;
