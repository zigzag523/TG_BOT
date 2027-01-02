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

## Second supplier: Steam.ru game gifts

The official [Steam.ru OpenAPI](https://docs.steam.ru/openapi.json) contains
`GET /catalog/gifts` and `GET /catalog/gifts/{app_id}`. Their documented prices
are USD. The selected shop's already-saved Steam.ru connection is used; the
owner alone may call this catalog and must pass the selected `shop` value.
No new key is needed; credentials are never returned or logged.

* GET `/api/plugins/steamru/steam-gifts?shop=11&search=Example&page=1&limit=24`
  returns the same list fields plus `provider: "steamru"` and `fetched_at`.
  Availability is unknown because Steam.ru's response has no such field.
* GET `/api/plugins/steamru/steam-gifts/42?shop=11` returns `provider`, `game`,
  `fetched_at` (our observation timestamp), `prices_checked_at: null`,
  `currency: "USD"`, `orderable: false` and `editions`.
  Each edition has `edition_id` (a provider string, not G2Bulk `sub_id`), name
  and `regions` with region, exact country codes and indicative_price string.
  Do not map a Steam.ru edition name or region code to a G2Bulk package ID.
  Even matching appid and country is insufficient to prove equal editions.

The HMAC request uses the existing Steam.ru signer; the fixed host, no redirect,
120-second scoped cache including credential revision, bounded query/response,
12 reads/minute per actor or revision, 60 total, four inflight, and per-revision
429 cooldown apply locally. No automatic retries. Disconnection/rotation means
old cached prices are unavailable. Provider authentication errors are safe 502,
missing connection/shop change is 409/400, and permission denial is 403.

Steam.ru's order creation schema does not document a server-enforced price cap
and has a region schema inconsistency. This work only reads catalog data; no
purchase endpoint, order permission, key management or fabricated match exists.
`GET /catalog/keys` is a separate product family, not compared to gifts.

`python -m pytest -q tests/test_steam_gifts.py tests/test_steamru_gifts.py`
uses signed synthetic sessions and a MockTransport; there is no authenticated
request to the real provider and no verified production permission.

## Steam.ru game activation keys (separate product family)

The same [OpenAPI](https://docs.steam.ru/openapi.json) documents
`GET /catalog/keys` and `GET /catalog/keys/{app_id}`. Unlike gifts or wallet
codes, these return activation-key options, including DLC without its base game.
They must never be grouped with gifts or with each other based only on the app ID.

* GET `/api/plugins/steamru/steam-keys?shop=11&search=Example&page=1&limit=24`
  returns provider, `family:"keys"`, fetched_at, page, limit, has_more and game
  list. The API's listing is the base game's cheapest position; its price is
  deliberately not displayed as the price of another edition or final quote.
* GET `/api/plugins/steamru/steam-keys/42?shop=11` returns provider, family, game,
  fetched_at, prices_checked_at=null, currency USD, orderable=false and
  `variants`: exact `option_id`, name, content_kind (game/edition/dlc), platform,
  region, countries, excluded_countries, reported stock, min_quantity,
  max_quantity, indicative_price. A null excluded_countries means the supplier
  did not provide precise exclusions; explicit exclusions override broad country
  lists. Available country data can itself fall back to region-wide defaults;
  this is reference information, not proof of activation on a specific account.

Both catalogs share the same owner permission, shop/revision-scoped limits and
credential handling, but different cache keys. No account validation or purchase
requests are sent. Key-specific tests use synthetic stock, DLC, country exclusions,
invalid/duplicate identifiers and separate cached gift/activation-key responses.
