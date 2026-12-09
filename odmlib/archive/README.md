# `odmlib.archive` — Define-XML batch archive reconciliation

A streaming reconciliation desk for the GSB1109-PERSONAL-62357 scenario:
**two Define-XML contracts in one measurement batch**, two summaries of the
same measurement that must be reconciled under one real batch signature,
explicit-blank vs missing control items, same-named controls that must not
borrow another table's values, typed out-values with checkable clauses,
three clearly separated verdicts, scoped late signatures, and a targeted
correction path over 120,000 rows.

The package is stdlib-only at its core (exact `fractions.Fraction`
arithmetic, `xml.etree` contract extraction, streaming JSONL/CSV) and uses
the host `odmlib` Define-XML models as the standards integration point.
Generated contracts are verified to load with both
`XMLDefineLoader(model_package="define_2_0")` and `define_2_1`.

## Canonical case layout

```
case_dir/
  contracts/
    contract_a.xml        # Define-XML 2.0 contract
    contract_b.xml        # Define-XML 2.1 contract
  summaries.jsonl         # one summary row per line (ordered by batch_id)
  signatures.jsonl        # append-only batch signature ledger
  signature_corrections.jsonl   # optional late/replacement signatures
  case.json               # optional manifest: candidate_steps, expectations
```

`python -m odmlib.archive.cli demo --dir <dir>` generates the small
narrative case (10 rows) and reconciles it. `scripts/archive_benchmark.py`
generates the full 120,000-row case and runs the A/B/C experiment.

### Summary row fields

| Field | Meaning |
|---|---|
| `summary_id` / `row_id` | Stable row identity used by signature scopes |
| `batch_id` | The batch whose sign-off covers the row |
| `measurement_id` | Links the two summaries of one physical measurement (`null` for standalone control rows) |
| `contract_id` | Matches the contract file stem (`contract_a` / `contract_b`) |
| `define_version` | `"2.0"` / `"2.1"` (also detected from the XML) |
| `table_oid` | Actual `ItemGroupDef` OID (the table) |
| `item_ref` | Actual `ItemRef`/`ItemDef` OID — the only identity used for resolution |
| `item_name` | Display name; never used for lookup (same names can collide across tables) |
| `item_kind` | `"measurement"` or `"control"` |
| `raw_value` | Recorded token; `""` means **explicit blank**, `null`/absent means **not received** |
| `raw_range` | `[min, max]` possible raw-value range for this archive record |
| `conversion` | Approved linear relation `{conversion_id, factor, offset, approved, method_oid}`; `canonical = factor * raw + offset`, factors may be exact rationals such as `"1/18"` or `"-160/9"` |
| `candidate_step` | Optional grid quantum for multiple-candidate enumeration |

### Signature record fields

`signature_id`, `batch_id`, `signer`, `signed_at`/`signed_seq` (ordering),
`scope` (`{"all": true}` or `{"row_ids": [...]}` / `{"row_range": [n,m]}` /
`{"measurement_ids": [...]}`), `digest` (sha256 of the canonical JSON
concatenation of exactly the covered rows, with the
`gsb-archive-batch-signature-v1` domain prefix), `state`
(`active`/`superseded`/`revoked`), `replaces`.

A signature is **real and establishable** when its required fields are
present, its scope resolves to rows of its declared batch, and its digest
recomputes over those rows. Old records are never deleted; a late
signature only attributes rows inside its own scope.

## Verdicts

* `confirmed` — one common original value satisfies both summaries: exact
  agreement after the approved conversions, or a single grid point in the
  joint precision/range interval.
* `multiple_candidates` — the joint constraints admit ≥2 distinct common
  originals; every candidate is reported with exact and native numeric
  values.
* `no_common_explanation` — no admissible common value (unresolved ItemRef,
  unapproved conversion, range violation, disjoint feasible intervals, or
  a non-present summary).

Each output `ArchiveEntry` carries `numeric_type` (`integer`/`decimal`/
`text`), JSON-native `value`, exact `value_exact`, the `data_type` from the
Define contract, the conversion, the raw range, and `clause`/`clauses`
locators of the ItemRef/ItemDef (with source line), RangeCheck, Origin
document page and MethodDef conversion clause.

Batch verdicts are `conformant` (one valid signature covers the whole
batch), `conformant_scoped` (union of valid scoped signatures covers all
rows) or `non_conformant` (uncovered rows or only invalid signatures).

## API

```python
from odmlib.archive import (
    build_scenario, run_reconciliation, reconcile_in_memory,
    run_streaming, run_correction_experiment,
    load_define_contract, ContractIndex,
)

# File-based in-memory report (small/narrative cases)
report = run_reconciliation("<case_dir>")
print(report.status_counts())
for entry in report.entries:
    print(entry.summary_id, entry.numeric_type, entry.value, entry.clause["locator"])

# Direct in-memory call with plain dicts / DefineContract objects
report = reconcile_in_memory(contracts=[...], rows=[...], signatures=[...])

# Streaming full review with sharded outputs + byte-offset index
result = run_streaming("<case_dir>", "<out_dir>", state_dir="<state_dir>")

# Targeted correction: only the three corrected batches are re-read
result = run_streaming(
    "<case_dir>", "<out_inc>", state_dir="<state_full>",
    targeted_batches=["BATCH-STORY-CONFIRM", "BATCH-STORY-AMBIG", "BATCH-STORY-CONTRA"],
)

# End-to-end 120k experiment with equivalence + resource evidence
evidence = run_correction_experiment("<work_dir>", total_rows=120_000)
assert evidence["all_passed"]
```

CLI:

```bash
python -m odmlib.archive.cli demo  --dir /tmp/demo
python -m odmlib.archive.cli run   --case <case> --out <out>
python -m odmlib.archive.cli correct --case <case> --out <out-inc> --state <state> \
    --batches BATCH-STORY-CONFIRM,BATCH-STORY-AMBIG,BATCH-STORY-CONTRA
python -m odmlib.archive.cli bench  --rows 120000 --work <work>
python scripts/archive_benchmark.py --rows 120000 --save bench.json
```

## Efficiency contract

The full streaming pass records a byte range per batch in
`state/index.json`. The incremental correction seeks only the targeted
batches' ranges through `read_batch_ranges_jsonl` and reuses the other
batches' shards; outputs are deterministic concatenations of per-batch
shards, so incremental and fresh full-corrected output files are
byte-identical. `ReadMeter` reports actual fetched bytes/rows per source
category. The experiment asserts incremental row bytes `< 0.2 ×` full-review
row bytes and `tracemalloc` peak new allocation `≤ 64 MiB`.

## Tests

```bash
python -m pytest tests/test_archive_reconcile.py -q
GSB_ARCHIVE_FULL_BENCH=1 python -m pytest tests/test_archive_reconcile.py -q
```

The suite covers exact conversions, both Define versions loading in
odmlib, the three verdict classes, blank-vs-absent, the ControlFlag
collision guard, typed/claused entries, digest failures, scoped late
signing, in-memory dict/object APIs, and the medium-scale equivalence and
resource guards.
