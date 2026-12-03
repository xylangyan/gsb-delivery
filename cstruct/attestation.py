#!/usr/bin/env python
# Copyright (c) 2013-2025 Andrea Bonomi <andrea.bonomi@gmail.com>
#
# Published under the terms of the MIT license.

"""
Signed approval of a reading volume shared by two record readers.

Both readers use ``MemCStruct`` with the same declaration::

    struct { uint8_t kind; uint16_t n; uint8_t samples[]; }

The packed reader uses ``LITTLE_ENDIAN`` and steps by ``3 + n`` bytes.  The
native reader uses ``NATIVE_ORDER``, so its record has a pad byte after
``kind``, ``n`` at offset 2, ``samples`` at offset 4, and the whole record is
rounded up to a multiple of two bytes.

``certify_volume`` chooses one common byte string.  Every ticket must select
the same option at each of its intervals; the total option cost is minimised.
Bytes not covered by a ticket keep their original value.  The resulting volume
is then re-read with unmodified ``MemCStruct`` instances, and the record starts
and checking-field sources are returned.
"""

from __future__ import annotations

import heapq
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from typing import (
    Any,
    Dict,
    FrozenSet,
    Hashable,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from .base import LITTLE_ENDIAN, NATIVE_ORDER
from .exceptions import CStructException
from .mem_cstruct import MemCStruct

__all__ = [
    "PACKED",
    "NATIVE",
    "Span",
    "Segment",
    "RecordSpec",
    "RecordRequirement",
    "SegmentTable",
    "SideTable",
    "SideSpec",
    "TicketOption",
    "Ticket",
    "RecordReading",
    "CertificationResult",
    "AttestationError",
    "NoSolution",
    "certify_volume",
    "attest_volume",
    "issue_certified_volume",
    "verify_certified_volume",
    "read_side",
    "LOADING",
]

PACKED = "packed"
NATIVE = "native"
MAX_SAMPLES = 15

#: The shared C declaration, used to create two independent view classes.
LOADING = "struct { uint8_t kind; uint16_t n; uint8_t samples[]; };"


class AttestationError(CStructException):
    "Invalid approval description."


class NoSolution(AttestationError):
    "No ticket selection satisfies both signed tables."


@dataclass(frozen=True)
class Span:
    "Half-open byte interval ``[start, end)``."

    start: int
    end: int

    def __post_init__(self) -> None:
        if self.start < 0 or self.end < self.start:
            raise AttestationError(f"invalid span [{self.start}, {self.end})")

    @property
    def length(self) -> int:
        return self.end - self.start


#: A segment is a half-open span too.  The alias keeps call sites readable.
Segment = Span

Interval = Span


@dataclass(frozen=True)
class RecordSpec:
    """
    Commitments made by one record entry of a signed table.

    ``index`` is the zero-based record number inside the segment.  A ``None``
    commitment is not checked.  ``optional`` names fields which are explicitly
    marked as omittable; naming a field there suppresses its check even if a
    value is present.  ``samples`` checks the sample contents and
    ``samples_len`` checks only their count.
    """

    index: Optional[int] = None
    kind: Optional[int] = None
    n: Optional[int] = None
    samples: Optional[Tuple[int, ...]] = None
    samples_len: Optional[int] = None
    start: Optional[int] = None
    optional: FrozenSet[str] = field(default_factory=frozenset)

    @property
    def checked_fields(self) -> Tuple[str, ...]:
        result = []
        if "kind" not in self.optional and self.kind is not None:
            result.append("kind")
        if "n" not in self.optional and self.n is not None:
            result.append("n")
        if "samples" not in self.optional and self.samples is not None:
            result.append("samples")
        if ("samples_len" not in self.optional and "length" not in self.optional) and self.samples_len is not None:
            result.append("samples_len")
        if "start" not in self.optional and self.start is not None:
            result.append("start")
        return tuple(result)


RecordRequirement = RecordSpec


@dataclass
class SegmentTable:
    "Signed record entries for one segment."

    records: Any = field(default_factory=OrderedDict)
    count: Optional[int] = None
    start: Optional[int] = None
    end: Optional[int] = None

    @property
    def record_count(self) -> int:
        if self.count is not None:
            return self.count
        entries = self.entries
        if entries:
            return max(entries) + 1
        return 0

    @property
    def entries(self) -> Dict[int, RecordSpec]:
        cached = getattr(self, "_entries_cache", None)
        if cached is not None:
            return cached
        result: Dict[int, RecordSpec] = {}
        source = self.records
        if isinstance(source, Mapping):
            for key, value in source.items():
                index = _get(value, "index", default=key)
                result[int(key if index is None else index)] = _record_spec(value, int(key if index is None else index))
        else:
            for position, value in enumerate(source):
                index = getattr(value, "index", None)
                if isinstance(value, Mapping):
                    index = value.get("index", value.get("record", value.get("record_index", position)))
                result[int(position if index is None else index)] = _record_spec(value, int(position if index is None else index))
        self._entries_cache = result
        return result


@dataclass
class SideTable:
    "One signed approval table: one ``SegmentTable`` per volume segment."

    segments: Any
    name: str = ""

    def segment_tables(self, segments: Sequence[Span]) -> List[SegmentTable]:
        source = self.segments
        if isinstance(source, Mapping):
            source = [source.get(i, {}) for i in range(len(segments))]
        elif isinstance(source, SegmentTable):
            source = [source]
        result: List[SegmentTable] = []
        for position, item in enumerate(source):
            if isinstance(item, SegmentTable):
                table = item
            elif isinstance(item, Mapping):
                records = item.get("records", item.get("entries", item.get("record_specs", [])))
                count = item.get("count", item.get("record_count", None))
                start = item.get("start", None)
                end = item.get("end", None)
                table = SegmentTable(records=records, count=count, start=start, end=end)
            elif hasattr(item, "records") or hasattr(item, "entries"):
                table = SegmentTable(
                    records=getattr(item, "records", getattr(item, "entries", [])),
                    count=getattr(item, "count", getattr(item, "record_count", None)),
                    start=getattr(item, "start", None),
                    end=getattr(item, "end", None),
                )
            else:
                table = SegmentTable(records=item)
            result.append(table)
        if len(result) < len(segments):
            result.extend(SegmentTable() for _ in range(len(segments) - len(result)))
        return result[: len(segments)]


SideSpec = SideTable


@dataclass(frozen=True)
class TicketOption:
    """
    One complete replacement choice of a ticket.

    ``data`` is either ``None`` (no change), one byte string (used for the
    single interval, or repeated for intervals of equal length), or one byte
    string per interval.  A zero-change choice is only possible when the
    ticket explicitly lists a ``None`` choice or an option equal to the
    original interval bytes.
    """

    data: Any = None
    cost: int = 0


@dataclass(frozen=True)
class Ticket:
    "A ticket fixes one option at every one of its intervals."

    intervals: Tuple[Span, ...]
    options: Tuple[TicketOption, ...]
    ticket_id: Optional[Hashable] = None


@dataclass(frozen=True)
class RecordReading:
    "A record observed by one side after the common volume was reopened."

    side: str
    segment_index: int
    record_index: int
    start: int
    end: int
    kind: int
    n: int
    samples: Tuple[int, ...]
    sources: Dict[str, str] = field(default_factory=dict)


@dataclass
class CertificationResult:
    "Selected common volume and both readers' observations."

    volume: bytes
    cost: int
    records: Dict[str, List[RecordReading]]
    ticket_choices: Dict[Hashable, int]
    signatures: Dict[str, List[Dict[str, str]]]
    segments: Tuple[Span, ...] = ()

    @property
    def common_bytes(self) -> bytes:
        return self.volume

    @property
    def a_records(self) -> List[RecordReading]:
        return self.records.get("a", [])

    @property
    def b_records(self) -> List[RecordReading]:
        return self.records.get("b", [])

    @property
    def side_a_records(self) -> List[RecordReading]:
        return self.a_records

    @property
    def side_b_records(self) -> List[RecordReading]:
        return self.b_records

    def to_dict(self) -> Dict[str, Any]:
        return {
            "volume": list(self.volume),
            "cost": self.cost,
            "ticket_choices": {str(k): v for k, v in self.ticket_choices.items()},
            "segments": [{"start": s.start, "end": s.end} for s in self.segments],
            "records": {
                side: [
                    {
                        "segment": r.segment_index,
                        "record": r.record_index,
                        "start": r.start,
                        "end": r.end,
                        "kind": r.kind,
                        "n": r.n,
                        "samples": list(r.samples),
                        "sources": dict(r.sources),
                    }
                    for r in rows
                ]
                for side, rows in self.records.items()
            },
            "signatures": self.signatures,
        }


def _get(value: Any, *names: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        for name in names:
            if name in value:
                return value[name]
    else:
        for name in names:
            if hasattr(value, name):
                candidate = getattr(value, name)
                if not callable(candidate):
                    return candidate
    return default


def _span(value: Any) -> Span:
    if isinstance(value, Span):
        return value
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return Span(int(value[0]), int(value[1]))
    start = _get(value, "start", "begin", "offset", "from")
    end = _get(value, "end", "stop", "to")
    if start is None or end is None:
        raise AttestationError(f"invalid span {value!r}")
    return Span(int(start), int(end))


def _record_spec(value: Any, index: int) -> RecordSpec:
    if isinstance(value, RecordSpec):
        return value if value.index is not None else replace(value, index=index)
    optional = _get(value, "optional", "omit", "omitted", "skip", default=())
    optional = frozenset(str(x) for x in optional)
    sample_value = _get(value, "samples", "sample", "content", default=None)
    samples = None if sample_value is None else tuple(int(x) for x in sample_value)
    samples_len = _get(value, "samples_len", "sample_len", "length", "sample_count", "count", default=None)
    return RecordSpec(
        index=index,
        kind=_get(value, "kind", "record_kind", default=None),
        n=_get(value, "n", "sample_count_field", default=None),
        samples=samples,
        samples_len=None if samples_len is None else int(samples_len),
        start=_get(value, "start", "actual_start", "position", default=None),
        optional=optional,
    )


def _option(value: Any) -> TicketOption:
    if isinstance(value, TicketOption):
        return value
    if isinstance(value, Mapping):
        return TicketOption(
            data=_get(value, "data", "bytes", "replacement", "value"),
            cost=int(_get(value, "cost", "price", default=0)),
        )
    if isinstance(value, (bytes, bytearray)):
        return TicketOption(data=bytes(value), cost=0)
    if isinstance(value, (tuple, list)):
        if len(value) == 2 and isinstance(value[1], int) and not isinstance(value[0], int):
            return TicketOption(data=value[0], cost=int(value[1]))
        if len(value) == 2 and isinstance(value[0], int) and not isinstance(value[1], int):
            return TicketOption(data=value[1], cost=int(value[0]))
    return TicketOption(data=value, cost=0)


def _ticket(value: Any, position: int) -> Ticket:
    if isinstance(value, Ticket):
        return value
    intervals = _get(value, "intervals", "ranges", "spans", "regions")
    if intervals is None:
        raise AttestationError("a ticket needs intervals")
    options = _get(value, "options", "choices", "alternatives")
    if options is None:
        raise AttestationError("a ticket needs options")
    return Ticket(
        intervals=tuple(_span(x) for x in intervals),
        options=tuple(_option(x) for x in options),
        ticket_id=_get(value, "ticket_id", "id", "name", default=position),
    )


# ---------------------------------------------------------------------------
# Layout helpers


@dataclass(frozen=True)
class _Layout:
    "Byte offsets and record size for one reading convention."

    side: str
    byte_order: str
    kind_offset: int
    n_offset: int
    samples_offset: int
    alignment: int

    @property
    def header_end(self) -> int:
        return max(self.samples_offset, self.n_offset + 2, self.kind_offset + 1)

    def record_size(self, n: int) -> int:
        size = self.samples_offset + n
        if self.alignment:
            remainder = size % self.alignment
            if remainder:
                size += self.alignment - remainder
        return size


def _layout_for(byte_order: str, side: str) -> _Layout:
    cls = MemCStruct.parse(LOADING, __byte_order__=byte_order)
    fields = cls.__fields_types__
    alignment = cls.__alignment__ if byte_order != LITTLE_ENDIAN else 0
    return _Layout(
        side=side,
        byte_order=byte_order,
        kind_offset=fields["kind"].offset,
        n_offset=fields["n"].offset,
        samples_offset=fields["samples"].offset,
        alignment=alignment,
    )


_LAYOUTS = {
    "a": _layout_for(LITTLE_ENDIAN, "a"),
    "b": _layout_for(NATIVE_ORDER, "b"),
}


def _normalise_option_data(data: Any, intervals: Sequence[Span]) -> List[Optional[bytes]]:
    if data is None:
        return [None for _ in intervals]
    if isinstance(data, (bytes, bytearray)):
        result = [bytes(data) for _ in intervals]
    elif isinstance(data, (list, tuple)):
        if all(isinstance(x, int) for x in data):
            result = [bytes(data) for _ in intervals]
        elif len(data) == len(intervals):
            result = []
            for item in data:
                if item is None:
                    result.append(None)
                elif isinstance(item, (bytes, bytearray)):
                    result.append(bytes(item))
                else:
                    raise AttestationError("option data must be bytes or None")
        else:
            raise AttestationError("option data does not match the ticket intervals")
    else:
        raise AttestationError("option data must be bytes, a byte list, or one entry per interval")
    for item, interval in zip(result, intervals):
        if item is not None and len(item) != interval.length:
            raise AttestationError("replacement length does not match ticket interval length")
    return result


@dataclass(frozen=True)
class _TicketPlan:
    index: int
    public_id: Hashable
    intervals: Tuple[Span, ...]
    option_data: Tuple[Tuple[Optional[bytes], ...], ...]
    option_costs: Tuple[int, ...]
    last_end: int


def _ticket_plans(tickets: Iterable[Any], segments: Optional[Sequence[Span]] = None) -> List[_TicketPlan]:
    plans: List[_TicketPlan] = []
    all_intervals: List[Tuple[int, int, int]] = []
    for position, raw_ticket in enumerate(tickets):
        ticket = _ticket(raw_ticket, position)
        intervals = tuple(sorted(ticket.intervals, key=lambda x: (x.start, x.end)))
        for a, b in zip(intervals, intervals[1:]):
            if a.end > b.start:
                raise AttestationError("ticket intervals overlap")
        datas = []
        costs = []
        for raw_option in ticket.options:
            option = _option(raw_option)
            if option.cost < 0:
                raise AttestationError("ticket option costs must be non-negative")
            datas.append(tuple(_normalise_option_data(option.data, intervals)))
            costs.append(option.cost)
        if not datas:
            raise AttestationError("a ticket needs at least one option")
        plans.append(
            _TicketPlan(
                index=position,
                public_id=ticket.ticket_id if ticket.ticket_id is not None else position,
                intervals=intervals,
                option_data=tuple(datas),
                option_costs=tuple(costs),
                last_end=intervals[-1].end,
            )
        )
        for interval in intervals:
            if segments is not None and not any(
                segment.start <= interval.start and interval.end <= segment.end for segment in segments
            ):
                raise AttestationError("a ticket interval lies outside the signed segments")
            all_intervals.append((interval.start, interval.end, position))
    all_intervals.sort()
    for a, b in zip(all_intervals, all_intervals[1:]):
        if a[1] > b[0]:
            raise AttestationError("ticket intervals overlap")
    return plans


class _IntervalIndex:
    "Lookup a ticket interval covering a byte position."

    def __init__(self, plans: Sequence[_TicketPlan]) -> None:
        self.entries: List[Tuple[int, int, int, int]] = []
        for plan in plans:
            for interval_index, interval in enumerate(plan.intervals):
                self.entries.append((interval.start, interval.end, plan.index, interval_index))
        self.entries.sort()
        self.starts = [entry[0] for entry in self.entries]

    def covering(self, position: int) -> Optional[Tuple[int, int, int]]:
        import bisect

        index = bisect.bisect_right(self.starts, position) - 1
        if index < 0:
            return None
        start, end, plan_index, interval_index = self.entries[index]
        if start <= position < end:
            return plan_index, interval_index, position - start
        return None


def _active_key(active: Mapping[int, int]) -> Tuple[Tuple[int, int], ...]:
    return tuple(sorted((int(ticket), int(option)) for ticket, option in active.items()))


# ---------------------------------------------------------------------------
# Record table matching


def _record_sources(side: str, segment_index: int, record_index: int, spec: RecordSpec) -> Dict[str, str]:
    sources = {}
    for name in spec.checked_fields:
        sources[name] = f"{side}.segment{segment_index}.record{record_index}.{name}"
    return sources


def _check_record(
    side: str,
    segment_index: int,
    record_index: int,
    spec: Optional[RecordSpec],
    start: int,
    kind: int,
    n: int,
    samples: Sequence[int],
) -> Optional[Dict[str, str]]:
    if spec is None:
        return {}
    if spec.kind is not None and "kind" not in spec.optional and kind != spec.kind:
        return None
    if spec.n is not None and "n" not in spec.optional and n != spec.n:
        return None
    if spec.samples is not None and "samples" not in spec.optional:
        if tuple(samples) != tuple(spec.samples):
            return None
    if spec.samples_len is not None and "samples_len" not in spec.optional and "length" not in spec.optional:
        if len(samples) != spec.samples_len:
            return None
    if spec.start is not None and "start" not in spec.optional and start != spec.start:
        return None
    return _record_sources(side, segment_index, record_index, spec)


def _table_spec(table: SegmentTable, index: int) -> Optional[RecordSpec]:
    return table.entries.get(index)


# ---------------------------------------------------------------------------
# Small bounded scan state


def _normalise_segments(segments: Any) -> List[Span]:
    if isinstance(segments, Span):
        return [segments]
    if isinstance(segments, Mapping):
        return [_span(segments[key]) for key in sorted(segments)]
    return [_span(item) for item in segments]


def _side_table(side: Any, name: str, segments: Sequence[Span]) -> Tuple[List[SegmentTable], int]:
    if isinstance(side, SideTable):
        tables = side.segment_tables(segments)
    elif isinstance(side, SegmentTable):
        tables = SideTable([side]).segment_tables(segments)
    elif isinstance(side, Mapping):
        if "segments" in side:
            tables = SideTable(side["segments"], name=_get(side, "name", default=name)).segment_tables(segments)
        else:
            tables = SideTable([side]).segment_tables(segments)
    elif hasattr(side, "segments"):
        tables = SideTable(getattr(side, "segments"), name=getattr(side, "name", name)).segment_tables(segments)
    else:
        tables = SideTable(side).segment_tables(segments)
    total = 0
    for table in tables:
        total += table.record_count
    return tables, total


def _segment_bounds(segments: Sequence[Span], tables: Sequence[Dict[str, SegmentTable]]) -> List[Span]:
    result = list(segments)
    for segment_index, pair in enumerate(tables):
        for side, table in pair.items():
            if table.start is not None and table.start != result[segment_index].start:
                raise AttestationError(f"{side} segment {segment_index} start does not match the original volume")
            if table.end is not None and table.end != result[segment_index].end:
                raise AttestationError(f"{side} segment {segment_index} end does not match the original volume")
    return result


def _make_volume(original: bytes, plans: Sequence[_TicketPlan], choices: Mapping[int, int]) -> bytes:
    volume = bytearray(original)
    for ticket_index in sorted(choices):
        plan = plans[ticket_index]
        option = choices[ticket_index]
        datas = plan.option_data[option]
        for interval, data in zip(plan.intervals, datas):
            if data is not None:
                volume[interval.start : interval.end] = data
    return bytes(volume)


def _verify_volume(
    volume: bytes,
    segments: Sequence[Span],
    tables: Tuple[List[SegmentTable], List[SegmentTable]],
    original: bytes,
    plans: Sequence[_TicketPlan],
    choices: Mapping[int, int],
    cost: int,
) -> CertificationResult:
    "Reopen the selected volume with unmodified MemCStruct readers."

    records: Dict[str, List[RecordReading]] = {"a": [], "b": []}
    signatures: Dict[str, List[Dict[str, str]]] = {"a": [], "b": []}
    for side_number, side_name in enumerate(("a", "b")):
        layout = _LAYOUTS[side_name]
        table_list = tables[side_number]
        cls = MemCStruct.parse(LOADING, __byte_order__=layout.byte_order)
        for segment_index, segment in enumerate(segments):
            table = table_list[segment_index]
            entries = table.entries
            position = segment.start
            record_index = 0
            while position < segment.end:
                if record_index >= table.record_count:
                    raise AttestationError(f"{side_name} has more records than its signed count in segment {segment_index}")
                # Check bounds before letting the native view read any field.
                if position + layout.n_offset + 2 > segment.end:
                    raise AttestationError(f"{side_name} segment {segment_index} record {record_index} has no complete header")
                header = cls()
                header.unpack_from(volume, position)
                n = int(header.n)
                if n < 0 or n > MAX_SAMPLES:
                    raise AttestationError(f"{side_name} segment {segment_index} record {record_index} has invalid n={n}")
                size = layout.record_size(n)
                if position + size > segment.end:
                    raise AttestationError(f"{side_name} segment {segment_index} record {record_index} overruns the segment")
                # A fresh instance per record keeps its flexible length local.
                record = cls()
                record.unpack_from(volume, position, flexible_array_length=n)
                if hasattr(record, "size") and int(record.size) != size:
                    raise AttestationError(f"{side_name} flexible-array view size changed")
                kind = int(record.kind)
                samples = tuple(int(x) for x in record.samples)
                spec = entries.get(record_index)
                source = _check_record(side_name, segment_index, record_index, spec, position, kind, n, samples)
                if source is None:
                    raise AttestationError(f"{side_name} segment {segment_index} record {record_index} does not verify")
                reading = RecordReading(
                    side=side_name,
                    segment_index=segment_index,
                    record_index=record_index,
                    start=position,
                    end=position + size,
                    kind=kind,
                    n=n,
                    samples=samples,
                    sources=source,
                )
                records[side_name].append(reading)
                signatures[side_name].append({"record": str(record_index), "segment": str(segment_index), **source})
                position += size
                record_index += 1
            if record_index != table.record_count:
                raise AttestationError(f"{side_name} read {record_index} records but signed {table.record_count}")
            if position != segment.end:
                raise AttestationError(f"{side_name} did not finish segment {segment_index} at its end")

    choices_out = {plans[ticket].public_id: option for ticket, option in choices.items()}
    return CertificationResult(
        volume=volume,
        cost=cost,
        records=records,
        ticket_choices=choices_out,
        signatures=signatures,
        segments=tuple(segments),
    )


def certify_volume(
    original: Any,
    segments: Any,
    tables: Any = None,
    tickets: Any = (),
    *,
    original_volume: Any = None,
    side_a: Any = None,
    side_b: Any = None,
) -> CertificationResult:
    """
    Select and verify one common volume for both readers.

    Args:
        original: original volume bytes (or a path).
        segments: sequence of ``(start, end)`` half-open segment spans.
        tables: ``(side_a_table, side_b_table)``, or an object with those names.
        tickets: sequence of tickets.  Each ticket fixes one option at all of
        its intervals.

    Keyword aliases ``original_volume``, ``side_a`` and ``side_b`` are accepted
    for callers which name the parts explicitly.

    Returns:
        ``CertificationResult`` with the selected bytes, total cost, both
        readers' record positions and checked-field sources.

    Raises:
        AttestationError: malformed input.
        NoSolution: no ticket selection verifies both tables.
    """

    if original_volume is not None:
        original = original_volume
    if side_a is not None or side_b is not None:
        if tables is not None:
            raise AttestationError("give either tables or side_a/side_b, not both")
        tables = (side_a, side_b)
    if isinstance(original, (str, bytes, bytearray)) and not isinstance(original, bytes):
        if isinstance(original, str):
            with open(original, "rb") as handle:
                original = handle.read()
        else:
            original = bytes(original)
    if not isinstance(original, bytes):
        raise AttestationError("original volume must be bytes or a file path")
    if not isinstance(original, (str, bytes, bytearray)):
        raise AttestationError("original volume must be bytes or a file path")
    if isinstance(original, bytearray):
        original = bytes(original)

    spans = _normalise_segments(segments)
    if not spans:
        raise AttestationError("at least one segment is required")
    if any(span.end > len(original) for span in spans):
        raise AttestationError("a segment extends past the original volume")

    if tables is None:
        raise AttestationError("both signed tables are required")
    if isinstance(tables, Mapping):
        table_a = tables.get("a", tables.get("side_a"))
        table_b = tables.get("b", tables.get("side_b"))
    elif isinstance(tables, (tuple, list)) and len(tables) == 2:
        table_a, table_b = tables
    else:
        table_a = _get(tables, "a", "side_a")
        table_b = _get(tables, "b", "side_b")
    if table_a is None or table_b is None:
        raise AttestationError("both signed tables are required")

    tables_a, _ = _side_table(table_a, "a", spans)
    tables_b, _ = _side_table(table_b, "b", spans)
    spans = _segment_bounds(spans, [{"a": ta, "b": tb} for ta, tb in zip(tables_a, tables_b)])

    plans = _ticket_plans(tickets, spans)
    interval_index = _IntervalIndex(plans)
    min_costs = [min(plan.option_costs) for plan in plans]
    base_cost = sum(min_costs)

    solved = _solve_volume(spans, original, tables_a, tables_b, plans, min_costs, interval_index, base_cost)
    if solved is None:
        raise NoSolution("no ticket selection verifies both signed tables")
    choices, total_cost, volume = solved
    return _verify_volume(volume, spans, (tables_a, tables_b), original, plans, choices, total_cost)


attest_volume = certify_volume
issue_certified_volume = certify_volume


def read_side(
    volume: bytes,
    segments: Any,
    table: Any,
    side: str = "a",
) -> List[RecordReading]:
    "Read one side with unmodified ``MemCStruct`` instances (diagnostic helper)."

    if side not in ("a", "b"):
        raise AttestationError("side must be 'a' or 'b'")
    spans = _normalise_segments(segments)
    tables, _ = _side_table(table, side, spans)
    layout = _LAYOUTS[side]
    cls = MemCStruct.parse(LOADING, __byte_order__=layout.byte_order)
    result: List[RecordReading] = []
    for segment_index, segment in enumerate(spans):
        position = segment.start
        index = 0
        while position < segment.end:
            if position + layout.n_offset + 2 > segment.end:
                raise AttestationError(f"{side} cannot read record {index} in segment {segment_index}")
            header = cls()
            header.unpack_from(volume, position)
            n = int(header.n)
            if n > MAX_SAMPLES or position + layout.record_size(n) > segment.end:
                raise AttestationError(f"{side} cannot read record {index} in segment {segment_index}")
            record = cls()
            record.unpack_from(volume, position, flexible_array_length=n)
            samples = tuple(int(x) for x in record.samples)
            spec = tables[segment_index].entries.get(index)
            sources = _check_record(side, segment_index, index, spec, position, int(record.kind), n, samples) or {}
            result.append(
                RecordReading(
                    side=side,
                    segment_index=segment_index,
                    record_index=index,
                    start=position,
                    end=position + layout.record_size(n),
                    kind=int(record.kind),
                    n=n,
                    samples=samples,
                    sources=sources,
                )
            )
            position += layout.record_size(n)
            index += 1
    return result


def verify_certified_volume(result: CertificationResult, table_a: Any = None, table_b: Any = None) -> bool:
    "Re-run the signed tables against an already selected volume."

    if table_a is None or table_b is None:
        raise AttestationError("both signed tables are required")
    read_side(result.volume, result.segments, table_a, "a")
    read_side(result.volume, result.segments, table_b, "b")
    return True


# ---------------------------------------------------------------------------
# Global bounded scan


@dataclass(frozen=True)
class _Slot:
    positions: Tuple[int, ...]
    expected: Tuple[Optional[int], ...]
    stamp: Tuple[int, ...] = ()


@dataclass(frozen=True)
class _GlobalState:
    seg_a: int
    seg_b: int
    index_a: int
    index_b: int
    pos_a: int
    pos_b: int
    window: Tuple[Tuple[int, int], ...]
    active: Tuple[Tuple[int, int], ...]

    def key(self) -> Tuple[Any, ...]:
        return (
            self.seg_a,
            self.seg_b,
            self.index_a,
            self.index_b,
            self.pos_a,
            self.pos_b,
            self.window,
            self.active,
        )


@dataclass
class _GlobalNode:
    state: _GlobalState
    cost: int
    parent: Optional["_GlobalNode"]
    fixed: Tuple[Tuple[int, int], ...]


def _merge_bytes(
    window: Tuple[Tuple[int, int], ...], positions: Sequence[int], values: Sequence[int]
) -> Tuple[Tuple[int, int], ...]:
    assign = dict(window)
    for position, value in zip(positions, values):
        assign[position] = value
    return tuple(sorted(assign.items()))


def _trim_window(
    window: Tuple[Tuple[int, int], ...],
    before_a: int,
    before_b: int,
) -> Tuple[Tuple[int, int], ...]:
    "Keep bytes which a reader whose head is still behind can yet check."

    return tuple((position, value) for position, value in window if (position >= before_a and position >= before_b))


def _resolve_slot(
    state: _GlobalState,
    slot: _Slot,
    original: bytes,
    plans: Sequence[_TicketPlan],
    min_costs: Sequence[int],
    interval_index: _IntervalIndex,
) -> List[Tuple[Dict[int, int], int, Tuple[int, ...]]]:
    "Resolve one contiguous signed slot, branching newly needed tickets."

    branches: List[Tuple[Dict[int, int], int, Tuple[int, ...]]] = [(dict(state.active), 0, ())]
    known = dict(state.window)
    for position, expected in zip(slot.positions, slot.expected):
        next_branches: List[Tuple[Dict[int, int], int, Tuple[int, ...]]] = []
        for active, delta, values in branches:
            if position in known:
                value = known[position]
                if expected is None or value == expected:
                    next_branches.append((active, delta, values + (value,)))
                continue
            covered = interval_index.covering(position)
            if covered is None:
                value = original[position]
                if expected is None or value == expected:
                    next_branches.append((active, delta, values + (value,)))
                continue
            ticket_index, interval_index_in_ticket, offset = covered
            plan = plans[ticket_index]
            selected = active.get(ticket_index)
            if selected is not None:
                replacement = plan.option_data[selected][interval_index_in_ticket]
                value = original[position] if replacement is None else replacement[offset]
                if expected is None or value == expected:
                    next_branches.append((active, delta, values + (value,)))
                continue
            for option, datas in enumerate(plan.option_data):
                replacement = datas[interval_index_in_ticket]
                value = original[position] if replacement is None else replacement[offset]
                if expected is not None and value != expected:
                    continue
                new_active = dict(active)
                new_active[ticket_index] = option
                next_branches.append((new_active, delta + plan.option_costs[option] - min_costs[ticket_index], values + (value,)))
        best: Dict[Tuple[Tuple[Tuple[int, int], ...], Tuple[int, ...]], Tuple[Dict[int, int], int, Tuple[int, ...]]] = {}
        for item in next_branches:
            branch_key = (_active_key(item[0]), item[2])
            old = best.get(branch_key)
            if old is None or item[1] < old[1]:
                best[branch_key] = item
        branches = list(best.values())
        if not branches:
            return []
    return branches


def _header_slot(layout: _Layout, position: int, spec: Optional[RecordSpec]) -> _Slot:
    expected: Tuple[Optional[int], Optional[int]]
    if spec is not None and spec.n is not None and "n" not in spec.optional:
        expected = (spec.n & 0xFF, (spec.n >> 8) & 0xFF)
    else:
        expected = (None, None)
    return _Slot((position + layout.n_offset, position + layout.n_offset + 1), expected, (0, 1))


def _body_slot(layout: _Layout, position: int, spec: Optional[RecordSpec]) -> _Slot:
    if spec is None:
        kind: Optional[int] = None
        samples: Tuple[Optional[int], ...] = ()
    else:
        kind = None if "kind" in spec.optional else spec.kind
        samples = tuple(spec.samples) if spec.samples is not None and "samples" not in spec.optional else ()
    return _Slot(
        (position + layout.kind_offset,) + tuple(position + layout.samples_offset + j for j in range(len(samples))),
        (kind,) + samples,
    )


def _roll_segments(
    state: _GlobalState,
    segments: Sequence[Span],
    tables_a: Sequence[SegmentTable],
    tables_b: Sequence[SegmentTable],
) -> Optional[_GlobalState]:
    "Close completed segments and reject a side which cannot advance."

    seg_a, seg_b, index_a, index_b, pos_a, pos_b = (
        state.seg_a,
        state.seg_b,
        state.index_a,
        state.index_b,
        state.pos_a,
        state.pos_b,
    )
    if seg_a < len(segments):
        done_a = index_a >= tables_a[seg_a].record_count and pos_a >= segments[seg_a].end
        if done_a:
            seg_a += 1
            index_a = 0
            pos_a = segments[seg_a].start if seg_a < len(segments) else state.pos_a
        elif index_a > tables_a[seg_a].record_count or pos_a > segments[seg_a].end:
            return None
    if seg_b < len(segments):
        done_b = index_b >= tables_b[seg_b].record_count and pos_b >= segments[seg_b].end
        if done_b:
            seg_b += 1
            index_b = 0
            pos_b = segments[seg_b].start if seg_b < len(segments) else state.pos_b
        elif index_b > tables_b[seg_b].record_count or pos_b > segments[seg_b].end:
            return None
    return _GlobalState(seg_a, seg_b, index_a, index_b, pos_a, pos_b, state.window, state.active)


def _solve_volume(
    segments: Sequence[Span],
    original: bytes,
    tables_a: Sequence[SegmentTable],
    tables_b: Sequence[SegmentTable],
    plans: Sequence[_TicketPlan],
    min_costs: Sequence[int],
    interval_index: _IntervalIndex,
    base_cost: int,
) -> Optional[Tuple[Dict[int, int], int, bytes]]:
    "Find the cheapest global scan, keeping cross-segment ticket choices."

    layouts = (_LAYOUTS["a"], _LAYOUTS["b"])
    start_position = segments[0].start if segments else 0
    start_state = _GlobalState(0, 0, 0, 0, start_position, start_position, (), ())
    start_node = _GlobalNode(start_state, base_cost, None, ())
    best: Dict[Tuple[Any, ...], _GlobalNode] = {start_state.key(): start_node}
    heap: List[Tuple[int, int, Tuple[Any, ...]]] = [(base_cost, 0, start_state.key())]
    counter = 1
    goal: Optional[_GlobalNode] = None

    while heap:
        cost, _, key = heapq.heappop(heap)
        node = best.get(key)
        if node is None or node.cost != cost:
            continue
        state = node.state
        if state.seg_a == len(segments) and state.seg_b == len(segments):
            goal = node
            break

        # A side whose current segment is complete but has more segments
        # advances without consuming a record.  This also lets an empty
        # table side cross zero-record segments.
        advanced = False
        if state.seg_a < len(segments) and state.index_a >= tables_a[state.seg_a].record_count:
            if state.pos_a >= segments[state.seg_a].end:
                state = _GlobalState(
                    state.seg_a + 1,
                    state.seg_b,
                    0,
                    state.index_b,
                    segments[state.seg_a + 1].start if state.seg_a + 1 < len(segments) else state.pos_a,
                    state.pos_b,
                    state.window,
                    state.active,
                )
                advanced = True
            else:
                continue
        elif state.seg_b < len(segments) and state.index_b >= tables_b[state.seg_b].record_count:
            if state.pos_b >= segments[state.seg_b].end:
                state = _GlobalState(
                    state.seg_a,
                    state.seg_b + 1,
                    state.index_a,
                    0,
                    state.pos_a,
                    segments[state.seg_b + 1].start if state.seg_b + 1 < len(segments) else state.pos_b,
                    state.window,
                    state.active,
                )
                advanced = True
            else:
                continue
        if advanced:
            key = state.key()
            old = best.get(key)
            if old is None or old.cost > node.cost:
                best[key] = _GlobalNode(state, node.cost, node, ())
                heapq.heappush(heap, (node.cost, counter, key))
                counter += 1
            continue

        side = 0 if state.pos_a <= state.pos_b else 1
        if side == 0 and (state.seg_a >= len(segments) or state.index_a >= tables_a[state.seg_a].record_count):
            if state.seg_b < len(segments) and state.index_b < tables_b[state.seg_b].record_count:
                side = 1
            else:
                continue
        if side == 1 and (state.seg_b >= len(segments) or state.index_b >= tables_b[state.seg_b].record_count):
            if state.seg_a < len(segments) and state.index_a < tables_a[state.seg_a].record_count:
                side = 0
            else:
                continue

        segment_index = state.seg_a if side == 0 else state.seg_b
        position = state.pos_a if side == 0 else state.pos_b
        record_index = state.index_a if side == 0 else state.index_b
        table = (tables_a if side == 0 else tables_b)[segment_index]
        segment = segments[segment_index]
        layout = layouts[side]
        spec = _table_spec(table, record_index)
        if position >= segment.end or position + layout.n_offset + 2 > segment.end:
            continue
        if spec is not None and spec.start is not None and "start" in spec.checked_fields and position != spec.start:
            continue

        header = _header_slot(layout, position, spec)
        header_branches = _resolve_slot(state, header, original, plans, min_costs, interval_index)
        for header_active, header_delta, header_values in header_branches:
            n = header_values[0] | (header_values[1] << 8)
            if n > MAX_SAMPLES:
                continue
            size = layout.record_size(n)
            if position + size > segment.end:
                continue
            window = _merge_bytes(state.window, header.positions, header_values)
            middle = _GlobalState(
                state.seg_a, state.seg_b, state.index_a, state.index_b, state.pos_a, state.pos_b, window, _active_key(header_active)
            )
            body = _body_slot(layout, position, spec)
            body_branches = _resolve_slot(middle, body, original, plans, min_costs, interval_index)
            for body_active, body_delta, body_values in body_branches:
                full_window = _merge_bytes(window, body.positions, body_values)
                new_position = position + size
                if side == 0:
                    new_state = _GlobalState(
                        state.seg_a,
                        state.seg_b,
                        state.index_a + 1,
                        state.index_b,
                        new_position,
                        state.pos_b,
                        full_window,
                        _active_key(body_active),
                    )
                else:
                    new_state = _GlobalState(
                        state.seg_a,
                        state.seg_b,
                        state.index_a,
                        state.index_b + 1,
                        state.pos_a,
                        new_position,
                        full_window,
                        _active_key(body_active),
                    )
                # Only bytes the lagging reader can still check need to be
                # carried.  Everything behind the lagging head is done, and
                # the leading reader never re-reads finished bytes.
                new_state = _GlobalState(
                    new_state.seg_a,
                    new_state.seg_b,
                    new_state.index_a,
                    new_state.index_b,
                    new_state.pos_a,
                    new_state.pos_b,
                    _trim_window(new_state.window, state.pos_a, state.pos_b),
                    new_state.active,
                )
                prefix = min(new_state.pos_a, new_state.pos_b)
                # Choices whose final interval is behind the scan need not be kept.
                new_state = _GlobalState(
                    new_state.seg_a,
                    new_state.seg_b,
                    new_state.index_a,
                    new_state.index_b,
                    new_state.pos_a,
                    new_state.pos_b,
                    new_state.window,
                    _active_key(
                        {ticket: option for ticket, option in dict(new_state.active).items() if plans[ticket].last_end > prefix}
                    ),
                )
                rolled = _roll_segments(new_state, segments, tables_a, tables_b)
                if rolled is None:
                    continue
                new_cost = cost + header_delta + body_delta
                key2 = rolled.key()
                old = best.get(key2)
                if old is not None and old.cost <= new_cost:
                    continue
                previous_active = dict(state.active)
                newly_fixed = tuple(sorted(set(dict(body_active).items()) - set(previous_active.items())))
                best[key2] = _GlobalNode(rolled, new_cost, node, newly_fixed)
                heapq.heappush(heap, (new_cost, counter, key2))
                counter += 1

    if goal is None:
        return None
    choices: Dict[int, int] = {}
    walk: Optional[_GlobalNode] = goal
    while walk is not None:
        for ticket, option in walk.fixed:
            previous = choices.get(ticket)
            if previous is not None and previous != option:
                return None
            choices[ticket] = option
        walk = walk.parent
    # A ticket whose bytes were never consulted still applies its cheapest
    # listed replacement; the base cost already includes it.
    for ticket, plan in enumerate(plans):
        if ticket not in choices:
            choices[ticket] = min(range(len(plan.option_costs)), key=lambda option: plan.option_costs[option])
    return choices, goal.cost, _make_volume(original, plans, choices)


def _load_json(path: str) -> Any:
    import json

    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def main(argv: Optional[Sequence[str]] = None) -> int:
    "Run ``python -m cstruct.attestation <spec.json>``."

    import argparse
    import json

    parser = argparse.ArgumentParser(description="Select and verify one approved byte string for both readers.")
    parser.add_argument("spec", help="JSON file with original, segments, tables and tickets")
    parser.add_argument("-o", "--output", help="write the selected volume bytes to this file")
    args = parser.parse_args(argv)

    spec = _load_json(args.spec)
    original = spec["original"]
    if isinstance(original, str):
        original_path = original
        with open(original_path, "rb") as handle:
            original_bytes = handle.read()
    else:
        original_bytes = bytes(original)
    result = certify_volume(
        original_bytes,
        spec["segments"],
        (spec["tables"]["a"], spec["tables"]["b"]),
        spec.get("tickets", ()),
    )
    if args.output:
        with open(args.output, "wb") as handle:
            handle.write(result.volume)
    print(json.dumps(result.to_dict(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
