# STAGE118 — UI readability and wallet transaction history

## What changed

### Mini App navigation and clarity

- Added a separate **Кошелёк** view instead of keeping wallet history at the bottom of the crowded seller-tools page.
- Added wallet shortcuts to the desktop sidebar, mobile “Ещё” menu, and home quick-access panel.
- Server bootstrap now advertises wallet-view availability only after `SALES_STATS` authorization succeeds and only for the shop owner/operator. The transaction API still enforces authorization independently.
- Renamed the seller tools area to **Помощники продавца** and clarified section names, descriptions, labels and form hints.
- Corrected the dashboard sales period label to “Текущий месяц”, matching the monthly period calculated by the backend.
- Improved text sizes, line-height, contrast, control heights, focus indicators and mobile wallet layout.
- Bumped static asset query versions to `v=118` to prevent clients from keeping old UI assets.

### Wallet history

- Fixed SDK enum normalization: PlayerokAPI transaction enums expose numeric `.value` codes, so the adapter now prefers `.name` (`IN`, `OUT`, operation and status names) instead of turning them into numeric strings.
- Added Russian labels for common wallet operations and statuses.
- Added direction filters: all operations, incoming, outgoing.
- Corrected amount signs, commissions, dates and summaries across all loaded pages.
- The UI now deduplicates paginated rows by transaction ID, rejects a repeated cursor, and avoids issuing duplicate concurrent page requests.
- Failed refreshes no longer erase previously loaded rows; users can retry the failed page.
- Missing optional commission values are no longer counted as malformed amounts. Outgoing amounts and commissions are summed as absolute values.
- The backend only reports another page when a continuation cursor exists.
- The history remains read-only; payment details and transaction `props` are not exposed.

## Files changed

- `playerok/client.py`
- `bot/service.py`
- `bot/miniapp/static/index.html`
- `bot/miniapp/static/app.js`
- `bot/miniapp/static/styles.css`
- `tests/test_playerok_client.py`
- `tests/test_miniapp_write_service.py`
- `tests/test_miniapp_service.py`
- `tests/test_miniapp_server.py`

## Verification

- `node --check bot/miniapp/static/app.js` — passed.
- `python -m compileall -q bot core database modules playerok tests` — passed.
- Focused regression batch — 155 passed, 6 subtests passed.
- Access control, connection isolation, licensing, multi-account, OTP, Playerok toolkit, service and scheduler batch — 110 passed, 12 subtests passed.
- Total across these completed batches: **265 passed, 18 subtests passed**.
- The complete 972-test suite did not finish within 180 seconds and reached approximately 20%; it is not reported as a full-suite pass.

## Not verified live

No Playerok account credentials were provided, so requests against a real Playerok account were not performed. The enum regression is covered with numeric Python `IntEnum` fixtures matching the SDK contract, but the final live result should still be confirmed by opening the Wallet page with a connected account.
