"""SQL predicates shared by the queue CAS, retry scan and crash recovery.

The outer customer_deliveries row is always aliased d. Only fixed SQL is
composed here. Scope and attempt parameters are bound by the caller.
"""

# Absence of a reservation is not evidence of a static delivery. Require the
# actual scoped template ref as well, and exclude orphaned or moved stock refs.
SOURCE_PROVEN = """
d.sent_at IS NULL AND d.secret_ref<>'' AND d.playerok_deal_id<>''
AND d.item_id<>'' AND d.chat_id<>''
AND EXISTS (
    SELECT 1 FROM playerok_connections p
    WHERE p.user_id=d.user_id AND p.id=d.connection_id AND p.connection_status='active'
      AND p.playerok_account_id<>'' AND trim(p.playerok_account_id)=p.playerok_account_id
)
AND (
    (
        EXISTS (
            SELECT 1 FROM customer_delivery_stock_items s
            JOIN customer_stock_coverage v ON v.id=s.id AND v.verified
            WHERE s.user_id=d.user_id AND s.connection_id=d.connection_id
              AND s.deal_id=d.playerok_deal_id AND s.secret_ref=d.secret_ref AND s.status='reserved'
        )
        AND 1 = (
            SELECT count(*) FROM customer_delivery_stock_items s
            WHERE s.user_id=d.user_id AND s.connection_id=d.connection_id AND s.deal_id=d.playerok_deal_id
        )
    ) OR (
        EXISTS (
            SELECT 1 FROM customer_delivery_items t
            WHERE t.user_id=d.user_id AND t.connection_id=d.connection_id
              AND t.stock_mode='static' AND t.secret_ref=d.secret_ref AND t.enabled=1
              AND (t.item_id=d.item_id OR t.item_id='*' OR substr(t.item_id,1,5)='name:')
        )
        AND NOT EXISTS (
            SELECT 1 FROM customer_delivery_stock_items s WHERE s.user_id=d.user_id
              AND (s.secret_ref=d.secret_ref OR (s.connection_id=d.connection_id AND s.deal_id=d.playerok_deal_id))
        )
        AND NOT EXISTS (
            SELECT 1 FROM customer_stock_history h WHERE h.user_id=d.user_id AND h.secret_ref=d.secret_ref
        )
    )
)
"""

CLAIMABLE = """
(
    (d.status='pending' AND d.attempts=0 AND d.error='')
    OR (d.status='failed' AND (
        (d.error='interrupted_before_send' AND d.attempts=0)
        OR (d.error='get_deal_failed' AND d.attempts>0)
    ))
) AND """ + SOURCE_PROVEN


def recover_verified_pending(c, user_id, connection_id, now, cutoff):
    return c.execute(
        "UPDATE customer_deliveries AS d SET status='failed',error='interrupted_before_send',"
        "updated_at=?,next_attempt_at=NULL WHERE d.user_id=? AND d.connection_id=? "
        "AND d.status='pending' AND d.updated_at<? AND " + CLAIMABLE,
        (now, user_id, connection_id, cutoff),
    ).rowcount
