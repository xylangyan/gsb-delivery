# Reindex Ledger for Errata-Applied ASCII Batches

This module adds a **reindex ledger** to the tiktoken snapshot in this
workspace.  A batch of explanatory text is stored as ordinary ASCII raw
slices (`raw` segments) and single-byte repeat segments (`repeat` segments,
which may contain up to billions of bytes).  The errata sheet gives deletion
intervals in **original, zero-based, half-open byte coordinates** and insertion
slices anchored at original coordinates.  All edits are applied
**simultaneously relative to the original**.

The ledger is built from the ordinary tokenization (`Encoding.encode_ordinary`)
of the batch's registered tiktoken `Encoding` — its `pat_str` and
`mergeable_ranks` table; the batch uses no special tokens.

Canonical implementation: [`tiktoken/reindex_ledger.py`](tiktoken/reindex_ledger.py).
A top-level re-export package is provided as [`reindex_ledger/`](reindex_ledger/).
Tests: [`tests/test_reindex_ledger.py`](tests/test_reindex_ledger.py).

## Retention rule

Old token numbering starts at `0`.  An old token `k` (rank `r`, covering the
original byte interval `[a, b)`) is **retained** iff the edited stream contains
a new token `j` such that:

1. its token rank (id) is identical (`r`), and
2. its bytes are exactly the original group `O[a:b]` in the same order —
   i.e. its provenance is the single contiguous original interval `[a, b)`.

A new token that is merely spelled the same (same rank/bytes) but covers a
different original interval — for example an `aa` paired across a shifted
phase — is **not** a retained old token.  A token that mixes surviving
original bytes with inserted bytes (or spans a deleted gap) is reported with
its segment-by-segment provenance and never claims an old span.  Inserted
bytes keep their errata insertion id and slice offsets.

## Worked sample (the `aa`-only encoding)

The small encoding has all 256 single-byte tokens (rank = byte value) plus the
single extra token `aa` (rank 256); the pattern coalesces ASCII letters and
whitespace into maximal runs.  The original is 12 `a` bytes followed by `b`:

```
old tokens: aa aa aa aa aa aa b        # old indices 0..6, aa spans [0,2)..[10,12), b at [12,13)
```

* Delete the leftmost `a` (`[0,1)`) only: the edited text is `a`×11 + `b`,
  tokenized as `aa`×5 + `a` + `b`.  All six old `aa` tokens (`#0..#5`) are
  unreferenceable even though five new tokens are also named `aa`; only `b`
  (`#6 → #6`) survives.
* Apply **both** edits at once — delete `[0,1)` and insert one `a` before
  original byte `#6` (anchor `position=6`): the edited bytes are again
  `a`×12 + `b`, but the provenance at the junction differs.  The ledger
  answers:

| old token | original span | status | new index |
| --- | --- | --- | --- |
| `#0` `aa` | `[0,2)` | lost (`deletion`) | — |
| `#1` `aa` | `[2,4)` | lost (`realignment`) | — |
| `#2` `aa` | `[4,6)` | lost (`realignment`) | — |
| `#3` `aa` | `[6,8)` | **retained** | `3` |
| `#4` `aa` | `[8,10)` | **retained** | `4` |
| `#5` `aa` | `[10,12)` | **retained** | `5` |
| `#6` `b`  | `[12,13)` | **retained** | `6` |

New token `#2` is the rare junction token `aa` with provenance
`orig[5,6)` + `insertion#0 offset[0,1]` (original byte 5 paired with the
inserted `a`).  Every repeated `aa` pair elsewhere in the body is matched by
the same interval rule; the randomized oracle tests cover repeated bodies.

The second scenario in the task (an `a`-run with spaces entering/leaving at
the edit) is reproduced in
[`examples/space_boundary_task.json`](examples/space_boundary_task.json):
`a`×101 + space + `a`×100 with the space deleted.  The merged 201-`a` run
re-pairs from the left; the first 50 old `aa` tokens (`#0..#49`) survive, the
odd leftover `a` (`#50`) is consumed in a cross-deletion junction token
(new `#50`, sources `orig[100,101)` + `orig[102,103)`), the space token
(`#51`) is deleted, and all 50 `aa` tokens of the second run (`#52..#101`)
change phase and are lost as one equal-step group — the effect propagates
through the whole repeat rather than a fixed window around the edit.

## Manifest format

