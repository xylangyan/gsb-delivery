# Inventory import regression samples

Runnable regression samples for the inventory import group. They cover the
original incident receipt (GraphQL responses `A`, `B` and `C`), the round A
acceptance list and per-item discrepancy sheet, the interleaved round B
correction and replay, and the 50,000 item manifest with a single correction.

## Run

From the repository root:

```sh
.venv/bin/python -m pytest -q -o addopts= tests/inventory
```

The samples are self-contained: no external fixtures or services are needed.

## Layout

- `receipts.py`: the GraphQL receipt schema and the sample resolvers.
- `model.py`: acceptance lists, discrepancy sheets, import state, manifest.
- `test_receipts.py`: aliased `A`/`B`/`C` semantics, nullable `sku` input,
  pre-execution rejection.
- `test_interleaved_rounds.py`: round A sheet, duplicate receipt, round B
  recovery, list/sheet version agreement.
- `test_incremental_receipt.py`: incremental C delivery before the final
  receipt, shutdown mid-round, recovered round B state.
- `test_large_manifest.py`: one business change, one snapshot read per
  download, unaffected warehouses.

## Covered regressions

- `A` confirms an empty list; `B` is `[Item!]` and nulls on its failing first
  SKU; `C` is `[Item]`, keeps `null` for the failing first item and keeps the
  second item with a business `None` note.
- Both errors share one message; alias and actual index are preserved in
  `path`, in query order, for both receipt orderings.
- Nullable `sku` accepts one incoming object `{"sku": null}` as a valid
  one-element list.
- An invalid field name is rejected before execution, so no list is published
  and only the rejection record remains.
- The round A sheet confirms the `A` withdrawal, keeps `B` and marks the whole
  column incomplete, and itemizes `C` (R11 replenishment, R12 note correction).
- The round A C discrepancy can be delivered before the final receipt; the
  duplicate round A receipt causes no second withdrawal or correction while
  the original errors and delivered sheet remain inspectable.
- Round B accepts R12 then R11, corrects R11 from S11 to S21, keeps `B` on
  timeout, and publishes list and sheet at the same version.
- On a 50,000 item manifest, one download has one business change while the
  old snapshot is read once and the other warehouses still return results.
