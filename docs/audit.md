# Offline Record Audit

The line-oriented parsers read one physical line per record. Old fixed-width
volumes are not always that regular: a record may be followed by no line
break, and a negative-width skip field may legitimately contain LF or CRLF
bytes. Reading those files line by line can split a valid record in half.

`audit_records()` audits the raw bytes instead. It never depends on physical
line boundaries.

## Inputs

* Raw bytes, a binary stream, or an iterable of byte chunks. Chunks are joined
  before auditing, so a real CRLF may be split across two chunks.
* Exactly one existing layout, in any form accepted by the parsers.
* An approved start offset (inclusive) and end offset (exclusive).
* The record numbers that must appear, in ledger order.
* A small list of approved byte ranges that may be skipped only as whole
  segments.

## Record Rules

* Every record starts at its own start offset and consumes exactly the layout
  width, including negative-width skip fields.
* After a record come no separator, one LF, or one CRLF.
* Newlines inside a record are ordinary record bytes.
* Every other raw byte must be explained by an actual record or by one whole
  approved skip segment.
* Field values are converted with the existing layout converters.

## Accepted and Suspicious Records

Every complete reading of the window is considered. A ledger record is posted
directly only if **all** readings give it the same raw byte range and the same
converted field values. If a record can be read from more than one real
range, it is listed as suspicious with every possible range.

```python
from fixwidth import audit_records

layout = [
    (-1, 'str', 'padding'),
    (2, 'int', 'row_id'),
]

result = audit_records(
    b'X01\n222Z23', layout, 0, 10, ['01', '22', '23']
)

for record in result.accepted:
    print(record.expected, record.byte_range, record.fields)
```

Here `X01` is followed by one LF and then `222Z23`. The LF can be read as the
separator after `01`, or as the first raw byte of `22`; both locally read 22.
Only the separator reading continues to `23`, so all three records have one
complete reading and are posted.

```python
result = audit_records(
    b'X24Y24', layout, 0, 6, ['24'], skips=[(0, 3), (3, 6)]
)

for record in result.suspicious:
    print(record.expected, record.possible_ranges)
# 24 ((0, 3), (3, 6))
```

Both three-byte pieces display 24, so the same displayed number is not enough
to post the record. Both real ranges are reported.

## When No Reading Works

If no reading explains the whole window, `result.ok` is `False` and
`result.failure` identifies either the expected record number that cannot be
matched or the approved skip segment that blocks the reading.

```python
result = audit_records(b'X01\n222Z23', layout, 0, 10, ['01', '22', '99'])

print(result.failure.expected)      # '99'
print(result.failure.ledger_index)  # 2
print(result.failure.message)
```

## Result Shape

* `ok` / `complete`: at least one reading explains the window.
* `accepted`: records with one agreed range and field result.
* `suspicious`: records with more than one real range.
* `reading_count`: number of complete readings. Counting uses a state graph,
  so many local ambiguities are not expanded into every combination.
* `failure`: `None`, or an `AuditFailure` with `reason`, `expected`,
  `ledger_index`, `position`, and `skip_segment`.

Aliases are provided for common spellings: `posted` for `accepted`,
`ambiguous` for `suspicious`, `possible_ranges` for candidate ranges, and
`error` for `failure`.

## Command Line

The normal line-oriented CLI is unchanged. The audit is available as a
subcommand:

```bash
pyfixwidth audit example/data.layout example/data1.txt \
  --start 0 --end 300 --expected 100001,100002,100003
```

Use `--skip START:END` repeatedly for approved whole-segment skips. The
command writes a JSON report and exits non-zero when no reading explains the
window.
