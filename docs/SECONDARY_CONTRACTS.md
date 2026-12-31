# GTD and Bulk Epin offline contracts

Run `python -B -m unittest discover -s tests -p test_secondary_contracts.py -v`.
Only synthetic fixtures and exact synchronous httpx.MockTransport instances are
supported. No registration, credentials, wallet, delivery payload, UI or persistence.
The shared port test requires the optional #43 modules.procurement_sandbox.contracts.

Use plugins.secondary_models.Item with a trusted catalog SKU, selection and required
field names. Order carries a stable operation_id, a decimal unit ceiling and exact
recipient fields. One order unit only, including for keys and gift cards. A plan's
duration or Stars count belongs in selection. The caller checks offer availability,
edition, region and field-specific constraints before building these fixtures.

1. Call plugins.secondary_contracts.quote(item, order, transport). Keep the returned
   immutable quote with the original order. Its snapshot contains recipient data.
   Never log or serialize it to a public response.
2. Review the total, currency, recipient, expiry and cancellation terms. Only the
   manual mock path create(item, order, transport, reviewed=q, manual_confirmation=True)
   simulates confirmation. Never regenerate the ID after an uncertain attempt.
3. Keep Result.reference as the polling ID and supplier_reference separately.
   Call poll(order, transport, reference=result.reference, kind=item.kind).
   Without an ID, reconcile manually. Pending, unknown, failed and partial outcomes
   cannot release fulfillment or establish a refund. No automatic purchase retry.
   GTD code fixtures may perform a second mock status read with reveal=true,
   only for an explicitly correlated completed order. Codes never leave this adapter.

[GTD](https://www.gametopupdistribution.com/docs/) uses product and variant for
topups and giftcards. Service kinds follow the documented hyphenated routes.
The operation ID is client_ref. Keep the 64-character quote token, actual expiry
and cancellation policy before confirming. Service response envelopes are
assumed to follow the catalog examples. This subset expects the numeric polling ID, display reference and wallet_debited.
Use real-format lowercase 24-hex product and variant IDs in fixtures. A create
response cannot establish fulfillment; a subsequent status needs the exact
correlation, bounded USDT total from total_label, and completed delivery status.
Gift cards and game keys additionally require a nonempty revealed label/value
receipt, unchanged display reference and equal decimal total between the two status reads.
The reveal read must still report completed delivery; a changed price or refund is
unknown, not a new settlement. A refund
contradicting a completed delivery remains unknown. Duplicate JSON fields are
rejected. These are local protocol checks, not a guarantee of supplier-side
price binding, recipient validation or real refund settlement.

[Bulk Epin](https://bulkepin.com/reseller-api) quotes reserve nothing. No
supplier-enforced debit ceiling is proven. The local price check cannot prevent
a changed debit. Orders repeat the quote body with idempotency_key. Only topups
has a full request example. Other kind spellings, selection parameters, flat USD
total/currency and id/status responses with key echo on creation are fixture
assumptions. No live schema, availability, settlement or code validation.

The optional plugins.secondary_port.SecondarySupplier implements the
[shared port](https://github.com/zigzag523/TG_BOT/issues/43#issuecomment-8260689631)
for one attempt. Supply the shared RUB Offer in kopecks independently. No currency
conversion is inferred. Both previews force confirmed and orderable false.
submit always returns UNKNOWN without dispatch. Only status of an explicitly
bound manual reference can report SUCCESS or REFUNDED. The shared Result is
imported lazily from the separate #43 package. No orchestration or ledger here.
