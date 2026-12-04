"""Offline reconstruction of withdrawn ADC streams from panel records.

This module implements the offline re-alignment / raw-code reconstruction for
the GSB1109 durability-batch scenario.  Two panel ends recorded converted
"gear" values through their own MDF4 CC type-6 (value range -> value) tables:

* the integer acquisition panel entered the table with an integer input dtype,
  so the fixed mdfreader type-6 evaluator matches **closed** ranges
  ``[low, high]`` (see ``mdfreader.mdf4reader.
  _value_range_to_value_table_conversion``);
* the floating-point review panel cast the very same integer sample to a float
  dtype before entering its table, so ranges are matched **half open**
  ``[low, high)``;
* rows are tried in registered order and the first matching row wins, and an
  unmatched code receives the registered default gear.

The reconstruction never enumerates raw codes.  Every per-seat domain is kept
as sorted disjoint closed integer intervals; the continuity constraints
(per-channel rise/fall caps between adjacent seats, broken only at registered
reset seats) are propagated with two linear sweeps (vectorised on the compact
single-interval fast path).  Clock-segment offsets are discrete wiring choices
shared by every channel of a segment; the solver enumerates offset
configurations and keeps only configurations that are jointly feasible across
all channels.  A witness is a complete per-channel trajectory together with the
chosen segment offsets and can be re-checked by running the delivered codes
through the *native* mdfreader type-6 conversion.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

import numpy as np

__all__ = [
    "INT32_MIN",
    "INT32_MAX",
    "INVALID",
    "InvalidRecord",
    "IntSet",
    "Type6Row",
    "IntervalConversionTable",
    "ChannelSpec",
    "ClockSegment",
    "ReviewItem",
    "RebuildSpec",
    "Placement",
    "Witness",
    "WitnessOutcome",
    "VerificationCheck",
    "VerificationReport",
    "ReconstructionResult",
    "OfflineReconstruction",
    "solve",
    "rebuild",
    "reconstruct",
    "rebuild_from_dict",
    "spec_from_dict",
    "build_witness",
    "verify_witness",
    "build_worked_example",
    "two_channel_worked_example",
    "main",
]

INT32_MIN = -(1 << 31)
INT32_MAX = (1 << 31) - 1


# ---------------------------------------------------------------------------
# Integer interval sets
# ---------------------------------------------------------------------------


def _normalize_intervals(
    intervals: Sequence[tuple[int, int]] | None,
) -> tuple[tuple[int, int], ...]:
    """Normalise, clip and merge a sequence of closed integer intervals."""
    if not intervals:
        return ()
    cleaned: list[tuple[int, int]] = []
    for item in intervals:
        low, high = int(item[0]), int(item[1])
        if low > high:
            continue
        cleaned.append((low, high))
    if not cleaned:
        return ()
    cleaned.sort()
    merged: list[tuple[int, int]] = []
    for low, high in cleaned:
        if not merged:
            merged.append([low, high])  # type: ignore[list-item]
        elif low <= merged[-1][1] + 1:  # adjacent integer intervals join
            if high > merged[-1][1]:
                merged[-1][1] = high
        else:
            merged.append([low, high])  # type: ignore[list-item]
    return tuple((low, high) for low, high in merged)


class IntSet:
    """An exact set of integers represented as sorted disjoint closed intervals."""

    __slots__ = ("intervals",)

    def __init__(self, intervals: Sequence[tuple[int, int]] | None = None):
        self.intervals: tuple[tuple[int, int], ...] = _normalize_intervals(intervals)

    @classmethod
    def whole(cls, low: int = INT32_MIN, high: int = INT32_MAX) -> "IntSet":
        return cls(((int(low), int(high)),))

    @classmethod
    def one(cls, value: int) -> "IntSet":
        value = int(value)
        return cls(((value, value),))

    @classmethod
    def from_range(cls, low: int, high: int) -> "IntSet":
        return cls(((int(low), int(high)),)) if low <= high else cls()

    def __bool__(self) -> bool:
        return bool(self.intervals)

    def __repr__(self) -> str:
        return f"IntSet({list(self.intervals)})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, IntSet) and self.intervals == other.intervals

    def __len__(self) -> int:
        return sum(high - low + 1 for low, high in self.intervals)

    @property
    def lo(self) -> int | None:
        return self.intervals[0][0] if self.intervals else None

    @property
    def hi(self) -> int | None:
        return self.intervals[-1][1] if self.intervals else None

    def contains(self, value: int) -> bool:
        value = int(value)
        for low, high in self.intervals:
            if value < low:
                return False
            if value <= high:
                return True
        return False

    def intersect(self, other: "IntSet") -> "IntSet":
        out: list[tuple[int, int]] = []
        i = j = 0
        a, b = self.intervals, other.intervals
        while i < len(a) and j < len(b):
            low = max(a[i][0], b[j][0])
            high = min(a[i][1], b[j][1])
            if low <= high:
                out.append((low, high))
            if a[i][1] < b[j][1]:
                i += 1
            else:
                j += 1
        return IntSet(out)

    def union(self, other: "IntSet") -> "IntSet":
        return IntSet(tuple(self.intervals) + tuple(other.intervals))

    def difference(self, other: "IntSet") -> "IntSet":
        out: list[tuple[int, int]] = []
        for low, high in self.intervals:
            cursor = low
            for olow, ohigh in other.intervals:
                if ohigh < cursor:
                    continue
                if olow > high:
                    break
                if olow > cursor:
                    out.append((cursor, min(olow - 1, high)))
                cursor = max(cursor, ohigh + 1)
                if cursor > high:
                    break
            if cursor <= high:
                out.append((cursor, high))
        return IntSet(out)

    def dilate(self, left_pad: int, right_pad: int) -> "IntSet":
        """Expand every interval ``[l, r]`` to ``[l-left_pad, r+right_pad]``."""
        left_pad = int(left_pad)
        right_pad = int(right_pad)
        return IntSet(
            ((low - left_pad, high + right_pad) for low, high in self.intervals)
        )

    def clamp_to(self, low: int, high: int) -> "IntSet":
        return self.intersect(IntSet.from_range(low, high))


# ---------------------------------------------------------------------------
# Invalid panel items
# ---------------------------------------------------------------------------


class InvalidRecord:
    """Sentinel for a panel item reported invalid (occupies its seat, no limit)."""

    _instance: "InvalidRecord | None" = None

    def __new__(cls) -> "InvalidRecord":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "<INVALID_PANEL_RECORD>"

    def __bool__(self) -> bool:
        return False


INVALID = InvalidRecord()


def is_invalid_record(value: Any) -> bool:
    """True for panel entries that carry no usable gear value."""
    if value is None or isinstance(value, InvalidRecord):
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    if isinstance(value, np.floating) and np.isnan(value):
        return True
    if isinstance(value, str) and value.strip().lower() in {"invalid", "nan", "na", "n/a", "?"}:
        return True
    return False


def _scalar_key(value: Any) -> Any:
    if hasattr(value, "item") and not isinstance(value, (str, bytes)):
        try:
            return value.item()
        except Exception:
            return value
    return value


def values_equal(observed: Any, registered: Any) -> bool:
    """Exact equality used for the registered, exactly representable values."""
    observed = _scalar_key(observed)
    registered = _scalar_key(registered)
    try:
        return bool(observed == registered)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Registered MDF4 CC type-6 table
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Type6Row:
    """One registered interval row ``[low, high] -> output`` in table order."""

    low: float
    high: float
    output: float


class IntervalConversionTable:
    """A registered CC type-6 interval table for one panel end.

    Parameters
    ----------
    rows:
        Ordered ``(low, high, output)`` triples.  Overlaps are resolved by the
        fixed mdfreader rule: the first matching row wins.
    default:
        Gear value returned when no row matches.
    input_dtype:
        Dtype of the unconverted sample entering the table.  Integer dtypes
        select the closed-boundary evaluator, floating dtypes the half-open
        one, exactly as in ``_value_range_to_value_table_conversion``.
    name:
        Optional label used in reports.
    """

    def __init__(
        self,
        rows: Sequence[tuple[Any, Any, Any] | Type6Row],
        default: Any,
        input_dtype: Any = np.int32,
        name: str = "",
    ):
        parsed: list[Type6Row] = []
        for row in rows:
            if isinstance(row, Type6Row):
                parsed.append(row)
            else:
                low, high, output = row
                parsed.append(Type6Row(low, high, output))
        self.rows: tuple[Type6Row, ...] = tuple(parsed)
        self.default = default
        self.input_dtype: np.dtype = np.dtype(input_dtype)
        self.name = name
        self._inverse_cache: dict[Any, IntSet] = {}
        self._row_intervals: tuple[IntSet, ...] | None = None

    # -- construction helpers -------------------------------------------------

    @classmethod
    def from_cc_val(
        cls,
        cc_val: Sequence[Any],
        input_dtype: Any = np.int32,
        name: str = "",
    ) -> "IntervalConversionTable":
        """Build from the native mdfreader ``cc_val`` layout.

        ``cc_val = [lo0, hi0, out0, lo1, hi1, out1, ..., default]``.
        """
        cc_val = list(cc_val)
        row_count = int(len(cc_val) / 3)
        rows = [
            (cc_val[3 * i], cc_val[3 * i + 1], cc_val[3 * i + 2])
            for i in range(row_count)
        ]
        default = cc_val[3 * row_count] if cc_val else None
        return cls(rows, default, input_dtype=input_dtype, name=name)

    @classmethod
    def from_conversion(
        cls,
        conversion: Mapping[str, Any],
        input_dtype: Any = np.int32,
        name: str = "",
    ) -> "IntervalConversionTable":
        """Build from an ``mdf[channel]['conversion']`` CC dict (type 6)."""
        parameters = conversion.get("parameters", conversion)
        cc_val = parameters["cc_val"]
        return cls.from_cc_val(cc_val, input_dtype=input_dtype, name=name)

    # -- native compatible view ----------------------------------------------

    @property
    def cc_val(self) -> list[Any]:
        """The flat ``[lo, hi, out, ..., default]`` list consumed by mdfreader."""
        flat: list[Any] = []
        for row in self.rows:
            flat.extend([row.low, row.high, row.output])
        flat.append(self.default)
        return flat

    @property
    def is_integer_input(self) -> bool:
        return bool(np.issubdtype(self.input_dtype, np.integer))

    def native_convert(self, codes: Sequence[int] | np.ndarray) -> np.ndarray:
        """Run the *fixed mdfreader* type-6 converter on ``codes``.

        The codes are cast to this table's registered input dtype exactly like
        the panel end did before entering the CC table.  A private copy is used
        because the fixed converter writes its outputs back into the vector
        (``vector[:] = ...``); the caller's raw witness codes must stay intact.
        """
        from .mdf4reader import _value_range_to_value_table_conversion

        vector = np.array(codes, dtype=self.input_dtype, copy=True)
        return _value_range_to_value_table_conversion(vector, list(self.cc_val))

    # -- exact integer inversion ---------------------------------------------

    def _domain_bounds(self) -> tuple[int, int]:
        """Integer code domain reachable through the registered input dtype."""
        low, high = INT32_MIN, INT32_MAX
        if self.is_integer_input:
            info = np.iinfo(self.input_dtype)
            low, high = max(low, int(info.min)), min(high, int(info.max))
        return low, high

    def _row_predicate(self, x: int, row: Type6Row) -> bool:
        """Mirror one native row predicate on a single integer code."""
        vector = np.array([x], dtype=self.input_dtype)
        key_min = np.array([row.low])
        key_max = np.array([row.high])
        if self.is_integer_input:
            return bool((vector >= key_min) & (vector <= key_max))
        return bool((vector >= key_min) & (vector < key_max))

    def _first_true(
        self, predicate: Callable[[int], bool], low: int, high_exclusive: int
    ) -> int:
        """First x in ``[low, high_exclusive)`` with monotone predicate True."""
        lo, hi = low, high_exclusive
        while lo < hi:
            mid = (lo + hi) // 2
            if predicate(mid):
                hi = mid
            else:
                lo = mid + 1
        return lo

    def _last_true(
        self, predicate: Callable[[int], bool], low: int, high_exclusive: int
    ) -> int:
        """Last x in ``[low, high_exclusive)`` with monotone predicate True."""
        lo, hi = low, high_exclusive - 1
        result = low - 1
        while lo <= hi:
            mid = (lo + hi) // 2
            if predicate(mid):
                result = mid
                lo = mid + 1
            else:
                hi = mid - 1
        return result

    def row_match_interval(self, row: Type6Row) -> IntSet:
        """Integer codes matched by this row's raw range predicate."""
        domain_low, domain_high = self._domain_bounds()
        ge_low = lambda x: self._row_predicate_ge(x, row, side="low")  # noqa: E731
        if self.is_integer_input:
            upper = lambda x: self._row_predicate_le(x, row)  # noqa: E731
        else:
            upper = lambda x: self._row_predicate_lt(x, row)  # noqa: E731
        first = self._first_true(ge_low, domain_low, domain_high + 1)
        last = self._last_true(upper, domain_low, domain_high + 1)
        if first > last or last < domain_low or first > domain_high:
            return IntSet()
        return IntSet.from_range(max(first, domain_low), min(last, domain_high))

    def _row_predicate_ge(self, x: int, row: Type6Row, side: str = "low") -> bool:
        vector = np.array([x], dtype=self.input_dtype)
        key_min = np.array([row.low])
        return bool(vector >= key_min)

    def _row_predicate_le(self, x: int, row: Type6Row) -> bool:
        vector = np.array([x], dtype=self.input_dtype)
        key_max = np.array([row.high])
        return bool(vector <= key_max)

    def _row_predicate_lt(self, x: int, row: Type6Row) -> bool:
        vector = np.array([x], dtype=self.input_dtype)
        key_max = np.array([row.high])
        return bool(vector < key_max)

    def _build_inverse_map(self) -> dict[Any, IntSet]:
        domain_low, domain_high = self._domain_bounds()
        domain = IntSet.from_range(domain_low, domain_high)
        if self._row_intervals is None:
            self._row_intervals = tuple(
                self.row_match_interval(row) for row in self.rows
            )
        inverse: dict[Any, IntSet] = {}
        covered = IntSet()
        for row, raw_interval in zip(self.rows, self._row_intervals):
            effective = raw_interval.difference(covered)
            key = _scalar_key(row.output)
            inverse[key] = inverse.get(key, IntSet()).union(effective)
            covered = covered.union(raw_interval)
        default_region = domain.difference(covered)
        default_key = _scalar_key(self.default)
        inverse[default_key] = inverse.get(default_key, IntSet()).union(default_region)
        return inverse

    def inverse(self, observed_value: Any) -> IntSet:
        """Exact set of integer codes whose native conversion equals the value.

        The result accounts for row order (first match), closed vs half-open
        boundaries, overlaps and the default gear, without enumerating codes.
        """
        key = _scalar_key(observed_value)
        if key not in self._inverse_cache:
            self._inverse_cache.update(self._build_inverse_map())
        cached = self._inverse_cache.get(key)
        if cached is None:
            # Registered gear values are exactly representable; an unknown
            # observed value simply has no explaining code.
            return IntSet()
        return cached

    def forward(self, codes: Sequence[int]) -> np.ndarray:
        """Convenience alias for :meth:`native_convert`."""
        return self.native_convert(codes)


# ---------------------------------------------------------------------------
# Registration records (handover table + panel items)
# ---------------------------------------------------------------------------


@dataclass
class ChannelSpec:
    """Per-channel handover constraints.

    Attributes
    ----------
    name:
        Channel name shared by the integer panel records and review items.
    code_low, code_high:
        Inclusive allowed raw-code range (bounded 32-bit integers).  May cover
        the whole machine domain ``[-2**31, 2**31-1]``.
    rise_max:
        Maximum allowed increase ``x[i+1] - x[i]`` between adjacent seats.
    fall_max:
        Maximum allowed decrease ``x[i] - x[i+1]`` between adjacent seats.
    resets:
        Registered reset seats ``r`` where the edge ``(r-1, r)`` may break the
        continuity limit.  Continuity is enforced on every other adjacent edge,
        including edges crossed by invalid panel items.
    int_table / review_table:
        Optional per-channel table overrides; otherwise the spec-level tables
        are used.
    """

    name: str
    code_low: int = INT32_MIN
    code_high: int = INT32_MAX
    rise_max: int = 1
    fall_max: int = 1
    resets: Sequence[int] = field(default_factory=tuple)
    int_table: IntervalConversionTable | None = None
    review_table: IntervalConversionTable | None = None

    def __post_init__(self) -> None:
        self.code_low = int(self.code_low)
        self.code_high = int(self.code_high)
        self.rise_max = int(self.rise_max)
        self.fall_max = int(self.fall_max)
        if not (INT32_MIN <= self.code_low <= self.code_high <= INT32_MAX):
            raise ValueError(
                f"channel {self.name!r}: code range must lie within "
                f"[{INT32_MIN}, {INT32_MAX}] and be ordered"
            )
        if self.rise_max < 0 or self.fall_max < 0:
            raise ValueError(f"channel {self.name!r}: rise/fall limits must be >= 0")
        self.reset_seats: frozenset[int] = frozenset(int(r) for r in self.resets)


@dataclass
class ClockSegment:
    """A clock segment sharing one integer alignment offset across channels.

    The review-machine seat ``t`` of an item in this segment maps to the fixed
    integer-panel seat ``p = t + offset``.  ``offsets`` are the wiring-given
    candidate integer offsets.  Optional ``canonical_start/end`` restrict mapped
    seats to the segment's registered span on the fixed seat axis.
    """

    segment_id: str
    offsets: Sequence[int] | range
    canonical_start: int | None = None
    canonical_end: int | None = None

    def __post_init__(self) -> None:
        if isinstance(self.offsets, range):
            self.offset_choices: list[int] = list(self.offsets)
        else:
            self.offset_choices = [int(d) for d in self.offsets]
        if self.canonical_start is not None:
            self.canonical_start = int(self.canonical_start)
        if self.canonical_end is not None:
            self.canonical_end = int(self.canonical_end)


@dataclass
class ReviewItem:
    """One floating review-panel spot check.

    ``review_seat`` is the timestamp expressed as a seat on the other
    acquisition machine.  ``value=None`` (or ``valid=False``) marks an invalid
    spot check: it keeps its seat/record but imposes no raw-code constraint and
    does not restrict offsets.
    """

    channel: str
    segment: str
    review_seat: int
    value: Any = None
    item_id: str | int | None = None
    valid: bool = True

    @property
    def is_valid(self) -> bool:
        return bool(self.valid) and not is_invalid_record(self.value)


@dataclass
class RebuildSpec:
    """Complete registered input for one offline re-alignment solve."""

    seats: int
    channels: Sequence[ChannelSpec]
    int_table: IntervalConversionTable
    review_table: IntervalConversionTable
    integer_records: Mapping[str, Sequence[Any]] = field(default_factory=dict)
    review_items: Sequence[ReviewItem] = field(default_factory=tuple)
    segments: Sequence[ClockSegment] = field(default_factory=tuple)
    name: str = ""

    def __post_init__(self) -> None:
        self.seats = int(self.seats)
        if self.seats <= 0:
            raise ValueError("seats must be a positive integer")
        if not self.channels:
            raise ValueError("at least one channel is required")
        names = [ch.name for ch in self.channels]
        if len(set(names)) != len(names):
            raise ValueError("channel names must be unique")
        segment_ids = [seg.segment_id for seg in self.segments]
        if len(set(segment_ids)) != len(segment_ids):
            raise ValueError("segment ids must be unique")
        segment_by_id = {seg.segment_id: seg for seg in self.segments}
        for item in self.review_items:
            if item.segment not in segment_by_id:
                raise ValueError(
                    f"review item {item.item_id!r} references unknown segment "
                    f"{item.segment!r}"
                )
            if item.channel not in names:
                raise ValueError(
                    f"review item {item.item_id!r} references unknown channel "
                    f"{item.channel!r}"
                )
        for name, records in self.integer_records.items():
            if name not in names:
                raise ValueError(f"integer records reference unknown channel {name!r}")
            if records is not None and len(records) != self.seats:
                raise ValueError(
                    f"integer records for channel {name!r} have {len(records)} "
                    f"entries but the panel has {self.seats} seats"
                )

    def channel(self, name: str) -> ChannelSpec:
        for channel in self.channels:
            if channel.name == name:
                return channel
        raise KeyError(name)

    def segment(self, segment_id: str) -> ClockSegment:
        for segment in self.segments:
            if segment.segment_id == segment_id:
                return segment
        raise KeyError(segment_id)


# ---------------------------------------------------------------------------
# Placement / witness / verification
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Placement:
    """Resolved alignment of one valid review item to a fixed-panel seat."""

    item_id: str | int | None
    channel: str
    segment: str
    review_seat: int
    offset: int
    canonical_seat: int
    value: Any


@dataclass
class VerificationCheck:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class VerificationReport:
    ok: bool
    checks: list[VerificationCheck] = field(default_factory=list)
    native_integer: dict[str, np.ndarray] = field(default_factory=dict)
    native_review: dict[str, np.ndarray] = field(default_factory=dict)

    def add(self, name: str, ok: bool, detail: str = "") -> None:
        self.checks.append(VerificationCheck(name, bool(ok), detail))
        if not ok:
            self.ok = False

    def __str__(self) -> str:
        lines = ["NATIVE TYPE-6 RE-PAIRING VERIFICATION", "=" * 42]
        for check in self.checks:
            mark = "PASS" if check.ok else "FAIL"
            lines.append(f"[{mark}] {check.name}" + (f" -- {check.detail}" if check.detail else ""))
        lines.append("-" * 42)
        lines.append("OVERALL: " + ("OK" if self.ok else "FAILED"))
        return "\n".join(lines)


@dataclass
class Witness:
    """A complete feasible full-path reconstruction."""

    codes: dict[str, np.ndarray]
    offsets: dict[str, int]
    placements: list[Placement]
    config_index: int = 0
    spec: RebuildSpec | None = None

    def verify(self, spec: RebuildSpec | None = None) -> VerificationReport:
        return verify_witness(self, spec or self.spec)


@dataclass
class WitnessOutcome:
    ok: bool
    witness: Witness | None = None
    reason: str | None = None
    matching_configs: list[dict[str, int]] = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.ok


# ---------------------------------------------------------------------------
# Dynamic programming over one channel under a fixed offset configuration
# ---------------------------------------------------------------------------


@dataclass
class ChannelDP:
    ok: bool
    kind: str = "interval"  # "interval" (single intervals) or "union"
    Plo: np.ndarray | None = None
    Phi: np.ndarray | None = None
    Pset: list[IntSet] | None = None
    Flo: np.ndarray | None = None
    Fhi: np.ndarray | None = None
    Blo: np.ndarray | None = None
    Bhi: np.ndarray | None = None
    Dlo: np.ndarray | None = None
    Dhi: np.ndarray | None = None


def _runs(seats: int, reset_seats: frozenset[int]) -> list[tuple[int, int]]:
    starts = sorted({0} | {r for r in reset_seats if 0 < r < seats})
    runs: list[tuple[int, int]] = []
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else seats
        runs.append((start, end))
    return runs


def _apply_inverse(
    domain_lo: np.ndarray,
    domain_hi: np.ndarray,
    seat: int,
    allowed: IntSet,
    complex_domains: dict[int, IntSet],
) -> bool:
    """Intersect one seat domain with an inverse table set."""
    if not allowed:
        return False
    if seat in complex_domains:
        complex_domains[seat] = complex_domains[seat].intersect(allowed)
        return bool(complex_domains[seat])
    intervals = allowed.intervals
    if len(intervals) == 1:
        low, high = intervals[0]
        new_lo = max(int(domain_lo[seat]), low)
        new_hi = min(int(domain_hi[seat]), high)
        domain_lo[seat] = new_lo
        domain_hi[seat] = new_hi
        return new_lo <= new_hi
    base = IntSet.from_range(int(domain_lo[seat]), int(domain_hi[seat]))
    merged = base.intersect(allowed)
    if not merged:
        return False
    complex_domains[seat] = merged
    return True


@dataclass
class BaseDomains:
    """Config-independent per-seat domains after the handover range and the
    integer panel records (the integer panel alignment never depends on the
    review offset configuration)."""

    lo: np.ndarray
    hi: np.ndarray
    complex_domains: dict[int, IntSet]


_BASE_CACHE_ATTR = "_offline_rebuild_base_cache"


def _build_base_domains(channel: ChannelSpec, spec: RebuildSpec) -> BaseDomains:
    n = spec.seats
    int_table = channel.int_table or spec.int_table
    low = np.full(n, channel.code_low, dtype=np.int64)
    high = np.full(n, channel.code_high, dtype=np.int64)
    complex_domains: dict[int, IntSet] = {}

    records = spec.integer_records.get(channel.name)
    if records is not None:
        for seat, observed in enumerate(records):
            if is_invalid_record(observed):
                continue  # invalid panel item occupies the seat but adds no limit
            allowed = int_table.inverse(observed).clamp_to(
                channel.code_low, channel.code_high
            )
            intervals = allowed.intervals
            if len(intervals) == 1:
                seat_low, seat_high = intervals[0]
                low[seat] = max(channel.code_low, seat_low)
                high[seat] = min(channel.code_high, seat_high)
            elif len(intervals) > 1:
                complex_domains[seat] = allowed
            else:
                low[seat] = 1
                high[seat] = 0  # empty domain marker -> DP reports infeasible
    return BaseDomains(lo=low, hi=high, complex_domains=complex_domains)


def _base_domains(spec: RebuildSpec, channel: ChannelSpec) -> BaseDomains:
    cache = getattr(spec, _BASE_CACHE_ATTR, None)
    if cache is None:
        cache = {}
        try:
            setattr(spec, _BASE_CACHE_ATTR, cache)
        except AttributeError:  # pragma: no cover - slots-based specs
            cache = {}
    base = cache.get(channel.name)
    if base is None:
        base = _build_base_domains(channel, spec)
        cache[channel.name] = base
    return base


def _channel_dp(
    channel: ChannelSpec,
    spec: RebuildSpec,
    placements: Sequence[Placement],
) -> ChannelDP:
    n = spec.seats
    review_table = channel.review_table or spec.review_table

    base = _base_domains(spec, channel)
    domain_lo = base.lo.copy()
    domain_hi = base.hi.copy()
    complex_domains: dict[int, IntSet] = dict(base.complex_domains)

    for placement in placements:
        if placement.channel != channel.name:
            continue
        allowed = review_table.inverse(placement.value).clamp_to(
            channel.code_low, channel.code_high
        )
        if not _apply_inverse(
            domain_lo, domain_hi, placement.canonical_seat, allowed, complex_domains
        ):
            return ChannelDP(ok=False)

    runs = _runs(n, channel.reset_seats)
    up = channel.rise_max
    down = channel.fall_max

    if complex_domains:
        projection = _dp_union(
            domain_lo, domain_hi, complex_domains, runs, up, down, n
        )
        if projection is None:
            return ChannelDP(ok=False)
        return ChannelDP(ok=True, kind="union", Pset=projection)

    flo = np.empty(n, dtype=np.int64)
    fhi = np.empty(n, dtype=np.int64)
    blo = np.empty(n, dtype=np.int64)
    bhi = np.empty(n, dtype=np.int64)
    plo = np.empty(n, dtype=np.int64)
    phi = np.empty(n, dtype=np.int64)

    for start, end in runs:
        length = end - start
        j = np.arange(length, dtype=np.int64)
        d_lo = domain_lo[start:end]
        d_hi = domain_hi[start:end]

        if np.any(d_lo > d_hi):
            return ChannelDP(ok=False)

        # Forward sweep: F[i] = D[i] & dilate(F[i-1], fall, rise)
        # L_i = max_{k<=i}(Dlo[k] + fall*(i-k)); U_i = min_{k<=i}(Dhi[k] + rise*(i-k))
        flo[start:end] = np.maximum.accumulate(d_lo + down * j) - down * j
        fhi[start:end] = up * j + np.minimum.accumulate(d_hi - up * j)

        # Backward sweep: predecessor of [l,r] at i+1 is [l-up, r+down]
        # BLo_i = i*up + max_{k>=i}(Dlo[k] - k*up)
        # BHi_i = min_{k>=i}(Dhi[k] + k*down) - i*down
        blo[start:end] = up * j + np.maximum.accumulate((d_lo - up * j)[::-1])[::-1]
        bhi[start:end] = np.minimum.accumulate((d_hi + down * j)[::-1])[::-1] - down * j

        run_plo = np.maximum(flo[start:end], blo[start:end])
        run_phi = np.minimum(fhi[start:end], bhi[start:end])
        if np.any(run_plo > run_phi):
            return ChannelDP(ok=False)
        plo[start:end] = run_plo
        phi[start:end] = run_phi

    return ChannelDP(
        ok=True,
        kind="interval",
        Plo=plo,
        Phi=phi,
        Flo=flo,
        Fhi=fhi,
        Blo=blo,
        Bhi=bhi,
        Dlo=domain_lo,
        Dhi=domain_hi,
    )


def _dp_union(
    domain_lo: np.ndarray,
    domain_hi: np.ndarray,
    complex_domains: dict[int, IntSet],
    runs: list[tuple[int, int]],
    rise_max: int,
    fall_max: int,
    n: int,
) -> list[IntSet] | None:
    """Two-sweep propagation when some per-seat domains are interval unions."""

    def domain_at(seat: int) -> IntSet:
        if seat in complex_domains:
            return complex_domains[seat]
        return IntSet.from_range(int(domain_lo[seat]), int(domain_hi[seat]))

    forward: list[IntSet | None] = [None] * n
    backward: list[IntSet | None] = [None] * n
    for start, end in runs:
        forward[start] = domain_at(start)
        for seat in range(start + 1, end):
            previous = forward[seat - 1]
            assert previous is not None
            reachable = previous.dilate(fall_max, rise_max)
            current = domain_at(seat).intersect(reachable)
            if not current:
                return None
            forward[seat] = current
        backward[end - 1] = domain_at(end - 1)
        for seat in range(end - 2, start - 1, -1):
            following = backward[seat + 1]
            assert following is not None
            predecessor = following.dilate(rise_max, fall_max)
            current = domain_at(seat).intersect(predecessor)
            if not current:
                return None
            backward[seat] = current

    projection: list[IntSet] = []
    for seat in range(n):
        f_set = forward[seat]
        b_set = backward[seat]
        assert f_set is not None and b_set is not None
        feasible = f_set.intersect(b_set)
        if not feasible:
            return None
        projection.append(feasible)
    return projection


# ---------------------------------------------------------------------------
# Witness trajectory reconstruction
# ---------------------------------------------------------------------------


def _reconstruct_interval(
    dp: ChannelDP,
    channel: ChannelSpec,
    forced_seat: int | None = None,
    forced_code: int | None = None,
) -> np.ndarray | None:
    n = len(dp.Plo)  # type: ignore[arg-type]
    codes = [0] * n
    runs = _runs(n, channel.reset_seats)
    up, down = channel.rise_max, channel.fall_max

    forced_by_run: dict[tuple[int, int], tuple[int, int]] = {}
    if forced_seat is not None and forced_code is not None:
        for start, end in runs:
            if start <= forced_seat < end:
                forced_by_run[(start, end)] = (forced_seat, int(forced_code))
                break

    for start, end in runs:
        if (start, end) in forced_by_run:
            anchor_seat, anchor_code = forced_by_run[(start, end)]
            if not (int(dp.Plo[anchor_seat]) <= anchor_code <= int(dp.Phi[anchor_seat])):  # type: ignore[index]
                return None
            codes[anchor_seat] = anchor_code
        else:
            anchor_seat = start
            anchor_code = int(dp.Plo[start])  # smallest globally feasible at run start
            codes[start] = anchor_code

        # Extend to the right using the backward-feasible sets B.
        for seat in range(anchor_seat, end - 1):
            x = codes[seat]
            lower = max(int(dp.Blo[seat + 1]), x - down)  # type: ignore[index]
            upper = min(int(dp.Bhi[seat + 1]), x + up)  # type: ignore[index]
            if lower > upper:
                return None
            codes[seat + 1] = lower  # smallest feasible successor

        # Extend to the left using the forward-feasible sets F.
        for seat in range(anchor_seat, start, -1):
            x = codes[seat]
            lower = max(int(dp.Flo[seat - 1]), x - up)  # type: ignore[index]
            upper = min(int(dp.Fhi[seat - 1]), x + down)  # type: ignore[index]
            if lower > upper:
                return None
            codes[seat - 1] = lower  # smallest feasible predecessor

    return np.asarray(codes, dtype=np.int64)


def _reconstruct_union(
    dp: ChannelDP,
    channel: ChannelSpec,
    forced_seat: int | None = None,
    forced_code: int | None = None,
) -> np.ndarray | None:
    assert dp.Pset is not None
    n = len(dp.Pset)
    codes = [0] * n
    runs = _runs(n, channel.reset_seats)
    up, down = channel.rise_max, channel.fall_max

    for start, end in runs:
        anchor_seat = start
        anchor_code: int | None = None
        if forced_seat is not None and forced_code is not None and start <= forced_seat < end:
            if not dp.Pset[forced_seat].contains(forced_code):
                return None
            anchor_seat, anchor_code = forced_seat, int(forced_code)
        else:
            anchor_code = dp.Pset[start].lo
            if anchor_code is None:
                return None
        codes[anchor_seat] = anchor_code

        for seat in range(anchor_seat, end - 1):
            x = codes[seat]
            window = IntSet.from_range(x - down, x + up)
            candidates = dp.Pset[seat + 1].intersect(window)
            if not candidates:
                return None
            codes[seat + 1] = candidates.lo  # smallest feasible successor

        for seat in range(anchor_seat, start, -1):
            x = codes[seat]
            window = IntSet.from_range(x - up, x + down)
            candidates = dp.Pset[seat - 1].intersect(window)
            if not candidates:
                return None
            codes[seat - 1] = candidates.lo  # smallest feasible predecessor

    return np.asarray(codes, dtype=np.int64)


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


class ReconstructionResult:
    """Outcome of a full joint re-alignment solve.

    Per-seat feasible sets are stored as compact ``int64`` endpoint arrays
    (the common case: one contiguous interval per seat).  Seats whose merged
    feasible set is fragmented across offset configurations are kept as exact
    interval tuples in ``fragmented``; channels whose table inversion itself
    yields unions use ``union_sets``.  Raw codes are never enumerated.
    """

    def __init__(
        self,
        spec: RebuildSpec,
        configs: list[tuple[dict[str, int], tuple[int, ...]]],
        feasible_config_indices: list[int],
        channel_config_ok: dict[str, list[bool]],
        joint_feasible_offsets: dict[str, list[int]],
        channel_feasible_offsets: dict[str, dict[str, list[int]]],
        placement_by_config: list[list[Placement]],
        merged_lo: dict[str, np.ndarray] | None = None,
        merged_hi: dict[str, np.ndarray] | None = None,
        fragmented: dict[str, dict[int, tuple[tuple[int, int], ...]]] | None = None,
        union_sets: dict[str, list[IntSet] | None] | None = None,
    ):
        self.spec = spec
        self.configs = configs
        self.feasible_config_indices = feasible_config_indices
        self.channel_config_ok = channel_config_ok
        self.feasible_offsets: dict[str, list[int]] = joint_feasible_offsets
        self.channel_feasible_offsets = channel_feasible_offsets
        self.placement_by_config = placement_by_config
        n = spec.seats
        self.merged_lo = merged_lo or {
            ch.name: np.zeros(n, dtype=np.int64) for ch in spec.channels
        }
        self.merged_hi = merged_hi or {
            ch.name: np.zeros(n, dtype=np.int64) for ch in spec.channels
        }
        self.fragmented = fragmented or {ch.name: {} for ch in spec.channels}
        self.union_sets = union_sets or {ch.name: None for ch in spec.channels}

    @property
    def ok(self) -> bool:
        return bool(self.feasible_config_indices)

    @property
    def seats(self) -> int:
        return self.spec.seats

    @property
    def channel_names(self) -> list[str]:
        return [ch.name for ch in self.spec.channels]

    @property
    def feasible_configs(self) -> list[dict[str, int]]:
        return [dict(self.configs[q][0]) for q in self.feasible_config_indices]

    # -- interval access ------------------------------------------------------

    def interval_at(self, channel: str, seat: int) -> IntSet:
        """Exact feasible raw-code set at ``(channel, seat)`` over all joint paths."""
        if not self.ok:
            return IntSet()
        union = self.union_sets.get(channel)
        if union is not None:
            return union[seat]
        fragments = self.fragmented.get(channel, {}).get(seat)
        if fragments is not None:
            return IntSet(fragments)
        return IntSet.from_range(
            int(self.merged_lo[channel][seat]), int(self.merged_hi[channel][seat])
        )

    def bounds(self, channel: str) -> tuple[np.ndarray, np.ndarray]:
        """Outer ``(low, high)`` int64 arrays of the merged per-seat feasible sets.

        For fragmented seats the outer hull may span gaps; use
        :meth:`interval_at` for the exact set or :meth:`fragmented_seats`.
        """
        return self.merged_lo[channel], self.merged_hi[channel]

    def fragmented_seats(self, channel: str) -> dict[int, tuple[tuple[int, int], ...]]:
        """Seats where the feasible set has more than one disjoint interval."""
        return dict(self.fragmented.get(channel, {}))

    def feasible_intervals(self) -> dict[str, list[list[list[int]]]]:
        """Materialise the deliverable: per channel, per seat, interval parts."""
        report: dict[str, list[list[list[int]]]] = {}
        for channel in self.channel_names:
            report[channel] = [
                [[low, high] for low, high in self.interval_at(channel, seat).intervals]
                for seat in range(self.seats)
            ]
        return report

    def offset_report(self) -> dict[str, Any]:
        return {
            "joint_feasible_offsets": {
                seg_id: list(values) for seg_id, values in self.feasible_offsets.items()
            },
            "per_channel_feasible_offsets": {
                channel: {seg_id: list(values) for seg_id, values in segments.items()}
                for channel, segments in self.channel_feasible_offsets.items()
            },
            "feasible_offset_configurations": self.feasible_configs,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.spec.name,
            "feasible": self.ok,
            "seats": self.seats,
            "channels": self.channel_names,
            "intervals": self.feasible_intervals(),
            **self.offset_report(),
            "diagnostics": self.diagnostics(),
        }

    def diagnostics(self) -> list[str]:
        lines: list[str] = []
        if not self.ok:
            lines.append(
                "no offset configuration is jointly feasible across all channels"
            )
            for segment in self.spec.segments:
                joint = self.feasible_offsets.get(segment.segment_id, [])
                if not joint:
                    per_channel = {
                        channel: self.channel_feasible_offsets[channel].get(
                            segment.segment_id, []
                        )
                        for channel in self.channel_names
                    }
                    lines.append(
                        f"segment {segment.segment_id!r}: no common offset; "
                        f"per-channel feasible offsets: {per_channel}"
                    )
        return lines

    # -- witness --------------------------------------------------------------

    def witness(
        self,
        channel: str | None = None,
        seat: int | None = None,
        code: int | None = None,
        offsets: Mapping[str, int] | None = None,
        codes: Mapping[str, Mapping[int, int]] | None = None,
    ) -> WitnessOutcome:
        """Build one full-path witness supporting the requested code/offset.

        ``code`` at ``(channel, seat)`` and/or ``codes`` mapping
        ``channel -> {seat: code}`` pin raw codes; ``offsets`` pins segment
        offsets (partial mapping allowed).  Returns a :class:`WitnessOutcome`
        whose ``ok`` is False with an explicit reason when the combination is
        impossible under the joint constraints.
        """
        return build_witness(
            self.spec,
            self,
            channel=channel,
            seat=seat,
            code=code,
            offsets=offsets,
            codes=codes,
        )


def _merge_channel_projections(
    spec: RebuildSpec,
    channel: ChannelSpec,
    feasible_q: list[int],
    configs: list[tuple[dict[str, int], tuple[int, ...]]],
    placement_by_config: list[list[Placement]],
) -> tuple[np.ndarray, np.ndarray, dict[int, tuple[tuple[int, int], ...]], list[IntSet] | None]:
    """Re-run the channel DP for each joint-feasible config and merge projections."""
    n = spec.seats
    summaries: list[ChannelDP] = []
    for q in feasible_q:
        dp = _channel_dp(channel, spec, placement_by_config[q])
        if not dp.ok:  # deterministic: a joint-feasible config stays feasible
            return (
                np.zeros(n, dtype=np.int64),
                np.zeros(n, dtype=np.int64),
                {},
                None,
            )
        summaries.append(dp)

    if any(dp.kind == "union" for dp in summaries):
        sets: list[IntSet] = []
        fragmented: dict[int, tuple[tuple[int, int], ...]] = {}
        low = np.empty(n, dtype=np.int64)
        high = np.empty(n, dtype=np.int64)
        for seat in range(n):
            merged = IntSet()
            for dp in summaries:
                if dp.kind == "union":
                    merged = merged.union(dp.Pset[seat])  # type: ignore[index]
                else:
                    merged = merged.union(
                        IntSet.from_range(int(dp.Plo[seat]), int(dp.Phi[seat]))  # type: ignore[index]
                    )
            sets.append(merged)
            low[seat] = merged.lo if merged.lo is not None else 0
            high[seat] = merged.hi if merged.hi is not None else 0
            if len(merged.intervals) > 1:
                fragmented[seat] = merged.intervals
        return low, high, fragmented, sets

    q_count = len(summaries)
    lows = np.stack([dp.Plo for dp in summaries])  # type: ignore[arg-type]
    highs = np.stack([dp.Phi for dp in summaries])  # type: ignore[arg-type]
    merged_low = lows.min(axis=0)
    merged_high = highs.max(axis=0)

    order = np.argsort(lows, axis=0)
    sorted_low = np.take_along_axis(lows, order, axis=0)
    sorted_high = np.take_along_axis(highs, order, axis=0)
    running_max_high = np.maximum.accumulate(sorted_high, axis=0)
    gap = np.zeros(n, dtype=bool)
    for k in range(1, q_count):
        gap |= sorted_low[k] > running_max_high[k - 1] + 1

    fragmented_seats: dict[int, tuple[tuple[int, int], ...]] = {}
    for seat_index in np.nonzero(gap)[0]:
        seat = int(seat_index)
        parts = [
            (int(lows[q, seat]), int(highs[q, seat])) for q in range(q_count)
        ]
        fragmented_seats[seat] = IntSet(parts).intervals
    return merged_low, merged_high, fragmented_seats, None


# ---------------------------------------------------------------------------
# Solver entry point
# ---------------------------------------------------------------------------


def _configs(spec: RebuildSpec) -> list[tuple[dict[str, int], tuple[int, ...]]]:
    segment_ids = [segment.segment_id for segment in spec.segments]
    choices = [segment.offset_choices for segment in spec.segments]
    configs: list[tuple[dict[str, int], tuple[int, ...]]] = []
    for chosen in itertools.product(*choices):
        offset_map = {
            segment_id: int(value) for segment_id, value in zip(segment_ids, chosen)
        }
        configs.append((offset_map, tuple(int(v) for v in chosen)))
    return configs


def _placements_for_config(
    spec: RebuildSpec, offset_map: Mapping[str, int]
) -> list[Placement] | None:
    placements: list[Placement] = []
    for item in spec.review_items:
        if not item.is_valid:
            continue
        segment = spec.segment(item.segment)
        offset = int(offset_map[item.segment])
        canonical_seat = int(item.review_seat) + offset
        if not (0 <= canonical_seat < spec.seats):
            return None
        if segment.canonical_start is not None and canonical_seat < segment.canonical_start:
            return None
        if segment.canonical_end is not None and canonical_seat >= segment.canonical_end:
            return None
        placements.append(
            Placement(
                item_id=item.item_id if item.item_id is not None else id(item),
                channel=item.channel,
                segment=item.segment,
                review_seat=int(item.review_seat),
                offset=offset,
                canonical_seat=canonical_seat,
                value=item.value,
            )
        )
    return placements


def solve(spec: RebuildSpec) -> ReconstructionResult:
    """Run the full joint offline reconstruction over all registered records.

    Phase 1 enumerates every wiring offset configuration and checks joint
    feasibility with the linear interval DP.  Phase 2 merges the per-seat
    projections of the jointly feasible configurations into compact endpoint
    arrays.  All records (integer panel, review spot checks, segments,
    handover limits and resets) participate in every solve, so late tables or
    additional opinions always trigger a complete re-alignment.
    """
    configs = _configs(spec)

    channel_config_ok: dict[str, list[bool]] = {
        channel.name: [False] * len(configs) for channel in spec.channels
    }
    placement_by_config: list[list[Placement]] = []
    feasible_indices: list[int] = []

    for q, (offset_map, _chosen) in enumerate(configs):
        placements = _placements_for_config(spec, offset_map)
        placement_by_config.append(placements or [])
        if placements is None:
            continue  # an item maps outside the fixed seat axis / segment span
        all_ok = True
        for channel in spec.channels:
            dp = _channel_dp(channel, spec, placements)
            channel_config_ok[channel.name][q] = dp.ok
            if not dp.ok:
                all_ok = False
        if all_ok:
            feasible_indices.append(q)

    joint_offsets: dict[str, list[int]] = {}
    for segment in spec.segments:
        allowed = {
            configs[q][0][segment.segment_id]
            for q in feasible_indices
            if segment.segment_id in configs[q][0]
        }
        joint_offsets[segment.segment_id] = [
            d for d in segment.offset_choices if d in allowed
        ]

    channel_offsets: dict[str, dict[str, list[int]]] = {}
    for channel in spec.channels:
        per_segment: dict[str, list[int]] = {}
        for segment in spec.segments:
            allowed = {
                configs[q][0][segment.segment_id]
                for q in range(len(configs))
                if channel_config_ok[channel.name][q]
                and segment.segment_id in configs[q][0]
            }
            per_segment[segment.segment_id] = [
                d for d in segment.offset_choices if d in allowed
            ]
        channel_offsets[channel.name] = per_segment

    merged_lo: dict[str, np.ndarray] = {}
    merged_hi: dict[str, np.ndarray] = {}
    fragmented: dict[str, dict[int, tuple[tuple[int, int], ...]]] = {}
    union_sets: dict[str, list[IntSet] | None] = {}
    zero_lo = np.zeros(spec.seats, dtype=np.int64)
    zero_hi = np.zeros(spec.seats, dtype=np.int64)
    for channel in spec.channels:
        if feasible_indices:
            lo, hi, frag, sets = _merge_channel_projections(
                spec,
                channel,
                feasible_indices,
                configs,
                placement_by_config,
            )
        else:
            lo, hi, frag, sets = zero_lo, zero_hi, {}, None
        merged_lo[channel.name] = lo
        merged_hi[channel.name] = hi
        fragmented[channel.name] = frag
        union_sets[channel.name] = sets

    return ReconstructionResult(
        spec=spec,
        configs=configs,
        feasible_config_indices=feasible_indices,
        channel_config_ok=channel_config_ok,
        joint_feasible_offsets=joint_offsets,
        channel_feasible_offsets=channel_offsets,
        placement_by_config=placement_by_config,
        merged_lo=merged_lo,
        merged_hi=merged_hi,
        fragmented=fragmented,
        union_sets=union_sets,
    )


