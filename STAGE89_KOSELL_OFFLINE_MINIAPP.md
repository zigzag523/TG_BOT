# Stage 89 — KOSell Offline Mini App & fulfillment

## What is included

- Mini App workspace for Offline subscription status, price quote, explicit purchase confirmation and auto-renew consent.
- Offline catalog search and Playerok item → KOSell game mapping. The Playerok item is checked through the active account before saving the mapping.
- Automatic issue for outgoing, verified `PAID` deals only. Every Playerok buyer receives a stable, opaque `buyer_ref`; the original Playerok buyer ID is not stored in the Offline fulfillment row.
- One persistent UUID per deal for KOSell issue. Ambiguous provider outcomes are reconciled through `/offline/issues/attempts/{key}` and only replayed with the same key after KOSell confirms `committed=false`.
- Account credentials are read from the issue response or, when issue metadata omits them, from the scoped `/offline/games/{product_id}/account` endpoint. Credentials are not stored in SQLite, operation logs, or fulfillment history.
- Playerok message delivery is claimed atomically. An uncertain message-send outcome is marked `unknown`; automatic resend is blocked to prevent sending credentials twice.
- Buyer directory with prefix search and cursor pagination, customer library lookup, and temporary credential viewing with `no-store` responses.
- Steam Guard read-only rule check and an explicitly confirmed, idempotent Guard request. Guard codes are returned to the Mini App only and are never persisted.
- Separate Offline mapping and fulfillment tables are scoped by `user_id` and Playerok `connection_id`.
- Existing KOSell Rental mapping is preferred when both rental and Offline mappings were valid at payment time. If only Offline mapping predates payment, Offline handles the order.
- Retry UI exposes safe `started` / `waiting` / unresolved-without-issue states. It blocks automatic resend after an issue has been sent to the Playerok chat or its outcome became uncertain.

## Competitive inspiration

The customer list/history view follows the customer-management direction found in seller workspaces such as AutoSel and Pixora. These ideas are implemented specifically for KOSell Offline customer scopes rather than duplicating the existing general seller CRM.

## Safety properties

- No API key or customer credentials are stored in the database.
- All write actions that debit the KOSell balance or request a Guard code require explicit confirmation and a UUID idempotency key.
- Provider issue and subscription operations are checked after network ambiguity before any replay.
- New mappings cannot retroactively trigger purchases for older paid deals.
- KOSell Offline and Rental mappings cannot cause both fulfillment paths to run for the same deal.
- Playerok item ownership is checked before a mapping is saved.
- Customer/buyer history and credentials endpoints disable browser/proxy caching.

## Verification

- Python compileall: passed.
- Mini App JavaScript syntax: passed.
- KOSell Offline, Stage 87 plugin/Stars and Mini App server focused tests: passed.
- Automated tests cover customer-scoped buyer refs, issue idempotency, attempt reconciliation, account endpoint fallback, duplicate-send prevention, mapping eligibility and user/connection isolation.

Real KOSell payments, account issuance and live Playerok message delivery were not run against production credentials. The integration must first be tested with a reseller-enabled KOSell key and a low-value/test listing.

## Official API

https://www.kosell.store/developers
