"""SQL predicates shared by the queue CAS, retry scan and crash recovery.

The outer customer_deliveries row is always aliased d. Only fixed SQL is
composed here. Scope and attempt parameters are bound by the caller.
"""

# A reconnect may move queue rows to another connection. Never move this proof.
BINDING_PROVEN = """
EXISTS (
    SELECT 1 FROM customer_delivery_bindings b
    JOIN playerok_connections p ON p.user_id=b.user_id AND p.id=b.connection_id
    WHERE b.delivery_id=d.id AND b.user_id=d.user_id AND b.connection_id=d.connection_id
      AND b.playerok_deal_id=d.playerok_deal_id AND p.connection_status='active'
      AND b.playerok_account_id=p.playerok_account_id
      AND b.credentials_ref=p.encrypted_credentials_reference
      AND p.playerok_account_id<>'' AND trim(p.playerok_account_id)=p.playerok_account_id
      AND b.credentials_ref<>'' AND trim(b.credentials_ref)=b.credentials_ref
)
"""

# Absence of a reservation is not evidence of a static delivery. Require the
# actual scoped template ref as well, and exclude orphaned or moved stock refs.
SOURCE_PROVEN = BINDING_PROVEN + """AND
d.sent_at IS NULL AND d.secret_ref<>'' AND d.playerok_deal_id<>''
AND d.item_id<>'' AND d.chat_id<>''
AND (
    (
        EXISTS (
            SELECT 1 FROM customer_delivery_stock_items s
            JOIN customer_stock_eligibility v ON v.id=s.id AND v.eligible
              AND (v.variant_version IS NULL OR (v.variant_version=1 AND s.variant_writer=1
                AND (d.status<>'sending' OR d.variant_attempt=d.attempts)))
              AND ((v.policy_version IS NULL AND NOT EXISTS (
                SELECT 1 FROM customer_stock_expiry_policy p JOIN playerok_connections a
                ON a.user_id=p.user_id AND a.playerok_account_id=p.account_id
                WHERE a.id=d.connection_id AND p.user_id=d.user_id AND p.template_item_id=d.item_id
              )) OR (v.policy_version=1 AND s.expiry_writer=1 AND s.template_item_id=d.item_id
                AND (d.status<>'sending' OR d.expiry_attempt=d.attempts)))
            WHERE s.user_id=d.user_id AND s.connection_id=d.connection_id
              AND s.deal_id=d.playerok_deal_id AND s.secret_ref=d.secret_ref AND s.status='reserved'
        )
        AND 1 = (
            SELECT count(*) FROM customer_delivery_stock_items s
            WHERE s.user_id=d.user_id AND s.connection_id=d.connection_id AND s.deal_id=d.playerok_deal_id
        )
    ) OR (
        NOT EXISTS (
            SELECT 1 FROM customer_stock_expiry_policy p JOIN playerok_connections a
            ON a.user_id=p.user_id AND a.playerok_account_id=p.account_id
            WHERE a.id=d.connection_id AND p.user_id=d.user_id AND p.template_item_id=d.item_id
        )
        AND EXISTS (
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


def recover_verified_pending(c, user_id, connection_id, now, cutoff, actor_telegram_id=None):
    return c.execute(
        "UPDATE customer_deliveries AS d SET status='failed',error='interrupted_before_send',"
        "updated_at=?,next_attempt_at=NULL WHERE d.user_id=? AND d.connection_id=? "
        "AND d.status='pending' AND d.updated_at<? "
        "AND (? IS NULL OR EXISTS (SELECT 1 FROM customer_delivery_bindings b "
        "WHERE b.delivery_id=d.id AND b.actor_telegram_id=?)) AND " + CLAIMABLE,
        (now, user_id, connection_id, cutoff, actor_telegram_id, actor_telegram_id),
    ).rowcount


def select_auto_confirm_candidates(c, user_id: int, connection_id: int, limit: int):
    """Fixed proof query scoped by both bound user and connection parameters."""
    return c.execute(
        "SELECT * FROM deals WHERE user_id=? AND connection_id=? "
        "AND category='active' AND (status='SENT' OR (status='PAID' AND "
        "EXISTS (SELECT 1 FROM customer_deliveries d WHERE d.user_id=deals.user_id "
        "AND d.connection_id=deals.connection_id AND d.playerok_deal_id=deals.playerok_deal_id "
        "AND d.item_id=deals.item_id AND d.chat_id<>'' AND d.status='sent' "
        "AND d.sent_at IS NOT NULL AND " + BINDING_PROVEN + "))) "
        "AND NOT EXISTS (SELECT 1 FROM processed_events pe WHERE pe.user_id=deals.user_id "
        "AND pe.event_type='auto_confirm_unknown' AND pe.event_id="
        "CAST(deals.connection_id AS TEXT)||':'||deals.playerok_deal_id) "
        "ORDER BY updated_at DESC,id DESC LIMIT ?",
        (user_id, connection_id, limit),
    ).fetchall()
