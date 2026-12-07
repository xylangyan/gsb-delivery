"""Deterministic replay of a recorded calibration stream.

Unlike :func:`aiostream.stream.cycle`, replay opens the source only once.  The
recorded events are buffered after the source is fully drained, and later
queries are answered from that local snapshot by arithmetic rather than by
walking the stream round after round.  This matters for real acquisition
interfaces which can only be consumed once, and for round numbers or windows
that may reach a billion.

The public value types use the following vocabulary:

``second``
    The time at which an event originally occurred.  For a
    :class:`ReplayRow`, ``second`` is the *actual* replay time.

``occurrence``
    The original sequence number of the sample.  It is the identity of the
    original sample: two samples with equal values are still distinct when
    their occurrence numbers differ.

``round``
    The zero-based repetition number.  Without a correction or a scheduling
    shift, an event occurs at ``second + round * period``.

Corrections replace a sample's relative second for an inclusive range of
rounds.  They are appended in ledger order; for a given sample and round the
last correction covering that round wins.  Receipts can be evaluated against
an earlier correction prefix, so a newer correction never changes what a
historical receipt saw.

Scheduling shifts add a constant offset from a cutover round onward.  One
cutover applies to every original sample in a replay batch.

The normal ``cycle`` operator is intentionally left unchanged.  Use
:func:`replay` or :class:`Replay` when the source must be consumed exactly
once; use ``stream.cycle`` only for re-iterable sources.
"""

from __future__ import annotations

import asyncio
import heapq
import inspect
import math
from dataclasses import dataclass
from typing import (
    Any,
    Callable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
    Tuple,
    Union,
)

__all__ = [
    "ReplaySample",
    "ReplayRow",
    "ReplayCorrection",
    "ReplayShift",
    "ReplaySchedule",
    "ReplayReceipt",
    "ReplayPage",
    "ReplayChange",
    "ReplayChanges",
    "ReceiptCheck",
    "PeriodResolution",
    "ScheduleResolution",
    "ReplayTimeline",
    "Replay",
    "ReplaySourceError",
    "CorruptSourceError",
    "ReplayConflict",
    "Window",
    "window",
    "replay",
    "build_timeline",
    "resolve_periods",
    "resolve_cutovers",
    "feasible_periods",
    "compare_versions",
]


Number = Union[int, float]


# Errors


class ReplayError(Exception):
    """Base class for replay errors."""


class ReplaySourceError(ReplayError):
    """Raised when the recorded volume is malformed."""


class CorruptSourceError(ReplaySourceError):
    """Explicit alias for a rejected, malformed recorded volume."""


class ReplayConflict(ReplayError):
    """Raised when no period or cutover can explain the receipts."""


# Small value helpers


@dataclass(frozen=True, order=True)
class Window:
    """An inclusive ``[start, end]`` window of actual seconds."""

    start: Number
    end: Number

    def __post_init__(self) -> None:
        if self.end < self.start:
            raise ValueError("window end must not precede window start")

    def __contains__(self, second: Number) -> bool:
        return self.start <= second <= self.end

    def __iter__(self) -> Iterator[Number]:
        yield self.start
        yield self.end

    @property
    def closed(self) -> Tuple[Number, Number]:
        return self.start, self.end


def window(start: Number, end: Number | None = None) -> Window:
    """Build an inclusive replay window.

    ``window(4, 10)`` and ``window((4, 10))`` are equivalent.
    """

    if end is None and isinstance(start, (tuple, list)):
        start, end = start
    if end is None:
        end = start
    return Window(start, end)


def _as_window(value: Window | Sequence[Number] | None) -> Window:
    if value is None:
        raise TypeError("a replay window is required")
    if isinstance(value, Window):
        return value
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return Window(value[0], value[1])
    if hasattr(value, "start") and hasattr(value, "end"):
        return Window(value.start, value.end)
    if isinstance(value, Number):
        return Window(value, value)
    raise TypeError(f"invalid replay window: {value!r}")


@dataclass(frozen=True)
class ReplaySample:
    """One event from the original recorded stream.

    ``second`` is the original second, ``occurrence`` is the original
    occurrence number, and ``value`` is the payload associated with the
    event.  Occurrence numbers are unique within a replay batch.
    """

    second: Number
    occurrence: int
    value: Any = None

    def __post_init__(self) -> None:
        if self.occurrence < 0:
            raise ValueError("occurrence must be non-negative")

    @property
    def original_second(self) -> Number:
        return self.second

    @property
    def original_occurrence(self) -> int:
        return self.occurrence

    @property
    def order(self) -> int:
        return self.occurrence


@dataclass(frozen=True)
class ReplayRow:
    """A concrete replay occurrence.

    The sorting key used by every query is ``(second, round, occurrence)``.
    """

    second: Number
    round: int
    occurrence: int
    value: Any = None
    original_second: Number | None = None

    @property
    def actual_second(self) -> Number:
        return self.second

    @property
    def round_number(self) -> int:
        return self.round

    @property
    def original_occurrence(self) -> int:
        return self.occurrence

    @property
    def order(self) -> int:
        return self.occurrence

    @property
    def key(self) -> Tuple[Number, int, int]:
        return self.second, self.round, self.occurrence

    def __iter__(self) -> Iterator[Any]:
        yield self.second
        yield self.round
        yield self.occurrence

    def __getitem__(self, index: int) -> Any:
        return (self.second, self.round, self.occurrence, self.value)[index]

    def __len__(self) -> int:
        return 3

    def __lt__(self, other: Any) -> bool:
        if isinstance(other, ReplayRow):
            return self.key < other.key
        if isinstance(other, (tuple, list)):
            return self.key < tuple(other)[:3]
        return NotImplemented

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, ReplayRow):
            return (
                self.second,
                self.round,
                self.occurrence,
                self.value,
                self.original_second,
            ) == (
                other.second,
                other.round,
                other.occurrence,
                other.value,
                other.original_second,
            )
        if isinstance(other, (tuple, list)):
            values = tuple(other)
            if len(values) == 3:
                return self.key == values
            if len(values) == 4:
                return (self.second, self.round, self.occurrence, self.value) == values
            return False
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self.key)

    def as_tuple(self) -> Tuple[Number, int, int, Any]:
        return self.second, self.round, self.occurrence, self.value

    def identity(self) -> Tuple[int, int]:
        return self.round, self.occurrence


@dataclass(frozen=True)
class ReplayCorrection:
    """Move one original sample to another relative second.

    ``start_round`` and ``end_round`` are inclusive.  ``end_round=None`` means
    the correction is unbounded.  Corrections never add or remove an
    occurrence; they only change its relative second for the selected rounds.
    """

    occurrence: int
    start_round: int
    end_round: int | None
    relative_second: Number

    def __post_init__(self) -> None:
        if self.occurrence < 0:
            raise ValueError("occurrence must be non-negative")
        if self.start_round < 0:
            raise ValueError("start_round must be non-negative")
        if self.end_round is not None and self.end_round < self.start_round:
            raise ValueError("end_round must not precede start_round")

    @property
    def source(self) -> int:
        return self.occurrence

    @property
    def from_round(self) -> int:
        return self.start_round

    @property
    def to_round(self) -> int | None:
        return self.end_round

    @property
    def second(self) -> Number:
        return self.relative_second


@dataclass(frozen=True)
class ReplayShift:
    """Offset every actual time from ``start_round`` onward.

    A shift is applied after the sample's relative second (including any
    correction) has been combined with the round number.
    """

    start_round: int
    offset: Number

    def __post_init__(self) -> None:
        if self.start_round < 0:
            raise ValueError("start_round must be non-negative")

    @property
    def cutover(self) -> int:
        return self.start_round

    @property
    def cutover_round(self) -> int:
        return self.start_round

    def applies(self, round: int) -> bool:
        return round >= self.start_round


# Timeline internals


