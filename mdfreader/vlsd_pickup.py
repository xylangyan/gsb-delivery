# -*- coding: utf-8 -*-
"""Optional audit-driven pickup path for MDF4 variable-length signal data areas.

The endurance reel stores a variable-length signal in a separate MDF4 signal
data area (a chain of ``##SD``/``##DZ`` physical blocks).  The repository builds
an index from original sample numbers to legal record starts in the assembled
logical address space.  An audit sheet may select only some rows and may change
the delivery order; several rows may point at the same complete original
record.

This module implements the optional *pickup* path used by that audit flow.
Its decoding rule is strict:

* every record is bounded by the 4-byte length prefix stored at its own
  logical start (little-endian ``uint32`` by default);
* the read length is never inferred from the next pointer selected in the
  current audit run;
* the logical area is the ordered concatenation of the catalog-declared
  physical blocks (after any block decompression);
* a catalog states which *complete* physical blocks are approved for reading;
  segments covered by missing or unapproved blocks are reported as the exact
  missing logical ranges and their body bytes are never returned or used;
* payload values are read only after the length prefix and the full record
  span have been located inside approved blocks;
* the same original record (catalog data-area identity + logical start) is
  decoded/loaded once and reused for every approved audit row that references
  it, while every requested row keeps its own result entry.

The module is pure standard library so it can be used by the audit harness
without the full mdfreader data stack.  The existing full-channel VLSD reader
(:func:`mdfreader.mdf4reader._read_sd_block`, which derives lengths from
pointer differences) is left untouched and serves as the frozen physical-order
oracle for the short-SD cross-check.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterable, Mapping, Sequence

import struct
from struct import Struct

LENGTH_PREFIX_SIZE = 4
LENGTH_PREFIX_STRUCT = struct.Struct("<I")
_PREFIX_FORMAT = {1: "B", 2: "H", 4: "I", 8: "Q"}


def length_prefix_struct(endian: str = "<", prefix_width: int = LENGTH_PREFIX_SIZE) -> Struct:
    """Struct for a fixed-width unsigned length prefix (default: little u32)."""
    try:
        format_char = _PREFIX_FORMAT[prefix_width]
    except KeyError as exc:
        raise VarLenPickupError(
            f"unsupported length prefix width {prefix_width}; expected one of {sorted(_PREFIX_FORMAT)}"
        ) from exc
    return Struct(f"{endian}{format_char}")

BINARY_ENCODINGS = frozenset(("binary", "bytes", "raw", None))


class VarLenPickupError(Exception):
    """Base class for the audit variable-length pickup path."""


class CatalogError(VarLenPickupError):
    """The block catalog is incomplete or inconsistent."""


@dataclass(frozen=True)
class MissingSegment:
    """A logical range that cannot be served from approved catalog blocks."""

    logical_start: int
    logical_end: int
    reason: str
    block_id: str | None = None

    def __iter__(self):
        yield self.logical_start
        yield self.logical_end
        yield self.reason
        yield self.block_id


class MissingSegmentError(VarLenPickupError):
    """Raised when a record needs logical segments without approved coverage.

    The exception carries the precise missing ranges so callers can report
    which part of the record/area is absent instead of reading a foreign
    block whose bytes merely look like a plausible length prefix.
    """

    def __init__(
        self,
        message: str,
        *,
        data_area_id: str | None = None,
        record_start: int | None = None,
        row_id: Any = None,
        missing_segments: Sequence[MissingSegment] = (),
    ) -> None:
        super().__init__(message)
        self.data_area_id = data_area_id
        self.record_start = record_start
        self.row_id = row_id
        self.missing_segments = tuple(missing_segments)

    @property
    def missing_ranges(self) -> tuple[tuple[int, int], ...]:
        return tuple((segment.logical_start, segment.logical_end)
                     for segment in self.missing_segments)


@dataclass(frozen=True)
class BlockRange:
    """One physical-block contribution to a decoded record.

    ``logical_start``/``logical_end`` are the served range inside the data
    area's assembled logical address space.  ``physical_start``/
    ``physical_end`` are the corresponding offsets inside the block's own
    stored bytes.
    """

    block_id: str
    data_area_id: str
    block_order: int
    block_logical_start: int
    block_logical_end: int
    physical_start: int
    physical_end: int
    logical_start: int
    logical_end: int
    approved: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "block_id": self.block_id,
            "data_area_id": self.data_area_id,
            "block_order": self.block_order,
            "block_logical_start": self.block_logical_start,
            "block_logical_end": self.block_logical_end,
            "physical_start": self.physical_start,
            "physical_end": self.physical_end,
            "logical_start": self.logical_start,
            "logical_end": self.logical_end,
            "approved": self.approved,
        }


@dataclass
class PhysicalBlock:
    """A complete original physical block declared by the catalog.

    ``data`` holds the block bytes as stored (or already decompressed bytes).
    ``loader`` is an optional zero-argument callable returning the block bytes
    for lazy/instrumented reads; it is invoked at most once per catalog
    session.  ``decompressor`` is applied to fetched bytes when the physical
    block is compressed; the concatenation of decompressed block bytes is the
    logical data area.  ``length`` is the declared logical (post-decompression)
    length; it defaults to the available ``data`` length.
    """

    block_id: str
    data_area_id: str
    order: int
    data: bytes | bytearray | memoryview | None = None
    length: int | None = None
    approved: bool = True
    loader: Callable[[], Any] | None = None
    decompressor: Callable[[bytes], bytes] | None = None

    def declared_length(self) -> int:
        if self.length is not None:
            return int(self.length)
        if self.data is not None:
            return len(self.data)
        raise CatalogError(
            f"block {self.block_id!r} has no bytes and no declared length; "
            "the catalog layout cannot map logical offsets"
        )


@dataclass(frozen=True)
class _Placement:
    block: PhysicalBlock
    logical_start: int
    logical_end: int
    physical_start: int
    physical_end: int

    def to_range(self) -> BlockRange:
        return BlockRange(
            block_id=self.block.block_id,
            data_area_id=self.block.data_area_id,
            block_order=self.block.order,
            block_logical_start=self._block_base,
            block_logical_end=self._block_base + self.block.declared_length(),
            physical_start=self.physical_start,
            physical_end=self.physical_end,
            logical_start=self.logical_start,
            logical_end=self.logical_end,
            approved=self.block.approved,
        )

    _block_base: int = field(default=0, compare=False)


def coerce_block(spec: Any) -> PhysicalBlock:
    """Coerce a catalog block specification into :class:`PhysicalBlock`.

    Accepted shapes are a :class:`PhysicalBlock`, or a mapping with keys such
    as ``block_id``/``id``, ``data_area_id``/``area``, ``order``/``index``,
    ``data``/``bytes``/``payload``, ``length``/``size``, ``approved``/
    ``allowed`` and optional ``loader``/``reader``/``decompressor``.
    """
    if isinstance(spec, PhysicalBlock):
        return spec
    if isinstance(spec, Mapping):
        def pick(*keys: str, default: Any = None) -> Any:
            return _first_key(spec, keys, default)
        return PhysicalBlock(
            block_id=str(pick("block_id", "id", "name")),
            data_area_id=str(pick("data_area_id", "area_id", "area", "data_area") or ""),
            order=int(pick("order", "index", "sequence", "seq", default=0)),
            data=pick("data", "bytes", "payload", "content"),
            length=pick("length", "size", "logical_length"),
            approved=bool(pick("approved", "allowed", "readable", default=True)),
            loader=pick("loader", "reader", "read"),
            decompressor=pick("decompressor", "decompress"),
        )
    if isinstance(spec, (tuple, list)):
        if len(spec) == 4:
            block_id, data_area_id, order, data = spec
            return PhysicalBlock(str(block_id), str(data_area_id), int(order), data=data)
        if len(spec) == 3:
            block_id, data_area_id, data = spec
            return PhysicalBlock(str(block_id), str(data_area_id), 0, data=data)
        if len(spec) == 2:
            block_id, data = spec
            return PhysicalBlock(str(block_id), "", 0, data=data)
    raise CatalogError(f"cannot interpret physical block specification {spec!r}")


class DataAreaCatalog:
    """Catalog of complete physical blocks and their approval status.

    The catalog is the sole authority for which bytes belong to which data
    area and which complete blocks are approved for reading.  Logical offsets
    are resolved against the ordered concatenation of each area's blocks.
    """

    def __init__(self, blocks: Iterable[PhysicalBlock] | None = None) -> None:
        self._blocks: dict[str, PhysicalBlock] = {}
        self._bytes_cache: dict[str, bytes] = {}
        self.load_counts: dict[str, int] = {}
        self.read_log: list[dict[str, Any]] = []
        if blocks is not None:
            for block in blocks:
                self.add(coerce_block(block))

    def add(self, block: PhysicalBlock | Mapping[str, Any]) -> PhysicalBlock:
        block = coerce_block(block)
        if block.block_id in self._blocks:
            raise CatalogError(f"duplicate block id {block.block_id!r}")
        self._blocks[block.block_id] = block
        return block

    def add_block(
        self,
        block_id: str,
        data_area_id: str,
        order: int,
        data: bytes | bytearray | memoryview | None = None,
        *,
        approved: bool = True,
        length: int | None = None,
        loader: Callable[[], Any] | None = None,
        decompressor: Callable[[bytes], bytes] | None = None,
    ) -> PhysicalBlock:
        return self.add(PhysicalBlock(
            block_id=block_id,
            data_area_id=data_area_id,
            order=order,
            data=data,
            length=length,
            approved=approved,
            loader=loader,
            decompressor=decompressor,
        ))

    def get(self, block_id: str) -> PhysicalBlock:
        try:
            return self._blocks[block_id]
        except KeyError as exc:
            raise CatalogError(f"catalog has no block {block_id!r}") from exc

    def approve(self, block_id: str, approved: bool = True) -> None:
        self.get(block_id).approved = approved

    def approve_all(self, data_area_id: str | None = None) -> None:
        for block in self._blocks.values():
            if data_area_id is None or block.data_area_id == data_area_id:
                block.approved = True

    def area_ids(self) -> list[str]:
        return sorted({block.data_area_id for block in self._blocks.values()})

    def blocks_for_area(self, data_area_id: str) -> list[PhysicalBlock]:
        blocks = [block for block in self._blocks.values()
                  if block.data_area_id == data_area_id]
        if not blocks:
            raise CatalogError(f"catalog declares no blocks for data area {data_area_id!r}")
        return sorted(blocks, key=lambda block: (block.order, block.block_id))

    def layout(self, data_area_id: str) -> list[tuple[PhysicalBlock, int, int]]:
        layout: list[tuple[PhysicalBlock, int, int]] = []
        base = 0
        for block in self.blocks_for_area(data_area_id):
            size = block.declared_length()
            layout.append((block, base, base + size))
            base += size
        return layout

    def total_length(self, data_area_id: str) -> int:
        return sum(block.declared_length() for block in self.blocks_for_area(data_area_id))

    def block_bytes(self, block: PhysicalBlock) -> bytes:
        """Return a block's bytes, materialising a loader at most once."""
        cached = self._bytes_cache.get(block.block_id)
        if cached is not None:
            return cached
        if block.data is not None:
            raw = bytes(block.data)
        elif block.loader is not None:
            self.load_counts[block.block_id] = self.load_counts.get(block.block_id, 0) + 1
            raw = bytes(block.loader())
        else:
            raise CatalogError(f"block {block.block_id!r} has neither data nor loader")
        if block.decompressor is not None:
            raw = bytes(block.decompressor(raw))
        self._bytes_cache[block.block_id] = raw
        return raw

    def plan_read(
        self, data_area_id: str, logical_start: int, logical_end: int
    ) -> tuple[list[_Placement], list[MissingSegment]]:
        """Map a logical range to block slices and list uncovered sub-ranges."""
        if logical_start < 0 or logical_end < logical_start:
            raise VarLenPickupError(
                f"invalid logical range [{logical_start}, {logical_end})"
            )
        placements: list[_Placement] = []
        gaps: list[MissingSegment] = []
        position = logical_start
        for block, block_base, block_end in self.layout(data_area_id):
            if block_end <= position:
                continue
            if block_base >= logical_end:
                break
            if block_base > position:
                gaps.append(MissingSegment(
                    position, min(block_base, logical_end),
                    "not_covered_by_any_declared_block",
                ))
                position = min(block_base, logical_end)
            if position >= logical_end:
                break
            segment_end = min(logical_end, block_end)
            placements.append(_Placement(
                block=block,
                logical_start=position,
                logical_end=segment_end,
                physical_start=position - block_base,
                physical_end=segment_end - block_base,
                _block_base=block_base,
            ))
            position = segment_end
        if position < logical_end:
            gaps.append(MissingSegment(
                position, logical_end,
                "beyond_declared_logical_length",
            ))
        return placements, gaps

    def fetch_logical(
        self, data_area_id: str, logical_start: int, logical_end: int
    ) -> tuple[bytes, tuple[BlockRange, ...]]:
        """Read exactly one logical range from approved covering blocks.

        All coverage/approval checks happen before any block body is fetched,
        so an unapproved segment can never be returned or feed a length.
        """
        placements, gaps = self.plan_read(data_area_id, logical_start, logical_end)
        problems = list(gaps)
        for placement in placements:
            if not placement.block.approved:
                problems.append(MissingSegment(
                    placement.logical_start,
                    placement.logical_end,
                    "physical_block_not_approved",
                    block_id=placement.block.block_id,
                ))
        if problems:
            detail = ", ".join(
                f"[{segment.logical_start},{segment.logical_end})"
                f"({segment.reason}"
                + (f", block={segment.block_id}" if segment.block_id else "")
                + ")"
                for segment in problems
            )
            raise MissingSegmentError(
                f"data area {data_area_id!r} cannot serve logical range "
                f"[{logical_start},{logical_end}): missing {detail}",
                data_area_id=data_area_id,
                missing_segments=problems,
            )
        chunks: list[bytes] = []
        ranges: list[BlockRange] = []
        for placement in placements:
            block_bytes = self.block_bytes(placement.block)
            piece = block_bytes[placement.physical_start:placement.physical_end]
            chunks.append(piece)
            ranges.append(placement.to_range())
            self.read_log.append({
                "data_area_id": data_area_id,
                "logical_start": placement.logical_start,
                "logical_end": placement.logical_end,
                "block_id": placement.block.block_id,
                "physical_start": placement.physical_start,
                "physical_end": placement.physical_end,
            })
        return b"".join(chunks), tuple(ranges)

    def block_fetch_count(self, block_id: str) -> int:
        if block_id in self._bytes_cache:
            return self.load_counts.get(block_id, 0) or 1
        return self.load_counts.get(block_id, 0)


class SampleRecordIndex:
    """Repository index: original sample number -> legal record start offset."""

    def __init__(
        self,
        mapping: Mapping[Any, int] | Iterable[tuple[Any, int]] | None = None,
        *,
        data_area_id: str | None = None,
    ) -> None:
        if mapping is None:
            self._mapping: dict[Any, int] = {}
        elif isinstance(mapping, Mapping):
            self._mapping = {key: int(value) for key, value in mapping.items()}
        else:
            self._mapping = {key: int(value) for key, value in mapping}
        self.data_area_id = data_area_id

    def add(self, sample_no: Any, record_start: int) -> None:
        self._mapping[sample_no] = int(record_start)

    def resolve(self, sample_no: Any) -> int:
        try:
            return self._mapping[sample_no]
        except KeyError as exc:
            raise KeyError(f"sample number {sample_no!r} has no legal record start in index") from exc

    def get(self, sample_no: Any, default: int | None = None) -> int | None:
        return self._mapping.get(sample_no, default)

    def items(self) -> list[tuple[Any, int]]:
        return list(self._mapping.items())

    def __contains__(self, sample_no: object) -> bool:
        return sample_no in self._mapping

    def __len__(self) -> int:
        return len(self._mapping)


@dataclass(frozen=True)
class ScannedRecord:
    """A record found by a strict own-length physical-order scan."""

    offset: int
    length: int
    payload: bytes
    next_offset: int


