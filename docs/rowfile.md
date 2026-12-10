# Reopening retained acceptance sheets

The `rows.rowfile` module reopens real retained pages (goods tag, appearance
and reweigh sheets) into confirmed physical records. It is meant for receiving
workflows where several items can share a batch name, appearance and weight,
but each physical occurrence still belongs to at most one confirmed record.

## Pages and rows

A `Page` represents one retained page; its rows describe the sheet, page, line
and original occurrence number of each physical entry. Plain mappings or
`rows.Table` rows are accepted too:

```python
from rows.rowfile import Page, reopen

pages = [
    Page("tag", "T1", [
        {"line": 1, "number": "T1-01", "entry_key": "A", "batch": "b1"},
    ]),
    Page("appearance", "L1", [
        {"line": 1, "number": "L1-01", "entry_key": "A", "batch": "b1"},
    ]),
    Page("reweigh", "W1", [
        {"line": 1, "number": "W1-01", "entry_key": "A", "batch": "b1"},
    ]),
]
```

## Signed slips

A historical signed slip permits one combination of original occurrence
numbers. Its `entry_key` is the existing inbound key. A formal `signature` and
an `identity` token are preserved on the restored record:

```python
from rows.rowfile import SignedIdentity, SignedSlip

slip = SignedSlip(
    entry_key="A",
    batch="b1",
    signature="FORMAL-SIGNATURE",
    identity="old-slip-identity",
    identities=[
        SignedIdentity("tag", "T1", 1, "T1-01"),
        SignedIdentity("appearance", "L1", 1, "L1-01"),
        SignedIdentity("reweigh", "W1", 1, "W1-01"),
    ],
)
result = reopen(pages, slips=[slip])
```

Flat slip mappings such as `{"entry_key": "A", "tag_number": "T1-01",
"appearance_number": "L1-01", "reweigh_number": "W1-01"}` are also accepted.

## Allowed numbers

When a retained row is missing its original number, an allowed-number list can
provide candidates. A single candidate may complete the record; several
candidates remain pending and are reported in `missing_originals` rather than
chosen silently:

```python
from rows.rowfile import AllowedNumber

allowlist = [
    AllowedNumber("reweigh", "W1-01", page="W1", line=1, entry_key="A", batch="b1"),
]
```

## Results

`reopen` returns a `ReopenResult` with separate collections:

- `records`: confirmed `ReconciledRecord` objects, each with exactly one
  origin per sheet and its formal signature.
- `pending`: complete legal `RecordAlternative` combinations that need review.
- `pending_cases`: the same ambiguity grouped by inbound key, with `common`
  origins and `non_common` parts kept apart.
- `conflicts` / `unsatisfied`: batches or slips that cannot be satisfied
  without reusing an occurrence, including the actual conflicting origins.
- `missing_originals`: rows that still lack a number and their candidates.

An occurrence number is physical identity. If the same original number appears
on two page copies laid out on different lines, it still cannot be used twice.

## Incremental use

`RowFile` keeps only the current uncertain rows in its working set. Once a
record is confirmed, its compact history (not its source pages) is retained,
so adding a confirmed area does not cause the whole area to be read or
re-sent:

```python
from rows.rowfile import RowFile

rowfile = RowFile(allowlist)
for page in pages:
    rowfile.add_page(page)
rowfile.add_slip(slip)
result = rowfile.reconcile()
record = result.records[0]
```

Withdrawal accepts only a genuine historical signed identity (or the exact
`SignedSlip` object that produced the record). A fabricated or altered slip is
ignored and never affects other delivered originals:

```python
rowfile.withdraw(slip)
```
