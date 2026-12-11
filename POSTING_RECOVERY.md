# Posting Recovery

This directory contains an isolated, transactional recovery implementation
for the batch-posting incident described by the task: one posting consists of
one batch header and two detail lines, all committed in one database
transaction.

The implementation is backend-neutral. The tested reference backend uses
SQLite with real file-backed connections, threads, WAL snapshots, and
injected `COMMIT` failures. A PyMySQL/MySQL adapter is provided for production
use.

## Core invariants

- `request_key` / receipt key is the unique idempotency identity of a request.
- `batch_no` is only a displayed business number and may be reused by another
  request. It is not unique and must not be used to confirm a receipt.
- Header, details, and receipt are inserted and committed atomically.
- A key query returns either `ABSENT` with zero facts or `COMPLETE` with all
  three facts. A corrupted partial aggregate raises
  `IncompletePostingError` instead of returning a half posting.
- A failure around `COMMIT` raises `CommitOutcomeUnknown`; it never proves
  that the transaction rolled back.
- Recovery first reads the authoritative primary through a fresh connection.
  An existing key always returns its original receipt.
- A missing key is reconstructed only with the original request payload and is
  inserted once. Concurrent losers re-read the winning receipt.
- Replica observations are stored separately as pending verification records.
  A lagging replica's absent result is evidence to verify, never permission to
  submit a replacement.

## Run the isolated story

From the repository root:

```sh
.venv/bin/python -m posting_recovery.scenario
```

The command creates a temporary SQLite database, injects the two observed
interruption modes, and prints a JSON report containing:

- the client-side `CommitOutcomeUnknown` errors for samples `P` and `Q`;
- the primary-visible state immediately after each interruption (`P=3` facts,
  `Q=0` facts);
- the retained lagging-replica observation for `P` at zero facts;
- concurrent recovery outcomes and the single effective `Q` submission;
- repeated recovery counts and final database counts;
- the two postings that share the same displayed batch number;
- replica verification after reading the primary.

Run the focused regression tests:

```sh
.venv/bin/python -m pytest -q tests/test_posting_recovery.py
ruff check posting_recovery/__init__.py posting_recovery/errors.py \
  posting_recovery/models.py posting_recovery/schema.py posting_recovery/store.py \
  posting_recovery/service.py posting_recovery/mysql_store.py \
  posting_recovery/simulation.py posting_recovery/scenario.py \
  tests/test_posting_recovery.py
ruff format --check posting_recovery tests/test_posting_recovery.py
```

## Programming API

```python
from posting_recovery import (
    BatchPostingRequest,
    DetailLine,
    PostingRecoveryService,
    SqlitePostingStore,
)

store = SqlitePostingStore("posting.db")
store.initialize()
service = PostingRecoveryService(store)

request = BatchPostingRequest(
    request_key="receipt-key-P",
    batch_no="BATCH-20261212-001",
    details=(
        DetailLine(line_no=1, item_code="SKU-001", quantity=2),
        DetailLine(line_no=2, item_code="SKU-002", quantity=3),
    ),
    batch_quantity=5,
)

try:
    receipt = service.submit(request)
except Exception as exc:
    # CommitOutcomeUnknown means the COMMIT result is uncertain.
    recovery = service.recover("receipt-key-P", request, actor="on-call")
    receipt = recovery.receipt
```

For a key that is already verified, recovery is idempotent:

```python
result = service.query_posting("receipt-key-P")
print(result.status, result.fact_count)  # COMPLETE 3 or ABSENT 0

recovery = service.recover("receipt-key-P", request)
assert recovery.created is False
```

For the old same-number incident, query by the unique key and list all
postings that share the display label:

```python
old = service.query_posting("old-request-key")
new = service.query_posting("new-request-key")
same_batch = service.query_by_batch_no("BATCH-DISPLAY-SAME-001")
assert [item.request_key for item in same_batch] == [
    "old-request-key",
    "new-request-key",
]
```

Record and verify a lagging replica read without letting it drive recovery:

```python
observation = service.observe_replica(
    replica_id="replica-1",
    request_key="receipt-key-P",
    observed_fact_count=0,
    lagging=True,
    observed_summary="stale snapshot",
)
verified = service.verify_replica_observation(observation.observation_id)
```

## MySQL/PyMySQL

The same service works with `MySQLPostingStore`:

```python
from posting_recovery.mysql_store import MySQLPostingStore

store = MySQLPostingStore.from_dsn(
    "mysql://user:password@127.0.0.1:3306/ledger?charset=utf8mb4"
)
store.initialize()
service = PostingRecoveryService(store)
```

The schema uses `InnoDB`, `utf8mb4`, a primary key on `request_key`, foreign
keys from header/details to receipts, and a non-unique index on `batch_no`.
Concurrent first recoveries are serialized by the receipt primary key and
InnoDB duplicate-key locking; the service handles the losing transaction by
reading the committed winner.

## Operational recovery procedure

1. Preserve the client error and the submission receipt key. A connection drop
   near `COMMIT` is an unknown outcome, not a confirmed rollback.
2. Open a new connection to the primary and call `query_posting(key)`.
3. If the result is `COMPLETE`, return its existing receipt and record the
   recovery event as `EXISTING_COMMITTED`. Do not insert another posting.
4. If the result is `ABSENT`, pass the original immutable request payload to
   `recover(key, request)`. The database transaction inserts the receipt,
   header, and both details together.
5. If concurrent recovery returns `RACE_EXISTING`, use the winner receipt.
   `recovery_statistics().effective_submissions` counts only successful
   `SUBMITTED` recovery events and must reconcile with one receipt per key.
6. Keep any replica observation in `PENDING_VERIFICATION` until the primary
   check completes. The original zero-fact observation remains stored even
   after verification changes its status.
7. Never deduplicate or confirm by `batch_no` alone. Use `request_key`; a
   batch number can belong to multiple independent requests.