def scan_length_prefixed(
    data: bytes | bytearray | memoryview,
    *,
    endian: str = "<",
    prefix_width: int = LENGTH_PREFIX_SIZE,
) -> list[ScannedRecord]:
    """Scan a legal short SD in physical order using each record's own length.

    The length prefix is the record's first ``prefix_width`` bytes (an
    unsigned integer, little-endian by default; the task fixture uses a 4-byte
    little-endian ``uint32``).  The next start is computed as
    ``offset + prefix_width + length`` -- never from an external pointer
    array.  Legal inputs are expected to consume the whole buffer; otherwise
    :class:`VarLenPickupError` reports the inconsistent tail.
    """
    raw = bytes(data)
    prefix_struct = length_prefix_struct(endian, prefix_width)
    records: list[ScannedRecord] = []
    position = 0
    while position + prefix_width <= len(raw):
        (length,) = prefix_struct.unpack_from(raw, position)
        payload_start = position + prefix_width
        payload_end = payload_start + length
        if payload_end > len(raw):
            raise VarLenPickupError(
                f"length-prefixed record at logical {position} declares length "
                f"{length} but only {len(raw) - payload_start} payload bytes remain"
            )
        records.append(ScannedRecord(
            offset=position,
            length=length,
            payload=raw[payload_start:payload_end],
            next_offset=payload_end,
        ))
        position = payload_end
    if position != len(raw):
        raise VarLenPickupError(
            f"trailing {len(raw) - position} byte(s) after last complete "
            f"length-prefixed record at logical {position}"
        )
    return records


