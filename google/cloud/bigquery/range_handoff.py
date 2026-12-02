"""Offline ``RANGE<DATE>`` coverage handoff for warehouse weighbridge records.

The module deliberately does not talk to BigQuery. It consumes the REST rows and
schema that were saved with a query result and uses the normal ``tablesData``
decoder (``google.cloud.bigquery._helpers._rows_from_json``) so that a handoff
sees exactly the values that an ordinary ``RowIterator`` would see.

The handoff model is small and purpose-built:

* an item is identified by ``(warehouse, item_id)`` and its highest explicit
  ``revision`` wins;
* an effective calibration period and a REPEATED array of suspension periods
  are half-open ``RANGE<DATE>`` values;
* ``None`` in the whole range cell means "range not supplied" and is returned
  in ``pending`` rather than interpreted as an unbounded period;
* a supplied empty suspension array means "no suspension";
* duplicate rows for the same item and revision are collapsed;
* a voided/reversed highest revision retires the item instead of falling back
  to an older revision;
* coverage is computed with boundary events, never by expanding each day.

Public entry points are :func:`build_range_handoff`,
:func:`compare_range_handoffs`, and :func:`decode_handoff_rows`.
"""

from __future__ import annotations

import argparse
import datetime
import json
import re
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from google.cloud.bigquery._helpers import _rows_from_json


DateLike = Union[datetime.date, str, None]
RangeCell = Union["DateRange", Mapping[str, Any], str]

_RANGE_LITERAL = re.compile(r"^\[\s*(.*?)\s*,\s*(.*?)\s*\)$")

_FIELD_ALIASES = {
    "warehouse": ("warehouse", "warehouse_zone", "warehouse_id", "zone", "site"),
    "item_id": ("item_id", "handoff_id", "document_id", "doc_id", "id"),
    "revision": ("revision", "revision_no", "version", "rev"),
    "effective_range": (
        "effective_range",
        "calibration_range",
        "calibration_period",
        "effective_period",
        "range",
    ),
    "suspensions": (
        "suspensions",
        "suspension_ranges",
        "suspension_periods",
        "suspension",
        "pauses",
    ),
    "published_at": ("published_at", "published", "published_date", "release_date"),
    "voided": ("voided", "is_voided", "reversed", "is_reversed", "retracted"),
}

_DEFAULT_PUBLISHED_AT = datetime.date.min
_DEFAULT_REVISION = 0
_DEFAULT_VOIDED = False


# ---------------------------------------------------------------------------
# Value objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True, order=True)
class DateRange:
    """A half-open ``[start, end)`` range of dates.

    ``None`` denotes an unbounded endpoint. A range whose start is greater
    than its end is "reversed" and represents no coverage; the handoff retains
    it for provenance instead of raising.
    """

    start: Optional[datetime.date] = None
    end: Optional[datetime.date] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "start", _as_date(self.start))
        object.__setattr__(self, "end", _as_date(self.end))

    @property
    def is_reversed(self) -> bool:
        return self.start is not None and self.end is not None and self.start > self.end

    @property
    def is_empty(self) -> bool:
        """True when the range cannot contain any date."""
        if self.is_reversed:
            return True
        return (
            self.start is not None and self.end is not None and self.start == self.end
        )

    def clipped(self, window: "DateRange") -> Optional["DateRange"]:
        """Intersect with ``window``; return ``None`` when there is no overlap."""
        start = self.start
        end = self.end
        if window.start is not None and (start is None or start < window.start):
            start = window.start
        if window.end is not None and (end is None or end > window.end):
            end = window.end
        clipped = DateRange(start, end)
        if clipped.is_empty:
            return None
        return clipped

    def contains(self, day: datetime.date) -> bool:
        if self.start is not None and day < self.start:
            return False
        if self.end is not None and day >= self.end:
            return False
        return not self.is_reversed

    def as_literal(self) -> str:
        return "[{}, {})".format(_endpoint_text(self.start), _endpoint_text(self.end))

    def to_dict(self) -> Dict[str, Optional[str]]:
        return {"start": _date_text(self.start), "end": _date_text(self.end)}


def _endpoint_text(value: Optional[datetime.date]) -> str:
    return "UNBOUNDED" if value is None else value.isoformat()


def _date_text(value: Optional[datetime.date]) -> Optional[str]:
    return None if value is None else value.isoformat()


def _as_date(value: DateLike) -> Optional[datetime.date]:
    if value is None or isinstance(value, datetime.date):
        if isinstance(value, datetime.datetime):
            return value.date()
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.upper() == "UNBOUNDED" or text.upper() == "NULL":
            return None
        return datetime.date.fromisoformat(text)
    raise ValueError(f"Expected a date, date string, or None; got {value!r}")


