"""Public delivery-receipt API for Loguru.

See :mod:`loguru._receipt` for the full documentation and semantics.

The usual entry point is :class:`DeliveryTracker`::

    from loguru.receipt import DeliveryTracker

    tracker = DeliveryTracker()
    tracker.add_destination("full", full_writer)
    tracker.add_destination("quality", quality_writer, filter=quality_filter)

    result = tracker.wait_for(timeout=10)  # receipt up to the current point

    tracker.close()

The same names are also exported from the top-level ``loguru`` package.
"""

from ._receipt import (
    DEFER,
    BLOCK,
    RAISE,
    DEFERRED,
    DELIVERED,
    FAILED,
    FILTERED,
    PENDING,
    TERMINAL_STATES,
    Admission,
    BackpressureDeferred,
    BackpressurePolicy,
    DeliveryStatus,
    DeliveryTracker,
    Destination,
    DestinationReport,
    EmitResult,
    EventRecord,
    FileSequence,
    Journal,
    JournalBroker,
    LegFailure,
    LegState,
    PendingItem,
    Receipt,
    ReceiptCancelled,
    ReceiptError,
    ReceiptResult,
    Waiter,
    RCPT_EVENT_ID_KEY,
    RCPT_SEQ_KEY,
)

# Domain-friendly aliases for the same concepts.
ReceiptTracker = DeliveryTracker
ReceiptBroker = DeliveryTracker
AckTracker = DeliveryTracker
AckManager = DeliveryTracker
ReceiptManager = DeliveryTracker
DeliveryLedger = DeliveryTracker
ReceiptLedger = DeliveryTracker
LogDeliveryTracker = DeliveryTracker

DeliveryReceipt = Receipt
DeliveryAck = Receipt
AckReceipt = Receipt
Ack = Receipt
ReceiptHandle = Receipt

ReceiptReport = ReceiptResult
AckResult = ReceiptResult

LogEvent = EventRecord
DeliveryState = LegState

__all__ = [
    "DEFER",
    "BLOCK",
    "RAISE",
    "PENDING",
    "DELIVERED",
    "FILTERED",
    "FAILED",
    "DEFERRED",
    "TERMINAL_STATES",
    "RCPT_EVENT_ID_KEY",
    "RCPT_SEQ_KEY",
    "ReceiptError",
    "BackpressureDeferred",
    "ReceiptCancelled",
    "EventRecord",
    "LogEvent",
    "LegState",
    "DeliveryState",
    "DeliveryStatus",
    "BackpressurePolicy",
    "PendingItem",
    "LegFailure",
    "DestinationReport",
    "ReceiptResult",
    "ReceiptReport",
    "AckResult",
    "Admission",
    "EmitResult",
    "Waiter",
    "Receipt",
    "DeliveryReceipt",
    "DeliveryAck",
    "AckReceipt",
    "Ack",
    "ReceiptHandle",
    "Destination",
    "DeliveryTracker",
    "ReceiptTracker",
    "ReceiptBroker",
    "AckTracker",
    "AckManager",
    "ReceiptManager",
    "DeliveryLedger",
    "ReceiptLedger",
    "LogDeliveryTracker",
    "Journal",
    "FileSequence",
    "JournalBroker",
]
