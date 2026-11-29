# porecheck — through-pore intake check

Decides, at warehousing, whether two faces of a piece are joined by a
through pore, using only what survives of the originals: coarse MRC count
blocks (each cell records how many of its covered fine voxels are pores),
side fine-scan blocks, and coarse scans with a different origin.
Connectivity is face-sharing only — never through edges or corners.

## Model

- `porecheck.model.Block` — one registered original: entity id, kind
  (`coarse`/`fine`), scan origin in lab fine voxels, axis permutation
  (`axes`), per-cell fine coverage (`cell_shape`) and an optional
  fine-grained `coverage` mask so obliquely cut edge cells only count over
  their registered region. Placement always uses the registered origin and
  axes — never the array index — so a side scan with swapped rows/columns
  that starts in the middle lands in the middle.
- `porecheck.model.Lattice` — assembles blocks into the lab fine grid:
  determined voxels plus per-cell count constraints.
- `porecheck.solve.evaluate` — enumerates every filling consistent with
  the registry and returns a `Verdict`:
  - `connected` — every consistent filling percolates. If the fillings
    share no single fine path, `common_path` is `None` and the distinction
    is kept in the verdict note.
  - `not_connected` — no consistent filling percolates.
  - `insufficient` — both kinds occur; file witnesses.
  - `inconsistent` — registry counts clash.

## Witnesses (insufficient material)

`porecheck.witness.write_witness` files one witness per case (percolating
/ non-percolating), not one per filling. Large pieces usually miss only
thin segments, so a witness covers only the bounding box of the
undetermined voxels — never a full re-write of the volume. Each witness is
a real MRC file (openable with `mrcfile.open`; box origin in
`nxstart`/`nystart`/`nzstart`, provenance in the labels) plus a JSON
sidecar listing every fill and which registered originals speak for each
fine cell, for duty review. `verify_witness` reloads the MRC with mrcfile,
rebuilds the full lab filling and checks every original coarse count and
determined fine cell back.

## Demo

```
python -m porecheck.small_sample
```

runs the thin one-layer sample through its three intake stages and writes
witnesses to `outputs/`. Tests: `python -m pytest porecheck`.
