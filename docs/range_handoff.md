# Offline Warehouse Range Handoff

`google.cloud.bigquery.range_handoff` turns saved BigQuery REST rows into a per-warehouse, half-open `[start, end)` coverage ledger. It does not call BigQuery: rows and the matching schema are read as saved, then decoded through the normal `tablesData` parser so the handoff sees the same values as `RowIterator`.

## Rules encoded

- An item is keyed by `(warehouse, item_id)`. The highest explicit `revision` wins.
- Effective periods and suspensions are `RANGE<DATE>`. Suspensions belong only to their own item.
- A whole-cell SQL `NULL` is reported under `pending`; it is never treated as an unbounded period.
- An empty suspension array means the item definitely has no suspension.
- Exact resends of the same revision count once. If content differs, the latest publication wins and the discrepancy is reported under `conflicts`.
- A voided/reversed highest revision retires the item; older revisions are not revived.
- Unbounded source endpoints are clipped to the finite audit window only for coverage. Provenance keeps the original literal.
- Coverage is built from boundary events. Runtime tracks range boundaries, not calendar days.

## API

```python
from google.cloud.bigquery.range_handoff import (
    DateRange,
    build_range_handoff,
    compare_range_handoffs,
    decode_handoff_rows,
)

records = decode_handoff_rows(saved["rows"], saved["schema"])
handoffs = build_range_handoff(records, DateRange("2026-01-02", "2026-01-10"))
comparison = compare_range_handoffs(
    records,
    DateRange("2026-01-02", "2026-01-10"),
    released_through="2026-01-03",
    current_as_of="2026-01-04",
)
```

Each emitted segment carries `item_id`, `revision`, the original `effective_range`, the contributing sub-ranges, endpoint evidence, and every approved suspension with its source. `compare_range_handoffs` splits at every old/current boundary, so a supporter substitution remains visible even when joint coverage is unchanged.

## CLI

```bash
python -m google.cloud.bigquery.range_handoff payload.json \
  --window '[2026-01-02, 2026-01-10)' \
  --compare 2026-01-03 --as-of 2026-01-04
```

`payload.json` is `{"schema": <REST schema>, "rows": <REST rows>}`. `-` reads stdin.

## Sample result

For the January sample with audit window `[2, 10)`:

| Covered | Supporters |
| --- | --- |
| `[2026-01-02, 2026-01-04)` | A |
| `[2026-01-06, 2026-01-07)` | B |
| `[2026-01-07, 2026-01-08)` | A, B |
| `[2026-01-08, 2026-01-09)` | B |

C remains pending because its range cell is SQL `NULL`. After A revision 2 revokes the suspension, coverage becomes `[2026-01-02, 2026-01-09)`, with `[4, 6)` supported only by A. If B revision 2 ends on day 7, the old `[6, 9)` B interval is replaced by `[6, 7)`, leaving `[7, 8)` supported only by A.

Fixtures live in `tests/data/range_handoff_sample.json` and `tests/data/range_handoff_release.json`; tests are in `tests/unit/test_range_handoff.py`.
