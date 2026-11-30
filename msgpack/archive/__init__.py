"""Byte-preserving MessagePack report archiving.

The public surface is :class:`Archive` and :class:`BatchWriter`.  The scanner
in :mod:`msgpack.archive.raw` is a direct wire-format reader, so it does not use
(or depend on) the C extension and preserves every original byte.
"""

from .acceptance import check_volume, iter_volume_members
from .archive import Archive, BatchWriter
from .errors import (
    ArchiveCorruptError,
    ArchiveError,
    ConfirmationViolationError,
    IncompleteBatchError,
    InvalidMessagePack,
    ItemConflictError,
    LateItemError,
    NoPendingBatchError,
    NothingToSealError,
    ReportShapeError,
    SealNotReadyError,
    SealOrderError,
    UnknownStation,
    VolumeCorruptError,
)
from .models import ByteRange, Conflict, Entry, IngestResult, Volume
from .raw import ParseResult, parse_reports, spool_reports
from .volume import member_header

__all__ = [
    "Archive",
    "BatchWriter",
    "ArchiveError",
    "ArchiveCorruptError",
    "ByteRange",
    "check_volume",
    "Conflict",
    "ConfirmationViolationError",
    "Entry",
    "IncompleteBatchError",
    "IngestResult",
    "InvalidMessagePack",
    "ItemConflictError",
    "LateItemError",
    "NoPendingBatchError",
    "NothingToSealError",
    "ParseResult",
    "ReportShapeError",
    "SealNotReadyError",
    "SealOrderError",
    "UnknownStation",
    "Volume",
    "VolumeCorruptError",
    "iter_volume_members",
    "member_header",
    "parse_reports",
    "spool_reports",
]
