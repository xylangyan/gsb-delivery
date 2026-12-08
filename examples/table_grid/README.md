# Table-grid handover example

Runnable demonstration of the grid-faithful table capability added to
`html2text`.  The scenario mirrors the handover requirement: merged web
tables carried at their original grid positions, several groups on one
page, spans legally reaching group tails, pipes inside code cells, empty
and missing slots, and body text around the tables.

## Files

- `handover.html` — the source web page (two table groups plus surrounding text).
- `build_handover.py` — regenerates every artifact below with the installed code.
- `handover.md` — default grid-faithful Markdown (pad switch off).
- `handover_padded.md` — same conversion with `--pad-tables` width padding on.
- `handover_grid.json` — full grid data: every cell's text, span, state and
  original HTML source location (`line`/`column_offset`/`offset`).
- `handover_windows.json` — scattered small windows and point queries in
  different orders; each merged body appears once and covered slots reference
  their source.
- `benchmark_scale.py` — scale/memory/speed gate: 3 groups × 701 × 200 =
  420,600 logical cells, coordinate-by-coordinate oracle check, query-phase
  tracemalloc peak must be below 48 MiB, and window reorganization must be at
  least 4× faster than rebuilding the whole table per query.

## Commands

```bash
# Regenerate the artifacts
python examples/table_grid/build_handover.py

# Quantitative gates (exits non-zero on failure)
python examples/table_grid/benchmark_scale.py

# Markdown through the CLI (default grid mode; add --pad-tables for width)
python -m html2text examples/table_grid/handover.html

# Position data and small windows through the CLI
python -m html2text --grid-json examples/table_grid/handover.html
python -m html2text --grid-window 3,0,3,1 --grid-table 1 \
    examples/table_grid/handover.html
python -m html2text --grid-point 1,0 --grid-table 0 \
    examples/table_grid/handover.html

# Legacy streaming table output is still available
python -m html2text --no-grid-tables examples/table_grid/handover.html
```

The behavioral and gate tests live in `test/test_table_grid.py` and run with
the rest of the suite:

```bash
pytest test/
```
