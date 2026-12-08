Delivery Receipts
=================

Loguru's :meth:`~loguru._logger.Logger.complete` waits for queued messages and
scheduled asynchronous tasks to be processed, but it does not answer the more
precise question required by pipelines with several destinations:
*"Up to this point in the event stream, has every event really reached every
destination, according to that destination's own filter and write result?"*

The :mod:`loguru.receipt` module provides a delivery ledger, bounded per
destination pipelines and reusable watermark receipts for this purpose. It is
pure standard library and works both as a standalone event pipeline and as a
thin adapter around ordinary ``logger.add()`` calls.

Concepts
--------

Event identity
    Every received event owns a monotonic sequence number and a unique
    ``event_id``. Two log calls with the exact same literal text are two
    distinct events. Re-delivering the same event with the same ``event_id``
    is recognised as another delivery attempt of the same canonical record.

Per-destination confirmation
    Each :class:`~loguru.receipt.Destination` wraps one real writer (a callable,
    a file-like object or an ``async def`` sink) together with its own filter
    and a bounded worker pipeline. A leg ends in one of the terminal states
    ``delivered``, ``filtered`` or ``failed``. ``deferred`` is an explicit
    back-pressure admission result, never a silent drop.

Watermark receipts
    :meth:`~loguru.receipt.DeliveryTracker.receipt` binds a
    :class:`~loguru.receipt.Receipt` to an inclusive sequence range (a point in
    time). The receipt is waitable from any thread, supports several
    independent :class:`~loguru.receipt.Waiter` handles (one may be cancelled
    without affecting the others or the receipt itself), and can be waited on
    again after completion to retrieve the same
    :class:`~loguru.receipt.ReceiptResult`.

Back-pressure
    When a destination pipeline reaches its item/byte budget, the configured
    policy applies: ``"defer"`` returns an explicit
    :class:`~loguru.receipt.Admission` (or raises
    :class:`~loguru.receipt.BackpressureDeferred` under the ``"raise"``
    policy), while ``"block"`` waits for capacity. Deferred events stay
    addressable by ``event_id`` and can be retried with
    :meth:`~loguru.receipt.DeliveryTracker.retry_deferred`.

Basic usage
-----------

.. code-block:: python

    import asyncio
    from loguru.receipt import DeliveryTracker

    full_destination = []
    quality_destination = []

    async def quality_sink(message):
        await asyncio.sleep(0.01)  # real asynchronous write
        quality_destination.append(message)

    tracker = DeliveryTracker(max_pending_items=4096, max_pending_bytes=16 * 1024 * 1024)
    tracker.add_destination("full", full_destination.append)
    tracker.add_destination(
        "quality",
        quality_sink,
        filter=lambda record: record["extra"].get("quality") is True,
    )

    tracker.emit("order received")
    tracker.emit("quality record", extra={"quality": True})

    # Wait for every event up to the current point at both destinations.
    result = tracker.wait_for(timeout=10)
    assert result.complete and result.ok
    assert result.destinations["full"].delivered == 2
    assert result.destinations["quality"].delivered == 1
    assert result.destinations["quality"].filtered == 1

    print(result.report())
    tracker.close()

Waiting on a point in time and cancelling waiters
-------------------------------------------------

.. code-block:: python

    watermark = tracker.mark()          # sequence of the current point
    receipt = tracker.receipt(up_to=watermark)

    waiter_a = receipt.waiter()
    waiter_b = receipt.waiter()

    # In another thread: result = waiter_a.wait(timeout=30)
    # Cancelling one waiter only raises ReceiptCancelled in that waiter.
    waiter_a.cancel()

    result = receipt.wait(timeout=30)   # reusable: same snapshot on re-wait
    snapshot = receipt.snapshot()        # non-blocking partial view

Inspecting failures and pending work
-------------------------------------

A destination failure is terminal for that leg but does not hide the original
record or the legs still in flight:

.. code-block:: python

    partial = receipt.wait(timeout=1.0)
    for event in partial.events:       # the originally received records
        ...
    for item in partial.pending:        # which (event, destination) is still open
        ...
    for failure in partial.failures:    # type, message and traceback
        ...

After fixing the destination, re-drive the same identity and wait on a new
receipt over the same range:

.. code-block:: python

    tracker.redeliver(event.event_id, destinations=["quality"])
    recovered = tracker.receipt(up_to=watermark).wait(timeout=10)

Loguru-native integration
-------------------------

A tracker can attach one Loguru handler per registered destination. The
handlers use the destination's real filter and tracked sink, and a record
patcher stamps every log record with a tracker event identity (unless the
caller already bound one through ``logger.bind(...)``):

.. code-block:: python

    from loguru import logger

    tracker = DeliveryTracker()
    tracker.add_destination("full", open("full.log", "a", encoding="utf-8"))
    tracker.add_destination("quality", quality_writer, filter=quality_filter)
    handler_ids = tracker.attach_logger(logger, format="{message}")

    logger.info("business event")
    logger.info("quality event", tier="quality")

    result = tracker.receipt().wait(timeout=10)
    for handler_id in handler_ids:
        logger.remove(handler_id)
    tracker.close()

Multi-process receipts
----------------------

For processes that each own their tracker and worker threads, a
:class:`~loguru.receipt.Journal` (append-only JSONL status log) together with a
:class:`~loguru.receipt.FileSequence` (cross-process monotonic allocator) lets
a coordinator build the same watermark receipt with
:class:`~loguru.receipt.JournalBroker`:

.. code-block:: python

    from loguru.receipt import Journal, FileSequence, JournalBroker

    sequence = FileSequence("shared/sequence.txt")
    journal = Journal("shared/receipt-journal.jsonl")
    tracker = DeliveryTracker(seq_allocator=sequence, journal=journal)
    # ... child processes log through their own trackers ...

    broker = JournalBroker("shared/receipt-journal.jsonl")
    result = broker.wait_receipt(total_events, destinations=("full", "quality"), timeout=30)

The repository test suite ``tests/test_receipt_delivery.py`` covers real
spawn/fork processes, asynchronous destinations, waiter cancellation,
re-waiting, failure recovery, the 64 MiB memory bound and the 70% throughput
floor under a blocked quality destination.

API Reference
-------------

.. automodule:: loguru.receipt
   :members:
   :undoc-members:
