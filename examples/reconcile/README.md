Example: hand-over reconciliation
=================================

`build_example.py` generates `old.ods`, an original workbook whose two
time cells were both written through pyexcel-ods3 and therefore both
carry the ODS type `time`.

Run the example:

```bash
python build_example.py
python -m pyexcel_ods3.reconcile handover.json
```

The spec says:

- order `A` has the raw cells `PT01H00M00S` and `PT02H00M00S` and both
  older column orders are approved;
- order `B` is already confirmed as start-then-duration and occupies
  `00:00-02:00` on machine `M1`;
- the lookup target is `A`.

`A` alone is ambiguous (`01:00-03:00` or `02:00-03:00`).  Together with
`B`, only the second interval survives, so `A` is released as
`02:00-03:00` with its physical cells and layout in the JSON output.
Witness files are written to `witnesses/` and reopened during writing.
