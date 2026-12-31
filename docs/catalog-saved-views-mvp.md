# Catalog saved view preference contract (#74 partial)

This draft adds the local backend only. It is not a finished catalog view feature.
The existing catalog API still resolves the active store implicitly; enabling a UI
that loads a saved filter via that route would violate the exact-store requirement
in #29 when another device changes the active store. Keep UI apply, folder filters,
custom labels, staff access, and saved search modes out until the dependencies are
satisfied (#29, #44, #76). No upstream API is invoked by these routes.

Authenticated `GET /api/items/saved-views?connection_id=<id>` returns version 1,
the exact requested connection_id, and five slots. Each slot contains its slot
number (1–5; future UI can generate a display label), revision, status and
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
no-store response policy, not browser persistence. The eventual UI must keep
page-only coverage explicit, discard selections/previews before applying, and
use an explicitly authorized store-bound catalog read (never switch global state).