@dataclass(frozen=True)
class _Segment:
    """A contiguous round range with one constant relative second."""

    start: int
    end: int | None
    relative: Number

    def contains(self, round: int) -> bool:
        return round >= self.start and (self.end is None or round <= self.end)


class _OccurrenceView:
    __slots__ = ("sample", "segments")

    def __init__(self, sample: ReplaySample, segments: Sequence[_Segment]) -> None:
        self.sample = sample
        self.segments = tuple(segments)


def _floor_div(value: Number, divisor: Number) -> int:
    if isinstance(value, int) and isinstance(divisor, int):
        return value // divisor
    return math.floor(value / divisor)


def _ceil_div(value: Number, divisor: Number) -> int:
    if isinstance(value, int) and isinstance(divisor, int):
        return -((-value) // divisor)
    return math.ceil(value / divisor)


def _is_integral(value: Number) -> bool:
    if isinstance(value, int):
        return True
    return isinstance(value, float) and value.is_integer()


def _normalise_sample(item: Any) -> ReplaySample:
    if isinstance(item, ReplaySample):
        return item
    if isinstance(item, Mapping):
        second_key = next(
            (
                name
                for name in (
                    "second",
                    "original_second",
                    "time",
                    "at",
                    "original_time",
                    "second_original",
                    "original_at",
                )
                if name in item
            ),
            None,
        )
        if second_key is None:
            raise ReplaySourceError("sample mapping has no original second")
        occurrence_key = next(
            (
                name
                for name in (
                    "occurrence",
                    "original_occurrence",
                    "order",
                    "seq",
                    "occurrence_no",
                    "index",
                    "original_order",
                    "orig_seq",
                )
                if name in item
            ),
            None,
        )
        if occurrence_key is None:
            raise ReplaySourceError("sample mapping has no original occurrence")
        value = item.get(
            "value", item.get("data", item.get("payload", item.get("sample")))
        )
        return ReplaySample(item[second_key], int(item[occurrence_key]), value)
    if isinstance(item, (tuple, list)):
        if len(item) < 2:
            raise ReplaySourceError("sample tuple needs a second and an occurrence")
        if len(item) == 2:
            return ReplaySample(item[0], int(item[1]))
        return ReplaySample(item[0], int(item[1]), item[2])
    if all(hasattr(item, name) for name in ("second", "occurrence")):
        return ReplaySample(
            getattr(item, "second"),
            int(getattr(item, "occurrence")),
            getattr(item, "value", None),
        )
    raise ReplaySourceError(f"cannot read sample from {item!r}")


def _normalise_correction(value: Any) -> ReplayCorrection:
    if isinstance(value, ReplayCorrection):
        return value
    if isinstance(value, Mapping):
        occurrence = value.get("occurrence", value.get("source", value.get("order")))
        start = value.get(
            "start_round",
            value.get("from_round", value.get("start", value.get("round"))),
        )
        end = value.get("end_round", value.get("to_round", value.get("end")))
        relative = value.get(
            "relative_second",
            value.get("second", value.get("relative", value.get("value"))),
        )
        if None in (occurrence, start, relative):
            raise ValueError(f"invalid correction: {value!r}")
        if end is None:
            end = start
        return ReplayCorrection(
            int(occurrence),
            int(start),
            int(end),
            relative,
        )
    if isinstance(value, (tuple, list)):
        if len(value) == 3:
            occurrence, start, relative = value
            return ReplayCorrection(int(occurrence), int(start), int(start), relative)
        if len(value) == 4:
            occurrence, start, end, relative = value
            return ReplayCorrection(
                int(occurrence), int(start), None if end is None else int(end), relative
            )
    raise ValueError(f"cannot read correction from {value!r}")


def _normalise_shift(value: Any) -> ReplayShift:
    if isinstance(value, ReplayShift):
        return value
    if isinstance(value, Mapping):
        start = value.get(
            "start_round", value.get("cutover", value.get("cutover_round", value.get("start")))
        )
        offset = value.get("offset", value.get("seconds", value.get("add")))
        if start is None or offset is None:
            raise ValueError(f"invalid shift: {value!r}")
        return ReplayShift(int(start), offset)
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return ReplayShift(int(value[0]), value[1])
    raise ValueError(f"cannot read shift from {value!r}")


def _overlay(
    segments: Sequence[_Segment],
    correction: ReplayCorrection,
) -> list[_Segment]:
    """Overlay a correction on existing segments; later entries win."""

    result: list[_Segment] = []
    start = correction.start_round
    end = correction.end_round
    relative = correction.relative_second

    for segment in segments:
        segment_end = math.inf if segment.end is None else segment.end
        overlap_start = max(segment.start, start)
        overlap_end = min(segment_end, math.inf if end is None else end)

        if overlap_start > overlap_end:
            result.append(segment)
            continue

        if segment.start < overlap_start:
            result.append(_Segment(segment.start, overlap_start - 1, segment.relative))
        result.append(_Segment(overlap_start, None if end is None else overlap_end, relative))
        if overlap_end < segment_end:
            right_end = None if segment.end is None else overlap_end + 1
            result.append(_Segment(overlap_end + 1, right_end, segment.relative))

    # Coalesce adjacent segments that kept the same relative second.
    merged: list[_Segment] = []
    for segment in result:
        if (
            merged
            and merged[-1].relative == segment.relative
            and (
                (merged[-1].end is None and segment.start >= merged[-1].start)
                or (
                    merged[-1].end is not None
                    and merged[-1].end + 1 == segment.start
                )
            )
        ):
            previous = merged[-1]
            merged[-1] = _Segment(
                previous.start,
                segment.end if previous.end is None else segment.end,
                previous.relative,
            )
        else:
            merged.append(segment)
    return merged


# Timeline


class ReplayTimeline:
    """A finite recorded stream plus its replay calendar.

    The timeline can be queried without opening the original source again.
    Corrections and shifts are append-only.  Historical receipts can request
    a correction prefix with ``version=``; version ``0`` means the stream
    before any correction.
    """

    def __init__(
        self,
        samples: Iterable[Any],
        period: Number,
        *,
        corrections: Iterable[Any] = (),
        shifts: Iterable[Any] = (),
        shift: Any | None = None,
    ) -> None:
        if period <= 0:
            raise ValueError("period must be greater than zero")
        incoming = [_normalise_sample(item) for item in samples]
        previous_second: Number | None = None
        for sample in incoming:
            if previous_second is not None and sample.second < previous_second:
                raise ReplaySourceError("original stream is not ordered by second")
            previous_second = sample.second
        normalised = sorted(
            incoming,
            key=lambda sample: (sample.second, sample.occurrence),
        )
        seen: set[int] = set()
        for sample in normalised:
            if sample.occurrence in seen:
                raise ReplaySourceError(
                    f"duplicate original occurrence: {sample.occurrence}"
                )
            seen.add(sample.occurrence)

        self._samples = tuple(normalised)
        self._period = period
        self._corrections: list[ReplayCorrection] = []
        for value in corrections:
            self._corrections.append(_normalise_correction(value))
        self._shifts: list[ReplayShift] = []
        for value in shifts:
            self._shifts.append(_normalise_shift(value))
        if shift is not None:
            self._shifts.append(_normalise_shift(shift))
        self._cache: dict[int, tuple[_OccurrenceView, ...]] = {}
        self._validate_corrections()

    # Construction / copies

    @classmethod
    def from_samples(
        cls,
        samples: Iterable[Any],
        period: Number,
        **kwargs: Any,
    ) -> ReplayTimeline:
        return cls(samples, period, **kwargs)

    def with_period(self, period: Number) -> ReplayTimeline:
        return ReplayTimeline(
            self._samples,
            period,
            corrections=self._corrections,
            shifts=self._shifts,
        )

    def with_corrections(self, corrections: Iterable[Any]) -> ReplayTimeline:
        return ReplayTimeline(
            self._samples,
            self._period,
            corrections=corrections,
            shifts=self._shifts,
        )

    def with_shift(self, shift: Any | None) -> ReplayTimeline:
        return ReplayTimeline(
            self._samples,
            self._period,
            corrections=self._corrections,
            shifts=(shift,) if shift is not None else (),
        )

    def with_shifts(self, shifts: Iterable[Any]) -> ReplayTimeline:
        return ReplayTimeline(
            self._samples,
            self._period,
            corrections=self._corrections,
            shifts=shifts,
        )

    def without_shifts(self) -> ReplayTimeline:
        return ReplayTimeline(self._samples, self._period, corrections=self._corrections)

    def snapshot(self, version: int | None = None) -> ReplayTimeline:
        corrections = self._corrections if version is None else self._corrections[:version]
        return ReplayTimeline(
            self._samples,
            self._period,
            corrections=corrections,
            shifts=self._shifts,
        )

    # Basic properties

    @property
    def samples(self) -> tuple[ReplaySample, ...]:
        return self._samples

    @property
    def period(self) -> Number:
        return self._period

    @property
    def corrections(self) -> tuple[ReplayCorrection, ...]:
        return tuple(self._corrections)

    @property
    def shifts(self) -> tuple[ReplayShift, ...]:
        return tuple(self._shifts)

    @property
    def shift(self) -> ReplayShift | None:
        return self._shifts[0] if self._shifts else None

    @property
    def version(self) -> int:
        return len(self._corrections)

    @property
    def occurrences(self) -> tuple[int, ...]:
        return tuple(sample.occurrence for sample in self._samples)

    def occurence_index(self) -> dict[int, ReplaySample]:
        # Common misspelling kept as a small convenience.
        return {sample.occurrence: sample for sample in self._samples}

    def occurrence_index(self) -> dict[int, ReplaySample]:
        return {sample.occurrence: sample for sample in self._samples}

    # Mutating ledger operations

    def add_correction(
        self,
        correction: Any,
        *,
        occurrence: int | None = None,
        start_round: int | None = None,
        end_round: int | None = None,
        relative_second: Number | None = None,
    ) -> ReplayCorrection:
        """Append a correction in signed ledger order."""

        if not isinstance(correction, ReplayCorrection):
            if occurrence is not None:
                if start_round is None or relative_second is None:
                    raise TypeError("start_round and relative_second are required")
                correction = ReplayCorrection(
                    occurrence,
                    start_round,
                    start_round if end_round is None else end_round,
                    relative_second,
                )
            else:
                correction = _normalise_correction(correction)
        self._validate_one_correction(correction)
        self._corrections.append(correction)
        self._cache.clear()
        return correction

    def correct(
        self,
        occurrence: int,
        start_round: int,
        end_round: int | None = None,
        relative_second: Number | None = None,
        *,
        round: int | None = None,
        second: Number | None = None,
    ) -> ReplayCorrection:
        """Append a correction for one occurrence and an inclusive round range."""

        if round is not None:
            if start_round != round:
                raise TypeError("round and start_round disagree")
            end_round = round
        if second is not None:
            relative_second = second
        if relative_second is None:
            raise TypeError("relative_second is required")
        if end_round is None:
            end_round = start_round
        return self.add_correction(
            ReplayCorrection(occurrence, start_round, end_round, relative_second)
        )

    def add_shift(self, shift: Any) -> ReplayShift:
        normalised = _normalise_shift(shift)
        self._shifts.append(normalised)
        return normalised

    def set_shift(self, shift: Any | None) -> None:
        self._shifts.clear()
        if shift is not None:
            self._shifts.append(_normalise_shift(shift))

    def clear_shifts(self) -> None:
        self._shifts.clear()

    def clear_corrections(self) -> None:
        self._corrections.clear()
        self._cache.clear()

    # Internal calendar construction

    def _validate_one_correction(self, correction: ReplayCorrection) -> None:
        if correction.occurrence not in self.occurrence_index():
            raise ValueError(
                f"correction refers to unknown occurrence {correction.occurrence}"
            )

    def _validate_corrections(self) -> None:
        for correction in self._corrections:
            self._validate_one_correction(correction)

    def _views(self, version: int | None = None) -> tuple[_OccurrenceView, ...]:
        limit = len(self._corrections) if version is None else version
        if limit < 0 or limit > len(self._corrections):
            raise ValueError("correction version is out of range")
        if limit in self._cache:
            return self._cache[limit]

        by_occurrence: dict[int, list[_Segment]] = {
            sample.occurrence: [_Segment(0, None, sample.second)]
            for sample in self._samples
        }
        for correction in self._corrections[:limit]:
            by_occurrence[correction.occurrence] = _overlay(
                by_occurrence[correction.occurrence], correction
            )

        views = tuple(
            _OccurrenceView(sample, by_occurrence[sample.occurrence])
            for sample in self._samples
        )
        self._cache[limit] = views
        return views

    def _shift_for(self, shift: Any | None = None) -> ReplayShift | None:
        if shift is None:
            return self._shifts[0] if self._shifts else None
        return _normalise_shift(shift)

    def _actual(
        self,
        relative: Number,
        round: int,
        shift: ReplayShift | None,
    ) -> Number:
        actual = relative + round * self._period
        if shift is not None and shift.applies(round):
            actual = actual + shift.offset
        return actual

    def _make_row(
        self,
        sample: ReplaySample,
        round: int,
        relative: Number,
        shift: ReplayShift | None,
    ) -> ReplayRow:
        return ReplayRow(
            self._actual(relative, round, shift),
            round,
            sample.occurrence,
            sample.value,
            sample.second,
        )

    # Counting

    def _segment_ranges(
        self,
        segment: _Segment,
        window: Window,
        shift: ReplayShift | None,
    ) -> list[tuple[int, int]]:
        """Return the inclusive round ranges of a segment inside a window.

        A shift changes the actual time only from its cutover onward, so a
        segment that straddles the cutover contributes up to two disjoint
        round ranges.
        """

        relative = segment.relative
        segment_end = math.inf if segment.end is None else segment.end

        if shift is None:
            bounds = self._range_without_shift(
                segment.start, segment.end, relative, window
            )
            return [] if bounds is None else [bounds]

        ranges: list[tuple[int, int]] = []
        if segment.start < shift.start_round:
            pre_end = min(segment_end, shift.start_round - 1)
            pre = self._range_without_shift(
                segment.start,
                None if pre_end is math.inf else int(pre_end),
                relative,
                window,
            )
            if pre is not None:
                ranges.append(pre)
        post_start = max(segment.start, shift.start_round)
        post = self._range_with_shift(
            post_start, segment.end, relative, window, shift.offset
        )
        if post is not None:
            ranges.append(post)
        return ranges

    def _range_without_shift(
        self,
        start: int,
        end: int | None,
        relative: Number,
        window: Window,
    ) -> tuple[int, int] | None:
        if end is not None and end < start:
            return None
        lower = max(start, 0, _ceil_div(window.start - relative, self._period))
        upper = min(
            math.inf if end is None else end,
            _floor_div(window.end - relative, self._period),
        )
        if upper < lower:
            return None
        return int(lower), int(upper)

    def _range_with_shift(
        self,
        start: int,
        end: int | None,
        relative: Number,
        window: Window,
        offset: Number,
    ) -> tuple[int, int] | None:
        if end is not None and end < start:
            return None
        lower = max(start, 0, _ceil_div(window.start - relative - offset, self._period))
        upper = min(
            math.inf if end is None else end,
            _floor_div(window.end - relative - offset, self._period),
        )
        if upper < lower:
            return None
        return int(lower), int(upper)

    def count(
        self,
        window: Window | Sequence[Number],
        *,
        version: int | None = None,
        shift: Any | None = None,
    ) -> int:
        """Count concrete replay rows in an inclusive window."""

        target = _as_window(window)
        the_shift = self._shift_for(shift) if shift is not None or self._shifts else None
        total = 0
        for view in self._views(version):
            for segment in view.segments:
                total += sum(
                    last - first + 1
                    for first, last in self._segment_ranges(
                        segment, target, the_shift
                    )
                )
        return total

    # Row selection

    def _iter_all(
        self,
        window: Window | Sequence[Number],
        *,
        version: int | None = None,
        shift: Any | None = None,
    ) -> Iterator[ReplayRow]:
        target = _as_window(window)
        the_shift = self._shift_for(shift) if shift is not None or self._shifts else None
        heap: list[tuple[Number, int, int, Any]] = []
        for view in self._views(version):
            for segment in view.segments:
                for first_round, last_round in self._segment_ranges(
                    segment, target, the_shift
                ):
                    heapq.heappush(
                        heap,
                        (
                            self._actual(segment.relative, first_round, the_shift),
                            first_round,
                            view.sample.occurrence,
                            (view, segment, last_round, first_round),
                        ),
                    )
        while heap:
            _, round, _, payload = heapq.heappop(heap)
            view, segment, last_round, current = payload
            yield self._make_row(view.sample, round, segment.relative, the_shift)
            if current < last_round:
                next_round = current + 1
                heapq.heappush(
                    heap,
                    (
                        self._actual(segment.relative, next_round, the_shift),
                        next_round,
                        view.sample.occurrence,
                        (view, segment, last_round, next_round),
                    ),
                )

    def _integral_times(self, version: int | None, the_shift: ReplayShift | None) -> bool:
        if not _is_integral(self._period):
            return False
        if the_shift is not None and not _is_integral(the_shift.offset):
            return False
        for view in self._views(version):
            for segment in view.segments:
                if not _is_integral(segment.relative):
                    return False
        return True

    def rows(
        self,
        window: Window | Sequence[Number],
        *,
        offset: int = 0,
        limit: int | None = None,
        version: int | None = None,
        shift: Any | None = None,
    ) -> list[ReplayRow]:
        """Read a small ordered slice of concrete replay rows.

        Rows are ordered by ``(actual second, round, original occurrence)``.
        ``offset`` is zero-based; ``limit=None`` means all rows in the window.
        """

        if offset < 0:
            raise ValueError("offset must be non-negative")
        if limit is not None and limit < 0:
            raise ValueError("limit must be non-negative")
        target = _as_window(window)
        the_shift = self._shift_for(shift) if shift is not None or self._shifts else None
        total = self.count(target, version=version, shift=shift)

        if offset >= total:
            return []
        stop = total if limit is None else min(total, offset + limit)
        if limit == 0:
            return []

        if self._integral_times(version, the_shift) and offset + 64 < total:
            selected = self._rows_by_binary_seek(
                target, offset, stop, version, the_shift
            )
            if selected is not None:
                return selected

        result: list[ReplayRow] = []
        for index, row in enumerate(
            self._iter_all(target, version=version, shift=shift)
        ):
            if index < offset:
                continue
            if index >= stop:
                break
            result.append(row)
        return result

    def _rows_by_binary_seek(
        self,
        window: Window,
        offset: int,
        stop: int,
        version: int | None,
        shift: ReplayShift | None,
    ) -> list[ReplayRow] | None:
        """Select a slice by binary-searching actual seconds.

        This avoids walking up to the offset one event at a time.  It is used
        only when all generated times are integral; the heap fallback remains
        exact for arbitrary numeric seconds.
        """

        low = math.floor(window.start)
        high = math.floor(window.end)

        def count_le(second: int) -> int:
            return self.count((window.start, second), version=version, shift=shift)

        while low < high:
            middle = (low + high) // 2
            if count_le(middle) > offset:
                high = middle
            else:
                low = middle + 1

        at_second = low
        if at_second <= window.start:
            before = 0
        else:
            before = self.count(
                (window.start, at_second - 1), version=version, shift=shift
            )
        want = offset - before
        if want < 0:
            return None

        result: list[ReplayRow] = []
        for row in self._iter_all(
            (at_second, window.end), version=version, shift=shift
        ):
            if want > 0:
                want -= 1
                continue
            result.append(row)
            if len(result) >= stop - offset:
                break
        if len(result) == stop - offset:
            return result
        return None

    def page(
        self,
        window: Window | Sequence[Number],
        *,
        page: int = 0,
        page_size: int = 10,
        offset: int | None = None,
        version: int | None = None,
        shift: Any | None = None,
    ) -> ReplayPage:
        if page < 0:
            raise ValueError("page must be non-negative")
        if page_size <= 0:
            raise ValueError("page_size must be greater than zero")
        target = _as_window(window)
        total = self.count(target, version=version, shift=shift)
        start = page * page_size if offset is None else offset
        rows = self.rows(
            target,
            offset=start,
            limit=page_size,
            version=version,
            shift=shift,
        )
        return ReplayPage(
            window=target,
            page=page,
            page_size=page_size,
            offset=start,
            total=total,
            rows=tuple(rows),
        )

    # Identity queries

    def lookup(
        self,
        round: int,
        occurrence: int,
        *,
        version: int | None = None,
        shift: Any | None = None,
    ) -> ReplayRow | None:
        """Return the replay instance identified by ``(round, occurrence)``."""

        if round < 0:
            return None
        the_shift = self._shift_for(shift) if shift is not None or self._shifts else None
        sample = self.occurrence_index().get(occurrence)
        if sample is None:
            return None
        for view in self._views(version):
            if view.sample.occurrence != occurrence:
                continue
            for segment in view.segments:
                if segment.contains(round):
                    return self._make_row(sample, round, segment.relative, the_shift)
        return None

    def at(
        self,
        second: Number,
        *,
        version: int | None = None,
        shift: Any | None = None,
    ) -> list[ReplayRow]:
        """Return every replay row whose actual second equals ``second``."""

        return self.rows(
            (second, second), version=version, shift=shift
        )

    # Receipts and ambiguity resolution

    def check_receipt(
        self,
        receipt: Any,
        *,
        period: Number | None = None,
        shift: Any | None = None,
        version: int | None = None,
    ) -> ReceiptCheck:
        timeline = self if period is None else self.with_period(period)
        return _check_receipt(timeline, receipt, shift=shift, version=version)

    def resolve_periods(
        self,
        receipts: Iterable[Any],
        periods: Iterable[Number],
    ) -> PeriodResolution:
        """Find periods that explain every receipt at that receipt's version."""

        return resolve_periods(self, periods, receipts)


ReplayTimeline = ReplayTimeline


@dataclass(frozen=True)
class ReplayChange:
    """One row that differs between two correction versions."""

    second: Number
    round: int
    occurrence: int
    before: Any
    after: Any
    kind: str

    @property
    def original_occurrence(self) -> int:
        return self.occurrence


@dataclass(frozen=True)
class ReplayChanges:
    """The real differences between two versions for the same page."""

    window: Window
    version: int
    other_version: int
    removed: tuple[ReplayRow, ...]
    added: tuple[ReplayRow, ...]

    @property
    def changes(self) -> tuple[ReplayChange, ...]:
        values: list[ReplayChange] = []
        for row in self.removed:
            values.append(
                ReplayChange(row.second, row.round, row.occurrence, row, None, "removed")
            )
        for row in self.added:
            values.append(
                ReplayChange(row.second, row.round, row.occurrence, None, row, "added")
            )
        return tuple(
            sorted(
                values,
                key=lambda change: (
                    change.second,
                    change.round,
                    change.occurrence,
                ),
            )
        )

    def __bool__(self) -> bool:
        return bool(self.removed or self.added)

    @property
    def changed(self) -> bool:
        return bool(self.removed or self.added)


def compare_versions(
    timeline: ReplayTimeline,
    version: int,
    other_version: int,
    page: Window | Sequence[Number],
    *,
    offset: int = 0,
    limit: int | None = None,
    shift: Any | None = None,
) -> ReplayChanges:
    """Compare the same page position across two correction versions.

    Rows are matched by ``(second, round, occurrence)``.  Two occurrences with
    equal values are never merged, so this reports real removals and additions
    rather than a value-only diff.
    """

    target = _as_window(page)
    before = timeline.rows(
        target, offset=offset, limit=limit, version=version, shift=shift
    )
    after = timeline.rows(
        target, offset=offset, limit=limit, version=other_version, shift=shift
    )
    before_rows = {row.key: row for row in before}
    after_rows = {row.key: row for row in after}
    return ReplayChanges(
        window=target,
        version=version,
        other_version=other_version,
        removed=tuple(
            sorted(
                (row for key, row in before_rows.items() if key not in after_rows),
                key=lambda row: row.key,
            )
        ),
        added=tuple(
            sorted(
                (row for key, row in after_rows.items() if key not in before_rows),
                key=lambda row: row.key,
            )
        ),
    )


ReplayTimeline.diff = compare_versions


@dataclass(frozen=True)
class ReplayPage:
    """One page of replay rows plus its position and total."""

    window: Window
    page: int
    page_size: int
    offset: int
    total: int
    rows: tuple[ReplayRow, ...]

    def __iter__(self) -> Iterator[ReplayRow]:
        return iter(self.rows)

    def __len__(self) -> int:
        return len(self.rows)

    @property
    def count(self) -> int:
        return self.total

    @property
    def items(self) -> tuple[ReplayRow, ...]:
        return self.rows

    @property
    def has_more(self) -> bool:
        return self.offset + len(self.rows) < self.total

    @property
    def next_page(self) -> int | None:
        return self.page + 1 if self.has_more else None


# Receipts


@dataclass(frozen=True)
class ReplayReceipt:
    """A historical count or row receipt for one actual window.

    ``version`` is the number of corrections that had been signed when the
    receipt was taken.  ``rows`` optionally records the concrete identities
    that were observed; preserving those identities makes a receipt
    distinguish equally-sized pages when counts alone are ambiguous.
    """

    window: Window | Sequence[Number]
    count: int | None = None
    version: int | None = 0
    rows: tuple[Any, ...] | None = None
    id: Any = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "window", _as_window(self.window))
        if self.count is None and self.rows is not None:
            object.__setattr__(self, "count", len(self.rows))
        if self.rows is not None:
            object.__setattr__(self, "rows", tuple(self.rows))

    @property
    def start(self) -> Number:
        return self.window.start

    @property
    def end(self) -> Number:
        return self.window.end

    @property
    def expected_count(self) -> int | None:
        return self.count


