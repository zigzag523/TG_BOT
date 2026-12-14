# Stage127 — all-time dashboard and profile mapping

## Changes
- Main dashboard sales totals now represent all locally synchronized history, including successful deals with unknown event timestamps.
- Seller sales heatmap now supports 7, 30, 90 days and all-time history. The all-time heatmap reads only confirmed-sale timestamps from SQLite.
- Playerok account profile adapter maps SDK `testimonial_counter` / GraphQL `testimonialCounter` into `reviews_count`, preserving rating.
- Missing `hasConfirmedPhoneNumber` stays unknown instead of being converted from the SDK dataclass default `False`; explicit values are preserved, and an active `PHONE` identity is accepted as confirmation evidence.
- Static asset cache keys bumped to v127.

## Important
All-time results reflect the local synchronized deal history. Any deals not yet imported from Playerok cannot appear until synchronization completes.
