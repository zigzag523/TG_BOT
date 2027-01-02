# GamesDrop: conditional text-code procurement contract (offline)

Source: [official Partner API](https://gamesdrop.io/en/docs/partner-api),
sections Check Balance, Transaction History, Getting Product Information,
Price Confirmation and Supplier Selection, Check Order Status and Currency
Conversion. The documented current unit price is checked by the server; a
pinned `productOfferId` prevents substitution. The provider can convert an
actual prepaid debit when the balance currency differs from the quoted price.
Accordingly this harness accepts only a same-currency prepaid synthetic shop.

`plugins.gamesdrop_orders.GamesDropOfflineOrders(shop_id, MockTransport)`
uses existing `Item`, `Order` and `Result` from `plugins.order_contracts`.
Unlike the earlier single-response fixture, it requires bounded fresh quote,
explicit seller/group, country compatibility, available single text-key product,
matching wallet profile/currency and sufficient balance. It does not support
bulk, image, player-ID/character-name topups, account login, or test offer 999.
No credentials, live API, real purchase, registry, payment or real delivery.

* `submit(item, order)` uses `GET /api/v1/offers/balance` and
  `POST /api/v1/offers/find-one`, then one `POST /api/v1/offers/create-order`
  after checking the quoted total, requested ceiling and expiry. The synthetic
  `transactionId` is recorded before submit. Same ID with edited body is rejected;
  repeated/concurrent identical call reads status, never submits again.
* `status(operation_id)` reads `POST /api/v1/offers/order-status` by original
  ID. Group, seller, exact quote amount/currency, product and order ID must match.
  Contradictory pinned order IDs, terminal states or explicit non-true
  prepaid flags hold the attempt permanently in this instance. An omitted
  status flag is not a contradiction if exact ledger evidence exists. Creation
  alone never proves delivery. Text receipt must be present on a later final
  status; no code is returned to the application.
* `GET /api/v1/balance/transactions` uses bounded reference search with exact
  `orderId`, `orderTransactionId`, `shopId`, currency and `amountExact` proof.
  Owner history can contain multiple shops; missing identity, partial pages,
  contradictory amounts or duplicate debits keep UNKNOWN. Delivery expects one
  matched debit; refund requires REFUND state, no code, one debit and one exact
  refund. CANCELED/FAILED do not establish cash movement. Neither unknown nor
  a timeout permits switching supplier or retrying the POST.

The adapter's attempt lock and terminal cache are only inside one process;
no multi-process or restart guarantees and no production wiring. Later live
use would require a durable operation/ledger barrier with scoped account access,
contract/account authorization and permitted sandbox evidence. Account balance
and product price are indicative until actual provider evidence exists. A
supplier-side refund/chargeback after a terminal observation requires separate
reconciliation in the durable engine, not this offline harness.

Run `python -m pytest -q tests/test_gamesdrop_orders.py tests/test_order_contracts.py tests/test_verified_orders.py`.
