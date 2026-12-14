# STAGE120 — Playerok metrics, refunds and catalog 403 handling

## Changes

1. **Card metrics:** `list_my_items()` now uses the `MyItem` GraphQL fragment to request `viewsCounter` and `dealsCounter` along with the seller's products. The regular SDK `items.search()` query omits these fields from `ITEM_PROFILE`, so mapping that result could only produce `None` counters. Pagination, ownership checks and the service DTO remain unchanged.
2. **Historical refunds:** deal history now selects `updatedAt`, which the SDK `Deal` model understands but its default history projection omits. If a historical deal is `ROLLED_BACK` and no rollback log was supplied, the adapter uses the normalized `updatedAt` as the available timestamp. This is the deal's last update time, not independently verified event-log time; it is preferable to inventing the bot's import time.
3. **Obtaining types 403:** when the SDK's `games.obtaining_types()` call gets a 403, the adapter retries the same read-only resolver with a minimal field projection. This only helps if the denial is caused by the richer field set; it does not bypass a server-side permission denial.
4. **Mini App error mapping:** Playerok `ClientForbidden` now returns HTTP 403 with `playerok_operation_forbidden`, rather than a generic 502. The log records the endpoint path without credentials or request payloads.

## Files changed

- `playerok/client.py`
- `bot/miniapp/server.py`
- `docs/PLAYEROK_API_030_INTEGRATION.md`
- `tests/test_playerok_client.py`
- `tests/test_deals_fallback.py`
- `tests/test_miniapp_server.py`

## Verification

- `python -m py_compile playerok/client.py bot/miniapp/server.py tests/test_playerok_client.py tests/test_deals_fallback.py tests/test_miniapp_server.py` — passed.
- Focused test groups `tests.test_playerok_client`, `tests.test_deals_fallback`, `tests.test_listener`, `tests.test_statistics`, `tests.test_miniapp_server` — **150 tests passed**.
- No live Playerok account/session was available in this environment. Therefore, the real account's 403 and the precision of Playerok `updatedAt` as the refund event timestamp remain unverified live.