# Backwards-friendly aliases used by the task wording ("rebuild the two panels").
rebuild = solve
reconstruct = solve


def spec_from_dict(data: Mapping[str, Any]) -> RebuildSpec:
    """Build a :class:`RebuildSpec` from a JSON-friendly plain mapping.

    Shape mirrors the ``--spec`` CLI file::

        {"seats": 3,
         "int_table": {"rows": [[0,1,10], ...], "default": 30, "input_dtype": "int32"},
         "review_table": {... "input_dtype": "float64"},
         "channels": [{"name": "ADC1", "code_low": 0, "code_high": 2,
                       "rise_max": 1, "fall_max": 1, "resets": [2]}],
         "integer_records": {"ADC1": [10, 10, 20]},
         "segments": [{"segment_id": "clock-A", "offsets": [0, 1]}],
         "review_items": [{"channel": "ADC1", "segment": "clock-A",
                           "review_seat": 0, "value": 10}]}
    """
    int_table = IntervalConversionTable(
        rows=[tuple(row) for row in data["int_table"]["rows"]],
        default=data["int_table"]["default"],
        input_dtype=data["int_table"].get("input_dtype", "int32"),
        name=data["int_table"].get("name", "int_table"),
    )
    review_table = IntervalConversionTable(
        rows=[tuple(row) for row in data["review_table"]["rows"]],
        default=data["review_table"]["default"],
        input_dtype=data["review_table"].get("input_dtype", "float64"),
        name=data["review_table"].get("name", "review_table"),
    )
    channels = [
        ChannelSpec(
            name=channel["name"],
            code_low=channel.get("code_low", INT32_MIN),
            code_high=channel.get("code_high", INT32_MAX),
            rise_max=channel.get("rise_max", 1),
            fall_max=channel.get("fall_max", 1),
            resets=channel.get("resets", ()),
            int_table=(
                IntervalConversionTable.from_cc_val(
                    channel["int_table"]["cc_val"],
                    input_dtype=channel["int_table"].get("input_dtype", "int32"),
                )
                if isinstance(channel.get("int_table"), Mapping) and "cc_val" in channel["int_table"]
                else None
            ),
            review_table=(
                IntervalConversionTable.from_cc_val(
                    channel["review_table"]["cc_val"],
                    input_dtype=channel["review_table"].get("input_dtype", "float64"),
                )
                if isinstance(channel.get("review_table"), Mapping) and "cc_val" in channel["review_table"]
                else None
            ),
        )
        for channel in data["channels"]
    ]
    segments = [
        ClockSegment(
            segment_id=segment["segment_id"],
            offsets=segment["offsets"],
            canonical_start=segment.get("canonical_start"),
            canonical_end=segment.get("canonical_end"),
        )
        for segment in data.get("segments", [])
    ]
    review_items = [
        ReviewItem(
            channel=item["channel"],
            segment=item["segment"],
            review_seat=item["review_seat"],
            value=item.get("value"),
            item_id=item.get("item_id"),
            valid=item.get("valid", True),
        )
        for item in data.get("review_items", [])
    ]
    return RebuildSpec(
        seats=data["seats"],
        channels=channels,
        int_table=int_table,
        review_table=review_table,
        integer_records=data.get("integer_records", {}),
        review_items=review_items,
        segments=segments,
        name=data.get("name", ""),
    )


def rebuild_from_dict(data: Mapping[str, Any]) -> ReconstructionResult:
    """Convenience entry: parse a plain mapping and run the full solve."""
    return solve(spec_from_dict(data))


# ---------------------------------------------------------------------------
# Witness construction with explicit impossible-combination reporting
# ---------------------------------------------------------------------------


def _coerce_forced_codes(
    channel: str | None,
    seat: int | None,
    code: int | None,
    codes: Mapping[str, Mapping[int, int]] | None,
) -> dict[str, dict[int, int]]:
    forced: dict[str, dict[int, int]] = {}
    if codes:
        for ch_name, by_seat in codes.items():
            forced.setdefault(ch_name, {})
            for seat_index, raw_code in by_seat.items():
                forced[ch_name][int(seat_index)] = int(raw_code)
    if channel is not None and seat is not None and code is not None:
        forced.setdefault(channel, {})[int(seat)] = int(code)
    return forced


def build_witness(
    spec: RebuildSpec,
    result: ReconstructionResult,
    channel: str | None = None,
    seat: int | None = None,
    code: int | None = None,
    offsets: Mapping[str, int] | None = None,
    codes: Mapping[str, Mapping[int, int]] | None = None,
) -> WitnessOutcome:
    forced = _coerce_forced_codes(channel, seat, code, codes)
    requested_offsets = {str(k): int(v) for k, v in (offsets or {}).items()}

    if not result.ok:
        return WitnessOutcome(
            ok=False,
            reason=(
                "the registered constraints have no jointly feasible offset "
                "configuration; " + "; ".join(result.diagnostics())
            ),
        )

    if forced:
        for ch_name in forced:
            if ch_name not in result.channel_names:
                return WitnessOutcome(
                    ok=False, reason=f"unknown channel {ch_name!r} in requested code"
                )
        for seg_id, offset in requested_offsets.items():
            if seg_id not in {seg.segment_id for seg in spec.segments}:
                return WitnessOutcome(
                    ok=False, reason=f"unknown clock segment {seg_id!r}"
                )
            segment = spec.segment(seg_id)
            if offset not in segment.offset_choices:
                return WitnessOutcome(
                    ok=False,
                    reason=(
                        f"offset {offset} is not a wiring candidate for segment "
                        f"{seg_id!r}; candidates={segment.offset_choices}"
                    ),
                )

    requested_q: list[int] = []
    for q in result.feasible_config_indices:
        offset_map = result.configs[q][0]
        if all(offset_map.get(seg_id) == value for seg_id, value in requested_offsets.items()):
            requested_q.append(q)

    if not requested_q:
        reasons: list[str] = []
        if requested_offsets:
            feasible_here = {
                seg_id: result.feasible_offsets.get(seg_id, [])
                for seg_id in requested_offsets
            }
            reasons.append(
                f"requested offsets {requested_offsets} are not jointly feasible; "
                f"jointly feasible offsets: {feasible_here}"
            )
        if forced:
            reasons.append(
                "requested raw codes are not on any full-path trajectory under the "
                "compatible offset configurations"
            )
        return WitnessOutcome(
            ok=False,
            reason="; ".join(reasons) or "no configuration matches the request",
            matching_configs=[dict(result.configs[q][0]) for q in result.feasible_config_indices],
        )

    last_reason = "no compatible configuration supports the requested code"
    for q in requested_q:
        offset_map = dict(result.configs[q][0])
        placements = result.placement_by_config[q]

        dps: dict[str, ChannelDP] = {}
        config_ok = True
        for channel_spec in spec.channels:
            dp = _channel_dp(channel_spec, spec, placements)
            dps[channel_spec.name] = dp
            if not dp.ok:
                config_ok = False
                break
        if not config_ok:
            last_reason = f"configuration {offset_map} became infeasible"
            continue

        supported = True
        for ch_name, by_seat in forced.items():
            dp = dps[ch_name]
            for seat_index, raw_code in by_seat.items():
                if not (0 <= seat_index < spec.seats):
                    supported = False
                    break
                if dp.kind == "interval":
                    if not (int(dp.Plo[seat_index]) <= raw_code <= int(dp.Phi[seat_index])):  # type: ignore[index]
                        supported = False
                else:
                    if not dp.Pset[seat_index].contains(raw_code):  # type: ignore[index]
                        supported = False
                if not supported:
                    break
            if not supported:
                break
        if not supported:
            last_reason = (
                f"requested code is outside the feasible projection for "
                f"offset configuration {offset_map}"
            )
            continue

        trajectories: dict[str, np.ndarray] = {}
        reconstruction_failed = False
        for channel_spec in spec.channels:
            dp = dps[channel_spec.name]
            channel_forced = forced.get(channel_spec.name, {})
            if channel_forced:
                # Honour the smallest requested seat as the reconstruction anchor.
                anchor_seat = min(channel_forced)
                anchor_code = channel_forced[anchor_seat]
                if dp.kind == "interval":
                    trajectory = _reconstruct_interval(dp, channel_spec, anchor_seat, anchor_code)
                else:
                    trajectory = _reconstruct_union(dp, channel_spec, anchor_seat, anchor_code)
            else:
                if dp.kind == "interval":
                    trajectory = _reconstruct_interval(dp, channel_spec)
                else:
                    trajectory = _reconstruct_union(dp, channel_spec)
            if trajectory is None:
                last_reason = (
                    f"could not reconstruct a trajectory for channel {channel_spec.name!r}"
                )
                reconstruction_failed = True
                break
            trajectories[channel_spec.name] = trajectory
        if reconstruction_failed:
            continue

        witness = Witness(
            codes=trajectories,
            offsets=offset_map,
            placements=list(placements),
            config_index=q,
            spec=spec,
        )
        report = verify_witness(witness, spec)
        if not report.ok:
            last_reason = "witness failed native re-pairing verification: " + "; ".join(
                c.detail for c in report.checks if not c.ok
            )
            continue
        return WitnessOutcome(
            ok=True,
            witness=witness,
            matching_configs=[dict(result.configs[q][0]) for q in requested_q],
        )

    return WitnessOutcome(
        ok=False,
        reason=last_reason,
        matching_configs=[dict(result.configs[q][0]) for q in requested_q],
    )