def _as_bool(value: Any) -> bool:
    if value is None:
        return _DEFAULT_VOIDED
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "t", "true", "y", "yes", "void", "voided")
    return bool(value)


def _as_int(value: Any) -> int:
    if value is None or value == "":
        return _DEFAULT_REVISION
    return int(value)


def coerce_date_range(value: RangeCell) -> Optional[DateRange]:
    """Turn a decoded RANGE cell into a :class:`DateRange`.

    ``None`` means the whole cell was SQL ``NULL``. A string may be either a
    BigQuery range literal (``"[UNBOUNDED, 2026-01-08)"``) or a single date;
    mappings use ``{start, end}`` as produced by the BigQuery decoder.

    Raises:
        ValueError: for values that cannot possibly describe a range.
    """
    if value is None:
        return None
    if isinstance(value, DateRange):
        return value
    if isinstance(value, datetime.date):
        return DateRange(value, value)
    if isinstance(value, str):
        literal = value.strip()
        match = _RANGE_LITERAL.match(literal)
        if match:
            return DateRange(_as_date(match.group(1)), _as_date(match.group(2)))
        # A bare date is a degenerate, empty range; retain it for diagnostics.
        return DateRange(_as_date(literal), _as_date(literal))
    if isinstance(value, Mapping):
        if "start" not in value and "end" not in value:
            raise ValueError(f"Range mapping must have start/end keys: {value!r}")
        return DateRange(_as_date(value.get("start")), _as_date(value.get("end")))
    raise ValueError(f"Unsupported RANGE<DATE> cell value: {value!r}")


# ---------------------------------------------------------------------------
# Input records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HandoffRecord:
    """One saved handoff row, already decoded and normalized.

    ``suspensions`` is ``None`` only for malformed/absent input; a row carrying
    an empty array produces ``suspensions=()`` (definitely no suspension).
    """

    warehouse: str
    item_id: str
    revision: int
    effective_range: Optional[DateRange]
    suspensions: Tuple[DateRange, ...]
    published_at: datetime.date = _DEFAULT_PUBLISHED_AT
    voided: bool = False
    source_row: Optional[int] = None
    _clipped_effective: Optional[DateRange] = field(
        default=None, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        object.__setattr__(self, "warehouse", str(self.warehouse))
        object.__setattr__(self, "item_id", str(self.item_id))
        object.__setattr__(self, "revision", _as_int(self.revision))
        object.__setattr__(
            self,
            "suspensions",
            tuple(
                _dedupe_ranges(
                    coerced
                    for coerced in (
                        coerce_date_range(suspension) for suspension in self.suspensions
                    )
                    if coerced is not None
                )
            ),
        )

    @property
    def key(self) -> Tuple[str, str]:
        return (self.warehouse, self.item_id)

    @property
    def version_key(self) -> Tuple[str, str, int]:
        return (self.warehouse, self.item_id, self.revision)

    def with_window(self, window: DateRange) -> Optional["HandoffRecord"]:
        return self.clipped_to(window)

    def clipped_to(self, window: DateRange) -> Optional["HandoffRecord"]:
        """Return a copy clipped to ``window`` for the coverage sweep.

        Clipping is display-only: :attr:`effective_range` and
        :attr:`suspensions` stay as originally saved so provenance always cites
        the source's own interval rather than the audit window.
        """
        if self.effective_range is None:
            return None
        clipped = self.effective_range.clipped(window)
        if clipped is None:
            return None
        return HandoffRecord(
            warehouse=self.warehouse,
            item_id=self.item_id,
            revision=self.revision,
            effective_range=self.effective_range,
            suspensions=self.suspensions,
            published_at=self.published_at,
            voided=self.voided,
            source_row=self.source_row,
            _clipped_effective=clipped,
        )

    def active_ranges(self) -> Tuple[DateRange, ...]:
        """The effective range minus its own suspensions, in output order."""
        effective = self._clipped_effective
        if effective is None:
            effective = self.effective_range
        if effective is None or effective.is_empty:
            return ()
        pieces: List[DateRange] = [effective]
        for suspension in _sorted_ranges(self.suspensions):
            pieces = _subtract_range(pieces, suspension)
        return tuple(pieces)


# ------------------------------------------------------------------------
# REST decoding
# ----------------------------------------------------------------------------


def _resolve_field_name(
    schema_fields: Sequence[Any], logical_name: str
) -> Optional[str]:
    names = {field.name.lower(): field.name for field in schema_fields}
    for candidate in _FIELD_ALIASES[logical_name]:
        if candidate in names:
            return names[candidate]
    return None


def decode_handoff_rows(
    rows: Iterable[Mapping[str, Any]],
    schema: Sequence[Union[Mapping[str, Any], Any]],
) -> List[HandoffRecord]:
    """Decode saved REST rows and schema into :class:`HandoffRecord` objects.

    ``rows`` must be in the REST ``tabledata.list`` shape: ``{"f": [{"v": ...},
    ...]}``. ``schema`` may be the REST ``schema`` mapping (``{"fields": [...]}``)
    or a plain list of fields. Decoding goes through the library's normal
    BigQuery row parser, so RANGE and REPEATED RANGE cells behave exactly as
    they do for ordinary row iteration.
    """
    from google.cloud.bigquery.schema import _to_schema_fields

    if isinstance(schema, Mapping):
        schema_payload: Any = schema.get("fields", [])
    else:
        schema_payload = schema
    schema_fields = _to_schema_fields(schema_payload)

    raw_rows = list(rows)
    decoded_rows = _rows_from_json(raw_rows, schema_fields)

    warehouse_name = _resolve_field_name(schema_fields, "warehouse")
    item_name = _resolve_field_name(schema_fields, "item_id")
    revision_name = _resolve_field_name(schema_fields, "revision")
    effective_name = _resolve_field_name(schema_fields, "effective_range")
    suspensions_name = _resolve_field_name(schema_fields, "suspensions")
    published_name = _resolve_field_name(schema_fields, "published_at")
    voided_name = _resolve_field_name(schema_fields, "voided")

    missing = [
        label
        for label, name in (
            ("warehouse", warehouse_name),
            ("item_id", item_name),
            ("effective_range", effective_name),
            ("suspensions", suspensions_name),
        )
        if name is None
    ]
    if missing:
        raise ValueError(
            "Saved schema lacks required handoff column(s): " + ", ".join(missing)
        )

    records: List[HandoffRecord] = []
    for index, row in enumerate(decoded_rows):
        warehouse = row[warehouse_name]
        item_id = row[item_name]
        if warehouse is None or item_id is None:
            raise ValueError(
                f"Saved REST row {index} has no warehouse/item_id; cannot place it."
            )
        records.append(
            HandoffRecord(
                warehouse=str(warehouse),
                item_id=str(item_id),
                revision=_as_int(row[revision_name] if revision_name else None),
                effective_range=coerce_date_range(row[effective_name]),
                suspensions=tuple(
                    coerced
                    for coerced in (
                        coerce_date_range(cell)
                        for cell in (row[suspensions_name] or ())
                    )
                    if coerced is not None
                ),
                published_at=(
                    _as_date(row[published_name]) or _DEFAULT_PUBLISHED_AT
                    if published_name
                    else _DEFAULT_PUBLISHED_AT
                ),
                voided=(_as_bool(row[voided_name]) if voided_name else _DEFAULT_VOIDED),
                source_row=index,
            )
        )
    return records


def _validate_record(record: HandoffRecord) -> None:
    if not record.warehouse:
        raise ValueError(f"Handoff record {record.item_id!r} has an empty warehouse")
    if not record.item_id:
        raise ValueError(f"Handoff record in {record.warehouse!r} has an empty item id")
    if record.revision < 0:
        raise ValueError(
            f"Handoff record {record.item_id!r} has a negative revision: "
            f"{record.revision}"
        )


def merge_duplicate_versions(
    records: Iterable[HandoffRecord],
) -> Tuple[Dict[Tuple[str, str], HandoffRecord], List[Dict[str, Any]]]:
    """Collapse re-sends of the same item/revision and pick the latest version.

    Returns ``(selected, conflicts)``. ``selected`` maps ``(warehouse, item_id)``
    to the highest revision. Identical re-sends are counted once. Conflicting
    content under the same explicit revision uses the latest available
    publication and is additionally reported in ``conflicts`` so a reviewer can
    locate the discrepancy.
    """
    versioned: Dict[Tuple[str, str, int], List[HandoffRecord]] = defaultdict(list)
    for index, record in enumerate(records):
        _validate_record(record)
        if record.source_row is None:
            record = HandoffRecord(
                warehouse=record.warehouse,
                item_id=record.item_id,
                revision=record.revision,
                effective_range=record.effective_range,
                suspensions=record.suspensions,
                published_at=record.published_at,
                voided=record.voided,
                source_row=index,
                _clipped_effective=record._clipped_effective,
            )
        versioned[record.version_key].append(record)

    conflicts: List[Dict[str, Any]] = []
    ordered_versions = sorted(versioned)
    for version_key in ordered_versions:
        candidates = versioned[version_key]
        ordered = sorted(
            candidates,
            key=lambda candidate: (
                candidate.published_at,
                candidate.source_row if candidate.source_row is not None else -1,
            ),
        )
        for earlier, later in zip(ordered, ordered[1:]):
            if _fingerprint(earlier) != _fingerprint(later):
                conflicts.append(
                    {
                        "warehouse": version_key[0],
                        "item_id": version_key[1],
                        "revision": version_key[2],
                        "kept_published_at": later.published_at.isoformat(),
                        "discarded_published_at": earlier.published_at.isoformat(),
                        "kept_source_row": later.source_row,
                        "discarded_source_row": earlier.source_row,
                    }
                )

    # A later re-send of the same revision may legitimately revoke a suspension
    # or change a previously null range. The latest publication is therefore the
    # selected row even when its content differs from the earlier copy.
    selected: Dict[Tuple[str, str], HandoffRecord] = {}
    for version_key in ordered_versions:
        latest = max(
            versioned[version_key],
            key=lambda candidate: (
                candidate.published_at,
                candidate.source_row if candidate.source_row is not None else -1,
            ),
        )
        warehouse, item_id, revision = version_key
        current = selected.get((warehouse, item_id))
        if current is None or revision > current.revision:
            selected[(warehouse, item_id)] = latest
    return selected, conflicts


def _fingerprint(record: HandoffRecord) -> Tuple[Any, ...]:
    effective = (
        None if record.effective_range is None else record.effective_range.to_dict()
    )
    return (
        effective,
        tuple(
            suspension.to_dict() for suspension in _sorted_ranges(record.suspensions)
        ),
        record.voided,
    )


# ---------------------------------------------------------------------------
# Interval algebra
# ---------------------------------------------------------------------------


def _sorted_ranges(ranges: Iterable[DateRange]) -> List[DateRange]:
    return sorted(ranges, key=_range_sort_key)


def _dedupe_ranges(ranges: Iterable[DateRange]) -> List[DateRange]:
    """Drop exact duplicate suspension columns without merging distinct ones."""
    seen: Dict[Tuple[Optional[datetime.date], Optional[datetime.date]], DateRange] = {}
    for value in ranges:
        seen.setdefault((value.start, value.end), value)
    return _sorted_ranges(seen.values())


def _range_sort_key(value: DateRange) -> Tuple[int, datetime.date, int, datetime.date]:
    return (
        0 if value.start is None else 1,
        value.start or datetime.date.min,
        0 if value.end is None else 1,
        value.end or datetime.date.max,
    )


def _subtract_range(pieces: List[DateRange], cut: DateRange) -> List[DateRange]:
    """Remove ``cut`` from the ordered disjoint ``pieces``."""
    if cut.is_empty:
        return pieces
    result: List[DateRange] = []
    for piece in pieces:
        if piece.is_empty:
            continue
        if (
            cut.end is not None and piece.start is not None and piece.start >= cut.end
        ) or (
            cut.start is not None and piece.end is not None and piece.end <= cut.start
        ):
            result.append(piece)
            continue
        if cut.start is not None and (piece.start is None or piece.start < cut.start):
            left = DateRange(piece.start, cut.start)
            if not left.is_empty:
                result.append(left)
        if cut.end is not None and (piece.end is None or piece.end > cut.end):
            right = DateRange(cut.end, piece.end)
            if not right.is_empty:
                result.append(right)
    return _merge_adjacent(result)


def _merge_adjacent(pieces: Iterable[DateRange]) -> List[DateRange]:
    """Merge overlapping/adjacent pieces while preserving open endpoints."""
    ordered = sorted(
        (piece for piece in pieces if not piece.is_empty), key=_range_sort_key
    )
    merged: List[DateRange] = []
    for piece in ordered:
        if not merged:
            merged.append(piece)
            continue
        previous = merged[-1]
        if previous.end is None:
            continue
        if piece.start is None or piece.start <= previous.end:
            merged[-1] = DateRange(previous.start, _max_end(previous.end, piece.end))
        else:
            merged.append(piece)
    return merged


def _max_end(
    first: Optional[datetime.date], second: Optional[datetime.date]
) -> Optional[datetime.date]:
    if first is None or second is None:
        return None
    return max(first, second)


def intersect_ranges(first: DateRange, second: DateRange) -> Optional[DateRange]:
    """Intersect two half-open ranges, returning ``None`` when disjoint."""
    if first.is_empty or second.is_empty:
        return None
    start = _max_start(first.start, second.start)
    end = _min_end(first.end, second.end)
    result = DateRange(start, end)
    if result.is_empty:
        return None
    return result


def _max_start(
    first: Optional[datetime.date], second: Optional[datetime.date]
) -> Optional[datetime.date]:
    if first is None:
        return second
    if second is None:
        return first
    return max(first, second)


def _min_end(
    first: Optional[datetime.date], second: Optional[datetime.date]
) -> Optional[datetime.date]:
    if first is None:
        return second
    if second is None:
        return first
    return min(first, second)


def coverage_segments(
    active_ranges: Iterable[Tuple[HandoffRecord, DateRange]],
    window: DateRange,
) -> List["Segment"]:
    """Build maximal constant-source segments in a single boundary sweep.

    Each active range contributes one start and one end event. Only the
    supporters whose counters are non-zero between consecutive boundaries are
    emitted, so a long span does not cost one iteration per calendar day.
    """
    ranges = list(active_ranges)
    if not ranges:
        return []

    starts: Dict[datetime.date, List[HandoffRecord]] = defaultdict(list)
    ends: Dict[datetime.date, List[HandoffRecord]] = defaultdict(list)
    boundaries: List[datetime.date] = [window.start, window.end]
    for record, value in ranges:
        if value.start is not None:
            starts[value.start].append(record)
            boundaries.append(value.start)
        if value.end is not None:
            ends[value.end].append(record)
            boundaries.append(value.end)
    boundaries = sorted(set(boundaries))

    active: Dict[Tuple[str, str, int], HandoffRecord] = {}
    segments: List[Segment] = []
    for index, left in enumerate(boundaries[:-1]):
        for departure in ends.get(left, ()):
            active.pop(departure.version_key, None)
        for arrival in starts.get(left, ()):
            active[arrival.version_key] = arrival
        right = boundaries[index + 1]
        if left == right or not active:
            continue
        supporters = _sorted_supporters(active.values())
        if (
            segments
            and segments[-1].range.end == left
            and segments[-1].source_keys
            == tuple(supporter.version_key for supporter in supporters)
        ):
            segments[-1].range = DateRange(segments[-1].range.start, right)
        else:
            segments.append(
                Segment(range=DateRange(left, right), supporters=supporters)
            )
    return segments


def _sorted_supporters(records: Iterable[HandoffRecord]) -> List[HandoffRecord]:
    return sorted(
        records, key=lambda record: (record.warehouse, record.item_id, record.revision)
    )


# ---------------------------------------------------------------------------
# Output records
# ---------------------------------------------------------------------------


@dataclass
class Segment:
    """A contiguous interval with a constant set of supporting records."""

    range: DateRange
    supporters: List[HandoffRecord] = field(default_factory=list)

    @property
    def source_keys(self) -> Tuple[Tuple[str, str, int], ...]:
        return tuple(supporter.version_key for supporter in self.supporters)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "range": self.range.as_literal(),
            "start": _date_text(self.range.start),
            "end": _date_text(self.range.end),
            "supporters": [
                _supporter_payload(supporter, self.range)
                for supporter in self.supporters
            ],
        }


def _supporter_payload(
    record: HandoffRecord, segment_range: DateRange
) -> Dict[str, Any]:
    effective = record.effective_range
    active_pieces = [
        piece
        for piece in record.active_ranges()
        if intersect_ranges(piece, segment_range) is not None
    ]
    suspended_in_segment = [
        suspension
        for suspension in _sorted_ranges(record.suspensions)
        if intersect_ranges(suspension, segment_range) is not None
    ]
    evidence: Dict[str, Any] = {
        "item_id": record.item_id,
        "revision": record.revision,
        "effective_range": None if effective is None else effective.as_literal(),
        "contributing_ranges": [piece.as_literal() for piece in active_pieces],
        "segment_intersection": [
            intersection.as_literal()
            for intersection in (
                intersect_ranges(piece, segment_range) for piece in active_pieces
            )
            if intersection is not None
        ],
        "endpoints": _endpoint_evidence(record, segment_range),
        "suspensions": [
            {
                "range": suspension.as_literal(),
                "source_item_id": record.item_id,
                "source_revision": record.revision,
                "published_at": record.published_at.isoformat(),
            }
            for suspension in _sorted_ranges(record.suspensions)
        ],
        "suspensions_cutting_segment": [
            suspension.as_literal() for suspension in suspended_in_segment
        ],
        "published_at": record.published_at.isoformat(),
    }
    return evidence


def _endpoint_evidence(
    record: HandoffRecord, segment_range: DateRange
) -> List[Dict[str, Any]]:
    effective = record.effective_range
    assert effective is not None
    evidence: List[Dict[str, Any]] = []
    touched: List[Tuple[str, Optional[datetime.date], str]] = []
    if effective.start is not None and effective.start in (
        segment_range.start,
        segment_range.end,
    ):
        touched.append(
            (
                "start",
                effective.start,
                "segment boundary is the record's effective start",
            )
        )
    if effective.end is not None and effective.end in (
        segment_range.start,
        segment_range.end,
    ):
        touched.append(
            (
                "end",
                effective.end,
                "segment boundary is the record's effective end",
            )
        )
    for suspension in _sorted_ranges(record.suspensions):
        if suspension.start is not None and suspension.start in (
            segment_range.start,
            segment_range.end,
        ):
            touched.append(
                (
                    "suspension_start",
                    suspension.start,
                    "segment boundary is an approved suspension start",
                )
            )
        if suspension.end is not None and suspension.end in (
            segment_range.start,
            segment_range.end,
        ):
            touched.append(
                (
                    "suspension_end",
                    suspension.end,
                    "segment boundary is an approved suspension end",
                )
            )
    if (segment_range.start is None or effective.start is None) and not touched:
        touched.append(
            (
                "window_start" if effective.start is None else "start",
                segment_range.start,
                "record covers the audit window start",
            )
        )
    if (segment_range.end is None or effective.end is None) and not any(
        entry[0] == "end" for entry in touched
    ):
        touched.append(
            (
                "window_end" if effective.end is None else "end",
                segment_range.end,
                "record covers the audit window end",
            )
        )
    for kind, value, reason in touched:
        evidence.append(
            {
                "kind": kind,
                "date": _date_text(value),
                "reason": reason,
                "item_id": record.item_id,
                "revision": record.revision,
            }
        )
    return evidence


