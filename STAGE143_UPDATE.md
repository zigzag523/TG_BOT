# Stage 143 — decode persisted GraphQL HTTP response

## Cause
`PlayerokClient._obtaining_types_via_persisted_query()` called `self._account.http.request()` but treated its return value as an already-decoded GraphQL dictionary. In PlayerokAPI 0.3.0 this is an `httpx.Response`; consequently a successful HTTP 200 response was discarded as an empty result and the code proceeded to item-search fallbacks.

## Changes
- Check HTTP status with `Response.raise_for_status()` and translate HTTP 403 into the existing `ClientForbidden` path.
- Decode successful responses using `Response.json()` before parsing `data.gameCategoryObtainingTypes.edges`.
- Log only safe response/error metadata and GraphQL error codes, never response bodies or credentials.
- Added the `x-timezone-offset: -360` header observed in the supplied `/sell` HAR.
- Updated the persisted-query test fixture to return a Response-like object, matching httpx's actual contract.

## Verification
- `tests/test_playerok_client.py -k obtaining_types_403_retries_as_seller_ui_persisted_get`: 1 passed.
- Live Playerok verification is still required; the HAR response body was omitted, so catalog contents are not assumed.
