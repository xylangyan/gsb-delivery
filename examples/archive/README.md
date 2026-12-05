# Bench archive example

This directory is a worked instance of the sign-off archive built by
`vcd.archive`.  The VCD original, `bench.vcd`, is read only.

Inputs:

- `bench.alpha[1:0]`, `bench.beta[1:0]`, `bench.gamma[2:0]`
- At time 0, alpha and beta both read `b10`; gamma reads `b110`.
- At time 10, alpha reads `b01`, beta reads `b01`, gamma reads `b010`.

Sign-off rules:

| lane  | approved orders | verified samples |
|-------|-----------------|------------------|
| alpha | fixed MSB `(1,0)`, cost 0 | `BOOT` at t0 |
| beta  | `(1,0)` cost 0, `(0,1)` cost 1 | `RUN` at t0, `IDLE` at t10 |
| gamma | fixed MSB `(2,1,0)`, cost 0 | `MODE_A` at t10 |

Output:

- `archive.gtkw` — GTKWave save file with one combined trace per lane, a
  relative `[dumpfile]`, and a single shared text filter `archive.xlate`.
- `archive.xlate` — the text translation filter shared by all traces.
- `archive.json` — provenance: chosen orders, approval rows, cost, and the
  original source bits behind every verified sample.

Key decisions:

- Alpha's `BOOT` displays `10`, so beta must swap its source bits to display
  `01`.  The save file records beta as `(0)bench.beta[1:0] (1)bench.beta[1:0]`,
  making the original second bit beta's high bit.  This is the only feasible
  assignment and costs 1.
- Beta's t10 sample has original bits `(0,1)`, which after the swap also
  displays `10`.  `10` already belongs to alpha's `BOOT`, so `IDLE` is emitted
  as the unfiltered `beta_actual_10` trace with no shared-table entry.
- Gamma's `010` occupies three display columns, so it is a distinct key from
  the two-bit `10` even though both share `bench:`, and both keys appear in the
  filter.

Regenerate with:

```bash
python examples/archive/build_archive.py
```
