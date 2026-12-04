# Query Index (optional local index for `getByQuery`)

`JsonDatabase.getByQuery` always re-reads and parses the whole JSON file and
scans every row.  For ledgers that are queried repeatedly by the same field
values, PysonDB ships an **opt-in, on-disk query index**.

The index is a small JSON file stored next to the database
(`<db>.json.query-index.json`).  It is never enabled unless you ask for it;
without it every read and write follows the original code path exactly.

## Enabling the index

```python
from pysondb import getDb

# Option 1: turn it on when opening the database
db = getDb("ledger.json", query_index=True)

# Option 2: keep the classic constructor and opt in later
db = getDb("ledger.json")
index = db.enable_query_index()          # also available as db.create_index()

# Option 3: use the index standalone against an existing database file
from pysondb import QueryIndex
index = QueryIndex("ledger.json")       # or QueryIndex(db)
```

When the database is opened with the index enabled, all writes through that
instance (`add`, `addMany`, `updateById`, `updateByQuery`, `deleteById`,
`deleteAll`) maintain the index incrementally.  `getByQuery` then uses the
index by default:

```python
db.getByQuery({"x": 1})                  # indexed, same result as the plain scan
db.getByQuery({"x": 1}, use_index=False) # force the legacy full-file scan
db.getByQuery({"x": 1}, index=True)      # per-call opt-in on a plain database
```

You can restrict the index to hot fields with `index_fields=["x", "sku"]`;
queries touching any other field transparently fall back to the plain scan.

## What the index guarantees

- **Identical answers.** Indexed results contain exactly the same records in
  the same order as `getByQuery`.  Candidate ids come from posting lists kept
  in row order, and every candidate is still checked with the original
  predicate `field in record and record[field] == query[field]`.
- **Python equality semantics.** Index keys reproduce Python's usual `==` for
  JSON values: `True == 1 == 1.0` (and `False == 0 == 0.0`), dictionaries are
  compared independent of key order, and arrays are order sensitive.  Nested
  arrays/objects are handled recursively, including `1` versus `True` inside
  an array.
- **Missing field versus `null`.** An explicit JSON `null` is its own value
  bucket; a record that does not contain the field is tracked in a separate
  missing list and can never match `{"field": None}` (the original query also
  requires the key to be present).
- **Duplicate values are not collapsed.** Posting lists store every record id
  in row order; deleting the first row shifts order but the surviving original
  records are all returned.

## Versioning and stale indexes

The index records a signature of the database file it was built from
(sha256, size, mtime) plus an index format version and a checksum of its
payload.  Before serving a query the signature is verified:

- A write performed by a **plain** `JsonDatabase` instance, another process,
  or an external editor changes the database signature; the index that did
  not run that write is detected as stale and **rebuilt from the real
  database** before results are returned.
- An index copied from another database, an unknown format version, a
  checksum mismatch or a truncated/corrupt index is rejected and rebuilt.
  A wrong-version index can never filter actual records.

## Recovery after an interrupted update

Index persistence is atomic: the payload is written to
`<index>.tmp`, fsynced and renamed with `os.replace`, so an interruption
leaves either the previous complete index or a repairable one.  On the next
query the index is validated and automatically rebuilt when needed.  You can
also run recovery explicitly:

```python
status = index.recover()
# {"recovered": True, "reason": "index_corrupt", "removed_temp": [...], "records": 5}
```

`recover()` removes leftover `*.tmp` files and rebuilds a missing, corrupt,
wrong-version or stale index.

## Small corrections need no full rebuild

`updateById` / `updateByQuery` apply confirmed corrections to the affected
posting lists only (remove the id from the old value buckets, insert it into
the new ones, keep row order).  The whole database is not rescanned for a
small correction; `index.rebuild_count` stays at the initial build while
`index.incremental_count` grows.

## Versioned result tickets

A ticket is a small, checksummed JSON snapshot of one query answer plus the
database version it was produced against.  It is useful when a result must be
re-read later even after the ledger changed:

```python
ticket = db.issue_query_ticket({"x": 1}, "old_result_ticket.json")
db.updateById(3, {"x": 2})               # correction
current = db.getByQuery({"x": 1})        # current version: rows 1, 2
from pysondb import read_ticket
old = read_ticket("old_result_ticket.json")  # old version: rows 1, 2, 3
old["records"]                           # the exact old values and order
```

Tampered or malformed tickets raise `pysondb.TicketError`.

## Verification

The repository ships an acceptance suite covering the five-ledger
`true/1/1.0/null/missing` case, deep key-order/array semantics, tickets,
delete/shift, stale and foreign indexes, interrupted-update recovery,
incremental updates and a randomized differential comparison against the
plain scan:

```bash
.venv/bin/python -m pytest tests/test_query_index.py -v
make test   # collects tests/tests_query_index.py via the tests/tests_*.py glob
```

A standalone script runs the same scenarios and writes a small comparison
JSON (`query_index_check.json`) with reference vs indexed ids, values and
order for every case:

```bash
.venv/bin/python scripts/query_index_check.py --out query_index_check.json
```