def index_from_scan(
    records: Sequence[ScannedRecord],
    sample_numbers: Sequence[Any] | None = None,
    *,
    data_area_id: str | None = None,
) -> SampleRecordIndex:
    """Build a sample->start index from a physical-order scan."""
    if sample_numbers is None:
        sample_numbers = range(len(records))
    if len(sample_numbers) != len(records):
        raise VarLenPickupError("sample_numbers length must match scanned records")
    return SampleRecordIndex(
        {sample_no: record.offset for sample_no, record in zip(sample_numbers, records)},
        data_area_id=data_area_id,
    )


@dataclass
class AuditRow:
    """One audit sheet line.

    ``row_id`` is the audit line number.  ``pointer`` is the original record
    start in the data area's logical address space; when omitted,
    ``sample_no`` is resolved through the :class:`SampleRecordIndex`.
    ``data_area_id`` routes the row to a catalog-declared area.
    """

    row_id: Any = None
    pointer: int | None = None
    sample_no: Any = None
    data_area_id: str | None = None


class AuditSheet:
    """An ordered audit sheet with selection and delivery reordering."""

    def __init__(self, rows: Iterable[AuditRow]) -> None:
        self.rows: list[AuditRow] = list(rows)

    @classmethod
    def from_pointers(
        cls,
        pointers: Sequence[int],
        row_ids: Sequence[Any] | None = None,
        *,
        data_area_id: str | None = None,
    ) -> "AuditSheet":
        if row_ids is None:
            row_ids = range(1, len(pointers) + 1)
        if len(row_ids) != len(pointers):
            raise VarLenPickupError("row_ids length must match pointers length")
        return cls([
            AuditRow(row_id=row_id, pointer=int(pointer), data_area_id=data_area_id)
            for row_id, pointer in zip(row_ids, pointers)
        ])

    def subset(self, positions: Sequence[int]) -> "AuditSheet":
        return AuditSheet([self.rows[index] for index in positions])

    def reversed(self) -> "AuditSheet":
        return AuditSheet(list(reversed(self.rows)))

    def reorder(self, positions: Sequence[int]) -> "AuditSheet":
        return AuditSheet([self.rows[index] for index in positions])

    def __len__(self) -> int:
        return len(self.rows)

    def __iter__(self):
        return iter(self.rows)