@dataclass
class WarehouseHandoff:
    """Coverage handoff for one warehouse."""

    warehouse: str
    window: DateRange
    segments: List[Segment] = field(default_factory=list)
    pending: List[HandoffRecord] = field(default_factory=list)
    retired: List[HandoffRecord] = field(default_factory=list)
    excluded: List[HandoffRecord] = field(default_factory=list)
    conflicts: List[Dict[str, Any]] = field(default_factory=list)
    cutoff: Optional[datetime.date] = None

    @property
    def coverage(self) -> List[DateRange]:
        """Joint covered span, ignoring supporter changes inside it."""
        return _merge_adjacent(segment.range for segment in self.segments)

    def to_dict(self) -> Dict[str, Any]:
        covered = [segment.to_dict() for segment in self.segments]
        return {
            "warehouse": self.warehouse,
            "window": self.window.as_literal(),
            "cutoff": _date_text(self.cutoff),
            "covered": covered,
            "coverage": [piece.as_literal() for piece in self.coverage],
            "segment_count": len(covered),
            "pending": [_record_payload(record) for record in self.pending],
            "retired": [_record_payload(record) for record in self.retired],
            "excluded": [_record_payload(record) for record in self.excluded],
            "conflicts": list(self.conflicts),
        }


def _record_payload(record: HandoffRecord) -> Dict[str, Any]:
    return {
        "item_id": record.item_id,
        "revision": record.revision,
        "effective_range": (
            None
            if record.effective_range is None
            else record.effective_range.as_literal()
        ),
        "suspensions": [
            suspension.as_literal() for suspension in _sorted_ranges(record.suspensions)
        ],
        "published_at": record.published_at.isoformat(),
        "voided": record.voided,
    }


# ---------------------------------------------------------------------------
# Public build / comparison API
# ---------------------------------------------------------------------------


def build_range_handoff(
    records: Iterable[HandoffRecord],
    window: DateRange,
    *,
    as_of: Optional[datetime.date] = None,
) -> List[WarehouseHandoff]:
    """Build an offline coverage handoff per warehouse.

    ``window`` is a finite ``[start, end)`` audit window; it must have both
    endpoints. Every effective range is clipped to it, so wildly unbounded
    values never enter the ledger. Coverage is assembled from boundary events
    in one sweep, so runtime is proportional to the number of ranges, not to
    the number of days.

    ``as_of`` (when given) selects only records published on or before that
    date. This is the old-release cutoff; omitting it gives the current
    cutoff.
    """
    _validate_window(window)
    record_list = [
        record for record in records if as_of is None or record.published_at <= as_of
    ]

    selected, conflicts = merge_duplicate_versions(record_list)
    by_warehouse: Dict[str, List[HandoffRecord]] = defaultdict(list)
    for record in selected.values():
        by_warehouse[record.warehouse].append(record)

    handoffs: List[WarehouseHandoff] = []
    for warehouse in sorted(by_warehouse):
        warehouse_records = sorted(
            by_warehouse[warehouse], key=lambda record: record.item_id
        )
        handoff = WarehouseHandoff(
            warehouse=warehouse,
            window=window,
            cutoff=as_of,
            conflicts=[
                conflict for conflict in conflicts if conflict["warehouse"] == warehouse
            ],
        )
        active: List[Tuple[HandoffRecord, DateRange]] = []
        for record in warehouse_records:
            if record.voided:
                handoff.retired.append(record)
                continue
            if record.effective_range is None:
                handoff.pending.append(record)
                continue
            if record.effective_range.is_empty:
                handoff.excluded.append(record)
                continue
            clipped = record.with_window(window)
            if clipped is None:
                handoff.excluded.append(record)
                continue
            for piece in clipped.active_ranges():
                active.append((clipped, piece))

        handoff.segments = coverage_segments(active, window)
        handoffs.append(handoff)
    return handoffs