```json
{
  "encoding": {
    "name": "batch-encoding",
    "pat_str": "[A-Za-z]+|[ \\t\\r\\n\\v\\f]+|[^A-Za-z \\t\\r\\n\\v\\f]+",
    "ranks": { "<base64 of token bytes>": 0, "...": 256, "YWE=": 256 }
  },
  "batch": {
    "segments": [
      {"type": "repeat", "byte": "a", "count": 1000000000},
      {"type": "raw", "text": "b"}
    ]
  },
  "errata": {
    "deletions": [{"start": 0, "end": 1}],
    "insertions": [{"position": 6, "text": "a"}]
  },
  "queries": {"old": [3, 4, 5], "new": [2]},
  "include_groups": true,
  "include_mixed": true
}
```

Rank-table keys are standard base64 of the token bytes (the same convention
as tiktoken BPE files); an `ascii:` prefix is also accepted.  Raw segments
accept `text` (ASCII), `data` (latin-1 string) or `data_b64`.  Repeat
segments accept `byte` as an integer 0–255 or a one-character string.  A
registered encoding can be referenced with
`"encoding": {"encoding_name": "cl100k_base"}` (requires the BPE file to be
available to tiktoken).  Coordinates and all index ranges are zero-based
half-open intervals.

## Python API

```python
import tiktoken
from tiktoken.reindex_ledger import ReindexLedger, Batch, Segment, Errata, Deletion, Insertion

enc = tiktoken.Encoding(name="batch", pat_str=PAT, mergeable_ranks=ranks, special_tokens={})
batch = Batch([Segment.repeat(ord("a"), 10**9), Segment.raw(b"b")])
errata = Errata([Deletion(0, 1)], [Insertion(6, b"a")])
ledger = ReindexLedger(batch, errata, enc)

ledger.old_status(3)          # -> {retained: True, new_index: 3, original_span: [6,8], group: ...}
ledger.new_location(2)        # -> {rank, token_b64, sources: [orig/insert refs], retained_old}
ledger.retained_count()       # arithmetic, no token enumeration
ledger.mapping_groups_list()   # compact equal-step groups covering every old index
ledger.mixed_provenance()     # the few orig+insert / cross-gap tokens with segment sources
ledger.report(queries={"old": [0, 3], "new": [2]})
```

`ReindexLedger.from_manifest(path_or_dict)` and `ReindexLedger.from_json_file`
build the same object from the manifest above.  The already-issued old token
index list can be passed as `issued_old_ids=[...]` (or manifest key
`issued_old_tokens`); the ledger cross-checks it against the registered
encoding's ordinary tokenization and raises on disagreement.  The
`build_ledger(batch, errata, encoding, issued_old_ids=...)` factory and the
`Ledger` alias are also exported from both `tiktoken.reindex_ledger` and the
top-level `reindex_ledger` package.

## CLI

```bash
# Run a manifest and print the JSON ledger report
python -m reindex_ledger task.json --groups --mixed --count-retained \
    --old 3 --old 4 --new 2 --out ledger.json

# Built-in aa worked sample
python -m reindex_ledger --sample --groups --mixed

# Equivalent script wrapper
python scripts/reindex_ledger.py examples/sample_aa_task.json --groups
```

Committed example outputs:
[`examples/sample_aa_ledger.json`](examples/sample_aa_ledger.json) and
[`examples/space_boundary_ledger.json`](examples/space_boundary_ledger.json).

## How the billion-byte path stays linear in segments, not bytes

* The batch and edited stream are represented as ordered provenance runs
  (raw slices + repeat runs); edit construction is an interval/event merge
  over deletions and insertion anchors — it never walks repeat bytes.
* Regex chunk boundaries are found with the registered `pat_str`: small
  streams use the exact pattern over expanded bytes; huge streams use a
  one-character skeleton per repeat run and map a maximal-class match back to
  the whole run span.
* A uniform repeat is planned as arithmetic tile groups
  `(token length L, rank, count)`: the stable interior block comes from a
  bounded calibration run whose BPE is an exact mirror of tiktoken's heap
  merge; the bounded right closure is reduced exactly.  Token index `k` is
  resolved by division into its tile group.
* The old/new token interval grids are joined at group granularity (a merge
  sweep over tile runs with phase alignment), emitting compact
  `MappingGroup`s; retained counts are sums of group counts.  Junction tokens
  that cross run/edit boundaries are the only explicit per-token records.
* Short materialized chunks are tokenized with the registered Rust engine
  (`CoreBPE.encode_single_piece` + decoded token bytes for spans), and the
  test suite cross-checks the compressed ledger against full expansion plus
  `encode_ordinary` on hundreds of randomized small batches and on uniform
  runs up to 120k bytes.

Verification: `pytest tests/test_reindex_ledger.py -q` (34 tests).  The
1e9-byte case is run with `REINDEX_RUN_BILLION=1`; it builds the ledger in
well under a second and resolves arbitrary indices arithmetically.