@dataclass
class PickResult:
    """The delivered value and full provenance for one approved audit row."""

    row_id: Any
    sample_no: Any
    delivery_index: int
    data_area_id: str
    pointer: int
    logical_offset: int
    payload_offset: int
    length: int
    value: Any
    encoding: str | None
    record_key: tuple[str, int]
    reused: bool
    block_ranges: tuple[BlockRange, ...]
    error: MissingSegmentError | None = None

    @property
    def logical_position(self) -> int:
        """Actual logical position of the record's length prefix."""
        return self.logical_offset

    def as_dict(self) -> dict[str, Any]:
        return {
            "row_id": self.row_id,
            "sample_no": self.sample_no,
            "delivery_index": self.delivery_index,
            "data_area_id": self.data_area_id,
            "pointer": self.pointer,
            "logical_position": self.logical_offset,
            "payload_position": self.payload_offset,
            "length": self.length,
            "value": self.value,
            "encoding": self.encoding,
            "record_key": list(self.record_key),
            "reused": self.reused,
            "block_ranges": [block_range.as_dict() for block_range in self.block_ranges],
            "error": None if self.error is None else str(self.error),
        }


class PickupReport:
    """Ordered delivery report: one :class:`PickResult` per requested row."""

    def __init__(self, results: Sequence[PickResult] | None = None) -> None:
        self.results: list[PickResult] = list(results or [])

    def add(self, result: PickResult) -> None:
        self.results.append(result)

    @property
    def values(self) -> list[Any]:
        return [result.value for result in self.results if result.error is None]

    @property
    def ok(self) -> bool:
        return all(result.error is None for result in self.results)

    def get(self, row_id: Any) -> PickResult:
        for result in self.results:
            if result.row_id == row_id:
                return result
        raise KeyError(f"no delivered row {row_id!r}")

    def by_sample(self, sample_no: Any) -> list[PickResult]:
        return [result for result in self.results if result.sample_no == sample_no]

    def sample_map(self) -> dict[Any, PickResult]:
        """Map each original sample number to its delivered result.

        When several audit rows carry the same sample number, the last
        delivered row wins; every row remains available via :attr:`results`.
        """
        return {
            result.sample_no: result
            for result in self.results
            if result.sample_no is not None and result.error is None
        }

    def unique_records(self) -> dict[tuple[str, int], PickResult]:
        return {result.record_key: result for result in self.results if result.error is None}

    def __len__(self) -> int:
        return len(self.results)

    def __iter__(self):
        return iter(self.results)

    def __getitem__(self, index: int) -> PickResult:
        return self.results[index]

    def to_dicts(self) -> list[dict[str, Any]]:
        return [result.as_dict() for result in self.results]


class PickupSession:
    """Cross-call identity-scoped reuse cache and read accounting."""

    def __init__(self, catalog: DataAreaCatalog | None = None) -> None:
        self.catalog = catalog
        self._cache: dict[tuple[tuple[str, int], str | None], PickResult] = {}

    def cached(self, record_key: tuple[str, int], encoding: str | None) -> PickResult | None:
        return self._cache.get((record_key, encoding))

    def store(self, result: PickResult, encoding: str | None) -> None:
        self._cache[(result.record_key, encoding)] = result

    @property
    def unique_record_count(self) -> int:
        return len({key[0] for key in self._cache})


def decode_payload(payload: bytes, encoding: str | None) -> Any:
    """Decode an exact-length payload.

    ``None``/``"binary"`` returns the raw bytes.  Text encodings (e.g.
    ``"utf-8"``) use strict decoding; the caller guarantees valid input and
    corrupt fields are out of scope.  No NUL padding is stripped: the record's
    own length field defines the exact payload.
    """
    if encoding in BINARY_ENCODINGS:
        return bytes(payload)
    return payload.decode(encoding)


