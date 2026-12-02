# GSB1109-PERSONAL-59914 Verification

Native `bean-check --no-cache --json` exit code: `0`; errors: `0`.
The delivered ledger uses `option "tolerance_multiplier" "0"`, so CNY Balance assertions are exact to the integer cent.

**Selected vouchers**

- `CV-01` — 2026-01-02, `Assets:Cash:B -> Assets:Cash:A`, 200 cents (2.00 CNY).
- `CV-03` — 2026-01-04, `Equity:Archive:OutsideCorrections -> Assets:Cash:B`, 300 cents (3.00 CNY).
- Total absolute amount: 500 cents; voucher count: 2. The only other strict-feasible combination adds unused `CV-04` for another 300 cents and 1 voucher.

> Tolerance note: Beancount's default Balance tolerance for a two-decimal CNY assertion is one cent (`0.01 CNY`, inclusive). With the default policy, `CV-01=199` cents plus `CV-03=300` cents would also pass at 499 cents. This archive requires exact integer-cent equality and the registered optimum is explicitly 200 plus 300 cents, so the ledger sets `tolerance_multiplier "0"`. The selected 200/300-cent ledger passes under both the strict and default tolerance policies.

**Balance-to-voucher mapping**

| Assertion | Location | Expected | Actual | Required correction vouchers | Direct effects at cutoff |
|---|---:|---:|---:|---|---|
| `BAL-59914-20240630-PADA` | `GSB1109-PERSONAL-59914.beancount:29` | 100c | 100c | — | PAD-59914-20240601-PADA-100 +100c Pad |
| `BAL-59914-20260101-CASH-A` | `GSB1109-PERSONAL-59914.beancount:46` | 700c | 700c | — | sealed opening history only |
| `BAL-59914-20260101-CASH-B` | `GSB1109-PERSONAL-59914.beancount:51` | 300c | 300c | — | sealed opening history only |
| `BAL-59914-20260101-CASH-PARENT` | `GSB1109-PERSONAL-59914.beancount:56` | 1000c | 1000c | — | sealed opening history only |
| `BAL-59914-20260103-OPEN-A` | `GSB1109-PERSONAL-59914.beancount:63` | 900c | 900c | CV-01 | CV-01 +200c net subtree |
| `BAL-59914-20260103-OPEN-CASH-PARENT` | `GSB1109-PERSONAL-59914.beancount:68` | 1000c | 1000c | — | CV-01 +0c net subtree |
| `BAL-59914-20260105-OPEN-A` | `GSB1109-PERSONAL-59914.beancount:74` | 900c | 900c | CV-01 | CV-01 +200c net subtree |
| `BAL-59914-20260105-OPEN-B` | `GSB1109-PERSONAL-59914.beancount:79` | 400c | 400c | CV-01, CV-03 | CV-01 -200c net subtree<br>CV-03 +300c net subtree |
| `BAL-59914-20260105-OPEN-CASH-PARENT` | `GSB1109-PERSONAL-59914.beancount:84` | 1300c | 1300c | CV-03 | CV-01 +0c net subtree<br>CV-03 +300c net subtree |

**Retained Pad record**

- Source Pad: `GSB1109-PERSONAL-59914.beancount:22` for `Assets:Archive:PadA` from `Equity:Archive:PadSource` on `2024-06-01`.
- Signed Pad voucher metadata: `PAD-59914-20240601-PADA-100`, `100 cents`.
- Native-loaded padding transaction: `GSB1109-PERSONAL-59914.beancount:22` with flag `P`, date `2024-06-01`, amount `1.00 CNY`.
- The generated Pad entry has the same voucher metadata and exact A/source accounts; the selected corrections do not alter this 2024 Pad chain.

**Order and counterfactuals**

- Beancount sorts same-day `Balance` directives before transactions (`Balance` sort order `-1` versus transaction `0`), so `CV-02` on 2026-01-03 cannot repair the 2026-01-03 opening A assertion.
- `CV-04` on 2026-01-05 is likewise after the same-day January 5 Balance check in native order and cannot replace `CV-03`.
- A hypothetical outside-to-A injection on 2026-01-02 is outside `CV-01`'s B-to-A permission and raises the January 3 `Assets:Cash` parent to 12.00 CNY against the signed 10.00 CNY assertion.
- Full enumeration and exact error locations are in `solution_report.json`; machine-readable mapping is in `balance_mapping.json`.
