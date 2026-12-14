# Stage 84 — Seller Operations Suite

Stage 84 builds on Stage 83 and brings several seller workflows into the existing Cyber Panel. It reuses `BotService`, the existing Playerok ports/client, permission checks, `UserContext`, `UserScope`, the pricing queue, the Excel import/recreate flow, `SecretStore`, and the existing idempotent job manager.

## Included

### Card quality assistant
- A local, deterministic card review checks title/description structure, price availability, and status warnings.
- A description draft can be built from the current description plus facts explicitly entered by the seller.
- The panel clearly identifies the engine as `local_rules_v1`; no external LLM or generated product facts are used.
- Updating a description requires a fresh preview and explicit confirmation.
- Confirmation is bound to the user, active connection, item ID, original description, and a short expiry. Repeated confirmations are blocked; changes made after preview invalidate the token. An unknown Playerok result is not automatically retried.

### Auto-replies
- Rules support `contains`, `equals`, and `starts_with` match modes.
- Individual rules can be enabled/disabled.
- Reply templates support `{buyer_id}` and `{chat_id}` substitutions.
- Existing message-event deduplication and unknown-send protection remain in place.

### Multi-account analytics
- A single view aggregates locally stored sales/refunds for 7, 30, or 90 days.
- The response is explicitly marked as local history; unsynchronized remote sales are not guessed.
- Accounts with hidden statistics are omitted from totals and shown as hidden.
- Profit is returned only when the user has the relevant feature and sufficient local data.

### Competitor price recommendations
- Up to 10 selected competitor recommendations can be applied as one background job.
- Each recommendation is re-read and validated by the existing Competitor Intelligence flow.
- Price changes only enter the verified Pricing queue; the batch endpoint does not directly edit Playerok prices.

### Excel listing create/recreate
- The panel downloads existing create/recreate workbooks and accepts `.xlsx` uploads up to 5 MiB.
- Uploads are parsed with the existing workbook parsers and passed through the existing encrypted pending-confirmation flow.
- New listings are created as drafts; recreate continues to use the existing check that the replacement listing is approved before the original is removed.
- Preview/confirmation/cancel are separate operations. Confirm runs through the idempotent background job manager.

### Demo mode
- Migration `030_mock_listing_description.sql` adds a description column only to isolated mock listings.
- The mock client now supports user-scoped `edit_item`, so the card-description preview/confirm flow works in demo mode too.

## Security and operation notes

- Telegram `initData` HMAC verification remains the identity source for Mini App requests.
- Mutations require same-origin validation.
- Request bodies cannot supply a trusted `telegram_id` or internal `user_id`.
- Every service write re-authorizes the relevant feature and binds data to the caller's `UserContext`/active connection.
- Secret-bearing templates are not returned by these new endpoints.
- A card-description preview is in-memory and intentionally expires on server restart (fail closed).
- Database migration 030 is additive and does not rewrite user data.

## Validation

Targeted tests cover Mini App routes, Telegram identity/origin checks, card review and confirmed editing, stale/duplicate previews, auto-reply match modes and substitutions, multi-user mock isolation, and idempotent migrations. Real Playerok write operations are not exercised in automated tests; they must be smoke-tested on a controlled seller account before production rollout.