@dataclass(frozen=True)
class ReceiptCheck:
    receipt: ReplayReceipt
    period: Number
    actual_count: int
    actual_rows: tuple[ReplayRow, ...]
    count_matches: bool
    identities_match: bool | None
    identities_confirmed: bool

    @property
    def matches(self) -> bool:
        if not self.count_matches:
            return False
        return self.identities_match is not False

    @property
    def confirmed(self) -> bool:
        return self.matches


def _expected_identity(value: Any) -> tuple[Any, ...]:
    if isinstance(value, ReplayRow):
        return (value.round, value.occurrence)
    if isinstance(value, Mapping):
        round = value.get("round", value.get("round_number"))
        occurrence = value.get("occurrence", value.get("original_occurrence"))
        if round is not None and occurrence is not None:
            return (int(round), int(occurrence))
        second = value.get("second", value.get("actual_second"))
        return (second,)
    if isinstance(value, (tuple, list)):
        if len(value) >= 3 and isinstance(value[0], (int, float)):
            # (actual second, round, occurrence) or (round, occurrence, ...)
            if isinstance(value[1], int):
                return (int(value[1]), int(value[2]))
        if len(value) == 2:
            return (int(value[0]), int(value[1]))
    if hasattr(value, "round") and hasattr(value, "occurrence"):
        return (int(value.round), int(value.occurrence))
    return (value,)


