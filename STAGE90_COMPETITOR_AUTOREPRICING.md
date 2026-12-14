# Stage 90 — Competitor Auto-Repricing

## Mini App

Each competitor watch can now be linked to one owned listing and an optional automatic repricing rule. The feature is opt-in and is available only when `EDIT_ITEMS` is enabled for the active Playerok connection.

Controls:
- Strategy: undercut or match the observed competitor price.
- Adjustment and minimum price.
- Optional target profit, converted to a minimum price using stored cost/commission settings.
- Automatic downward repricing toggle.
- Maximum drop per step: 1–25% (default 10%).

## Safety model

- Never raises a price automatically.
- Only handles an owned listing in `APPROVED`/`ACTIVE` state.
- Rechecks `EDIT_ITEMS` for the same user and active connection.
- Refuses automatic changes if the sales-state check fails or is unknown.
- Skips listings with a paid/successful deal in the last 24 hours.
- Enqueues through `PricingService.enqueue`; it does not call Playerok write APIs directly.
- Existing unique active-queue index prevents duplicate queued/applying changes per user, connection, and item.
- `last_auto_price` is independent of the Telegram notification baseline so a failed notification does not replay the same repricing event.
- Existing auto rules remain off after migration.

## Database

Migration `037_competitor_auto_repricing.sql`:
- adds `auto_apply` and `max_drop_percent` to competitor rules;
- adds `last_auto_price` to competitor watches;
- rebuilds `price_changes` to allow the `competitor_auto_reprice` audit reason while preserving existing rows and indexes.

## Validation boundary

Automated tests cover the drop cap, minimum price, opt-in, user/connection scoping, queue-only behavior, 24-hour sale guard, and migration preservation. Live Playerok writes were not performed. Use a controlled test listing before enabling automatic repricing on a production listing.