# ---------------------------------------------------------------------------
# Native type-6 re-pairing verification
# ---------------------------------------------------------------------------


def verify_witness(witness: Witness, spec: RebuildSpec) -> VerificationReport:
    """Re-run every delivered code through the native type-6 converters.

    Checks position/alignment of review items, exact re-pairing of both panels
    through mdfreader's own converter, per-channel code ranges, and continuity
    limits with registered reset edges honoured.  Invalid panel items are
    accounted for as occupied seats without value constraints.
    """
    report = VerificationReport(ok=True)

    # 1. Shape and per-channel code ranges / dtype representability.
    for channel in spec.channels:
        codes = witness.codes.get(channel.name)
        if codes is None or len(codes) != spec.seats:
            report.add(
                f"shape:{channel.name}",
                False,
                f"expected {spec.seats} codes, got {None if codes is None else len(codes)}",
            )
            continue
        out_of_range = [
            (seat, code)
            for seat, code in enumerate(codes)
            if not (channel.code_low <= int(code) <= channel.code_high)
        ]
        report.add(
            f"code_range:{channel.name}",
            not out_of_range,
            "all codes within handover range"
            if not out_of_range
            else f"out-of-range seats: {out_of_range[:5]}",
        )
        int_table = channel.int_table or spec.int_table
        if int_table.is_integer_input:
            info = np.iinfo(int_table.input_dtype)
            overflow = [
                (seat, code)
                for seat, code in enumerate(codes)
                if not (int(info.min) <= int(code) <= int(info.max))
            ]
            report.add(
                f"dtype_fit:{channel.name}:{int_table.input_dtype}",
                not overflow,
                "codes fit the integer input dtype"
                if not overflow
                else f"codes outside dtype: {overflow[:5]}",
            )

    # 2. Continuity limits, with reset edges exempt.
    for channel in spec.channels:
        codes = witness.codes.get(channel.name)
        if codes is None or len(codes) != spec.seats:
            continue
        violations: list[tuple[int, int, int, str]] = []
        reset_edges: list[int] = []
        for seat in range(1, spec.seats):
            if seat in channel.reset_seats:
                reset_edges.append(seat - 1)
                continue
            delta_up = int(codes[seat]) - int(codes[seat - 1])
            delta_down = int(codes[seat - 1]) - int(codes[seat])
            if delta_up > channel.rise_max:
                violations.append((seat - 1, seat, delta_up, "rise"))
            if delta_down > channel.fall_max:
                violations.append((seat - 1, seat, delta_down, "fall"))
        report.add(
            f"continuity:{channel.name}",
            not violations,
            (
                f"rise<={channel.rise_max}, fall<={channel.fall_max}; "
                f"{len(reset_edges)} reset edge(s) exempt"
                if not violations
                else f"limit violations: {violations[:5]}"
            ),
        )

    # 3. Integer panel: native integer-dtype type-6 re-pair against records.
    for channel in spec.channels:
        codes = witness.codes.get(channel.name)
        records = spec.integer_records.get(channel.name)
        if codes is None or records is None:
            continue
        int_table = channel.int_table or spec.int_table
        try:
            native_output = int_table.native_convert(codes)
            report.native_integer[channel.name] = native_output
        except Exception as exc:  # pragma: no cover - defensive
            report.add(f"native_int_convert:{channel.name}", False, repr(exc))
            continue
        mismatches: list[tuple[int, Any, Any]] = []
        invalid_seats: list[int] = []
        for seat, registered in enumerate(records):
            if is_invalid_record(registered):
                invalid_seats.append(seat)
                continue
            repaired = native_output[seat]
            if not values_equal(repaired, registered):
                mismatches.append((seat, _scalar_key(repaired), registered))
        report.add(
            f"integer_repair:{channel.name}",
            not mismatches,
            f"native type-6 ({int_table.input_dtype} input) reproduces all "
            f"{sum(not is_invalid_record(v) for v in records)} valid gear records"
            + (f"; {len(invalid_seats)} invalid seat(s) unconstrained: {invalid_seats}" if invalid_seats else "")
            if not mismatches
            else f"mismatches (seat, native, registered): {mismatches[:5]}",
        )
        report.add(
            f"invalid_occupancy:{channel.name}",
            all(0 <= seat < spec.seats for seat in invalid_seats)
            and all(seat < len(codes) for seat in invalid_seats),
            f"{len(invalid_seats)} invalid item(s) still occupy seats and carry witness codes",
        )

    # 4. Review panel: position (offset alignment) + native float type-6 repair.
    review_channels = {item.channel for item in spec.review_items if item.is_valid}
    native_review_cache: dict[str, np.ndarray] = {}
    for channel_name in review_channels:
        channel = spec.channel(channel_name)
        codes = witness.codes.get(channel_name)
        if codes is None:
            continue
        review_table = channel.review_table or spec.review_table
        try:
            native_review_cache[channel_name] = review_table.native_convert(codes)
            report.native_review[channel_name] = native_review_cache[channel_name]
        except Exception as exc:  # pragma: no cover - defensive
            report.add(f"native_review_convert:{channel_name}", False, repr(exc))

    position_errors: list[str] = []
    repair_mismatches: list[tuple[Any, Any, Any]] = []
    invalid_review: list[str] = []
    shared_offsets: dict[str, set[int]] = {}
    for item in spec.review_items:
        shared_offsets.setdefault(item.segment, set()).add(witness.offsets.get(item.segment, -1))
        if not item.is_valid:
            invalid_review.append(str(item.item_id or f"{item.channel}@{item.review_seat}"))
            continue
        expected_seat = int(item.review_seat) + int(witness.offsets[item.segment])
        matching = [
            p
            for p in witness.placements
            if p.channel == item.channel
            and p.review_seat == int(item.review_seat)
            and p.segment == item.segment
        ]
        if not matching:
            position_errors.append(
                f"item {item.item_id}: no placement for {item.channel} "
                f"review_seat={item.review_seat}"
            )
            continue
        placement = matching[0]
        if placement.canonical_seat != expected_seat or placement.canonical_seat not in range(spec.seats):
            position_errors.append(
                f"item {item.item_id}: placement {placement.canonical_seat} != "
                f"review_seat+offset={expected_seat}"
            )
        segment = spec.segment(item.segment)
        if witness.offsets[item.segment] not in segment.offset_choices:
            position_errors.append(
                f"item {item.item_id}: offset {witness.offsets[item.segment]} not a candidate"
            )
        native_output = native_review_cache.get(item.channel)
        if native_output is not None:
            repaired = native_output[placement.canonical_seat]
            if not values_equal(repaired, item.value):
                repair_mismatches.append(
                    (
                        item.item_id,
                        (_scalar_key(repaired), placement.canonical_seat),
                        item.value,
                    )
                )

    report.add(
        "review_position_alignment",
        not position_errors,
        "every valid review item maps review_seat + shared segment offset to its seat"
        if not position_errors
        else "; ".join(position_errors[:5]),
    )
    report.add(
        "review_native_repair",
        not repair_mismatches,
        "all review spot checks reproduced by native float-input type-6 at aligned seats"
        if not repair_mismatches
        else f"mismatches (item, (native, seat), registered): {repair_mismatches[:5]}",
    )
    report.add(
        "shared_segment_offsets",
        all(len(values) == 1 for values in shared_offsets.values()),
        "; ".join(
            f"segment {seg}: offset {sorted(values)} shared by all channels"
            for seg, values in shared_offsets.items()
        ),
    )
    report.add(
        "invalid_review_items",
        True,
        f"{len(invalid_review)} invalid review item(s) excluded from constraints: {invalid_review}",
    )
    return report


# ---------------------------------------------------------------------------
# Builder for the "collect records, re-align everything" workflow
# ---------------------------------------------------------------------------