def _check_receipt(
    timeline: ReplayTimeline,
    receipt: ReplayReceipt,
    *,
    shift: Any | None = None,
    version: int | None = None,
) -> ReceiptCheck:
    receipt = (
        receipt
        if isinstance(receipt, ReplayReceipt)
        else ReplayReceipt(**_receipt_kwargs(receipt))
    )
    target_version = receipt.version if version is None else version
    actual_count = timeline.count(
        receipt.window, version=target_version, shift=shift
    )
    count_matches = receipt.count is None or actual_count == receipt.count

    identities_match: bool | None = None
    actual_rows: tuple[ReplayRow, ...] = ()
    if receipt.rows is not None:
        actual_rows = tuple(
            timeline.rows(
                receipt.window,
                version=target_version,
                shift=shift,
            )
        )
        expected = tuple(_expected_identity(row) for row in receipt.rows)
        observed = tuple(_expected_identity(row) for row in actual_rows)
        identities_match = expected == observed
    elif count_matches:
        # A count-only receipt cannot by itself prove which original
        # occurrences were on the page; keep that distinction explicit.
        actual_rows = tuple(
            timeline.rows(
                receipt.window,
                version=target_version,
                shift=shift,
            )
        )

    identities_confirmed = bool(
        receipt.rows is not None and identities_match
    )
    return ReceiptCheck(
        receipt=receipt,
        period=timeline.period,
        actual_count=actual_count,
        actual_rows=actual_rows,
        count_matches=count_matches,
        identities_match=identities_match,
        identities_confirmed=identities_confirmed,
    )


