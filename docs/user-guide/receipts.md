# Sensitivity Receipt Reconciliation

When the original settings of a knee-detection run are lost, all that remains
is often a *receipt*: the sensitivity `S` that was supposedly used, whether the
run was online, and the knee that was announced. `kneed.receipts` re-derives
from the curve itself exactly which sensitivities can reproduce each receipt.

## Why a single number is not enough

The Kneedle rule is a strict comparison against a threshold derived from the
difference curve:

```
y_difference[j] < y_difference[maximum] - S * mean(|diff(x_normalized)|)
```

Every candidate peak has one exact float `S` where it stops firing. Because the
rule is evaluated as floating-point arithmetic, the boundary is not the rounded
ratio `drop / spacing` — two adjacent representable floats can give different
decisions. `CurveSensitivityProfile` locates each boundary with the source
expression itself (a binary search over float64 bit patterns), so the open and
closed edges of every range are exact.

## Building a profile

A profile runs the Kneedle preprocessing once and caches the full sensitivity
map. Construction is `O(N log N)` time and `O(N)` memory.

```python
import numpy as np
from kneed import CurveSensitivityProfile

np.random.seed(23)
x = np.arange(1, 1001)
y = np.sort(np.random.gamma(0.5, 1.0, 1000))[::-1]

profile = CurveSensitivityProfile(
    x, y, curve="convex", direction="decreasing"
)
```

`evaluate(S, online)` returns the exact native result at any sensitivity:

```python
profile.evaluate(1.0, online=False).knee   # first knee
profile.evaluate(1.0, online=True).knee    # corrected (last) knee
```

## Exact usable ranges

`intervals(online)` partitions the whole non-negative sensitivity line into
maximal ranges whose selected knee is constant. Each interval records its open
or closed edges and provides a witness sensitivity guaranteed to lie inside it.

```python
for interval in profile.intervals(online=True):
    print(
        interval.format_edges(),
        "->", interval.selection.knee,
        "witness", interval.witness,
    )
```

`empty_regions(online)` lists the ranges where no knee is announced at all, and
`PeakCandidate.at_endpoint` marks peaks whose active window reaches the last
data point — the receipts that sit pressed against the curve endpoint.

## Reconciling receipts

A `SensitivityReceipt` captures one recorded run. Use `from_locator` to build
one from a live `KneeLocator`, or construct it directly from stored records.

```python
from kneed import KneeLocator, ReceiptReviewer, SensitivityReceipt

locator = KneeLocator(x, y, S=1.0, curve="convex",
                      direction="decreasing", online=False)
receipt = SensitivityReceipt.from_locator("offline-1", locator)
```

`reconcile` validates every receipt and groups the usable ones by the native
knee they actually select. Every member of a declared group is backed by a real
sensitivity interval, so a group can only exist when its members share one
native result.

```python
report = profile.reconcile([receipt])
report.valid_receipt_ids      # receipts reproducible on this curve
report.invalid_receipt_ids    # receipts no sensitivity can reproduce
report.common_settings        # exact intervals for each consistent group
report.conflicts              # candidate-peak evidence for clashes
```

When no common setting exists, `ReceiptConflict` names the candidate peaks
involved, their exact critical sensitivities with open/closed semantics, and
their active windows on the real difference curve.

## Incremental re-checks

A `ReceiptReviewer` keeps the profile cached. Appending a receipt or correcting
one bad record only reuses the cached map; it never re-runs preprocessing or
re-evaluates the historical receipts by trial and error.

```python
reviewer = ReceiptReviewer.from_curve(
    x, y, [receipt], curve="convex", direction="decreasing"
)
reviewer, report = reviewer.recheck_appended(new_receipt)
fixed = reviewer.corrected(corrected_receipt)
```

`full_revalidation` is the deliberately slow reference path: it re-runs
`KneeLocator` itself for every receipt and reconciles the reruns, giving an
independently reproducible baseline for the cached results.
