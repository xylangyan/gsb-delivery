"""
The `rfc8785` APIs.

See [RFC 8785](https://datatracker.ietf.org/doc/html/rfc8785) for a full
definition of the JSON Canonicalization Scheme.

## Quick start

```python
import rfc8785

rfc8785.dumps({"anything that can be json serialized": "here"})
```

## Segmented delivery

For pushing one canonical document to two receivers that may accept only
partial byte prefixes, use :class:`DeliverySession` (or the
:func:`deliver` one-shot helper):

```python
import rfc8785

session = rfc8785.DeliverySession(
    {"\U0001f517": "中", "\ue000": True},
    {"front": front_sink, "back": back_sink},
    lead=3,
)
while session.report().status is rfc8785.DeliveryStatus.RUNNING:
    session.pump()
report = session.report()
```
"""

__version__ = "0.1.4"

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
from ._impl import CanonicalizationError, FloatDomainError, IntegerDomainError, dump, dumps

# Descriptive aliases for the segmented push surface.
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
    "CanonicalizationError",
    "IntegerDomainError",
    "FloatDomainError",
    "dump",
    "dumps",
    # Segmented delivery API.
    "DeliverySession",
    "DeliveryReport",
    "PathReceipt",
    "ByteRange",
    "ByteReceiver",
    "Receiver",
    "PathStatus",
    "DeliveryStatus",
    "DeliveryBook",
    "DeliveryError",
    "DeliveryStalled",
    "ReceiverExited",
    "canonical_chunks",
    "deliver",
    "open_delivery",
    "DEFAULT_CHUNK_SIZE",
    "DEFAULT_LEAD",
    "DEFAULT_DIGEST_ALGORITHM",
    # Aliases.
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