def _receipt_kwargs(value: Any) -> dict[str, Any]:
    if isinstance(value, ReplayReceipt):
        return {
            "window": value.window,
            "count": value.count,
            "version": value.version,
            "rows": value.rows,
            "id": value.id,
        }
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        window_value = value.get(
            "window",
            value.get(
                "actual_window",
                value.get("actual", value.get("closed_window")),
            ),
        )
        if window_value is None and "start" in value and "end" in value:
            window_value = (value["start"], value["end"])
        if window_value is None and {"from", "to"} <= set(value):
            window_value = (value["from"], value["to"])
        result["window"] = window_value
        count = value.get(
            "count",
            value.get("rows_count", value.get("visible", value.get("seen"))),
        )
        if count is None and value.get("rows") is not None:
            count = len(value["rows"])
        result["count"] = count
        if "version" in value:
            result["version"] = value["version"]
        elif "corrections" in value:
            result["version"] = len(value["corrections"])
        else:
            result["version"] = 0
        if "rows" in value:
            result["rows"] = tuple(value["rows"])
        if "id" in value:
            result["id"] = value["id"]
        return result
    if isinstance(value, (tuple, list)):
        if len(value) == 2:
            return {"window": value[0], "count": value[1], "version": 0}
        if len(value) == 3:
            return {
                "window": value[0],
                "count": value[1],
                "version": value[2],
                "rows": None,
                "id": None,
            }
        if len(value) == 4:
            return {
                "window": value[0],
                "count": value[1],
                "version": value[2],
                "rows": value[3],
                "id": None,
            }
    if hasattr(value, "window") and hasattr(value, "count"):
        return {
            "window": value.window,
            "count": value.count,
            "version": getattr(value, "version", 0),
            "rows": getattr(value, "rows", None),
            "id": getattr(value, "id", None),
        }
    raise ValueError(f"cannot read receipt from {value!r}")


