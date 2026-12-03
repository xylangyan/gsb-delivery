# profarchive

Versioned, correction-aware archive built directly on the gprof2dot data
model.  It keeps the two raw columns gprof2dot works from:

- one **self-time cell** per function;
- one **call count per ordered pair of real functions**.

Correction sheets are stored separately and applied on top of immutable
snapshots, so every signed version stays queryable with its original ratios
and pruning results.

## Semantics

All derived numbers are produced by the *current* gprof2dot pipeline, with no
reimplementation of the math:

- `Profile.find_cycles` (Tarjan SCC) for cycles;
- `Profile.call_ratios` for external-entry apportioning;
- `Profile.integrate` for the Graham cycle integration;
- normalization relative to the whole profile total;
- `Profile.prune` for the node/edge thresholds.

Rules specific to the archive:

- a self-time cell with no call path is still counted in the denominator;
- an edge corrected to zero **ceases to exist** and can never form a cycle;
- inputs must have a positive total self time;
- correction values are complete integers (final cell values, not deltas).

Recomputation is **component scoped**.  A query for one function or arrow
integrates only its weakly connected component; a correction that only changes
the whole-profile denominator (an isolated self-time cell) is reflected at
query time without rebuilding any other component.  Graph-wide work (DOT
generation, pruning, full cycle listing) uses the full build.

## Command line

```sh
# 1. Archive a native gprof2dot profile (or a raw JSON snapshot).
python -m profarchive ingest ARCHIVE tests/callgrind/issue35.callgrind \
    --native-format callgrind --label week0

# 2. Store correction sheets (see schema below).
python -m profarchive correction ARCHIVE fix.json --label fix1

# 3. Freeze a snapshot plus an ordered list of sheets into a version.
python -m profarchive commit ARCHIVE --snapshot snap-0001
python -m profarchive commit ARCHIVE --snapshot snap-0001 --corrections corr-0001

# 4. Query functions, arrows and threshold-based pruning of any version.
python -m profarchive query ARCHIVE 2 \
    --function P --edge 'P->A' --node-threshold 0.3 --edge-threshold 0.0

# 5. Inspect the raw counts behind an old/new ratio difference.
python -m profarchive diff ARCHIVE 1 2

# 6. Emit an ordinary gprof2dot DOT graph, or cross-check the builds.
python -m profarchive graph ARCHIVE 2 > graph.dot
python -m profarchive check ARCHIVE 2
```

## Raw snapshot schema

```json
{
  "format": "profarchive-raw/1",
  "total": 10,
  "self_time": [{"id": "A", "self_time": 3}],
  "edges": [{"caller": "P", "callee": "A", "calls": 1}]
}
```

## Correction sheet schema

```json
{
  "note": "drop B->A and add isolated R",
  "self_time": [{"id": "R", "self_time": 10}],
  "edges": [{"caller": "B", "callee": "A", "calls": 0}]
}
```

Absent cells are untouched.  A zero edge removes the arrow; a zero self-time
cell zeroes that function's self time.

## Supported native inputs

Any gprof2dot format whose parser drives `call_ratios`/`integrate` from
self-time cells and per-pair counts is supported and round-trips exactly
(json, callgrind, collapse, perf, dtrace, hprof, prof, sysprof, xperf and
similar).  Formats carrying precomputed cumulative times (notably pstats) are
rejected because they cannot be rebuilt from the two archived columns.
