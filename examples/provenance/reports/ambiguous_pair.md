# Cell reuse report

- Old notebook: `examples/provenance/notebooks/ambiguous_old.ipynb`
- New notebook: `examples/provenance/notebooks/ambiguous_new.ipynb`
- Old cells: 2
- New cells: 2

## Summary

| Retained cells | Recompute cells | Rejected cells | Retained outputs | Recompute outputs | Rejected outputs |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 0 | 2 | 0 | 0 | 2 |

## Cell mapping

| Old index | Old id | New index | New id | Type | Status | Basis | Explanation |
| ---: | --- | ---: | --- | --- | --- | --- | --- |
| 0 | `copied` |  | *(none)* | code | rejected |  | several cells share the same source and there is no identity evidence; the old cell id is not unique; there is no provenance evidence |
| 1 | `copied` |  | *(none)* | code | rejected |  | several cells share the same source and there is no identity evidence; the old cell id is not unique; there is no provenance evidence |
|  | *(none)* | 0 | `new-a` | code | unmatched |  | several cells share the same source and there is no identity evidence; new cell has no old counterpart; there is no provenance evidence |
|  | *(none)* | 1 | `new-b` | code | unmatched |  | several cells share the same source and there is no identity evidence; new cell has no old counterpart; there is no provenance evidence |

## Output decisions

| Old cell | New cell | Output index | Output type | Action | Explanation |
| ---: | ---: | ---: | --- | --- | --- |
| 0 |  | 0 | execute_result | reject | stored output cannot be carried over; several cells share the same source and there is no identity evidence; the old cell id is not unique; there is no provenance evidence |
| 1 |  | 0 | execute_result | reject | stored output cannot be carried over; several cells share the same source and there is no identity evidence; the old cell id is not unique; there is no provenance evidence |

## Content-only candidates

- `code` digest `sha256:3696a93c6cbc4ea1...`: old indices [0, 1], new indices [0, 1] -> ambiguous
