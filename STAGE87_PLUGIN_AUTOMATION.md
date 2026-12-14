# Stage 87 — Plugin Automation Hub

## Included integrations

### KOSell Rentals

KOSell is integrated through the official developer API (`https://ru.kosell.store/api/v1`; documentation: `https://www.kosell.store/developers`). API keys are validated against `/account/balance` and stored only as an encrypted SecretStore entry. SQLite keeps the plugin key, encrypted-secret reference, safe config, operation idempotency keys and sanitized status metadata.

Mini App endpoints:

- `GET /api/plugins` — installed plugin metadata and per-user connection status
- `POST /api/plugins/kosell/connect` — verify and store API key (same-origin required)
- `POST /api/plugins/kosell/disconnect` — disconnect provider (same-origin required)
- `GET /api/plugins/kosell/balance`
- `GET /api/plugins/kosell/catalog?search=&currency=RUB|USD`
- `GET /api/plugins/kosell/quote?product_id=&hours=`
- `POST /api/plugins/kosell/rent` — provider idempotency key, job manager, explicit confirmation in UI
- `GET /api/plugins/kosell/active`
- `GET /api/plugins/kosell/{rental_uid}/delivery`
- `GET /api/plugins/kosell/{rental_uid}/credentials` — sensitive, no-store, returned only to the signed Telegram identity; never logged or persisted
- `GET /api/plugins/kosell/{rental_uid}/extend-quote?hours=`
- `POST /api/plugins/kosell/{rental_uid}/extend`
- `POST /api/plugins/kosell/{rental_uid}/terminate` — explicit confirmation; provider states termination does not refund the rental
- `POST /api/plugins/kosell/{rental_uid}/rotate-password` + `GET .../rotate-password/status` — one-shot password rotation and polling
- `POST /api/plugins/kosell/{rental_uid}/full-logout` + `GET .../full-logout/status` — one-shot session reset and polling
- `POST /api/plugins/kosell/{rental_uid}/guard` — local cooldown/idempotency lock; code remains transient
- `POST /api/plugins/kosell/{rental_uid}/rockstar-code` — code retrieval with provider cooldown and no-store response
- `GET /api/plugins/operations` — safe operation status history (includes idempotency UUID, never provider credentials)
- `POST /api/plugins/operations/{operation_key}/retry` — reconcile a `started`/`unknown` rent using the exact saved product, duration, currency and original provider idempotency key
- `GET /api/plugins/kosell/mappings` — listing-to-rental mappings and last 30 automatic fulfillments
- `POST /api/plugins/kosell/mappings` — bind a Playerok listing to KOSell product + rental hours/currency; backend verifies the listing via the active Playerok adapter
- `DELETE /api/plugins/kosell/mappings/{playerok_item_id}` — remove mapping
- `POST /api/plugins/kosell/fulfillments/{deal_id}/retry` — explicitly resume a `waiting` preparation; it does not initiate a second rent

KOSell API requests use `X-API-Key`. For paid rental, the UUID is persisted before the request and passed as `Idempotency-Key`. On network ambiguity the same provider key may be replayed to recover the provider's original result; no new key is generated automatically. 429 `Retry-After` is exposed to the caller; there is no blind retry loop for payment/issue actions.

## KOSell Auto Fulfillment for Playerok

Seller can map their own Playerok listing ID to a KOSell product, rental duration and billing currency. On a new verified outgoing `PAID` deal, the listener:

1. Re-authorizes both `PLUGINS` and `AUTO_DELIVERY`.
2. Requires a mapping on the exact Playerok connection and a verified paid timestamp newer than the mapping; old sales cannot trigger a new rental retroactively.
3. Persists a unique fulfillment attempt and deterministic UUID before KOSell rent.
4. Reuses the same KOSell idempotency key after crash/ambiguous rent outcome.
5. Polls provider delivery state until ready, then retrieves credentials.
6. Sends only allowlisted login/password fields to the deal chat.
7. Marks `sending` before Playerok message send. An uncertain message outcome becomes `unknown` and credentials are never automatically sent twice.
8. Stores rental UID, status and sanitized error code only; account credentials are not stored.

A `waiting` fulfillment can be resumed from Mini App after explicit confirmation. `unknown` send outcomes must be manually checked in Playerok chat before any manual resend. Existing `CustomerDelivery` is skipped for a deal with an enabled KOSell mapping to prevent double issuance.

## Billing scope

Telegram Stars subscription billing is not part of the product and has been removed. Historical database migrations remain in the repository solely to support upgrades from older installations; migration `043_remove_telegram_stars.sql` removes the obsolete payment ledger.

## Security and isolation

- `PermissionService.authorize(telegram_id, Feature.PLUGINS)` gates KOSell actions; Plugin Manager is ULTRA by default and owner bypass follows the existing permission model.
- KOSell API key is encrypted using `SecretStore` ownership envelope and never returned after connect.
- Plugin DB reads/writes are keyed by authenticated `UserContext.user_id`; provider credentials are user-scoped.
- Mini App write routes require verified Telegram initData and same-origin.
- Rental write actions require explicit confirmation and idempotency UUID.
- Credentials and Guard codes are transient API responses with `Cache-Control: no-store`; they are excluded from operation records.
- Migration `032_plugin_manager_and_stars.sql` historically introduced plugin connections, safe operation attempts, the now-retired Stars ledger, and enabled Plugin Manager for existing ULTRA subscriptions.
- Migration `034_kosell_playerok_auto_fulfillment.sql` adds user/account-scoped mappings and persistent fulfillment attempts.

## Testing limits

Unit tests use mocked KOSell API responses. No real KOSell API key or paid rental was executed during build validation. Test the integration first with a dedicated provider account.

## First launch checklist

1. Apply database migrations using the normal startup migration runner.
2. Start the bot with its normal Telegram token and existing SecretStore encryption configuration.
3. Open Mini App → Plugins → KOSell Rentals and connect a KOSell API key. The key is encrypted by SecretStore and is never displayed again.
4. Verify balance and catalog before enabling any paid rental flow. Map only listings owned by the connected Playerok account.
5. First test with a low-value listing and a dedicated KOSell account; inspect the fulfillment status and Playerok chat before scaling.

## Release scope and limitations

This release provides a static plugin registry and the first provider adapter (KOSell Rentals); it does not execute arbitrary third-party code or load plugins dynamically. The KOSell Offline provider is deliberately not included in this release because its method schema has not been validated in this build.
