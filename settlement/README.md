# Settlement migration package

The settlement store is moving from whole cents (`分`) to thousandths of a
yuan.  This package keeps both interfaces readable from the same published
snapshot.

## Amounts

`Amount` keeps the exact `Decimal`, its declared scale and where it came from.
Four zero/missing states remain distinct:

| Source | `AmountState` | `value` |
| --- | --- | --- |
| integer `0` | `integer_zero` | `Decimal("0")` |
| `0.000` | `decimal_zero` | `Decimal("0.000")` |
| SQL `NULL` | `sql_null` | `None` |
| column absent from the row | `missing_column` | `None` |

`Amount.from_row(value, column_present=False)` models a missing column.
`Amount.from_row(None)` models SQL `NULL`.  `Amount.exact_cents()` returns
`None` for `0.005`; it never silently rounds.

## Batches

`Batch.from_values()` builds original lines, the official total, optional
pending reasons and optional authorization groups.  `Batch.legacy_view()`
renders the whole-cent interface:

- A line that is exactly representable in cents is shown in cents.
- A line such as `0.005` without an authorization is never rounded.  It stays
  pending with its reason, and the batch is not reported complete.
- `Authorization.for_group()` authorizes a group of original lines as one
  delivery.  A pair of `0.005` lines authorized as one cent yields one group
  receipt pointing at both originals; the group total is one cent, not two.
- `Batch.new_view()` keeps the original values and declared scales.

## Downloads

`SettlementStore.publish()` snapshots a batch as an immutable version.
`issue_download()` pins a credential to one version.  `page()` and
`iter_pages()` materialise pages lazily and always use the credential's
version, even if a newer snapshot has been published since.  Reopening the
same credential returns the same version, total and pages.

`Publisher.recover()` completes an interrupted publication without moving an
existing credential.  Legacy group conversions are stored once per credential,
so replaying recovery never converts the same authorization twice.

## Large handoffs

`SettlementStore.audit()` re-checks an official total by streaming every line
of one version.  `iter_pages()` and `read_all()` yield lazily; a hundred
thousand lines can be handed over without retaining the whole batch on the
reader side.

## Try it

```sh
python -m settlement.demo
```

## Tests

```sh
pytest -q tests/test_settlement.py
```
