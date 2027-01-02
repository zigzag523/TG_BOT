# Catalog saved view preference contract (#74 partial)

The local backend introduced in #88 and the read-only consumer are a partial
catalog view feature. The legacy catalog API still resolves the active store
implicitly; applying a saved filter via that route would violate #29 when another
device changes the active store. The consumer uses the dedicated #92 first-page
read-only endpoint instead. Full catalog apply, folder filters, custom labels,
staff access and saved search modes remain outside this contract (#29, #44, #76).
No upstream API is invoked by the preference routes.

Authenticated `GET /api/items/saved-views?connection_id=<id>` returns version 1,
the exact requested connection_id, and five slots. Each slot contains its slot
number (1–5; UI generates a display label), revision, status and
favorites_only. Empty slot values are null; never-used slots have revision 0.

Authenticated same-origin `POST` on the same path accepts exactly:
`{"version":1,"slot":1,"revision":0,"status":"APPROVED","favorites_only":true}`.
Both filter values null clear a slot. The revision is the last observed revision;
a stale edit fails and requires the caller to re-read rather than retry blind.
Writing unchanged content with the current revision is a no-op. Empty slots retain
only the revision, so delayed requests cannot resurrect deleted views. Duplicate
filter pairs are rejected. Both operations check ITEMS_LIST permission and
verified active ownership of the explicit store; team roles are denied until
store-specific grants exist. The result is a preference, not a search result.

No query text, item IDs, folder text, labels, selections, tokens, prices, private
results or credentials are stored. This is server-only data with the existing
no-store response policy, not browser persistence. The UI must keep
page-only coverage explicit, discard selections/previews before applying, and
use an explicitly authorized store-bound catalog read (never switch global state).

## Read-only Mini App consumer

The owner's Catalog now shows an explicit "Личные виды · только просмотр"
entry when the server advertises a verified active personal connection and
ITEMS_LIST availability. Opening it replaces the legacy action surface, clears
selections and local previews, and lists the five generated slots. Save,
delete, and apply use the signed explicit connection routes and current slot
revision; an uncertain/stale save requires an explicit reload, never blind retry.
The applied view reads `/api/items/bound-page` only; there is no implicit
catalog request, store switch, pagination extension, or action button in this
mode. It shows first-page coverage, page count before local filtering, and
has_next without claiming complete catalog coverage. Leaving this mode restores
the ordinary Catalog with fresh selection/preview state. Account switch and
detached-view guards discard stale responses. No private search strings,
folder text, product IDs, tokens or result cache are stored by this interface.

Team grants, folder/name preferences, continuation, broader #29 isolation,
actual Android/WebView and 320px/200% accessibility and time/tap measurements
remain separate. Warm-only read may fail closed when no verified cached client
is available; the UI does not recover or reconnect automatically.
