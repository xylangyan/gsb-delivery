# Offline Binseg report audit

The legacy condition report (工况快报) segments integer samples with
[`Binseg`](detection/binseg-reference.md) and a shift-supplied penalty.
`ruptures.audit` is a read-only offline review entry point that checks, over a
closed interval of **non-negative integer penalties**, whether the actual
Binseg report remains one of the global optima of the penalised L2 problem.

The review rules are fixed by the archive protocol:

- Segment cost is the CostL2 sum of squared deviations; for integer samples
  it is computed exactly with rational arithmetic
  (`SSD = L * sum(x^2) - sum(x)^2 / L`).
- The review total adds **one penalty per real breakpoint**. The terminal
  `n_samples` marker returned by `Binseg.predict` is an end marker and is not
  charged.
- Global candidates only land on the absolute `jump` grid
  (`jump, 2*jump, ...`) and every segment satisfies the effective
  `min_size` (the value stored on the fitted `Binseg`, which already includes
  the cost's own minimum).
- Ties are allowed: the report passes whenever its review total equals the
  global minimum, even if it chose a different equal-cost segmentation.
- The Binseg report itself is replayed from one recorded greedy chain that
  uses the library's native floating gains and tie-breaking; no per-penalty
  `fit` is performed. The per-breakpoint-count optimum costs `D_k` are shared
  by one dynamic program, so arbitrarily large integer penalty ranges are
  handled by the piecewise-linear cost lines.

## Programmatic entry point

```python
from ruptures.audit import review_binseg

report = review_binseg(
    signal=[0, 0, 10, 0, 0],
    pen_low=0,
    pen_high=50,
    min_size=1,
    jump=1,
)

print(report.intervals.pass_intervals)  # [(0, 13), (40, 50)]
print(report.intervals.fail_intervals)  # [(14, 39)]

verdict = report.query(20)
print(verdict.report_cuts)            # ()  -> the old report stops at the root
print(verdict.global_cuts)            # (2, 3) -> replayable cheaper witness
print(verdict.witness.total_exact)    # 40 = data cost 0 + 2 * 20
```

For any failing penalty, `report.query(pen)` returns the report's positions
and true costs, the global witness with per-segment sample values and exact
costs, the saving, and a replay snippet using
[`Dynp`](detection/dynp-reference.md) (the short-sample enumeration
cross-check). `AuditSheet.build(...)` exposes the shared review sheet
(`cost_by_breakpoint_count`, `binseg_chain`, `root_candidate_table`,
`dynp_crosscheck`, rounding report) and `AuditSheet.verdict(pen)` for
ad-hoc queries.

## Command line

```bash
# Fixed hand-checkable example: [0,0,10,0,0], min_size=1, jump=1, P=0..50
python -m ruptures.audit canonical            # Chinese review sheet
python -m ruptures.audit canonical --json     # machine-readable sheet + 51 verdicts
python scripts/audit_binseg.py                # same zero-argument entry

# Custom production sample
python -m ruptures.audit review \
    --signal 0,0,10,0,0 --min-size 1 --jump 1 \
    --pen-low 0 --pen-high 50 --check

# One failing penalty with the replayable witness
python -m ruptures.audit query \
    --signal 0,0,10,0,0 --min-size 1 --jump 1 --pen 20
```

`--check` additionally runs the real `Dynp` per breakpoint count, replays
every queried penalty through the stock `Binseg.predict`, and verifies the
interval sweep against per-integer enumeration (ranges up to 5000 integers).

## Worked oracle: `[0, 0, 10, 0, 0]`, `min_size=1`, `jump=1`, `P=0..50`

The whole segment has squared deviation `80`. The best single cut saves at most
`40/3`, tied exactly at positions `2` and `3`; the library's
`(gain, position)` tuple tie-break selects position `3` as the real first
cut, after which the complementary cut at position `2` isolates the sample
`10` with gain `200/3`. Cutting at both `2` and `3` gives data cost `0` and
two penalties.

| k | best cuts | exact data cost `D_k` |
|---|-----------|------------------------|
| 0 | `()` | `80` |
| 1 | `(2,)` (also `(3,)`) | `200/3` |
| 2 | `(2, 3)` | `0` |
| 3 | `(1, 2, 3)` / `(2, 3, 4)` | `0` |
| 4 | `(1, 2, 3, 4)` | `0` |

The review returns pass intervals `[0, 13]` and `[40, 50]` and the failure
interval `[14, 39]`. At `P = 40` the no-cut report total `80` ties the
`{2,3}` segmentation total `2*40 = 80`, so the old report is still a global
optimum; for `P > 40` the no-cut segmentation is strictly optimal. No
native floating-rounding critical ambiguity occurs on this integer domain
(the symmetric root tie has bit-identical float gains and every boundary is
away from a rounding-sensitive integer).

## API reference

::: ruptures.audit.AuditSheet
    rendering:
        show_root_heading: true

::: ruptures.audit.review_binseg
    rendering:
        show_root_heading: true

::: ruptures.audit.PenaltyVerdict
    rendering:
        show_root_heading: true

::: ruptures.audit.Witness
    rendering:
        show_root_heading: true
