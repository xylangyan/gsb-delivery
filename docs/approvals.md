# Approval Work Orders

PysonDB ships a type-strict query matcher and an optional **approval work
order** layer for batches that must be listed against a condition, frozen
before formal approval, and published atomically with optimistic conflict
detection.

Runnable walkthrough:

```bash
python example/approval_workflow_demo.py
pytest tests/test_approval_workflow.py -q
```

## Type-strict conditions

The historical comparison `record[field] == query[field]` uses Python
semantics, where `False == 0`. A condition on the JSON boolean `false`
therefore also matched records holding the number `0`. `getByQuery` and
`updateByQuery` now compare by canonical JSON type:

| Query value | Matches stored | Does not match |
| --- | --- | --- |
| `False` (JSON boolean) | `false` | `0`, `1`, `"false"`, missing field |
| `0` (JSON number) | `0`, `0.0` | `false`, `True` |
| `None` (JSON null) | `null` | missing field |
| `"x"` (string) | `"x"` | `x` as a number |

```python
from pysondb import JsonDatabase, TypeCondition

db = JsonDatabase("orders.json")
db.getByQuery({"checked": False})          # only JSON booleans that are false
condition = TypeCondition.from_query({"checked": False})
condition.clauses[0].type_name             # "boolean"
```

## The approval ticket

`ApprovalWorkflow` wraps a local PysonDB file and keeps workflow state in a
separate sidecar file (`<database>.approvals.json`). The original records
stay in the database file; tickets, attempts and receipts never become rows
of the original `data` array.

```python
from pysondb import ApprovalWorkflow, BatchConflictError

workflow = ApprovalWorkflow("orders.json")

# 1. List + freeze. The ticket records the stable request number, the
#    actual JSON-type condition, the matching identities at freeze time
#    and the old values of every field the batch will change.
ticket = workflow.freeze(
    "WO-20261210-001",          # stable request number
    query={"checked": False},   # type-strict condition
    changes={"state": "approved"},
    budget=None,                # optional cap on frozen identities
    metadata={"owner": "ops"},
)
ticket.request_id               # "WO-20261210-001"
ticket.condition.to_dict()      # {"kind": ..., "clauses": [{"field": "checked", "value": false, "type": "boolean"}]}
ticket.frozen_ids               # identities satisfying the condition at freeze
ticket.old_values               # {"1": {"state": "new"}}
```

The freeze is read-only. A second handle (another `JsonDatabase` on the same
file, or another `ApprovalWorkflow`) may change records while the ticket
waits for approval.

## Conflict gate and atomic publication

At publish time the ticket is re-evaluated against the live database inside
the database lock. The whole batch is rejected — no record is written — when:

- a frozen identity no longer exists (`record_missing`);
- a frozen required field differs from its frozen old version
  (`field_changed`);
- a record genuinely enters the type-strict condition set
  (`membership_entered`);
- a frozen record leaves the condition set (`membership_left`).

Changes to fields outside `changes`, or modifications in an independent
scope/condition, do not conflict and proceed normally.

```python
report = workflow.check_conflicts("WO-20261210-001")  # non-raising inspection
report.ok                # False
report.kinds()           # ["membership_entered"]
report.records()         # [3]

try:
    receipt = workflow.approve("WO-20261210-001")
except BatchConflictError as error:
    error.report.to_dict()   # structured conflicts; database untouched
```

On success the batch is applied to every frozen identity in one locked
transaction and the database is replaced atomically (temp file +
`os.replace`), so ordinary reads (`getAll`, `getByQuery`,
`workflow.read_all()`) always observe a complete stable version. The returned
`Receipt` is the formal receipt: stable request number, receipt id, applied
identities, condition, frozen set, content hash and timestamp.

`grant_approval(request_id, approver=...)` records the formal approval
decision separately; `approve` performs grant (when needed) plus publication.
`submit(request_id, query, changes)` is the one-shot freeze-and-approve
convenience.

## Request identity, idempotency and recovery

- Same `request_id` + identical content: the registry keeps one effective
  ticket/receipt. A delayed-receipt retry via a fresh handle returns the same
  `Receipt` (same `receipt_id`) and does not rewrite the database again.
- Same `request_id` + different content: `RequestIdConflictError` — a real
  conflict.
- Every publish appends an `AttemptRecord` (`started` / `committed` /
  `conflict` / `error`). A failed or interrupted attempt leaves the original
  database at its old state (atomic commit) plus the attempt information.
- If the database commit landed but the receipt was lost,
  `recover_receipt(request_id)` reconstructs and persists the formal receipt;
  `recover_all()` reconciles every interrupted ticket.

```python
workflow.get_receipt("WO-20261210-001")
workflow.recover_receipt("WO-20261210-001")
workflow.list_tickets(status="conflict")
```

## Budget-scoped status corrections

Status-only corrections write only the sidecar state; the original database
file hash is unchanged and no records are appended:

```python
workflow.update_status("WO-20261210-001", "cancelled", note="superseded")
workflow.update_statuses(
    {"WO-1": "cancelled", "WO-2": "awaiting_approval"},
    budget=10,              # optional cap on corrections in this call
)
```

`freeze(..., budget=n)` and `update_statuses(..., budget=n)` raise
`ApprovalBudgetError` when the item count exceeds the budget.

## API surface

| Name | Purpose |
| --- | --- |
| `pysondb.conditions.TypeCondition` | Serialized JSON-type condition with `from_query` / `normalize` / `matches` |
| `pysondb.conditions.TypedClause` | One field + expected value + JSON type tag |
| `pysondb.conditions.json_deep_equal` | Recursive type-strict JSON equality |
| `pysondb.ApprovalWorkflow` | Work-order/freeze/approve/recover/status engine |
| `ApprovalManager`, `WorkOrderManager`, `WorkOrderHandle` | Aliases for `ApprovalWorkflow` |
| `ApprovalTicket`, `Receipt`, `ConflictReport`, `ConflictItem`, `AttemptRecord` | Serializable models |
| `BatchConflictError` | Carries the structured `ConflictReport` |
| `RequestIdConflictError` | Same request number, different content |
| `ApprovalBudgetError`, `TicketNotFoundError`, `ReceiptUnavailableError` | Other failure modes |
| `pysondb.workorder`, `pysondb.approval` | Vocabulary alias modules |
