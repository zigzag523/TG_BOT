# Stage 77 — Cyber Panel Control

Stage 77 extends the existing Telegram Mini App from read-only monitoring to controlled operations. The implementation is an adapter over the existing `BotService` and domain services; frontend code does not call Playerok directly.

## Added controls

- **Price changes:** enqueue through `PricingService`; the existing read-before-write check and duplicate queue protection remain in force.
- **Relist EXPIRED:** preview, one-use five-minute confirmation, a single selected card per run, and status verification. The selected item ID is bound to the preview; if it is no longer EXPIRED, another listing is not substituted.
- **Recreate:** preview and one-use confirmation over the existing safe recreate workflow. The original is removed only after the replacement is published and verified.
- **Automations:** list, pause/resume, delete, and create supported `relist_expired` / `recreate_auto` schedules. Existing scheduler validation and feature checks remain authoritative.
- **Jobs:** long actions are managed outside the browser request, job status is scoped to the signed Telegram user, and confirmation-token retries reuse the same job.

## Security

- Every API request requires Telegram `initData` HMAC verification and an acceptable `auth_date`.
- State-changing requests require same-origin `Origin` and JSON payloads.
- The Telegram ID is derived only from verified `initData`; caller-provided IDs are not accepted as identity.
- Feature access is decided server-side using `PermissionService.authorize()`; `UserContext` / `UserScope` remain the data boundary.
- Automation task IDs are loaded through the caller's `UserScope` and checked against the active Playerok connection.
- Playerok credentials and secret-store values are never sent to the browser.

## Important limits

- Mini App Relist/Recreate manual runs are limited to one item each.
- AutoDelivery settings, account linking, subscription management, and credential management remain in the Telegram bot.
- Mini App job status is in memory and is lost when the web process restarts. The operation records and recovery state in SQLite remain the source of truth. Check the item in Playerok and Seller Radar/Recovery before retrying an operation with an uncertain result.
- Production operation against Playerok requires a configured public HTTPS origin and an actual Telegram launch; it was not simulated with credentials in the test environment.

## Validation

- 647 tests collected and passed when executed in separate groups.
- After final control-flow changes, 53 targeted tests passed, including Mini App API/service, Relist selection, Recovery, Seller Radar, and Operations Health.
- `python -m compileall -q bot modules core database main.py` passed.
- `node --check bot/miniapp/static/app.js` passed.
