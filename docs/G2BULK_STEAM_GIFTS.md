# Steam game gifts for sellers

Both GET routes require Mini App Telegram authorization and Feature.PLUGINS.
Use the same Authorization header as /api/plugins/g2bulk/catalog. No provider key,
wallet card, recipient, order or automatic comparison is involved.

* GET /api/plugins/g2bulk/steam-gifts?search=Example&page=1&limit=24
  returns {page, limit, has_more, games}. Each game has integer appid, name and
  available (true, false or null for unknown). Search is optional for popular
  games. Send a title up to 80 characters or a positive uint32 appid. Text search
  can be fuzzy. Use page 1–1000 and limit 1–48. Defaults are 1 and 24.
* GET /api/plugins/g2bulk/steam-gifts/42 takes an exact positive uint32 appid,
  no query. Returns {game, prices_checked_at, editions, currency, orderable}.
  Each edition has integer sub_id, name and regions. Each region has region and
  indicative_price (decimal string). Keep appid, sub_id and region together.
  prices_checked_at is a timestamp with offset or null. Unknown availability
  and missing check time must stay unknown. Even checked prices may be stale.
  currency is USD according to the official all-prices policy; orderable is always
  false. An explicitly conflicting currency is rejected. Never rank across editions
  or regions, or treat these values as checkout quotes.

Source contracts for the fixed https://api.g2bulk.com host are
[G2Bulk list](https://g2bulk.com/docs/steam-gifts/list-steam-games) and
[G2Bulk detail](https://g2bulk.com/docs/steam-gifts/get-steam-game).
The [official payment-methods policy](https://g2bulk.com/payment-methods)
explicitly uses USD for the wallet and prices. The [Steam order contract](https://g2bulk.com/docs/steam-gifts/create-steam-order)
also gives the price-change amounts in USD. Prices here remain indicative; no account access or buying is enabled.
The adapter omits from_price, links, images and undocumented fields. It does
not follow redirects. Invalid parameters return 400, missing session 401,
permission denial 403, missing detail 404, throttling 429 (optional retry_after
in seconds), invalid or unavailable upstream 502. No automatic retries.

Successful responses are cached for 120 seconds per Telegram actor, user,
connection and query. Each manager keeps up to 64 entries and admits up to
12 upstream calls per actor and 60 total per minute, four concurrent calls,
one per cache key. Upstream 429 starts a shared cooldown. Controls are local
to the process. Responses are limited to 256 KiB. Existing Mini App request
limits also apply to cached reads.

Run python -B -m unittest tests.test_steam_gifts and python -B -m tools.ci_checks architecture.
The tests use signed synthetic sessions, a permission stub and httpx.MockTransport.
