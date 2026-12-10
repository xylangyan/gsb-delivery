.. _acceptance:

Acceptance Batches
==================

The :mod:`redbird.acceptance` package runs acceptance work as isolated
*tickets* grouped into a *batch* over one or more versioned warehouse
ledgers. It exists for workflows where several change orders may depend
on the same rows and every decision must be reconstructable from real
read/write records.

Concepts
--------

VersionedLedger
^^^^^^^^^^^^^^^

Each warehouse owns an independent :class:`~redbird.acceptance.VersionedLedger`.
Rows are dictionaries keyed by ``row_id``. Every write appends a new
immutable :class:`~redbird.acceptance.VersionedRow` to that row's version
chain; past versions are never overwritten. All reads and writes are
appended to an immutable :class:`~redbird.acceptance.JournalEntry`
journal.

Two ledgers that start with rows citing the same inspection content are
still fully separate: separate rows, version chains and journals.

TicketSpec
^^^^^^^^^^

A :class:`~redbird.acceptance.TicketSpec` is the immutable opening
material of a ticket and contains:

* ``scope`` - the warehouse it may touch,
* ``filter`` - the query that selects the rows it can rely on,
* ``changes`` - the approved field/value modifications,
* ``targets`` - optional subset of captured rows the changes apply to,
* ``conditions`` - preconditions, each marked as either an
  opening-time check or a hold.

A :class:`~redbird.acceptance.Condition` with
``hold_until_seal=False`` is evaluated once against the values captured
at opening. With ``hold_until_seal=True`` it must be true at opening and
stay true through every intermediate projected step until the batch is
sealed. A condition may be scoped to a specific captured row via
``row_id`` (the evidence row must be selected by the filter).

Lifecycle
---------

1. ``AcceptanceBatch.open_ticket(spec)`` runs the real filter, snapshots
   the matching rows with their current versions and returns a private
   :class:`~redbird.acceptance.PageDraft`. Draft edits and preview
   samples are deep copies and never reach a ledger.
2. ``AcceptanceBatch.seal_ticket(ticket_id)`` re-validates the ticket
   against the real ledger heads: a moved head raises
   :class:`~redbird.acceptance.StaleChangeError`, a broken hold blocks
   the ticket.
3. ``AcceptanceBatch.commit()`` is all-or-nothing. It projects every
   sealed write in seal order, re-checks every hold at each
   intermediate step, and either applies all writes or keeps every
   ledger at its original versions with block reasons on the receipt.

Receipts and reopening
^^^^^^^^^^^^^^^^^^^^^^

A committed or blocked batch returns a
:class:`~redbird.acceptance.BatchReceipt` listing, per ticket, the
member rows, the version each was based on, the resulting head version,
the data and the per-row effective state, plus the journal sequence
numbers of the real reads and writes.

:func:`~redbird.acceptance.verify_receipt` (or ``batch.verify()``)
reconstructs the outcome purely from the version histories and ledger
data, distinguishing:

* ``applied`` - a version carrying this batch/ticket origin exists,
* ``blocked`` - no such version exists and the head never moved for
  this ticket,
* ``stale_rejected`` - the captured base was superseded and no write
  exists, even if the head displays the same values again.

Example
-------

.. code-block:: python

    from redbird.acceptance import (
        AcceptanceBatch, Condition, TicketSpec, VersionedLedger,
    )
    from redbird.oper import equal, greater_than

    wh = VersionedLedger("wh")
    wh.insert({"code": "case-1", "row": "A", "a_status": "pending", "b_limit": 2},
              row_id="A")
    wh.insert({"code": "case-1", "row": "B", "a_status": "pass", "b_limit": 2},
              row_id="B")

    batch = AcceptanceBatch("batch-1", {"wh": wh})

    # Approve A only while B's limit stays above 1 until the batch seals.
    batch.open_ticket(TicketSpec(
        ticket_id="T_A",
        scope="wh",
        filter={"code": "case-1"},
        targets=["A"],
        changes={"a_status": "pass"},
        conditions=[Condition(
            field="b_limit", operation=greater_than(1),
            hold_until_seal=True, row_id="B",
        )],
    ))

    # Another ticket may lower B's limit; if it breaks the hold before
    # sealing, the whole batch is blocked and the ledger is untouched.
    batch.seal_ticket("T_A")
    receipt = batch.commit()
    print(receipt.status)
    print(batch.verify())

API
---

.. automodule:: redbird.acceptance
    :members:
    :imported-members:
