"""Small value objects shared by the archive implementation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, order=True)
class ByteRange:
    """A half-open byte range: ``[start, start + length)``."""

    start: int
    length: int

    def __post_init__(self) -> None:
        if self.start < 0:
            raise ValueError("range start must be non-negative")
        if self.length < 0:
            raise ValueError("range length must be non-negative")

    @property
    def end(self) -> int:
        return self.start + self.length

    def contains(self, offset: int) -> bool:
        return self.start <= offset < self.end

    def __contains__(self, offset: int) -> bool:
        return self.contains(offset)

    def as_dict(self) -> dict[str, int]:
        return {"start": self.start, "end": self.end, "length": self.length}


@dataclass(frozen=True)
class Entry:
    """A report item known to the archive.

    ``original_range`` is relative to the beginning of the report that carried
    the item.  ``batch_range`` is relative to the batch frame, and
    ``stream_range`` is relative to the station's accepted byte stream.  Once
    the item is sealed, ``volume_range`` locates the exact same item bytes in
    the official volume.  ``report_sha256`` identifies the content-addressed
    stored report that supplies the item bytes.
    """

    station: str
    original_id: Any
    time: Any
    original_range: ByteRange
    batch_range: ByteRange
    stream_range: ByteRange
    report_sha256: str
    report_index: int
    item_index: int
    report_length: int
    raw_length: int
    sha256: str
    volume_id: int | None = None
    volume_range: ByteRange | None = None

    @property
    def key(self) -> tuple[str, Any]:
        return (self.station, self.original_id)

    @property
    def sealed(self) -> bool:
        return self.volume_id is not None

    @property
    def report_batch_range(self) -> ByteRange:
        """The whole original report, relative to the accepted batch."""

        return ByteRange(self.batch_range.start - self.original_range.start, self.report_length)

    @property
    def report_stream_range(self) -> ByteRange:
        """The whole original report, relative to the station byte stream."""

        return ByteRange(self.stream_range.start - self.original_range.start, self.report_length)

    def as_dict(self) -> dict[str, Any]:
        return {
            "station": self.station,
            "original_id": self.original_id,
            "time": self.time,
            "original_range": self.original_range.as_dict(),
            "batch_range": self.batch_range.as_dict(),
            "report_batch_range": self.report_batch_range.as_dict(),
            "report_stream_range": self.report_stream_range.as_dict(),
            "stream_range": self.stream_range.as_dict(),
            "report_sha256": self.report_sha256,
            "volume_id": self.volume_id,
            "volume_range": (
                self.volume_range.as_dict() if self.volume_range is not None else None
            ),
            "report_index": self.report_index,
            "item_index": self.item_index,
            "raw_length": self.raw_length,
            "sha256": self.sha256,
        }


@dataclass(frozen=True)
class Conflict:
    """Details of an original id reused with different item bytes."""

    station: str
    original_id: Any
    existing_sha256: str
    new_sha256: str
    existing_length: int
    new_length: int
    sealed: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "station": self.station,
            "original_id": self.original_id,
            "existing_sha256": self.existing_sha256,
            "new_sha256": self.new_sha256,
            "existing_length": self.existing_length,
            "new_length": self.new_length,
            "sealed": self.sealed,
        }



@dataclass(frozen=True)
class Volume:
    """An immutable archive volume produced by a seal operation."""

    volume_id: int
    seal_time: Any
    path: str
    size: int
    header_length: int
    member_count: int
    sha256: str
    entries: tuple[Entry, ...] = field(default_factory=tuple)

    @property
    def manifest_path(self) -> str:
        return self.path[: -len(".msgpack")] + ".manifest.json"

    def as_dict(self) -> dict[str, Any]:
        return {
            "volume_id": self.volume_id,
            "seal_time": self.seal_time,
            "path": self.path,
            "size": self.size,
            "header_length": self.header_length,
            "member_count": self.member_count,
            "sha256": self.sha256,
            "entries": [entry.as_dict() for entry in self.entries],
        }


@dataclass(frozen=True)
class IngestResult:
    """The outcome of one fully parsed and accepted batch.

    Counts are used instead of materialising every entry, so a batch may be
    larger than process memory.  Query accepted items with
    ``Archive.entries(station=..., sealed=False)`` or by id.
    """

    station: str
    confirm_to: Any | None
    accepted_count: int
    duplicate_count: int
    batch_length: int
    report_count: int
    batch_sha256: str
    batch_id: int

    @property
    def item_count(self) -> int:
        return self.accepted_count + self.duplicate_count