@dataclass(frozen=True)
class PeriodResolution:
    """Result of checking several candidate periods against receipts."""

    periods: tuple[Number, ...]
    checks: tuple[tuple[Number, tuple[ReceiptCheck, ...], bool], ...]
    timeline: ReplayTimeline

    @property
    def feasible_periods(self) -> tuple[Number, ...]:
        return self.periods

    @property
    def period(self) -> Number:
        if len(self.periods) != 1:
            raise ReplayConflict(
                "no unique feasible period: "
                + ", ".join(str(period) for period in self.periods)
            )
        return self.periods[0]

    @property
    def unambiguous(self) -> bool:
        return len(self.periods) == 1

    def current_page(
        self,
        window: Window | Sequence[Number],
        *,
        page: int = 0,
        page_size: int = 10,
        period: Number | None = None,
        offset: int | None = None,
    ) -> ReplayPage | dict[Number, ReplayPage]:
        target = _as_window(window)
        if period is not None:
            timeline = self.timeline.with_period(period)
            return timeline.page(
                target, page=page, page_size=page_size, offset=offset
            )
        if len(self.periods) == 1:
            return self.timeline.with_period(self.periods[0]).page(
                target, page=page, page_size=page_size, offset=offset
            )
        pages: dict[Number, ReplayPage] = {}
        for candidate in self.periods:
            timeline = self.timeline.with_period(candidate)
            pages[candidate] = timeline.page(
                target, page=page, page_size=page_size, offset=offset
            )
        return pages

    def page_identities(
        self,
        window: Window | Sequence[Number],
        *,
        page: int = 0,
        page_size: int = 10,
        offset: int | None = None,
    ) -> dict[Number, tuple[tuple[int, int], ...]]:
        """Return page identities per period, preserving original samples."""

        target = _as_window(window)
        pages = self.current_page(
            target,
            page=page,
            page_size=page_size,
            offset=offset,
        )
        if isinstance(pages, ReplayPage):
            return {
                self.periods[0]: tuple(row.identity() for row in pages.rows)
            }
        return {
            period: tuple(row.identity() for row in result.rows)
            for period, result in pages.items()
        }

    def identities_agree(
        self,
        window: Window | Sequence[Number],
        *,
        page: int = 0,
        page_size: int = 10,
        offset: int | None = None,
    ) -> bool | None:
        """Say whether every feasible period yields the same original rows.

        ``None`` means no feasible period.  Equal counts alone do not establish
        that the rows are the same, so this compares concrete identities.
        """

        identities = self.page_identities(
            window, page=page, page_size=page_size, offset=offset
        )
        if not identities:
            return None
        first = next(iter(identities.values()))
        return all(value == first for value in identities.values())


def resolve_periods(
    timeline: ReplayTimeline,
    periods: Iterable[Number],
    receipts: Iterable[Any],
) -> PeriodResolution:
    """Check all candidate periods against all receipts.

    Each receipt is evaluated using its own correction version; newer
    corrections are never back-applied to an older receipt.
    """

    candidates = tuple(dict.fromkeys(periods))
    normalised_receipts = tuple(
        receipt
        if isinstance(receipt, ReplayReceipt)
        else ReplayReceipt(**_receipt_kwargs(receipt))
        for receipt in receipts
    )
    checks: list[tuple[Number, tuple[ReceiptCheck, ...], bool]] = []
    feasible: list[Number] = []
    for period in candidates:
        candidate_timeline = timeline.with_period(period)
        candidate_checks = tuple(
            _check_receipt(candidate_timeline, receipt)
            for receipt in normalised_receipts
        )
        ok = all(check.matches for check in candidate_checks)
        checks.append((period, candidate_checks, ok))
        if ok:
            feasible.append(period)
    return PeriodResolution(tuple(feasible), tuple(checks), timeline)


def feasible_periods(
    timeline: ReplayTimeline,
    periods: Iterable[Number],
    receipts: Iterable[Any],
    *,
    require_unique: bool = False,
) -> tuple[Number, ...]:
    resolution = resolve_periods(timeline, periods, receipts)
    if require_unique and not resolution.unambiguous:
        raise ReplayConflict(
            "no unique feasible period: "
            + ", ".join(str(period) for period in resolution.feasible_periods)
        )
    return resolution.feasible_periods


# Scheduling candidates


@dataclass(frozen=True)
class ScheduleResolution:
    """Result of checking candidate cutovers against receipts."""

    cutovers: tuple[int, ...]
    checks: tuple[tuple[int, tuple[ReceiptCheck, ...], bool], ...]
    timeline: ReplayTimeline
    offset: Number | None = None

    @property
    def feasible_cutovers(self) -> tuple[int, ...]:
        return self.cutovers

    @property
    def cutover(self) -> int:
        if len(self.cutovers) != 1:
            raise ReplayConflict(
                "no unique feasible cutover: "
                + ", ".join(str(value) for value in self.cutovers)
            )
        return self.cutovers[0]

    @property
    def unambiguous(self) -> bool:
        return len(self.cutovers) == 1


def _common_parts(
    views: Sequence[ReplayTimeline],
    window: Window,
    version: int | None,
) -> list[tuple[ReplaySample, _Segment, int, int, Number | None]]:
    """Round ranges whose rows have the same identity in every candidate.

    Candidate timelines differ only by a cutover shift.  In a region where
    the candidates are either all unshifted or all shifted by the same offset,
    the common rows form a plain range.  In a mixed region they only appear
    when every shifted candidate moved by zero.  This keeps ambiguous-schedule
    queries arithmetic rather than proportional to the number of rows in the
    window.
    """

    if not views:
        return []
    base = views[0]
    shifts = [timeline.shift for timeline in views]
    if any(shift is None for shift in shifts):
        return []

    active = [shift for shift in shifts if shift is not None]
    cuts = sorted({shift.start_round for shift in active})
    points = [0] + cuts + [None]
    parts: list[tuple[ReplaySample, _Segment, int, int, Number | None]] = []

    for index, region_start in enumerate(points[:-1]):
        region_end = points[index + 1]
        if region_end is not None and region_end <= region_start:
            continue
        shifted = [shift for shift in active if shift.start_round <= region_start]
        if not shifted:
            offset: Number | None = None
        elif len(shifted) == len(active):
            if all(shift.offset == shifted[0].offset for shift in shifted):
                offset = shifted[0].offset
            else:
                continue
        else:
            # Some candidates are shifted and some are not.  A row key is
            # common only when every shifted candidate moved by zero.
            if all(shift.offset == 0 for shift in shifted):
                offset = 0
            else:
                continue

        for view in base._views(version):
            for segment in view.segments:
                start = max(segment.start, region_start)
                end = segment.end
                if region_end is not None and region_end != math.inf:
                    region_last = region_end - 1
                    end = region_last if end is None else min(end, region_last)
                if end is not None and end < start:
                    continue
                if offset is None:
                    bounds = base._range_without_shift(
                        start, end, segment.relative, window
                    )
                else:
                    bounds = base._range_with_shift(
                        start, end, segment.relative, window, offset
                    )
                if bounds is None:
                    continue
                parts.append((view.sample, segment, bounds[0], bounds[1], offset))
    return parts


def _common_count(
    views: Sequence[ReplayTimeline],
    window: Window,
    version: int | None,
) -> int:
    if len(views) == 1:
        return views[0].count(window, version=version)
    total = 0
    for _, _, first, last, _ in _common_parts(views, window, version):
        total += last - first + 1
    return total


