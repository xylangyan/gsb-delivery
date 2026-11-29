Recoverable intake
==================

``portalocker.Intake`` stores originals submitted by work order and
publishes a formal receipt once they are durably received. It is meant
for one POSIX filesystem shared by a collector and the warehouse side:
the collector reads a supplier's original, and the warehouse side can
later ask for the complete received bytes plus their receipt in one
call.

The supplier's convention keeps this simple: originals arrive by rename,
hard link or a fresh file swapped in, and an already visible original is
never rewritten in place. The intake reads the source once through an
open descriptor and records its file identity, so a rename or swap after
the read cannot splice two files into one received object.

Staging and submitting
----------------------

.. code-block:: python

    import portalocker

    intake = portalocker.Intake('/var/lib/intake')

    ticket = intake.begin('/srv/incoming/a.csv', work_order='A17')
    ticket.status().state  # TicketState.STAGED
    receipt = ticket.submit()

``begin`` stages the bytes under the work-order number; nothing is
visible to the warehouse yet. ``submit`` publishes the object and then
the receipt. The receipt is the commit point: ``fetch`` sees either
nothing or the complete original with a receipt that describes it.

Use ``portalocker.Intake.allocate`` when the scan needs a number of its
own. The counter is durable, so two scans cannot receive the same number
and a restart does not reuse an older one. Allocate once and keep using
that number when retrying after a process restart.

Receiving the same original twice
---------------------------------

Receipts are keyed by file identity: device, inode, size and digest.
Two work orders that receive hard links to one untouched original share
one formal receipt, and both report it from ``status``. A byte-identical
file swapped in under the same name has a new inode and is received as a
separate original with its own receipt.

Cancelling
----------

``cancel`` writes a durable tombstone and returns the cancellation
status. A cancelled work order can never publish a receipt: later
``submit`` and ``retry`` calls raise ``portalocker.TicketCancelled``.
Cancelling is idempotent. A work order that already has a receipt keeps
it; cancellation only applies to tickets that have not been received.

A hard link in another directory is a different work order with its own
life. Cancelling a paused collector on one path therefore does not stop
another ticket from receiving the same original through a sibling link.

Recovering an interrupted submission
------------------------------------

Both crash points around publication are recoverable with the same two
steps: query the work order, then retry it.

.. code-block:: python

    status = intake.status('B31')
    if status.receipt is None:
        receipt = intake.retry('B31')
    else:
        receipt = status.receipt


If the process exited after the bytes were written but before the
receipt was visible, ``status`` reports ``STAGED`` and ``retry``
publishes the receipt. If it exited after the receipt was visible but
before the collector saw it, ``status`` already reports ``RECEIVED`` and
``retry`` returns that same receipt without publishing another.

``retry`` can be called with a source path when nothing was staged. When
staging did complete, the staged bytes are used; a source that has since
been renamed away is tolerated. Restarting a work order against a
different inode is reported as ``portalocker.TicketConflict`` rather than
silently replacing the staged original.

Warehouse queries
-----------------

.. code-block:: python

    received = intake.fetch(receipt.receipt_id)
    received.content   # the complete original bytes
    received.receipt   # the formal Receipt

    received = intake.result('B31')  # by work order, or None

``fetch`` verifies the stored size and digest before returning, so a
corrupt object is reported instead of being handed out as a complete
original. ``result`` and ``lookup`` return ``None`` while the work order
is pending, staged or cancelled, and the complete bytes once it is
received. ``receipts`` lists every formal receipt.

Multiple processes
------------------

All state is one directory, and short metadata critical sections are
serialized with ``portalocker.Lock``. Source files are never locked or
rewritten, so a paused collector holding a read descriptor cannot block
another ticket that receives a hard link to the same original. Ordinary
``Lock.acquire()`` handles are unchanged and still return a readable,
writable filehandle for the mode used to construct the lock.
