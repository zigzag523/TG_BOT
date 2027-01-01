# G2Bulk order evidence (offline draft)

Only synthetic data via an injected httpx.MockTransport and mock.invalid.
No registration, account access, code release, ledger mutation or activation.
No Roblox or Robux availability has been established.

## Inputs and price

Use a trusted, unique variable catalogue route. For top-ups pass the original
game code and full denomination name, the existing comparison source_id and
verified field tuple. Map userid to player_id, serverid to server_id and
charname to charname. A player_name is insufficient to verify a charname.
For cards use the exact numeric product ID as source_id and supply card_value
and value_currency separately from the USD charge. Use a canonical UUID as
operation_id. The caller's USD unit_cap times quantity bounds the entire quote.
The submitted max_price is the exact quoted total. Fixed products have no
documented price protection and are blocked. HTTP 409 can also mean key
conflict and cannot safely release funds.

- [Game quote](https://g2bulk.com/docs/game-top-up/get-game-quote), [place](https://g2bulk.com/docs/game-top-up/place-game-order), [read](https://g2bulk.com/docs/game-top-up/get-game-order)
- [Card quote](https://g2bulk.com/docs/catalog/get-product-quote), [purchase](https://g2bulk.com/docs/purchases/purchase-product), [read](https://g2bulk.com/docs/purchases/get-order), [delivery](https://g2bulk.com/docs/purchases/get-order-delivery)

## Shared journal binding

Use migration 077 and inject OrderJournal scoped by stable tenant, seller,
connection and provider g2bulk_public. Allocate globally unique operation IDs.
Keep the same scope when rotating credentials. The fingerprint binds the
original unit cap and all request fields. The stored price_cap is the exact
total submitted as max_price. Only the atomic claim winner may submit.
A crash or timeout leaves a durable unknown. Never resubmit, even inside
the provider's 30-minute replay window. Use status for GET-only checks on
pinned UIDs. Ignore supplier poll URLs. An unresolved refund stays unknown.

The accepted receipt digest binds the fingerprint, total, public UID,
numeric ID and digest of any immediate codes. Verify these on readback.
The delivered card artifact digest binds the fingerprint to a digest of
the sorted unique code list. No code is stored or released. Any future
release path must first win claim_artifact for that verified digest.

## Evidence and activation gates

A delivered result reports the matched order charge, not independent settlement.
Gift codes are counted and checked for uniqueness without returning their values.
A refund flag cannot establish the exact credit. The documented
[transaction list](https://g2bulk.com/docs/transactions/list-transactions)
has no structured order reference for refund matching. Keep failures unresolved
until account, order, debit and exact refund are independently linked. Never
infer a credit from description search, a balance change alone or HTTP 410.

Before activation require explicit owner approval, a provider-confirmed isolated
non-billing sandbox and credentials, verified account access and fresh product,
region, quantity, recipient and stock evidence. Confirm variable pricing and
rounding, UUID replay semantics and all required echoes in that sandbox,
including remark, description, denomination, charname where applicable,
UID and numeric ID, delivery timestamps and card values. Missing echoes block
proof. Verify debit and refund linkage, durable journal crash recovery and
concurrent claims, secure code custody and once-only delivery, and separate
ledger reconciliation before enabling any execution. No live transport exists
in this adapter.