def _common_rows(
    views: Sequence[ReplayTimeline],
    window: Window,
    version: int | None,
) -> Iterator[ReplayRow]:
    if len(views) == 1:
        yield from views[0].rows(
            window, offset=0, limit=None, version=version
        )
        return
    base = views[0]
    parts = _common_parts(views, window, version)
    heap: list[tuple[Number, int, int, Any]] = []
    for sample, segment, first_round, last_round, offset in parts:
        actual = base._actual(segment.relative, first_round, None)
        if offset is not None:
            actual += offset
        heapq.heappush(
            heap,
            (
                actual,
                first_round,
                sample.occurrence,
                (sample, segment, last_round, first_round, offset),
            ),
        )
    while heap:
        _, round, _, payload = heapq.heappop(heap)
        sample, segment, last_round, current, offset = payload
        actual = base._actual(segment.relative, round, None)
        if offset is not None:
            actual += offset
        yield ReplayRow(
            actual,
            round,
            sample.occurrence,
            sample.value,
            sample.second,
        )
        if current < last_round:
            next_round = current + 1
            next_actual = base._actual(segment.relative, next_round, None)
            if offset is not None:
                next_actual += offset
            heapq.heappush(
                heap,
                (
                    next_actual,
                    next_round,
                    sample.occurrence,
                    (sample, segment, last_round, next_round, offset),
                ),
            )


def _common_slice(
    views: Sequence[ReplayTimeline],
    window: Window,
    offset: int,
    limit: int | None,
    version: int | None,
) -> list[ReplayRow]:
    if offset < 0:
        raise ValueError("offset must be non-negative")
    if limit is not None and limit < 0:
        raise ValueError("limit must be non-negative")
    total = _common_count(views, window, version)
    if offset >= total or limit == 0:
        return []
    stop = total if limit is None else min(total, offset + limit)

    if limit is not None and offset + 64 < total:
        integral = (
            _is_integral(views[0].period)
            and all(
                part[4] is None or _is_integral(part[4])
                for part in _common_parts(views, window, version)
            )
            and all(
                _is_integral(segment.relative)
                for view in views[0]._views(version)
                for segment in view.segments
            )
        )
        if integral:
            low = math.floor(window.start)
            high = math.floor(window.end)
            while low < high:
                middle = (low + high) // 2
                if _common_count(
                    views, Window(window.start, middle), version
                ) > offset:
                    high = middle
                else:
                    low = middle + 1
            at_second = low
            if at_second <= window.start:
                before = 0
            else:
                before = _common_count(
                    views, Window(window.start, at_second - 1), version
                )
            want = offset - before
            if want >= 0:
                result: list[ReplayRow] = []
                for row in _common_rows(
                    views, Window(at_second, window.end), version
                ):
                    if want > 0:
                        want -= 1
                        continue
                    result.append(row)
                    if len(result) >= stop - offset:
                        break
                if len(result) == stop - offset:
                    return result

    result = []
    for index, row in enumerate(_common_rows(views, window, version)):
        if index < offset:
            continue
        if index >= stop:
            break
        result.append(row)
    return result


class ReplaySchedule:
    """A replay batch with one shared, still-unknown cutover.

    The schedule can contain several candidate :class:`ReplayShift` values.
    Ordinary page queries return only occurrences that are present in every
    candidate version, which is the safe answer while the cutover is not
    established.
    """

    def __init__(
        self,
        timeline: ReplayTimeline,
        shifts: Iterable[Any] | None = None,
        *,
        cutovers: Iterable[int] | None = None,
        offset: Number | None = None,
        cutover_range: Sequence[int] | None = None,
    ) -> None:
        candidates: list[ReplayShift] = []
        if shifts is not None:
            candidates.extend(_normalise_shift(value) for value in shifts)
        if cutovers is not None:
            if offset is None:
                raise TypeError("offset is required with cutovers")
            candidates.extend(ReplayShift(int(value), offset) for value in cutovers)
        if cutover_range is not None:
            if offset is None:
                raise TypeError("offset is required with cutover_range")
            start, end = cutover_range
            if end < start:
                raise ValueError("cutover_range end must not precede start")
            candidates.extend(ReplayShift(value, offset) for value in range(start, end + 1))
        if not candidates:
            candidates = list(timeline.shifts)
        if not candidates:
            raise ValueError("a schedule needs at least one candidate shift")
        self._timeline = timeline
        self._shifts = tuple(dict.fromkeys(candidates))
        self._offset = offset

    @property
    def timeline(self) -> ReplayTimeline:
        return self._timeline

    @property
    def shifts(self) -> tuple[ReplayShift, ...]:
        return self._shifts

    @property
    def cutovers(self) -> tuple[int, ...]:
        return tuple(shift.start_round for shift in self._shifts)

    @property
    def offset(self) -> Number | None:
        return self._offset

    def _views(self) -> tuple[ReplayTimeline, ...]:
        return tuple(
            self._timeline.with_shift(shift) for shift in self._shifts
        )

    def count(
        self,
        window: Window | Sequence[Number],
        *,
        version: int | None = None,
        mode: str = "intersection",
    ) -> int:
        target = _as_window(window)
        if mode == "intersection":
            return _common_count(self._views(), target, version)
        if mode == "union":
            counts = [
                timeline.count(target, version=version)
                for timeline in self._views()
            ]
            return sum(counts)
        raise ValueError("mode must be 'intersection' or 'union'")

    def rows(
        self,
        window: Window | Sequence[Number],
        *,
        offset: int = 0,
        limit: int | None = None,
        version: int | None = None,
    ) -> list[ReplayRow]:
        target = _as_window(window)
        views = self._views()
        return _common_slice(views, target, offset, limit, version)

    def page(
        self,
        window: Window | Sequence[Number],
        *,
        page: int = 0,
        page_size: int = 10,
        offset: int | None = None,
        version: int | None = None,
    ) -> ReplayPage:
        if page_size <= 0:
            raise ValueError("page_size must be greater than zero")
        target = _as_window(window)
        start = page * page_size if offset is None else offset
        views = self._views()
        total = _common_count(views, target, version)
        rows = _common_slice(views, target, start, page_size, version)
        return ReplayPage(
            target,
            page,
            page_size,
            start,
            total,
            tuple(rows),
        )

    def check_receipt(
        self,
        receipt: Any,
        *,
        shift: Any,
        version: int | None = None,
    ) -> ReceiptCheck:
        timeline = self._timeline.with_shift(shift)
        return _check_receipt(timeline, receipt, version=version)

    def resolve_cutovers(
        self,
        receipts: Iterable[Any],
    ) -> ScheduleResolution:
        normalised = tuple(
            receipt
            if isinstance(receipt, ReplayReceipt)
            else ReplayReceipt(**_receipt_kwargs(receipt))
            for receipt in receipts
        )
        checks: list[tuple[int, tuple[ReceiptCheck, ...], bool]] = []
        feasible: list[int] = []
        for shift in self._shifts:
            timeline = self._timeline.with_shift(shift)
            candidate_checks = tuple(
                _check_receipt(timeline, receipt)
                for receipt in normalised
            )
            ok = all(check.matches for check in candidate_checks)
            checks.append((shift.start_round, candidate_checks, ok))
            if ok:
                feasible.append(shift.start_round)
        return ScheduleResolution(
            tuple(feasible),
            tuple(checks),
            self._timeline,
            self._offset,
        )


def resolve_cutovers(
    timeline: ReplayTimeline,
    receipts: Iterable[Any],
    candidates: Iterable[Any],
    *,
    offset: Number | None = None,
) -> ScheduleResolution:
    """Check candidate cutovers against receipts, applying one shift to all."""

    if offset is None:
        shifts = tuple(_normalise_shift(value) for value in candidates)
    else:
        shifts = tuple(ReplayShift(int(value), offset) for value in candidates)
    return ReplaySchedule(timeline, shifts).resolve_cutovers(receipts)


# One-shot asynchronous entry point


