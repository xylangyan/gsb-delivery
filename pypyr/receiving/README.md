# Receiving ledger

Durable, local work-order receiving driven by pypyr pipelines. All state is
files under one root, so a crashed or reopened run resumes from the same
journals.

## Identity and state

- A formal receipt is looked up by `(work order, step)`, never by display
  material. Two receipts with identical material stay separate pieces when
  their identities differ.
- `completion` is the only receipt kind that settles a step. `attempt` is a
  try, `skip` is a deliberate bypass, `withdrawal` retires a branch group.
  Attempts and skips stay visible but leave the step not done.
- A repeated formal receipt (same id and same content) is a no-op. The same
  content under a new id is rejected as already applied, so a restart cannot
  process a piece twice. Reusing an id for different content is an error.
- Journals are fsynced per line before the step returns, so an acknowledged
  receipt survives a crash after the ack but before outer confirmation.

## Journals

| File | Contents |
| --- | --- |
| `receipts.jsonl` | Formal completion, skip and withdrawal records, ordered by sequence. |
| `attempts.jsonl` | Try-level records. Never settle a step. |
| `accounts.jsonl` | Published ledgers, one per work order revision. |
| `readiness.jsonl` | Readiness snapshots, including blocked attempts. |
| `downstream.jsonl` | Ledgers that reference a work-order revision. |
| `work_orders.json` | Approved work-order spec. |

Peak memory is bounded by active identities. Only the newest
`live_attempt_limit` attempts per identity are hot, and attempts never enter
the global id map. A 10x longer attempt history costs no 10x memory.

## Work order spec

```yaml
work_orders:
  WO-42:
    branches:
      A:
        required_receipts: [receive, check]
        fields: [lot, qty]
        nullable_fields: [note]      # explicit null may count as present
      B:
        required_receipts: [check]
        fields: [lot, qty]
    required_fields: [lot, qty]      # every live branch must approve these
    withdrawal_groups:
      GB: [B]                        # withdrawing GB retires only B
```

## Publish gates

A ledger publishes only when all of these hold:

1. every live branch has a live completion for every required receipt;
2. every live branch approves every `required_fields` entry and supplies it;
3. a supplied value is not `missing` (that blocks) and is not an explicit
   `null` unless the branch lists the field in `nullable_fields`;
4. all supplied values for a field are equal by JSON type and value
   (`1`, `"1"` and `true` are three different values);
5. no formal receipt id is reused across branches.

Missing and null are reported separately (`missing_fields` vs `null_fields`).
A conflict names both sides (`values`) and the previous published value when
one is known (`previous`). Publishing different content for an already
published revision is refused: a changed consolidation belongs to a new
revision. Re-publishing unchanged content is a no-op.

A withdrawal of one group does not disturb independent groups. Backfill and
closure name only the consolidated ledger and downstream ledgers that actually
reference that work-order revision.

## Steps

All steps read `context['receiving'] = {root, work_orders?}`. Pypyr's `run`,
`skip`, `while`, `foreach`, `retry`, `swallow` and failure handlers still
apply; the ledger only enforces identity and duplicity.

| Step | Input | Effect |
| --- | --- | --- |
| `pypyr.steps.receivingreceive` | `receivingReceipt` | Formal completion receipt. |
| `pypyr.steps.receivingattempt` | `receivingAttempt` | Records a try; never settles. |
| `pypyr.steps.receivingskip` | `receivingSkip` | Deliberate skip; leaves not done. |
| `pypyr.steps.receivingcheck` | `receivingCheck` | Reports `receivingCheckOut[done/skipped/attempt_count]`. |
| `pypyr.steps.receivingwithdraw` | `receivingWithdrawal` | Withdraws a branch group. |
| `pypyr.steps.receivingpublish` | `receivingPublish` | Raises `PublishBlocked` with readiness attached. |
| `pypyr.steps.receivingreport` | `receivingReport` | Readiness and/or per-revision history. |

Example: skip repeating a settled action.

```yaml
- name: pypyr.steps.receivingcheck
  in:
    receivingCheck: {work_order: WO-42, step: receive, branch: A}
- name: pypyr.steps.receivingreceive
  skip: '{receivingCheckOut[done]}'
  in:
    receivingReceipt:
      receipt_id: A-receive-1
      work_order: WO-42
      step: receive
      branch: A
      fields: {lot: L-7, qty: 12}
```

## API

```python
from pypyr.receiving import ReceivingEngine

engine = ReceivingEngine('ledger-root')
engine.define_work_order('WO-42', spec)
engine.receive(receipt_id, work_order, step, branch, fields=..., revision=...)
engine.publish('WO-42', revision=1)
engine.revision('WO-42', 1)        # historic view as it stood
engine.backfill('WO-42', 2)        # closure of what the completion changed
engine.closure('WO-42', 2, previous_revision=1)
```
