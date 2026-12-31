# Seller feedback batch (PR 24 base)

| Feedback | Outcome |
|---|---|
| Graph tap | Keep the interactive weekday chart and hourly chart from PR 24. Remove the redundant top-seven views bar chart. |
| Native pickers | Studio dialog for dynamically rendered single selects outside suppliers. Preserve native select values/events, dynamic disabled/loaded options, old WebView fallback, multi/required native controls. Search long option lists. |
| Oversized competitors forms | Compact paired numeric controls, full-size touch targets, advanced auto-price limits in a disclosure. Existing safety and confirmed actions retained. |
| Wallet date range and partial results | 7/30/90 and all-time filters by device local creation date. Progressive read-only history up to ten pages per viewing pass, visible partial coverage, stop on errors/repeated cursor, deduplicate IDs. Filtering does not fetch again. Totals only for confirmed transactions with known amounts; never assume all history loaded. |
| Phone | SDK returns confirmation/linkage flags, not the number. Display that limitation; no private identity fields. |
| "Without price" zero counts | Conditional short coverage notice only if amounts are missing. |
| Profit | Actual sale fee before settings-based estimate, matching costed subset, net credit, cost and net profit before withdrawal; configured withdrawal commission shown separately as an estimate. No apparent zero profit without enough data. Refunds separate; no invented actual withdrawal cost. |
| Oversized ranking | Five compact rows; remaining rows in disclosure. |
| Redundant top seven bars | Removed, useful weekday/hour graphs retained. |
| Duplicate finance | Show all-account summary only with several connections, on demand. Avoid repeating active order totals as two separate cards. Full redesign explicitly deferred. |
| Product photos | Owned listing attachment from SDK, scoped cache migration 053; validated HTTPS playerok.com URL, lazy image, initials fallback. Live CDN availability not proven. |
| Buyer labels | Optional private organization, hidden routine "regular" badge; no API restrictions or auto blocking. |
| Recreate | Single-card preview checks snapshot first. If masked, no confirmation token. Direct manual Excel path using seller-owned original values; still respects duplicate restrictions. Old card not deleted by preview. |
| Creation schedule | Renamed and collapsed as optional advanced feature; explains it creates new cards, not changes to old ones; rules and stored configurations unchanged. |
| Reviews | Automatic bounded pagination, preserve loaded rows, dedupe/repeated cursor protection and manual fallback. Rating average is of actually displayed published reviews. |
| Suppliers | Untouched. |

Model split: GPT-6.3-Astra handled SDK/wallet/photos/phone in a separate local worktree; root integrated the commit with the UI/finance/review work. No live mutations or deployment. Real Android touch, actual photo URL availability, full wallet coverage and seller authorization still require owner testing.
