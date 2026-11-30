"""Exceptions raised by the archive package."""

from __future__ import annotations


class ArchiveError(Exception):
    """Base class for archive errors."""


class InvalidMessagePack(ArchiveError):
    """The input is not a complete, valid MessagePack report."""


class IncompleteBatchError(InvalidMessagePack):
    """A batch ended before the last report and item were complete."""

    def __init__(self, message: str = "incomplete batch", *, unread: int = 0):
        super().__init__(message)
        self.unread = unread


class ReportShapeError(InvalidMessagePack):
    """A report or report item has the wrong MessagePack shape."""


class UnknownStation(ArchiveError):
    """The station is not part of the configured station order."""


class SealNotReadyError(ArchiveError):
    """Not every station has confirmed up to the requested seal time."""

    def __init__(self, seal_time: int, missing: dict[str, int | None]):
        super().__init__(f"cannot seal at {seal_time}: {missing}")
        self.seal_time = seal_time
        self.missing = missing


class SealOrderError(ArchiveError):
    """Seal times must not move backwards."""


class NothingToSealError(ArchiveError):
    """There are no unsealed items at or before the requested seal time."""


class ConfirmationViolationError(ArchiveError):
    """A new item falls at or before its station's previous confirmation."""

    def __init__(self, station: str, item_time, confirm_to):
        super().__init__(
            f"new item at {item_time!r} from {station!r} is at or before "
            f"the previous confirmation {confirm_to!r}"
        )
        self.station = station
        self.item_time = item_time
        self.confirm_to = confirm_to


class NoPendingBatchError(ArchiveError):
    """``end_batch`` was called without a staged batch."""


class ItemConflictError(ArchiveError):
    """An original id was reused with different original bytes."""

    def __init__(self, conflict):
        super().__init__(
            f"conflict for station {conflict.station!r} id {conflict.original_id!r}"
        )
        self.conflict = conflict


class LateItemError(ArchiveError):
    """A new item belongs at or before a time that has already been sealed."""

    def __init__(self, station: str, original_id, item_time, sealed_to):
        super().__init__(
            f"new item {original_id!r} at {item_time!r} from {station!r} "
            f"is at or before sealed time {sealed_to!r}"
        )
        self.station = station
        self.original_id = original_id
        self.item_time = item_time
        self.sealed_to = sealed_to


class VolumeCorruptError(ArchiveError):
    """A sealed volume, report, or stored range does not verify."""


class ArchiveCorruptError(VolumeCorruptError):
    """Persistent archive state is inconsistent."""

