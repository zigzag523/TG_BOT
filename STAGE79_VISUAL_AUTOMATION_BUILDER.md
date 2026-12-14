# Stage 79 — Visual Automation Builder

## Added
- Mini App visual builder for the existing `listing_rule` automation engine.
- Two-step create flow: validated preview, then one-time confirmation (five-minute TTL).
- Preview token is bound to Telegram user, internal user ID, and active Playerok connection.
- Create draft or published cards, specify price, quantity, name/description templates, one-time or recurring schedule, and maximum run count.
- List, pause, resume, and delete rules from Mini App.
- Listing rule bodies remain in SecretStore; API responses expose only safe metadata.
- Actions call `ListingScheduleService`; no separate automation runtime or direct Playerok frontend calls were added.

## Supported templates
- `{n}`, `{i}`, `{total}`, `{run}`, `{date}`, `{time}` and padded forms such as `{n:03}` for numeric placeholders.

## Safety
- Permission checks: `EXCEL_IMPORT_LISTING`; recurring rules additionally require `AUTOMATION_REPEAT`.
- Existing daily plan limits and publication checks are applied by `ListingScheduleService.check_access`.
- Rule confirmation is one-time and rejected after expiry or active-account switch.
- Rule operations remain bound to the current user's scope and active connection.
- Existing idempotency, unknown-outcome pause, and recovery handling in `ListingScheduleService` are unchanged.

## Not included
- This is a visual editor for scheduled listing creation, not a generic arbitrary trigger/action scripting engine.
- No automatic repricing conditions or marketplace event triggers are fabricated; they require dedicated domain modules and verification rules.

## Additional supported automation
- Mini App can create existing `auto_discount` tasks through `PricingService.add_discount`.
- The rule is bound to one item on the active Playerok account and supports 1–50% discount steps, 1–2160-hour intervals, and a minimum-price floor.
- Optional minimum profit is derived from stored cost and commission; it replaces the entered floor and is recalculated during each run without lowering the previous safety floor.
- Recently sold and non-`APPROVED` items are skipped by the existing pricing engine. Price changes are queued and verified by the existing price worker.
- The API strictly validates item IDs and integer settings; no free-form operation code is accepted.

No database migration was required.
