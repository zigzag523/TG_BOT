# Stage 78 — Cyber Panel Fulfillment & Finance

## Added

- Mini App **Fulfillment** section for customer digital-goods delivery templates.
- Template operations: create/update, enable/disable, set stock limit, remove.
- Template payloads are handed directly to `CustomerDelivery` and stored through `SecretStore`; neither API responses nor UI reads the payload back.
- Exact item IDs are verified through the active user's Playerok client. `*` creates a global fallback template; `name:<part>` creates a normalized item-name rule.
- A scoped attention list shows `failed`, `unknown`, and `abandoned` customer deliveries. `unknown` explicitly instructs the seller to inspect the buyer chat before any manual resend; the Mini App never retries it automatically.
- Account page can switch the user's active Playerok connection. The API checks ownership via `UserScope.get_connection`; credential creation, replacement, and revocation remain in the Telegram bot.
- Finance API supports rolling 7/30/90-day windows, localized using the user's statistics timezone and scoped to the active Playerok connection.
- Finance data contains confirmed sales/revenue, current waiting deals, refunds, cancellations, gross profit, recorded cost, missing cost, and commission-adjusted net profit where both cost and commission are configured.

## Security and architecture

- Telegram identity comes only from validated `initData`; request-body `telegram_id` is rejected by strict body schemas.
- Every write route requires same-origin `Origin` and is subject to the Mini App rate limiter.
- Feature decisions remain in `PermissionService.authorize()`; account selection uses `authorize_basic()` and validates connection ownership.
- All Playerok calls use the active connection obtained server-side through `BotService._api()` and the existing connection manager/ports.
- Customer delivery operations go through `modules.customer_delivery.CustomerDelivery`; the distinct `modules.auto_delivery.AutoDelivery` service-license workflow is not exposed as a seller template editor.
- Secret template text is never stored in SQLite or operation logs. The Mini App only receives template metadata and attention statuses.
- Refunds and cancellations are displayed separately. As in the existing profit report, refunds are not silently subtracted from gross profit. Net profit is calculated only for deals with both cost and commission configured.

## API additions

- `GET /api/delivery`
- `POST /api/delivery/templates`
- `PATCH /api/delivery/templates/toggle`
- `PATCH /api/delivery/templates/stock`
- `POST /api/delivery/templates/remove`
- `POST /api/accounts/active`
- `GET /api/finance?days=7|30|90`

No database migration is required. Existing `customer_delivery_items`, `customer_deliveries`, `SecretStore`, multi-account scoping, and profit tables are reused.

## Deployment

1. Update the application from this archive and install the existing `requirements.txt`.
2. Keep `MINI_APP_URL` configured as a public HTTPS origin and keep the Telegram bot token private.
3. Restart the bot/service so the Mini App server serves the updated static assets and API routes.
4. Re-open Cyber Panel from the bot menu (not from an old browser tab) to load the new interface.
5. Check one test template with non-sensitive text first. For real delivery, verify the Playerok account, item rule, and recipient chat before enabling the template.

Live Playerok delivery and financial data have not been exercised against a production seller account by the automated test suite.

## Validation

- 269 distinct automated tests passed in grouped runs (304 successful test executions; the 35-test BotService module was deliberately rerun after the final async-I/O adjustment). Coverage includes Mini App authentication/API/service, customer delivery, Recovery, multi-account isolation, profit calculations, and database migrations.
- Python `compileall` and Node.js `--check` for `static/app.js` passed.
- Tests use mocks/local SQLite; no real seller account or production Playerok transaction was exercised.
- A separate oversized mixed test command exceeded the execution limit and is not counted in the passing total.
