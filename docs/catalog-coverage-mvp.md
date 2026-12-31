# Catalog cache observation coverage (#61 partial)

The existing #76 signed cached-search response now optionally includes
`catalog_observations` for the personal seller. The same exact-store SQLite
read transaction counts the four supported statuses (APPROVED, EXPIRED,
DRAFT, SOLD), searches the requested query, and reads the prior full-sync
marker from the exact account bucket. No additional Playerok or Mini App
request, cache write, schema migration, or sync attempt is initiated.

The descriptor describes the ages of all supported cached rows, not only
the returned search matches: `as_of`, oldest/newest validated UTC observation,
counts observed within 30 minutes / older / unknown. Future, malformed or
missing timestamps are unknown. The 30-minute comparison is the existing
analytics catalog snapshot reuse window; it is an age comparison only, not
a freshness SLA, a guarantee of current validity, or permission to mutate.
A prior recorded full pass does not prove current completeness: normal page
reads and partial/failed passes may modify rows without recording their result.
Therefore current coverage and last attempt remain explicitly unknown, even
if every row is recent or the cache is empty. Search truncation is independent.

The service rechecks the same actor, owner, explicit current connection,
verified account/ref and permission after the awaited read. Team access to
the existing search is unchanged, but the new store-wide breakdown remains
unavailable until explicit store grants (#44). Actual sync attempt outcomes,
other data domains, degraded-mode rules and broader #29 remain separate.
