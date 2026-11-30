# Provenance example

This example shows how to compare two monthly notebooks without executing
either one.  It uses only synthetic data.

```bash
python examples/provenance/make_examples.py
python -m nbformat.provenance \
    examples/provenance/notebooks/old_month.ipynb \
    examples/provenance/notebooks/new_month.ipynb \
    --json reports/month.json \
    --markdown reports/month.md

python -m nbformat.provenance \
    examples/provenance/notebooks/ambiguous_old.ipynb \
    examples/provenance/notebooks/ambiguous_new.ipynb \
    --json reports/ambiguous.json \
    --markdown reports/ambiguous.md
```

## What the monthly pair demonstrates

The old notebook has two code cells with identical source and the same
(non-unique) id, `dup-source`.  The only difference is
`metadata.provenance.source_id`: one cell reads source `X`, the other source
`Y`.

The new notebook reorders the cells, gives both a fresh unique id, and
changes only the `X` provenance record (`revision` and `checksum`).  The
report therefore:

- maps `Y` by provenance, keeps its single stored output, and reports
  `retained`;
- maps `X` by provenance, marks both of its stored outputs (a stream and an
  execute result) `recompute`, and shows the changed provenance fields;
- maps the markdown cells by id and reports `no_outputs`, even though one is
  reflowed and moved to a different position;
- ignores notebook-level and language-version metadata differences.

## What the ambiguous pair demonstrates

Both old cells have the same source, the same non-unique id (`copied`), and no
provenance record.  Their stored outputs differ.  Neither new cell carries
identity evidence either, so the report rejects both old outputs with
`ambiguous_identical_content`, `old_cell_id_duplicate`, and
`no_provenance_evidence`.  A content match alone never authorizes a cache
claim.

## Report fields

- `summary`: counts of cell decisions and output actions.
- `mappings`: one row per old or new cell, with old/new index, id, type,
  match basis, status, reasons, and output decisions.
- `content_groups`: content-only candidates, labelled `ambiguous` when more
  than one cell shares the same text.
- `provenance_changes`: per-field audit of what changed between the old and
  new provenance records.
- `unmatched_old` / `unmatched_new`: cells with no counterpart.

The Markdown report contains the same mapping and output-decision tables in a
form suitable for review.
