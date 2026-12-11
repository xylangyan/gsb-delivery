"""Segmented inspection list API.

This package implements the server side of the segmented inspection list API. The
API publishes the list as numbered revisions, sends only the changes as numbered
segments, and replays reconnect responses without moving items or adopting stale
notes.

The package is dependency free and for internal use only.
"""

from .models import (
    AppliedNote,
    AuditEntry,
    CheckItem,
    ItemAddedReceipt,
    ListEntry,
    ListView,
    NoteEvent,
    ReceiptResult,
    ReplayResult,
    Revision,
    Segment,
)
from .service import MAX_SEGMENT_BYTES, InspectionListService

__all__ = [
    "MAX_SEGMENT_BYTES",
    "AppliedNote",
    "AuditEntry",
    "CheckItem",
    "InspectionListService",
    "ItemAddedReceipt",
    "ListEntry",
    "ListView",
    "NoteEvent",
    "ReceiptResult",
    "ReplayResult",
    "Revision",
    "Segment",
]
