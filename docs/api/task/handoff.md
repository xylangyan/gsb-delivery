# pl.task handoff view

The optional handoff view (`pypeln.task.HandoffLedger`, also exported as
`HandoffView`) gives the asynchronous `task` backend a per-source-order
account of what was actually handed to the downstream consumer.

A plain `pl.task.flat_map` flattens every source element's iterable into a
stream of values, so a receiver that only counts flattened rows cannot tell
apart a valid order with zero recyclable items, an order whose reader failed
after delivering its first row, and an order whose remaining rows were still
queued when the consumer closed the iteration early.

Enable the view by passing a ledger to `flat_map` as `handoff=` (the
`ledger=` and `view=` keyword names are accepted as aliases):

```python
import asyncio
import dataclasses
import pypeln as pl


@dataclasses.dataclass
class ReturnOrder:
    order_id: str


@dataclasses.dataclass
class RecycleRow:
    order_id: str
    line_no: int


async def read_rows(order):
    if order.order_id == "JIA":
        return  # zero recyclable rows
        yield  # pragma: no cover
    yield RecycleRow("YI", 1, "bearing")
    raise RuntimeError("YI reader failed on the next line")


async def main():
    ledger = pl.task.handoff_view(order_id="order_id", line_no="line_no")
    stage = pl.task.flat_map(
        read_rows,
        [ReturnOrder("JIA"), ReturnOrder("YI")],
        workers=2,
        handoff=ledger,
    )

    try:
        async for row in stage:
            print("handed downstream:", row)
    except RuntimeError as exc:
        print("pipeline failure:", exc)

    for receipt in ledger.receipts():
        print(receipt.order_id, receipt.status, receipt.delivered_line_nos)
```

The ledger records a row only when the stage actually yields it to the
consumer (the real handoff boundary); rows merely produced into an output
queue stay in `produced_lines` / `missing_lines`. Each original order gets a
terminal `OrderReceipt` with one of three statuses:

- `completed`: the order reader exhausted and every produced row was handed
  downstream. A zero-row valid order yields a completed receipt with an empty
  `delivered_line_nos` list.
- `failed`: the reader raised after emitting rows; `delivered_line_nos` names
  the sub-rows already handed over and the receipt keeps the error type/message.
- `cancelled`: the consuming iterator was closed/cancelled before every
  produced row was handed (for example the consumer stops after the first of
  two rows even though the second is already queued).

Stable `(order_id, line_no)` identities make a redo of a failed order
reconcilable. Call `ledger.begin_attempt()` before re-running the same
orders; `ledger.history(order_id)` keeps every attempt and
`ledger.reconcile(order_id)` reports `matched` identities (delivered in both
attempts) and `new_rows` (received only in the redo), which can be counted
separately. `ledger.report()` returns a JSON-serializable snapshot.

When `handoff` is omitted, `flat_map` behaves exactly as before and yields
the flattened values with the original calling convention.

A complete deterministic scenario (three interleaved orders, failure and
cancellation checks with awaitable local iterators, and a YI redo) lives in
`examples/handoff_return_orders.py` and
`pypeln/task/api/handoff_task_test.py`.

::: pypeln.task.handoff
    options:
      show_root_heading: true
