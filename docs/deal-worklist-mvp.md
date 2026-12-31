# Observed local deal worklist (#45 partial)

The seller-tools deadline card keeps its established interface and calculation,
with a visible caveat about historical payment-time provenance. An opt-in
"Локальная очередь PAID/SENT · только просмотр" detail within the same card
shows locally recorded active outgoing statuses separately. It requires
personal seller ownership, SALES_STATS, a signed identity and explicit
verified connection. GET `/api/seller-tools/worklist?connection_id=<id>`
rechecks the same actor, owner, exact connection and account/ref after the
local snapshot. No upstream call, status verification, assignment, buyer
details, price data, export, mutation, or schema change is performed.

The exact-store SQLite snapshot counts PAID/SENT separately and returns at
most 30 records per status in stable local insertion order. Each row displays
its deal reference, item label and first saved local timestamp (including
historical import). Invalid/future local times are unknown. Coverage of live
and historical Playerok data remains unknown; zero local rows does not prove
zero marketplace orders. The queue is not ordered by SLA, promised deadline,
payment time, or actual delivery time.

**Payment provenance gate:** the existing listener falls back from missing
PAID paid_at to completed_at; record_deal sets paid_at_verified for either
value, and the legacy regression test explicitly expects this behavior.
Therefore a stored paid_at_verified bit does not distinguish the observed
source, and this worklist deliberately sets actual payment time and deadline
to unknown for every row. The existing deadline calculation/alert system
is not changed here. A separately reviewed provenance contract (#27/#29)
must distinguish explicit timestamps from fallback candidates and verify
platform/merchant-specific conditions before timed worklists are enabled.

Team scope/assignment, claim/WIP/capacity, blocked/support workflows, true
deadline sources, and actual browser/Android smoke remain outside this MVP.
