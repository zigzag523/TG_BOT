# Stage 88 — KOSell Offline API groundwork

Adds typed, validated methods to the existing KOSell async client for the official Offline API:
- scoped catalog (`buyer_ref`) and subscription status/quote
- subscription purchase using persisted UUID idempotency key
- issue account with stable customer scope and idempotency
- reconcile issue attempt after network ambiguity
- Steam Guard retrieval with issue/customer scope and idempotency

The API key continues to use the Stage 87 encrypted SecretStore flow. `buyer_ref` is validated against the provider's allowed alphabet and length; no customer credentials are persisted here. Paid writes are never blindly retried with a new UUID.

This stage is API-client groundwork only. It does not expose Offline operations in Mini App or automatically sell offline accounts through Playerok yet. Those workflows need explicit product mapping, buyer identity rules, fulfillment message format and issue/Guard recovery UX before being enabled.

Verified against the official KOSell API documentation: https://www.kosell.store/developers