def _validate_window(window: DateRange) -> None:
    if window.start is None or window.end is None:
        raise ValueError("The audit window must have finite start and end dates")
    if window.start > window.end:
        raise ValueError(f"Audit window is reversed: {window.as_literal()}")
    if window.start == window.end:
        raise ValueError("The audit window is empty")


def compare_range_handoffs(
    history: Sequence[HandoffRecord],
    window: DateRange,
    *,
    released_through: Optional[datetime.date] = None,
    current_as_of: Optional[datetime.date] = None,
) -> Dict[str, Any]:
    """Compare an old release cutoff with the current cutoff.

    Even when the union of covered intervals is unchanged, supporters are
    matched segment-by-segment, so a source substitution is visible in
    ``segments[].old_supporters`` / ``current_supporters``.
    """
    old = build_range_handoff(history, window, as_of=released_through)
    new = build_range_handoff(history, window, as_of=current_as_of)
    old_by_warehouse = {handoff.warehouse: handoff for handoff in old}
    new_by_warehouse = {handoff.warehouse: handoff for handoff in new}
    warehouses = sorted(set(old_by_warehouse) | set(new_by_warehouse))
    comparisons: List[Dict[str, Any]] = []
    for warehouse in warehouses:
        old_handoff = old_by_warehouse.get(
            warehouse, WarehouseHandoff(warehouse, window)
        )
        new_handoff = new_by_warehouse.get(
            warehouse, WarehouseHandoff(warehouse, window)
        )
        comparisons.append(_compare_warehouse(old_handoff, new_handoff, window))
    return {
        "window": window.as_literal(),
        "released_through": _date_text(released_through),
        "current_as_of": _date_text(current_as_of),
        "warehouses": comparisons,
        "changed": [
            comparison
            for comparison in comparisons
            if comparison["segments"] or comparison["coverage_changed"]
        ],
    }


def _compare_warehouse(
    old: WarehouseHandoff,
    new: WarehouseHandoff,
    window: DateRange,
) -> Dict[str, Any]:
    boundaries: List[datetime.date] = [window.start, window.end]
    for handoff in (old, new):
        for segment in handoff.segments:
            if segment.range.start is not None:
                boundaries.append(segment.range.start)
            if segment.range.end is not None:
                boundaries.append(segment.range.end)
    boundaries = sorted(set(boundaries))

    segment_changes: List[Dict[str, Any]] = []
    old_covered: List[DateRange] = []
    new_covered: List[DateRange] = []
    for left, right in zip(boundaries, boundaries[1:]):
        current = DateRange(left, right)
        if current.is_empty:
            continue
        old_supporters = _supporters_covering(old.segments, current)
        new_supporters = _supporters_covering(new.segments, current)
        if old_supporters:
            old_covered.append(current)
        if new_supporters:
            new_covered.append(current)
        old_keys = tuple(record.version_key for record in old_supporters)
        new_keys = tuple(record.version_key for record in new_supporters)
        if old_keys != new_keys:
            segment_changes.append(
                {
                    "range": current.as_literal(),
                    "old_supporters": [
                        _record_payload(record) for record in old_supporters
                    ],
                    "current_supporters": [
                        _record_payload(record) for record in new_supporters
                    ],
                    "coverage_changed": bool(old_supporters) != bool(new_supporters),
                    "source_changed": bool(old_supporters) and bool(new_supporters),
                }
            )
    return {
        "warehouse": old.warehouse,
        "old_window": old.window.as_literal(),
        "current_window": new.window.as_literal(),
        "old_covered": [piece.as_literal() for piece in _merge_adjacent(old_covered)],
        "current_covered": [
            piece.as_literal() for piece in _merge_adjacent(new_covered)
        ],
        "coverage_changed": _merge_adjacent(old_covered)
        != _merge_adjacent(new_covered),
        "segments": _coalesce_changes(segment_changes),
        "pending_added": [
            _record_payload(record)
            for record in new.pending
            if record.version_key
            not in {pending.version_key for pending in old.pending}
        ],
        "retired_added": [
            _record_payload(record)
            for record in new.retired
            if record.version_key
            not in {retired.version_key for retired in old.retired}
        ],
    }


