# Offline order contracts

Run from the repository root with `python -B -m unittest discover -s tests -p test_order_contracts.py -v`.
The only entry points are `plugins.order_contracts.create(item, order, transport)` and
`poll(order, transport, reference=...)`. Both dispatch directly to a synchronous
`httpx.MockTransport` at mock.invalid. Use synthetic data only. No plugin registration,
UI, checkout, wallet, provider credentials or persistence is involved.

**Fixture only.** This module does not implement or register the shared
[SupplierPort](https://github.com/zigzag523/TG_BOT/issues/43#issuecomment-8260689631).
Checked against [contracts.py at d026944](https://github.com/zigzag523/TG_BOT/blob/d026944bfc8b5e8354b1929e384cbfb023c63340/modules/procurement_sandbox/contracts.py).
Keep these four fixtures out of the supplier registry. An Item lacks the complete
Product identity, explicit base, fee and markup in RUB kopecks, availability,
confirmation, orderability, version and quote times required by eligible(). Even a
RUB unit price cannot establish those fields. Do not infer zero fees, invent a
conversion or derive a confirmed Offer from a provider response.

For a fixture-only SKU the shared account has no Offer (quote returns None).
Do not submit, including through MockSupplier's default SUCCESS path. An absent
attempt stays UNKNOWN. Provider Result is local evidence only and cannot
authorize SUCCESS, REFUNDED, DECLINED or fallback in the procurement sandbox.
Both create and poll accept integer quantity 1 only.

Item is an exact trusted catalog selection. Supply required field names from the
provider schema, never infer them from buyer input. Order carries the independently
selected provider, source_id, currency, decimal string unit ceiling and a stable
operation_id. The caller owns uniqueness and persistence of this ID and must keep
the original order immutable across polls. Invalid inputs and unusable quotes
raise ValueError before the mock create call. After an uncertain create, poll with
the same ID. Never automatically retry a purchase or release fulfillment on unknown.
Accepted and pending are nonfinal. Delivered and refunded describe provider status
only. No codes or raw responses are returned.

* [YuPay v2](https://reseller.yupay.uz/en/docs/reference) uses yupay_reseller,
  canonical SKU UUID, explicit yupay_kind (topups or vouchers), one unit, USD,
  max_price and order_id. The mock assumes order_id and sku_id echoes. A delayed
  or failing fulfillment remains pending. A refund requires fulfillment_failed_refunded, a paid order,
  matching positive refunded_usd and price_usd, and no delivery evidence.
  Delivery requires a full order read, timestamps, zero refund and a single voucher
  code or a matching top-up fields echo. YuPay has no sandbox.
* [SHOP2TOPUP](https://www.shop2topup.com/en/reseller-api/docs/orders) uses
  shop2topup and the numeric subcategory as a canonical decimal ID. The mock uses
  the documented string type for expected_unit_price (the curl sample uses a number).
  Create wraps the order twice. Partial yields unknown with partial=True for manual
  reconciliation. A delivered fixture requires a SKU echo, one completed
  child, matching player, amount and consistent summary. The documented example
  lacks a SKU echo, so it remains unknown. Refund status alone stays unknown.
* [OGPixelPay](https://ogpixelpay.com/en/partners/wholesale/docs) uses ogpixelpay,
  slug:pkgId, RUB and Idempotency-Key. The local fixture models sandbox player
  validation, including zoneId on validate and zone on orders. No sandbox key or
  real endpoint is used. The exact order envelope is unspecified in the reference.
  Fixtures assume flat id/status, gameSlug, pkgId and qty echoes.
  Only new and processing are mapped. Even done lacks fulfillment proof. Pass the returned reference to poll.
  A lost ID or cancelled order needs manual reconciliation. The documented
  idempotency window is seven days.
* [GamesDrop](https://gamesdrop.io/en/docs/partner-api) uses gamesdrop, numeric
  group ID as a decimal string, exact product and variant names, and a country.
  This subset requires an allowed country and text format. The fresh find-one
  reply must include a seller offer, consistent prices, expiry and requirement flags.
  Send its unit price and productOfferId, then poll by transactionId. Server list,
  live player checks, login flows, image keys and region-risk overrides are outside
  this mock. Reject bulk markers even with count 1. REFUND remains unknown
  without balance history. Delivery requires a correlated single order with price,
  currency and a nonempty text key or an exact customer echo for direct top-ups.
  The latter is a stronger fixture assumption than the public example.

These fixtures do not establish live schema compatibility, availability, settlement,
player ownership or actual delivery. The catalog and order workflow are deliberately
disconnected. No network or sandbox verification has been performed.
