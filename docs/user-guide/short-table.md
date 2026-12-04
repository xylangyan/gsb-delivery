# Minimal Short Tables

A measured sweep can contain far more points than a deployed configuration can
hold.  A **short table** keeps a subset of the original measured points and
retains their original `x`, `y`, and occurrence ids.  `select_short_table()`
finds a smallest such subset that every receiver reproduces its confirmed
`KneeLocator` result.

The receivers use the existing settings `direction="increasing"`,
`curve="concave"`, `interp_method="interp1d"`, and `online=False`.  Each
receiver keeps its own `S`; the selector never moves a point or changes a
sensitivity.

## Python API

```python
from kneed import select_short_table

x = list(range(8))
y = [0, 9, 11, 16, 17, 18, 20, 29]

result = select_short_table(x, y, [0.4, 1.15])
print(result.minimum_points)   # 7
print(result.selected_ids)     # (0, 1, 2, 3, 4, 5, 7)
```

Each item in `stations` may be:

- an `S` value, which derives the expected result from the full table;
- a `Station(S, expected)`, where `expected` is an original id;
- a mapping `{"S": ..., "expected": ...}`;
- a pair `(S, expected)`.

Use `expected=None` for a confirmed empty result.  An empty result matches only
another empty result; it is never replaced by the nearest point.

### Anchors, selectable points, and capacity

```python
result = select_short_table(
    x, y,
    stations=[0.4, 1.15],
    anchors=[1, 2],           # original ids that must remain
    candidates=[3, 4, 5, 6],  # only these non-anchor ids may be kept
    ids=[10, 11, 12, 13, 14, 15, 16, 17],  # occurrence ids
    capacity=6,
)

print(result.status)          # "capacity_exceeded"
print(result.minimum_points)  # 7
print(result.selected_ids)    # (10, 11, 12, 13, 14, 15, 17)
```

If `candidates` is omitted, every point that is not an anchor is selectable.
If it is given, other non-anchor points are forbidden from the short table.
The first and last points are always anchors.  An expected knee must be an
anchor or a selectable candidate, because an expected knee that is absent from
the short table cannot be reproduced.

When the true minimum exceeds `capacity`, the result has status
`"capacity_exceeded"`, keeps `solvable=True`, and returns both the true
minimum table and its passing `stations` receipt.  It never returns a smaller
table on which one receiver drifts.

### Point records

Measurements can also be supplied as records carrying their original ids:

```python
from kneed import select_short_table_from_points

points = [
    {"x": 0, "y": 0,  "id": "p0", "role": "anchor"},
    {"x": 1, "y": 9,  "id": "p1", "role": "candidate"},
    {"x": 2, "y": 11, "id": "p2", "role": "candidate"},
    {"x": 3, "y": 16, "id": "p3", "role": "candidate"},
    {"x": 4, "y": 17, "id": "p4", "role": "candidate"},
    {"x": 5, "y": 18, "id": "p5", "role": "candidate"},
    {"x": 6, "y": 20, "id": "p6", "role": "candidate"},
    {"x": 7, "y": 29, "id": "p7", "role": "anchor"},
]
result = select_short_table_from_points(points, [0.4, 1.15], capacity=6)
```

### Verification

`result.stations` is a library-level receipt: each entry contains the expected
and actual original id and `x`, plus a `passed` flag.  `verify_short_table()`
re-runs the same check for a short table you already have:

```python
from kneed import verify_short_table

receipt = verify_short_table(x, y, [0, 1, 2, 3, 4, 5, 7], [0.4, 1.15])
assert all(item.passed for item in receipt)
```

For small candidate sets, `exhaustive_short_table()` enumerates candidate
subsets with the original library and provides an independent reference.
Pass `cross_check=True` to `select_short_table()` to require the dynamic
programming optimum to agree with that brute-force reference.

## Command line

```bash
python -m kneed.short_table table.json --cross-check
```

```json
{
  "x": [0, 1, 2, 3, 4, 5, 6, 7],
  "y": [0, 9, 11, 16, 17, 18, 20, 29],
  "stations": [0.4, 1.15],
  "anchors": null,
  "candidates": null,
  "capacity": 6
}
```

The command prints JSON with the minimum count, selected original ids, the
station-by-station expected/actual receipt, and search metadata.  Exit status
is `0` when the minimum fits the capacity and `2` otherwise.

## How the minimum is computed

With the first and last points fixed, normalizing a subset does not change any
point's normalized difference value.  Only the sampled grid, local
maxima/minima, and the mean spacing depend on which points were kept.  For a
candidate total size `m`, the threshold offset is `S / (m - 1)`.

The selector runs an exact state dynamic program over mandatory anchors,
selectable points, and forbidden points.  The state stores the last two kept
points, whether threshold detection is active, the last local maximum, and
which receivers have already produced their confirmed result.  At each total
size it tries progressively larger tables, so the first feasible size is the
global minimum.  Equal-size tables are ordered by their original retained
point numbers.  The final subset is re-run through `KneeLocator` before it is
returned; no numerical refitting is used.

The state program never enumerates all optional-point subsets, so it also
handles a 3000-point shift table with up to 36 independently selectable
points.  A `None` expectation is enforced as a real empty result throughout
the search.
