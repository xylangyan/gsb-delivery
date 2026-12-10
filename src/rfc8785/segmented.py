"""
Segmented push API for RFC 8785 canonical bytes.

This module is a descriptive entry point for the segmented two-receiver
delivery feature; the implementation lives in :mod:`rfc8785._delivery` and
the same names are exported from the top-level `rfc8785` package.
"""

from ._delivery import (
    DEFAULT_CHUNK_SIZE,
    DEFAULT_DIGEST_ALGORITHM,
    DEFAULT_LEAD,
    ByteRange,
    ByteReceiver,
    DeliveryBook,
    DeliveryError,
    DeliveryReport,
    DeliverySession,
    DeliveryStalled,
    DeliveryStatus,
    PathReceipt,
    PathStatus,
    Receiver,
    ReceiverExited,
    canonical_chunks,
    deliver,
    open_delivery,
)

Delivery = DeliverySession
SegmentedDelivery = DeliverySession
SegmentedPusher = DeliverySession
SegmentedPushSession = DeliverySession
DeliveryReceipt = PathReceipt
Receipt = PathReceipt
ReconciliationBook = DeliveryBook
iter_canonical_chunks = canonical_chunks
dumps_segments = canonical_chunks
segmented_dumps = canonical_chunks
push_delivery = deliver
run_delivery = deliver
segmented_delivery = open_delivery

__all__ = [
    "DEFAULT_CHUNK_SIZE",
    "DEFAULT_DIGEST_ALGORITHM",
    "DEFAULT_LEAD",
    "ByteRange",
    "ByteReceiver",
    "DeliveryBook",
    "DeliveryError",
    "DeliveryReport",
    "DeliverySession",
    "DeliveryStalled",
    "DeliveryStatus",
    "PathReceipt",
    "PathStatus",
    "Receiver",
    "ReceiverExited",
    "canonical_chunks",
    "deliver",
    "open_delivery",
    "Delivery",
    "SegmentedDelivery",
    "SegmentedPusher",
    "SegmentedPushSession",
    "DeliveryReceipt",
    "Receipt",
    "ReconciliationBook",
    "iter_canonical_chunks",
    "dumps_segments",
    "segmented_dumps",
    "push_delivery",
    "run_delivery",
    "segmented_delivery",
]