class OfflineReconstruction:
    """Mutable builder: register panels/segments/opinions and re-solve fully.

    Adding a late table or additional review opinions and calling
    :meth:`solve` re-runs the complete joint alignment over every record;
    previously added constraints are never silently kept as independent
    per-item decisions.
    """

    def __init__(
        self,
        seats: int,
        int_table: IntervalConversionTable | None = None,
        review_table: IntervalConversionTable | None = None,
        name: str = "",
    ):
        self.seats = int(seats)
        self.int_table = int_table
        self.review_table = review_table
        self.name = name
        self._channels: list[ChannelSpec] = []
        self._integer_records: dict[str, list[Any]] = {}
        self._review_items: list[ReviewItem] = []
        self._segments: list[ClockSegment] = []

    def set_tables(
        self,
        int_table: IntervalConversionTable | None = None,
        review_table: IntervalConversionTable | None = None,
    ) -> "OfflineReconstruction":
        if int_table is not None:
            self.int_table = int_table
        if review_table is not None:
            self.review_table = review_table
        return self

    def add_channel(
        self,
        name: str,
        code_range: tuple[int, int] = (INT32_MIN, INT32_MAX),
        rise_max: int = 1,
        fall_max: int = 1,
        resets: Sequence[int] = (),
        int_table: IntervalConversionTable | None = None,
        review_table: IntervalConversionTable | None = None,
    ) -> ChannelSpec:
        channel = ChannelSpec(
            name=name,
            code_low=code_range[0],
            code_high=code_range[1],
            rise_max=rise_max,
            fall_max=fall_max,
            resets=resets,
            int_table=int_table,
            review_table=review_table,
        )
        self._channels.append(channel)
        self._integer_records.setdefault(name, [None] * self.seats)
        return channel

    def set_integer_panel(self, channel: str, records: Sequence[Any]) -> "OfflineReconstruction":
        if len(records) != self.seats:
            raise ValueError(
                f"panel for {channel!r} has {len(records)} entries, expected {self.seats}"
            )
        self._integer_records[channel] = list(records)
        return self

    def set_integer_value(self, channel: str, seat: int, value: Any) -> "OfflineReconstruction":
        if channel not in self._integer_records:
            self.add_channel(channel)
        self._integer_records[channel][seat] = value
        return self

    def add_segment(
        self,
        segment_id: str,
        offsets: Sequence[int] | range,
        canonical_start: int | None = None,
        canonical_end: int | None = None,
    ) -> ClockSegment:
        segment = ClockSegment(
            segment_id=segment_id,
            offsets=offsets,
            canonical_start=canonical_start,
            canonical_end=canonical_end,
        )
        self._segments.append(segment)
        return segment

    def add_review(
        self,
        channel: str,
        segment: str,
        review_seat: int,
        value: Any = None,
        item_id: str | int | None = None,
        valid: bool = True,
    ) -> "OfflineReconstruction":
        self._review_items.append(
            ReviewItem(
                channel=channel,
                segment=segment,
                review_seat=review_seat,
                value=value,
                item_id=item_id,
                valid=valid,
            )
        )
        return self

    def build_spec(self) -> RebuildSpec:
        if self.int_table is None or self.review_table is None:
            raise ValueError("both int_table and review_table must be registered")
        return RebuildSpec(
            seats=self.seats,
            channels=tuple(self._channels),
            int_table=self.int_table,
            review_table=self.review_table,
            integer_records=self._integer_records,
            review_items=tuple(self._review_items),
            segments=tuple(self._segments),
            name=self.name,
        )

    def solve(self) -> ReconstructionResult:
        return solve(self.build_spec())


# ---------------------------------------------------------------------------
# Worked examples from the task brief (shared by tests and the demo CLI)
# ---------------------------------------------------------------------------


def _example_tables() -> tuple[IntervalConversionTable, IntervalConversionTable]:
    rows = [(0, 1, 10), (1, 2, 20)]
    int_table = IntervalConversionTable(
        rows, default=30, input_dtype=np.int32, name="integer-panel CC type 6"
    )
    review_table = IntervalConversionTable(
        rows, default=30, input_dtype=np.float64, name="float-review CC type 6"
    )
    return int_table, review_table


def build_worked_example(
    with_review: bool = True,
) -> tuple[RebuildSpec, IntervalConversionTable, IntervalConversionTable]:
    """The brief's three-seat example: ``[0,1]->10, [1,2]->20, default 30``."""
    int_table, review_table = _example_tables()
    channel = ChannelSpec(
        name="ADC1", code_low=0, code_high=2, rise_max=1, fall_max=1
    )
    segment = ClockSegment("clock-A", offsets=[0, 1])
    review_items: list[ReviewItem] = []
    if with_review:
        review_items.append(
            ReviewItem(
                channel="ADC1",
                segment="clock-A",
                review_seat=0,
                value=10,
                item_id="spot-10",
            )
        )
    spec = RebuildSpec(
        seats=3,
        channels=[channel],
        int_table=int_table,
        review_table=review_table,
        integer_records={"ADC1": [10, 10, 20]},
        review_items=review_items,
        segments=[segment],
        name="brief-three-seat-example",
    )
    return spec, int_table, review_table


def two_channel_worked_example() -> RebuildSpec:
    """Two-channel redo with disjoint channel-forced offsets.

    ADC1 is the brief example (its float spot check forces offset 0).  ADC2 has
    asymmetric limits (rise 1 / fall 2) and integer gear sequence
    ``[20, 10, 10]``; its float spot check of 10 is only viable when the shared
    offset is 1 (the second fixed beat).  No single segment offset satisfies
    both channels, so the segment must report no common offset.
    """
    int_table, review_table = _example_tables()
    adc1 = ChannelSpec(
        name="ADC1", code_low=0, code_high=2, rise_max=1, fall_max=1
    )
    adc2 = ChannelSpec(
        name="ADC2", code_low=0, code_high=2, rise_max=1, fall_max=2
    )
    segment = ClockSegment("clock-A", offsets=[0, 1])
    return RebuildSpec(
        seats=3,
        channels=[adc1, adc2],
        int_table=int_table,
        review_table=review_table,
        integer_records={"ADC1": [10, 10, 20], "ADC2": [20, 10, 10]},
        review_items=[
            ReviewItem("ADC1", "clock-A", 0, 10, item_id="spot-adc1"),
            ReviewItem("ADC2", "clock-A", 0, 10, item_id="spot-adc2"),
        ],
        segments=[segment],
        name="brief-two-channel-no-common-offset",
    )


def _demo() -> int:
    print("=" * 70)
    print("GSB1109 offline reconstruction - three consecutive seats")
    print("tables (both ends): [0,1] -> 10, [1,2] -> 20, default 30")
    print("integer end dtype=int32 (closed ranges); review end dtype=float64")
    print("handover: raw codes in [0,2], |step| <= 1 on both rise and fall")
    print("integer panel records (fixed seats 0,1,2): [10, 10, 20]")
    print("review spot check: one value 10 at review seat 0; wiring offsets [0,1]")
    print("=" * 70)

    spec_before, _, _ = build_worked_example(with_review=False)
    result_before = solve(spec_before)
    print("\n[1] Before adding the review spot check:")
    for seat in range(3):
        print(f"    seat {seat} (beat {seat + 1}): feasible codes "
              f"{list(result_before.interval_at('ADC1', seat).intervals)}")
    print(f"    joint feasible: {result_before.ok}")

    spec_after, _, _ = build_worked_example(with_review=True)
    result_after = solve(spec_after)
    print("\n[2] After adding the float review item (value 10):")
    for seat in range(3):
        print(f"    seat {seat} (beat {seat + 1}): feasible codes "
              f"{list(result_after.interval_at('ADC1', seat).intervals)}")
    print(f"    feasible offsets per segment: {result_after.feasible_offsets}")

    outcome = result_after.witness(
        channel="ADC1", seat=0, code=0, offsets={"clock-A": 0}
    )
    if not outcome.ok or outcome.witness is None:
        print(f"    WITNESS IMPOSSIBLE: {outcome.reason}")
        return 1
    witness = outcome.witness
    print("\n[3] Witness supporting code 0 at seat 0 and offset clock-A=0:")
    print(f"    ADC1 trajectory: {witness.codes['ADC1'].tolist()}")
    print(f"    offsets: {witness.offsets}")
    print(f"    placements: {[(p.item_id, p.review_seat, p.offset, p.canonical_seat) for p in witness.placements]}")
    report = witness.verify(spec_after)
    print("\n[4] Native mdfreader type-6 re-pairing:")
    print(report)
    print("    native integer-dtype repair: "
          f"{report.native_integer['ADC1'].tolist()}")
    print("    native float-dtype repair   : "
          f"{report.native_review['ADC1'].tolist()}")

    print("\n[5] Two-channel redo (ADC2 forces offset 1, ADC1 forces offset 0):")
    spec_2ch = two_channel_worked_example()
    result_2ch = solve(spec_2ch)
    print(f"    joint feasible: {result_2ch.ok}")
    print(f"    joint feasible offsets: {result_2ch.feasible_offsets}")
    print(f"    per-channel feasible offsets: "
          f"{result_2ch.channel_feasible_offsets}")
    for line in result_2ch.diagnostics():
        print(f"    diagnosis: {line}")
    bad = result_2ch.witness(offsets={"clock-A": 0})
    print(f"    witness with offset 0 requested: ok={bad.ok}; reason={bad.reason}")
    bad2 = result_2ch.witness(offsets={"clock-A": 1})
    print(f"    witness with offset 1 requested: ok={bad2.ok}; reason={bad2.reason}")

    return 0 if report.ok and not result_2ch.ok else 1


def main(argv: Sequence[str] | None = None) -> int:
    import argparse
    import json
    import sys

    parser = argparse.ArgumentParser(
        description="Offline MDF4 CC type-6 panel reconstruction (GSB1109)."
    )
    parser.add_argument("--demo", action="store_true", help="run the brief's worked example")
    parser.add_argument("--spec", type=str, default=None, help="JSON spec file")
    parser.add_argument("--out", type=str, default=None, help="write JSON report here")
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])

    if args.demo or (args.spec is None):
        return _demo()

    with open(args.spec, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    spec = spec_from_dict(data)
    result = solve(spec)
    payload = result.to_dict()
    if args.out:
        with open(args.out, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, default=str)
    else:
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=2, default=str)
        sys.stdout.write("\n")
    return 0 if result.ok else 2


if __name__ == "__main__":
    raise SystemExit(main())