class Replay:
    """A one-shot asynchronous replay source.

    The recorded source is opened exactly once.  While it is being drained,
    all queries share one ingestion task; cancelling one query does not
    cancel that task or disturb another reader.  The buffered timeline is
    published only after the whole source has been read successfully, so a
    corrupt volume is rejected as a whole rather than exposing a partial
    prefix as signed material.

    ``source`` may be an async iterable, an iterable, or a zero-argument
    callable returning one.  A callable is invoked once, which is useful for
    test and hardware adapters that deliberately raise on a second open.
    """

    def __init__(
        self,
        source: Any,
        period: Number,
        *,
        corrections: Iterable[Any] = (),
        shifts: Iterable[Any] = (),
        shift: Any | None = None,
        opener: Callable[[], Any] | None = None,
    ) -> None:
        if period <= 0:
            raise ValueError("period must be greater than zero")
        self._source = source
        self._opener = opener
        self._period = period
        self._pending_corrections = [
            _normalise_correction(value) for value in corrections
        ]
        self._pending_shifts = [_normalise_shift(value) for value in shifts]
        if shift is not None:
            self._pending_shifts.append(_normalise_shift(shift))
        self._timeline: ReplayTimeline | None = None
        self._task: asyncio.Task[ReplayTimeline] | None = None
        self._error: BaseException | None = None
        self._open_count = 0

    # Loading

    async def _open_source(self) -> Any:
        if self._opener is not None:
            opened = self._opener()
        elif callable(self._source):
            opened = self._source()
        else:
            opened = self._source
        if inspect.isawaitable(opened):
            opened = await opened
        self._open_count += 1
        return opened

    async def _ingest(self) -> ReplayTimeline:
        if self._timeline is not None:
            return self._timeline
        if self._error is not None:
            raise self._error

        opened = await self._open_source()
        samples: list[ReplaySample] = []
        try:
            if hasattr(opened, "__aiter__"):
                async for item in opened:
                    samples.append(_normalise_sample(item))
            elif hasattr(opened, "__iter__") and not isinstance(
                opened, (str, bytes, Mapping)
            ):
                for item in opened:
                    samples.append(_normalise_sample(item))
                    if len(samples) % 64 == 0:
                        await asyncio.sleep(0)
            else:
                raise ReplaySourceError(
                    f"source is not iterable: {type(opened).__name__}"
                )
        except asyncio.CancelledError:
            # Only an explicit close cancels ingestion; a cancelled reader
            # merely stops waiting thanks to asyncio.shield below.
            raise
        except BaseException as exc:
            self._error = exc
            samples.clear()
            raise

        try:
            timeline = ReplayTimeline(
                samples,
                self._period,
                corrections=self._pending_corrections,
                shifts=self._pending_shifts,
            )
        except BaseException as exc:
            self._error = exc
            raise
        self._timeline = timeline
        return timeline

    def _ensure_task(self) -> asyncio.Task[ReplayTimeline]:
        if self._task is None:
            self._task = asyncio.create_task(self._ingest())

        def retrieve_exception(task: asyncio.Task[ReplayTimeline]) -> None:
            # The exception is stored for every later reader.  Retrieving it
            # here also avoids "exception was never retrieved" warnings when
            # the original waiter was cancelled.
            if task.cancelled():
                return
            try:
                task.exception()
            except BaseException:
                pass

        self._task.add_done_callback(retrieve_exception)
        return self._task

    async def load(self) -> ReplayTimeline:
        """Drain the source once and return its local timeline."""

        if self._timeline is not None:
            return self._timeline
        if self._error is not None:
            raise self._error
        task = self._ensure_task()
        return await asyncio.shield(task)

    async def timeline(self) -> ReplayTimeline:
        return await self.load()

    async def get_timeline(self) -> ReplayTimeline:
        return await self.load()

    @property
    def opened(self) -> int:
        return self._open_count

    @property
    def open_count(self) -> int:
        return self._open_count

    @property
    def error(self) -> BaseException | None:
        return self._error

    def _require_timeline(self) -> ReplayTimeline:
        if self._timeline is None:
            raise RuntimeError("the recorded source has not been drained yet")
        return self._timeline

    # Asynchronous queries

    async def count(
        self,
        window: Window | Sequence[Number],
        *,
        version: int | None = None,
        shift: Any | None = None,
    ) -> int:
        timeline = await self.load()
        return timeline.count(window, version=version, shift=shift)

    async def rows(
        self,
        window: Window | Sequence[Number],
        *,
        offset: int = 0,
        limit: int | None = None,
        version: int | None = None,
        shift: Any | None = None,
    ) -> list[ReplayRow]:
        timeline = await self.load()
        return timeline.rows(
            window,
            offset=offset,
            limit=limit,
            version=version,
            shift=shift,
        )

    async def page(
        self,
        window: Window | Sequence[Number],
        *,
        page: int = 0,
        page_size: int = 10,
        offset: int | None = None,
        version: int | None = None,
        shift: Any | None = None,
    ) -> ReplayPage:
        timeline = await self.load()
        return timeline.page(
            window,
            page=page,
            page_size=page_size,
            offset=offset,
            version=version,
            shift=shift,
        )

    async def at(
        self,
        second: Number,
        *,
        version: int | None = None,
        shift: Any | None = None,
    ) -> list[ReplayRow]:
        timeline = await self.load()
        return timeline.at(second, version=version, shift=shift)

    async def lookup(
        self,
        round: int,
        occurrence: int,
        *,
        version: int | None = None,
        shift: Any | None = None,
    ) -> ReplayRow | None:
        timeline = await self.load()
        return timeline.lookup(
            round, occurrence, version=version, shift=shift
        )

    # Ledger updates (allowed before or after loading)

    def add_correction(self, correction: Any) -> ReplayCorrection:
        normalised = _normalise_correction(correction)
        self._pending_corrections.append(normalised)
        if self._timeline is not None:
            self._timeline.add_correction(normalised)
        return normalised

    def correct(
        self,
        occurrence: int,
        start_round: int,
        end_round: int | None = None,
        relative_second: Number | None = None,
        *,
        round: int | None = None,
        second: Number | None = None,
    ) -> ReplayCorrection:
        if round is not None:
            end_round = round
        if second is not None:
            relative_second = second
        assert relative_second is not None
        if end_round is None:
            end_round = start_round
        return self.add_correction(
            ReplayCorrection(occurrence, start_round, end_round, relative_second)
        )

    def add_shift(self, shift: Any) -> ReplayShift:
        normalised = _normalise_shift(shift)
        self._pending_shifts.append(normalised)
        if self._timeline is not None:
            self._timeline.add_shift(normalised)
        return normalised

    def set_shift(self, shift: Any | None) -> None:
        self._pending_shifts.clear()
        if shift is not None:
            self._pending_shifts.append(_normalise_shift(shift))
        if self._timeline is not None:
            self._timeline.set_shift(shift)

    def schedule(
        self,
        shifts: Iterable[Any] | None = None,
        *,
        cutovers: Iterable[int] | None = None,
        offset: Number | None = None,
        cutover_range: Sequence[int] | None = None,
    ) -> ReplaySchedule:
        timeline = self._require_timeline()
        return ReplaySchedule(
            timeline.with_shift(None) if timeline.shifts else timeline,
            shifts,
            cutovers=cutovers,
            offset=offset,
            cutover_range=cutover_range,
        )

    # Exiting

    async def aclose(self) -> None:
        """Cancel an in-flight drain; loaded data remains queryable."""

        task = self._task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        self._task = None

    async def __aenter__(self) -> Replay:
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.aclose()


def replay(
    source: Any,
    period: Number,
    *,
    corrections: Iterable[Any] = (),
    shifts: Iterable[Any] = (),
    shift: Any | None = None,
    opener: Callable[[], Any] | None = None,
) -> Replay:
    """Create a local, one-shot replay entry point."""

    return Replay(
        source,
        period,
        corrections=corrections,
        shifts=shifts,
        shift=shift,
        opener=opener,
    )


def build_timeline(
    samples: Iterable[Any],
    period: Number,
    *,
    corrections: Iterable[Any] = (),
    shifts: Iterable[Any] = (),
    shift: Any | None = None,
) -> ReplayTimeline:
    return ReplayTimeline(
        samples,
        period,
        corrections=corrections,
        shifts=shifts,
        shift=shift,
    )
