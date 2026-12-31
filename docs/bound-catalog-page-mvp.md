# Explicit own catalog page (#29 partial, prerequisite for #74)

`GET /api/items/bound-page?connection_id=<id>&status=ALL&favorites_only=false`
is an authenticated, display-only first-page read. It is **not a replacement**
for `/api/items` and is not a general store-scoped operation contract.

- The actor is derived from Telegram authentication. Fresh ITEMS_LIST permission
  and exact active owned connection are checked before reading Playerok, again
  before reading local favorites, and again before returning. Team members are
  denied until #44 verifies store-specific grants.
- Only an already installed, verified warm client is eligible. The manager
  records owner, connection, credential reference, verified account identity,
  and client object at its existing verified install paths. A pure cache lookup
  must match all of those with the current connection and the adapter's
  cache-only identity accessor. Drop and replacement invalidate old provenance.
  Unknown or cold clients fail closed: the route never connects, recovers,
  claims trials, rotates keys, or switches global account preference.
- One call to the existing read port `list_my_items(status, None, 24)`; no new
  upstream operations, retries, cache upserts, unbounded crawl, or client-side
  source switching. The adapter's own established filtering and fallback
  semantics remain in force; the new route does not claim live platform access.
- Only display name, known status (otherwise UNKNOWN), and current exact-store
  local favorite boolean are returned. No item IDs, credentials, account ID,
  costs, private descriptions, notes, tags, tokens or raw cursors are returned.
  Local favorites use a bounded exact-store projection, not legacy unbound rows.
- Response includes version, exact connection_id, requested status and favorite
  filter, page=1, page_size=24, loaded_count, has_next, coverage=first_page_only,
  read_only=true. `loaded_count` is before local favorite filtering; a blank
  filtered first page is not proof of an empty catalog. No page/continuation
  cursor is accepted. The route cannot authorize any action from its output.

UI application of saved filters (#74) remains separate. Later continuation
needs a store-bound cursor contract and fresh access, and all mutations and
other reads remain gated by #29. No Android/live seller smoke was performed.
