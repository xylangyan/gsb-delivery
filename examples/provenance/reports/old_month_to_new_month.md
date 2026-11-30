# Cell reuse report

- Old notebook: `examples/provenance/notebooks/old_month.ipynb`
- New notebook: `examples/provenance/notebooks/new_month.ipynb`
- Old cells: 4
- New cells: 4

## Summary

| Retained cells | Recompute cells | Rejected cells | Retained outputs | Recompute outputs | Rejected outputs |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1 | 0 | 1 | 2 | 0 |

## Cell mapping

| Old index | Old id | New index | New id | Type | Status | Basis | Explanation |
| ---: | --- | ---: | --- | --- | --- | --- | --- |
| 0 | `intro` | 3 | `intro` | markdown | no_outputs | cell_id | matched by a cell id that is unique in both notebooks; non-code cells have no stored outputs to reuse |
| 1 | `dup-source` | 2 | `cell-x` | code | recompute | provenance | matched by unique provenance identity; cell source is unchanged; provenance record changed while the source identity stayed the same |
| 2 | `dup-source` | 1 | `cell-y` | code | retained | provenance | matched by unique provenance identity; cell source is unchanged; provenance record is unchanged |
| 3 | `notes` | 0 | `notes` | markdown | no_outputs | cell_id | matched by a cell id that is unique in both notebooks; non-code source changed; no outputs are affected; non-code cells have no stored outputs to reuse |

## Output decisions

| Old cell | New cell | Output index | Output type | Action | Explanation |
| ---: | ---: | ---: | --- | --- | --- |
| 1 | 2 | 0 | stream | recompute | stored output must be recomputed; cell source is unchanged; provenance record changed while the source identity stayed the same |
| 1 | 2 | 1 | execute_result | recompute | stored output must be recomputed; cell source is unchanged; provenance record changed while the source identity stayed the same |
| 2 | 1 | 0 | execute_result | retain | stored output is still valid |
