"""
Public segmented-delivery API for RFC 8785 canonical bytes.

See :mod:`rfc8785._delivery` for the implementation and the package-level
`rfc8785` exports for the same names.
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
]
