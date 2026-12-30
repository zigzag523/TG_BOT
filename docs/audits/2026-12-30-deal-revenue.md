# Playerok seller revenue reconciliation

A read-only live comparison confirmed OUT deal transaction.value is the wallet credit and transaction.fee is the separately charged commission: 319.20 + 79.80 = 399.00 RUB, 79.20 + 19.80 = 99.00 RUB. The existing ledger total 26,382.40 RUB is exactly 80% of 32,978 RUB. Do not infer rates for other sales from this observation, or use current listing prices for historical transactions.

- Explicit finite, non-negative API fee and net values define gross price = value + fee. Missing fee is not a zero fee (the SDK defaults absent fields to zero).
- Store verified commission in nullable deals.transaction_fee. Correct existing prices and recalculate previously stored profit without modifying cost entries. Take the verified fee ahead of the configured estimate in net profit and Excel.
- Migration 052 removes only saved history-sync state/cursors at root and per-account scope so the next normal listener performs one full read-only reconciliation. No delivery or notifications triggered by historical ingestion. Existing deals, IDs, costs, profiles, credentials and non-history settings remain. If API history is incomplete, settlement coverage is visible; unknown values are not included in verified fee/net sums.
- All-time gross, verified commission and net credit are shown before refunds; refunds reported separately. Legacy rows lacking verified fee may remain incomplete, and existing configured commission estimates are not actual API fees.
- Cases include actual 10%, 20%, zero, absent raw fee, idempotent repair of old rows, preserved manual costs, tenant isolation, refund preserving previously verified amount and Excel using actual fee.