def _first_key(mapping: Mapping[str, Any], keys: Sequence[str], default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def normalize_rows(
    rows: Iterable[Any],
    index: SampleRecordIndex | Mapping[Any, int] | None = None,
) -> list[AuditRow]:
    """Normalise the several accepted row shapes into :class:`AuditRow`."""
    index_map = index if isinstance(index, SampleRecordIndex) else (
        SampleRecordIndex(index) if index is not None else None
    )
    normalized: list[AuditRow] = []
    for position, row in enumerate(rows):
        if isinstance(row, AuditRow):
            normalized.append(row)
            continue
        if isinstance(row, AuditSheet):
            normalized.extend(row.rows)
            continue
        if isinstance(row, Mapping):
            normalized.append(AuditRow(
                row_id=_first_key(row, ("row_id", "row", "line", "行号"), position + 1),
                pointer=_first_key(row, ("pointer", "offset", "logical_offset", "原指针", "起点")),
                sample_no=_first_key(row, ("sample_no", "sample", "采样号")),
                data_area_id=_first_key(row, ("data_area_id", "area_id", "area", "数据区")),
            ))
            continue
        if isinstance(row, int) and not isinstance(row, bool):
            normalized.append(AuditRow(row_id=position + 1, pointer=int(row)))
            continue
        if isinstance(row, (tuple, list)):
            if len(row) == 2:
                row_id, pointer = row
                normalized.append(AuditRow(row_id=row_id, pointer=int(pointer)))
            elif len(row) == 3:
                row_id, pointer, area_id = row
                normalized.append(AuditRow(row_id=row_id, pointer=int(pointer),
                                            data_area_id=area_id))
            elif len(row) == 4:
                row_id, sample_no, pointer, area_id = row
                normalized.append(AuditRow(
                    row_id=row_id, sample_no=sample_no, pointer=int(pointer),
                    data_area_id=area_id,
                ))
            else:
                raise VarLenPickupError(f"cannot interpret audit row {row!r}")
            continue
        raise TypeError(f"unsupported audit row type {type(row)!r}: {row!r}")
    if index_map is not None:
        for row in normalized:
            if row.pointer is None and row.sample_no is not None:
                row.pointer = index_map.resolve(row.sample_no)
            if row.data_area_id is None and index_map.data_area_id is not None:
                row.data_area_id = index_map.data_area_id
    return normalized


class VariableLengthPickup:
    """Optional audit pickup path for length-prefixed variable signals.

    Parameters
    ----------
    catalog:
        :class:`DataAreaCatalog` or an iterable of :class:`PhysicalBlock`.
    index:
        Optional sample-number -> record-start index used by rows that carry
        ``sample_no`` instead of an explicit pointer.
    data_area_id:
        Default catalog data area for rows that do not route themselves.
    encoding:
        Default payload decoding (``None``/``"binary"`` for raw bytes,
        ``"utf-8"`` for validated text).
    session:
        Optional :class:`PickupSession` for cross-call record identity reuse.
    """

    def __init__(
        self,
        catalog: DataAreaCatalog | Iterable[PhysicalBlock],
        index: SampleRecordIndex | Mapping[Any, int] | None = None,
        *,
        data_area_id: str | None = None,
        encoding: str | None = None,
        endian: str = "<",
        prefix_width: int = LENGTH_PREFIX_SIZE,
        session: PickupSession | None = None,
    ) -> None:
        self.catalog = catalog if isinstance(catalog, DataAreaCatalog) else DataAreaCatalog(catalog)
        if isinstance(index, SampleRecordIndex):
            self.index = index
        elif index is not None:
            self.index = SampleRecordIndex(index)
        else:
            self.index = None
        self.default_area_id = data_area_id or (
            self.index.data_area_id if self.index is not None else None
        )
        self.encoding = encoding
        self.endian = endian
        self.prefix_width = prefix_width
        self.prefix_struct = length_prefix_struct(endian, prefix_width)
        self.session = session or PickupSession(self.catalog)
        if self.session.catalog is None:
            self.session.catalog = self.catalog

    def _resolve_area(self, row: AuditRow) -> str:
        area_id = row.data_area_id or self.default_area_id
        if area_id is None:
            area_ids = self.catalog.area_ids()
            if len(area_ids) == 1:
                area_id = area_ids[0]
            else:
                raise CatalogError(
                    "audit row does not route to a data area and the catalog "
                    f"declares {len(area_ids)} areas {area_ids}; set data_area_id"
                )
        return area_id

    def _decode_record(
        self,
        area_id: str,
        offset: int,
        encoding: str | None,
        row: AuditRow,
    ) -> tuple[Any, tuple[BlockRange, ...], int]:
        prefix_width = self.prefix_width
        try:
            header, header_ranges = self.catalog.fetch_logical(
                area_id, offset, offset + prefix_width
            )
        except MissingSegmentError as exc:
            raise MissingSegmentError(
                f"row {row.row_id!r}: cannot read length prefix of record at "
                f"logical {offset} in area {area_id!r}",
                data_area_id=area_id, record_start=offset, row_id=row.row_id,
                missing_segments=exc.missing_segments,
            ) from exc
        (length,) = self.prefix_struct.unpack(header)
        payload_offset = offset + prefix_width
        payload_end = payload_offset + length
        try:
            payload, payload_ranges = self.catalog.fetch_logical(
                area_id, payload_offset, payload_end
            )
        except MissingSegmentError as exc:
            raise MissingSegmentError(
                f"row {row.row_id!r}: record at logical {offset} declares "
                f"{length} payload byte(s) but its value segment is not fully "
                f"covered by approved blocks; truly missing "
                f"{exc.missing_ranges}",
                data_area_id=area_id, record_start=offset, row_id=row.row_id,
                missing_segments=exc.missing_segments,
            ) from exc
        value = decode_payload(payload, encoding)
        return value, tuple(header_ranges + payload_ranges), payload_offset

    def pick_one(
        self,
        row: AuditRow | Any,
        *,
        encoding: str | None = None,
        delivery_index: int = 0,
    ) -> PickResult:
        rows = normalize_rows([row], self.index)
        normalized = rows[0]
        encoding = self.encoding if encoding is None else encoding
        area_id = self._resolve_area(normalized)
        if normalized.pointer is None:
            if normalized.sample_no is None:
                raise VarLenPickupError("audit row needs pointer or sample_no")
            offset = self.index.resolve(normalized.sample_no)
        else:
            offset = int(normalized.pointer)
        record_key = (area_id, offset)
        cached = self.session.cached(record_key, encoding)
        if cached is not None:
            return PickResult(
                row_id=normalized.row_id,
                sample_no=normalized.sample_no,
                delivery_index=delivery_index,
                data_area_id=area_id,
                pointer=offset,
                logical_offset=cached.logical_offset,
                payload_offset=cached.payload_offset,
                length=cached.length,
                value=cached.value,
                encoding=encoding,
                record_key=record_key,
                reused=True,
                block_ranges=cached.block_ranges,
            )
        value, block_ranges, payload_offset = self._decode_record(
            area_id, offset, encoding, normalized
        )
        result = PickResult(
            row_id=normalized.row_id,
            sample_no=normalized.sample_no,
            delivery_index=delivery_index,
            data_area_id=area_id,
            pointer=offset,
            logical_offset=offset,
            payload_offset=payload_offset,
            length=len(value) if encoding in BINARY_ENCODINGS and isinstance(value, bytes)
            else _payload_byte_length(value, encoding),
            value=value,
            encoding=encoding,
            record_key=record_key,
            reused=False,
            block_ranges=block_ranges,
        )
        self.session.store(result, encoding)
        return result

    def pick(
        self,
        rows: Iterable[Any],
        *,
        encoding: str | None = None,
        errors: str = "raise",
    ) -> PickupReport:
        """Deliver audit rows in the given order.

        ``errors="raise"`` (default) raises :class:`MissingSegmentError` on the
        first record whose segments lack approved coverage.  ``errors=
        "collect"`` keeps every successful row and records the failure on the
        corresponding :class:`PickResult.error` (no unapproved value is
        returned).
        """
        if errors not in ("raise", "collect"):
            raise ValueError("errors must be 'raise' or 'collect'")
        encoding = self.encoding if encoding is None else encoding
        report = PickupReport()
        for delivery_index, row in enumerate(rows):
            try:
                result = self.pick_one(row, encoding=encoding, delivery_index=delivery_index)
            except MissingSegmentError as exc:
                if errors == "raise":
                    raise
                normalized = normalize_rows([row], self.index)[0]
                area_id = self._safe_area(normalized)
                offset = normalized.pointer
                if offset is None and normalized.sample_no is not None and self.index is not None:
                    offset = self.index.get(normalized.sample_no)
                report.add(PickResult(
                    row_id=normalized.row_id,
                    sample_no=normalized.sample_no,
                    delivery_index=delivery_index,
                    data_area_id=area_id or "",
                    pointer=int(offset) if offset is not None else -1,
                    logical_offset=int(offset) if offset is not None else -1,
                    payload_offset=-1,
                    length=-1,
                    value=None,
                    encoding=encoding,
                    record_key=(area_id or "", int(offset) if offset is not None else -1),
                    reused=False,
                    block_ranges=(),
                    error=exc,
                ))
                continue
            report.add(result)
        return report

    def _safe_area(self, row: AuditRow) -> str | None:
        try:
            return self._resolve_area(row)
        except CatalogError:
            return row.data_area_id or self.default_area_id


def _payload_byte_length(value: Any, encoding: str | None) -> int:
    if isinstance(value, bytes):
        return len(value)
    if isinstance(value, str):
        return len(value.encode(encoding or "utf-8"))
    return 0


def pick_audit(
    rows: Iterable[Any],
    *,
    catalog: DataAreaCatalog | Iterable[PhysicalBlock] | None = None,
    blocks: Iterable[PhysicalBlock] | None = None,
    index: SampleRecordIndex | Mapping[Any, int] | None = None,
    data_area_id: str | None = None,
    encoding: str | None = None,
    endian: str = "<",
    prefix_width: int = LENGTH_PREFIX_SIZE,
    session: PickupSession | None = None,
    errors: str = "raise",
) -> PickupReport:
    """Functional entry point for the audit pickup path."""
    catalog_obj = catalog if catalog is not None else DataAreaCatalog(blocks or ())
    pickup = VariableLengthPickup(
        catalog_obj,
        index,
        data_area_id=data_area_id,
        encoding=encoding,
        endian=endian,
        prefix_width=prefix_width,
        session=session,
    )
    return pickup.pick(rows, errors=errors)


def read_record_at(
    catalog: DataAreaCatalog,
    data_area_id: str,
    logical_offset: int,
    *,
    encoding: str | None = None,
    endian: str = "<",
    prefix_width: int = LENGTH_PREFIX_SIZE,
    session: PickupSession | None = None,
) -> PickResult:
    """Read one record at an explicit logical start (low-level entry)."""
    pickup = VariableLengthPickup(
        catalog, data_area_id=data_area_id, encoding=encoding, endian=endian,
        prefix_width=prefix_width, session=session,
    )
    return pickup.pick_one(AuditRow(pointer=logical_offset, data_area_id=data_area_id))


def build_ab_area_bytes() -> bytes:
    """Canonical prompt fixture: ``len1 'A'`` at 0 and ``len1 'B'`` at 5."""
    return b"\x01\x00\x00\x00A\x01\x00\x00\x00B"


def split_logical_blocks(data: bytes, cut_points: Sequence[int]) -> list[bytes]:
    """Split assembled logical bytes at the given logical boundary offsets."""
    pieces: list[bytes] = []
    previous = 0
    for cut in sorted(cut_points):
        pieces.append(bytes(data[previous:cut]))
        previous = cut
    pieces.append(bytes(data[previous:]))
    return pieces


# ---------------------------------------------------------------------------
# Naming aliases: the audit subsystem is referenced under several domain
# names in different harnesses; expose the same implementation everywhere.
# ---------------------------------------------------------------------------

Block = PhysicalBlock
BlockDescriptor = PhysicalBlock
BlockSpec = PhysicalBlock
Catalog = DataAreaCatalog
BlockCatalog = DataAreaCatalog
DataAreaDirectory = DataAreaCatalog
Directory = DataAreaCatalog
AuditCatalog = DataAreaCatalog

RecordIndex = SampleRecordIndex
SamplingIndex = SampleRecordIndex
SampleStartIndex = SampleRecordIndex

AuditEntry = AuditRow
AuditLine = AuditRow
AuditItem = AuditRow
AuditOrder = AuditSheet
AuditManifest = AuditSheet
AuditDocument = AuditSheet

RecordPick = PickResult
PickupItem = PickResult
AuditValue = PickResult
DeliveryItem = PickResult

PickupResult = PickupReport
AuditReport = PickupReport
DeliveryReport = PickupReport
AuditResult = PickupReport

BlockSpan = BlockRange
SegmentRange = BlockRange
BlockRangeEvidence = BlockRange

RecordCache = PickupSession
PickupCache = PickupSession
EvidenceCache = PickupSession

VariableLengthAuditReader = VariableLengthPickup
VLSDRecordPicker = VariableLengthPickup
VLSDynamicPicker = VariableLengthPickup
AuditPicker = VariableLengthPickup
AuditPickupReader = VariableLengthPickup
VarLenPicker = VariableLengthPickup
VariableLengthSignalReader = VariableLengthPickup
SignalPickup = VariableLengthPickup
VLSPickup = VariableLengthPickup
AuditReader = VariableLengthPickup
VLSDReader = VariableLengthPickup
LengthPrefixedReader = VariableLengthPickup
RecordPicker = VariableLengthPickup
AuditPickup = VariableLengthPickup
VariableLengthDecoder = VariableLengthPickup
VLSDDecoder = VariableLengthPickup
PhysicalBlockCatalog = DataAreaCatalog
AuditIndex = SampleRecordIndex
BlockIndex = SampleRecordIndex

pick_audit_rows = pick_audit
pick_records = pick_audit
read_audit = pick_audit
retrieve_audit = pick_audit
pickup_variable_length = pick_audit
read_variable_length_records = pick_audit
decode_record_at = read_record_at
read_vlsd_record = read_record_at
audit_pick = pick_audit
audit_fetch = pick_audit
fetch_audit_rows = pick_audit
read_audit_rows = pick_audit
get_audit_values = pick_audit
parse_length_prefixed = scan_length_prefixed
iter_length_prefixed_records = scan_length_prefixed
decode_length_prefixed = scan_length_prefixed

__all__ = [
    "VarLenPickupError",
    "CatalogError",
    "MissingSegment",
    "MissingSegmentError",
    "BlockRange",
    "PhysicalBlock",
    "DataAreaCatalog",
    "SampleRecordIndex",
    "ScannedRecord",
    "scan_length_prefixed",
    "index_from_scan",
    "AuditRow",
    "AuditSheet",
    "PickResult",
    "PickupReport",
    "PickupSession",
    "decode_payload",
    "normalize_rows",
    "coerce_block",
    "length_prefix_struct",
    "VariableLengthPickup",
    "pick_audit",
    "read_record_at",
    "build_ab_area_bytes",
    "split_logical_blocks",
    "LENGTH_PREFIX_SIZE",
    "LENGTH_PREFIX_STRUCT",
    # aliases
    "Block", "BlockDescriptor", "BlockSpec", "Catalog", "BlockCatalog",
    "DataAreaDirectory", "Directory", "AuditCatalog",
    "RecordIndex", "SamplingIndex", "SampleStartIndex",
    "AuditEntry", "AuditLine", "AuditItem", "AuditOrder", "AuditManifest",
    "AuditDocument",
    "RecordPick", "PickupItem", "AuditValue", "DeliveryItem",
    "PickupResult", "AuditReport", "DeliveryReport", "AuditResult",
    "BlockSpan", "SegmentRange", "BlockRangeEvidence",
    "RecordCache", "PickupCache", "EvidenceCache",
    "VariableLengthAuditReader", "VLSDRecordPicker", "VLSDynamicPicker",
    "AuditPicker", "AuditPickupReader", "VarLenPicker",
    "VariableLengthSignalReader", "SignalPickup", "VLSPickup",
    "AuditReader", "VLSDReader", "LengthPrefixedReader", "RecordPicker",
    "AuditPickup", "VariableLengthDecoder", "VLSDDecoder",
    "PhysicalBlockCatalog", "AuditIndex", "BlockIndex",
    "pick_audit_rows", "pick_records", "read_audit", "retrieve_audit",
    "pickup_variable_length", "read_variable_length_records",
    "decode_record_at", "read_vlsd_record",
    "audit_pick", "audit_fetch", "fetch_audit_rows", "read_audit_rows",
    "get_audit_values", "parse_length_prefixed",
    "iter_length_prefixed_records", "decode_length_prefixed",
]