def _supporters_covering(
    segments: Sequence[Segment], window: DateRange
) -> List[HandoffRecord]:
    supporters: List[HandoffRecord] = []
    for segment in segments:
        if intersect_ranges(segment.range, window) is None:
            continue
        supporters.extend(segment.supporters)
    return _sorted_supporters(supporters)


def _coalesce_changes(changes: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Merge adjacent comparison cells that describe the same source swap."""
    merged: List[Dict[str, Any]] = []
    for change in changes:
        if merged:
            previous = merged[-1]
            if (
                _supporters_signature(previous["old_supporters"])
                == _supporters_signature(change["old_supporters"])
                and _supporters_signature(previous["current_supporters"])
                == _supporters_signature(change["current_supporters"])
                and previous["end"] == change["start"]
            ):
                previous["end"] = change["end"]
                previous["range"] = DateRange(
                    previous["start"], previous["end"]
                ).as_literal()
                previous["coverage_changed"] = (
                    previous["coverage_changed"] or change["coverage_changed"]
                )
                previous["source_changed"] = (
                    previous["source_changed"] or change["source_changed"]
                )
                continue
        merged.append(
            {
                "range": change["range"],
                "start": _date_text(coerce_date_range(change["range"]).start),
                "end": _date_text(coerce_date_range(change["range"]).end),
                "old_supporters": change["old_supporters"],
                "current_supporters": change["current_supporters"],
                "coverage_changed": change["coverage_changed"],
                "source_changed": change["source_changed"],
            }
        )
    return merged


def _supporters_signature(supporters: Sequence[Mapping[str, Any]]) -> Tuple[Any, ...]:
    return tuple(
        (supporter.get("item_id"), supporter.get("revision"))
        for supporter in supporters
    )


# ---------------------------------------------------------------------------
# Serialization / CLI
# ---------------------------------------------------------------------------


def decode_and_build(
    rows: Iterable[Mapping[str, Any]],
    schema: Sequence[Union[Mapping[str, Any], Any]],
    window: DateRange,
    **kwargs: Any,
) -> List[WarehouseHandoff]:
    """Convenience: save-decode rows, then build the handoff."""
    return build_range_handoff(decode_handoff_rows(rows, schema), window, **kwargs)


def _handoffs_to_dict(handoffs: Iterable[WarehouseHandoff]) -> Dict[str, Any]:
    return {
        "warehouses": [handoff.to_dict() for handoff in handoffs],
        "coverage": [
            {
                "warehouse": handoff.warehouse,
                "covered": [segment.range.as_literal() for segment in handoff.segments],
            }
            for handoff in handoffs
        ],
    }


def _parse_window(value: str) -> DateRange:
    parsed = coerce_date_range(value)
    if parsed is None or parsed.start is None or parsed.end is None:
        raise argparse.ArgumentTypeError(
            "window must look like '[2026-01-02, 2026-01-10)'"
        )
    return parsed


def _parse_date(value: str) -> datetime.date:
    try:
        return datetime.date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _load_payload(path: str) -> Mapping[str, Any]:
    if path == "-":
        return json.load(sys.stdin)
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build an offline RANGE<DATE> coverage handoff from saved BigQuery REST rows."
    )
    parser.add_argument(
        "payload",
        nargs="?",
        default="-",
        help="JSON file containing {schema, rows}; '-' reads stdin",
    )
    parser.add_argument(
        "--window",
        required=True,
        type=_parse_window,
        help="Audit window, e.g. '[2026-01-02, 2026-01-10)'",
    )
    parser.add_argument(
        "--as-of",
        type=_parse_date,
        default=None,
        help="Only use records published on or before this date",
    )
    parser.add_argument(
        "--compare",
        type=_parse_date,
        default=None,
        metavar="YYYY-MM-DD",
        help="Also compare this old release cutoff with the current cutoff",
    )
    parser.add_argument(
        "--indent",
        type=int,
        default=2,
        help="JSON indentation width (default: 2)",
    )
    args = parser.parse_args(argv)

    payload = _load_payload(args.payload)
    records = decode_handoff_rows(payload["rows"], payload["schema"])
    handoffs = build_range_handoff(records, args.window, as_of=args.as_of)
    result: Dict[str, Any] = _handoffs_to_dict(handoffs)
    if args.compare is not None:
        result["comparison"] = compare_range_handoffs(
            records,
            args.window,
            released_through=args.compare,
            current_as_of=args.as_of,
        )
    json.dump(result, sys.stdout, indent=args.indent, default=str)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
