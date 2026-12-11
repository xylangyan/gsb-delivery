# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: 2021 Taneli Hukkinen
# Licensed to PSF under a Contributor Agreement.

"""Nanosecond calibration orders, slot resolution and common origins.

A calibration order owns a half-open validity window ``[start, end)``. Slots
are the instants ``origin + k * step`` for integer ``k``. An order wins a slot
when the slot lies in its window. Overlaps are resolved by approval priority
(higher wins) and then by source order (earlier wins).

The engine never materializes a complete slot range. :class:`SlotPlan` can
answer point queries and emit consecutive same-winner ranges lazily, so a
plan with billions of slots is still cheap to produce and resumable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from fractions import Fraction
from typing import Any, Iterable, Iterator, Mapping, Sequence
import math

from ._precise import (
    ATTOSECONDS_PER_MICROSECOND,
    ATTOSECONDS_PER_NANOSECOND,
    ATTOSECONDS_PER_SECOND,
    PreciseDateTime,
    PreciseLocalDate,
    SourceSpan,
    parse_precise_datetime,
)

NANOSECOND = ATTOSECONDS_PER_NANOSECOND
MICROSECOND = ATTOSECONDS_PER_MICROSECOND
SECOND = ATTOSECONDS_PER_SECOND

_UNIT_SCALE = {
    "attosecond": 1,
    "attoseconds": 1,
    "as": 1,
    "nanosecond": NANOSECOND,
    "nanoseconds": NANOSECOND,
    "ns": NANOSECOND,
    "microsecond": MICROSECOND,
    "microseconds": MICROSECOND,
    "us": MICROSECOND,
    "µs": MICROSECOND,
    "millisecond": 10**15,
    "milliseconds": 10**15,
    "ms": 10**15,
    "second": SECOND,
    "seconds": SECOND,
    "s": SECOND,
}


class CalibrationError(ValueError):
    """Raised for invalid calibration data."""


def _unit_scale(unit: str) -> int:
    try:
        return _UNIT_SCALE[unit]
    except KeyError:
        raise CalibrationError(f"unknown time unit {unit!r}") from None


def to_attoseconds(value: Any, *, unit: str = "attoseconds") -> int:
    """Convert an instant-like value to attoseconds since the Unix epoch.

    ``PreciseDateTime`` and offset ``datetime`` values are absolute. A string
    is parsed as a TOML offset date-time. An integer is scaled by ``unit``.
    """
    if isinstance(value, PreciseDateTime):
        return value.epoch_attoseconds
    if isinstance(value, datetime):
        if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
            raise CalibrationError("a UTC offset is required")
        delta = value - datetime(1970, 1, 1, tzinfo=timezone.utc)
        micros = (
            (delta.days * 86400 + delta.seconds) * 10**6 + delta.microseconds
        )
        return micros * ATTOSECONDS_PER_MICROSECOND
    if isinstance(value, PreciseLocalDate):
        raise CalibrationError("a date has no instant")
    if isinstance(value, str):
        parsed = parse_precise_datetime(value)
        if not isinstance(parsed, PreciseDateTime) or not parsed.is_offset:
            raise CalibrationError("a UTC offset is required")
        return parsed.epoch_attoseconds
    if isinstance(value, bool):
        raise CalibrationError("a boolean is not an instant")
    if isinstance(value, int):
        return value * _unit_scale(unit)
    if isinstance(value, float):
        # Treat the printed decimal literal as the intended value, so that
        # 12.1 nanoseconds means exactly 12.1 and not its binary approximation.
        return int(Fraction(str(value)) * _unit_scale(unit))
    raise TypeError(f"unsupported instant type {type(value).__qualname__}")


def to_nanoseconds(value: Any, *, unit: str = "attoseconds") -> int:
    attoseconds = to_attoseconds(value, unit=unit)
    if attoseconds % NANOSECOND:
        raise CalibrationError("instant is not on a nanosecond boundary")
    return attoseconds // NANOSECOND


def instant_from_attoseconds(value: int) -> PreciseDateTime:
    return PreciseDateTime.from_epoch_attoseconds(value, fraction_digits=18)


def instant_from_nanoseconds(value: int) -> PreciseDateTime:
    return PreciseDateTime.from_epoch_nanoseconds(value, fraction_digits=9)


def format_instant(value: int) -> str:
    return instant_from_attoseconds(value).isoformat(fraction_digits=18, trim=True)


def _ceil_div(a: int, b: int) -> int:
    return -((-a) // b)


def _fraction_digits(value: int) -> int:
    """Smallest decimal fractional digit count needed for an attosecond value."""
    if value % SECOND == 0:
        return 0
    for digits in range(1, 19):
        scale = 10 ** (18 - digits)
        if value % scale == 0:
            return digits
    return 18


@dataclass(frozen=True)
class Window:
    """A half-open validity window ``[start, end)``."""

    start: int
    end: int
    start_span: SourceSpan | None = None
    end_span: SourceSpan | None = None
    start_token: str | None = None
    end_token: str | None = None

    def __post_init__(self) -> None:
        if self.end < self.start:
            raise CalibrationError("window end precedes start")

    @classmethod
    def from_values(
        cls,
        start: Any,
        end: Any,
        *,
        unit: str = "attoseconds",
        base: Any | None = None,
    ) -> Window:
        if base is not None:
            base_abs = to_attoseconds(base, unit=unit)
            start = (
                base_abs + start * _unit_scale(unit)
                if isinstance(start, int)
                else to_attoseconds(start, unit=unit)
            )
            end = (
                base_abs + end * _unit_scale(unit)
                if isinstance(end, int)
                else to_attoseconds(end, unit=unit)
            )
            return cls(start, end)
        return cls(
            to_attoseconds(start, unit=unit),
            to_attoseconds(end, unit=unit),
        )

    @classmethod
    def from_nanoseconds(
        cls, start: Any, end: Any, *, base: Any | None = None
    ) -> Window:
        return cls.from_values(start, end, unit="nanoseconds", base=base)

    @property
    def start_attoseconds(self) -> int:
        return self.start

    @property
    def end_attoseconds(self) -> int:
        return self.end

    @property
    def start_nanoseconds(self) -> int:
        return to_nanoseconds(self.start)

    @property
    def end_nanoseconds(self) -> int:
        return to_nanoseconds(self.end)

    @property
    def duration(self) -> int:
        return self.end - self.start

    @property
    def start_datetime(self) -> PreciseDateTime:
        return instant_from_attoseconds(self.start)

    @property
    def end_datetime(self) -> PreciseDateTime:
        return instant_from_attoseconds(self.end)

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": format_instant(self.start),
            "end": format_instant(self.end),
            "start_token": self.start_token,
            "end_token": self.end_token,
        }

    def contains(self, instant: Any, *, unit: str = "attoseconds") -> bool:
        value = to_attoseconds(instant, unit=unit)
        return self.start <= value < self.end

    def __contains__(self, instant: object) -> bool:
        try:
            return self.contains(instant)  # type: ignore[arg-type]
        except (TypeError, CalibrationError):
            return False

    def slots(self, step: Any, *, unit: str = "nanoseconds") -> tuple[int, int]:
        """Return the inclusive/exclusive slot index range at a step size."""
        return _window_slots(self.start, self.end, step, unit=unit)


def _window_slots(
    start: int, end: int, step: Any, *, unit: str = "nanoseconds"
) -> tuple[int, int]:
    step_abs = to_attoseconds(step, unit=unit)
    if step_abs <= 0:
        raise CalibrationError("step must be positive")
    return _ceil_div(start, step_abs), _ceil_div(end, step_abs)


def _span_bytes(span: SourceSpan | None) -> list[int] | None:
    if span is None:
        return None
    return [span.start_byte, span.end_byte]


class CalibrationOrder:
    """One calibration order with a half-open window and approval rank."""

    __slots__ = (
        "order_id",
        "start",
        "end",
        "priority",
        "source_index",
        "window",
        "start_span",
        "end_span",
        "metadata",
    )

    def __init__(
        self,
        order_id: str | None = None,
        start: Any | None = None,
        end: Any | None = None,
        *,
        priority: int = 0,
        source_index: int | None = None,
        unit: str = "attoseconds",
        start_span: SourceSpan | None = None,
        end_span: SourceSpan | None = None,
        metadata: Mapping[str, Any] | None = None,
        approval_priority: int | None = None,
        approval: int | None = None,
        index: int | None = None,
        id: str | None = None,
        name: str | None = None,
        **aliases: Any,
    ) -> None:
        if order_id is None:
            order_id = id or name or aliases.pop("order_name", None)
        if order_id is None:
            raise CalibrationError("an order id is required")
        if approval_priority is not None:
            priority = int(approval_priority)
        elif approval is not None:
            priority = int(approval)
        if index is not None:
            source_index = int(index)
        start_value = aliases.pop("start_attoseconds", None)
        end_value = aliases.pop("end_attoseconds", None)
        start_ns = aliases.pop("start_ns", None)
        end_ns = aliases.pop("end_ns", None)
        if start_ns is not None:
            start, unit = start_ns, "nanoseconds"
        if end_ns is not None:
            end, unit = end_ns, "nanoseconds"
        if start_value is not None:
            start, unit = start_value, "attoseconds"
        if end_value is not None:
            end, unit = end_value, "attoseconds"
        if start is None:
            start = aliases.pop("begin", None)
        if end is None:
            end = aliases.pop("finish", None)
        if aliases:
            raise TypeError(f"unexpected order arguments: {', '.join(aliases)}")
        if start is None or end is None:
            raise CalibrationError("an order needs a start and end")
        start_abs = to_attoseconds(start, unit=unit)
        end_abs = to_attoseconds(end, unit=unit)
        if end_abs < start_abs:
            raise CalibrationError("order end precedes start")
        self.order_id = str(order_id)
        self.start = start_abs
        self.end = end_abs
        self.priority = int(priority)
        self.source_index = None if source_index is None else int(source_index)
        self.window = Window(start_abs, end_abs, start_span, end_span)
        self.start_span = start_span
        self.end_span = end_span
        self.metadata = dict(metadata or {})

    @classmethod
    def from_nanoseconds(
        cls,
        order_id: str,
        start: Any,
        end: Any,
        **kwargs: Any,
    ) -> CalibrationOrder:
        return cls(order_id, start, end, unit="nanoseconds", **kwargs)

    @property
    def id(self) -> str:
        return self.order_id

    @property
    def start_attoseconds(self) -> int:
        return self.start

    @property
    def end_attoseconds(self) -> int:
        return self.end

    @property
    def start_nanoseconds(self) -> int:
        return to_nanoseconds(self.start)

    @property
    def end_nanoseconds(self) -> int:
        return to_nanoseconds(self.end)

    @property
    def rank(self) -> tuple[int, int]:
        """Winner order: highest priority, then earliest source position."""
        source_index = self.source_index if self.source_index is not None else 0
        return (-self.priority, source_index)

    @property
    def start_byte_span(self) -> tuple[int, int] | None:
        if self.start_span is None:
            return None
        return self.start_span.start_byte, self.start_span.end_byte

    @property
    def end_byte_span(self) -> tuple[int, int] | None:
        if self.end_span is None:
            return None
        return self.end_span.start_byte, self.end_span.end_byte

    @property
    def span(self) -> SourceSpan | None:
        return self.start_span

    def covers(self, slot: Any, *, unit: str = "attoseconds") -> bool:
        value = to_attoseconds(slot, unit=unit)
        return self.start <= value < self.end

    __contains__ = covers

    def slot_range(self, step: Any, *, unit: str = "nanoseconds") -> tuple[int, int]:
        return self.window.slots(step, unit=unit)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.order_id,
            "start": format_instant(self.start),
            "end": format_instant(self.end),
            "priority": self.priority,
            "source_index": self.source_index,
            "start_byte_position": _span_bytes(self.start_span),
            "end_byte_position": _span_bytes(self.end_span),
        }

    def __repr__(self) -> str:
        return (
            f"CalibrationOrder({self.order_id!r}, start={format_instant(self.start)!r},"
            f" end={format_instant(self.end)!r}, priority={self.priority},"
            f" source_index={self.source_index})"
        )

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, CalibrationOrder):
            return NotImplemented
        return (
            self.order_id == other.order_id
            and self.start == other.start
            and self.end == other.end
            and self.priority == other.priority
            and self.source_index == other.source_index
        )

    def __hash__(self) -> int:
        return hash(
            (self.order_id, self.start, self.end, self.priority, self.source_index)
        )


@dataclass(frozen=True)
class Alternative:
    """An order that also covered a slot but did not win it."""

    order: CalibrationOrder
    slot: int
    reason: str
    reason_code: str

    @property
    def order_id(self) -> str:
        return self.order.order_id

    @property
    def span(self) -> SourceSpan | None:
        return self.order.start_span

    @property
    def byte_position(self) -> tuple[int, int] | None:
        return self.order.start_byte_span

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.order.order_id,
            "reason": self.reason,
            "reason_code": self.reason_code,
            "source_index": self.order.source_index,
            "start": format_instant(self.order.start),
            "end": format_instant(self.order.end),
            "byte_position": _span_bytes(self.order.start_span),
        }


@dataclass(frozen=True)
class SlotResolution:
    """The result for one slot."""

    slot: int
    instant: PreciseDateTime
    winner: CalibrationOrder | None
    alternatives: tuple[Alternative, ...] = ()

    @property
    def at(self) -> PreciseDateTime:
        return self.instant

    @property
    def order(self) -> CalibrationOrder | None:
        return self.winner

    @property
    def winner_id(self) -> str | None:
        return self.winner.order_id if self.winner is not None else None

    @property
    def is_empty(self) -> bool:
        return self.winner is None

    @property
    def source_span(self) -> SourceSpan | None:
        return self.winner.start_span if self.winner is not None else None

    @property
    def byte_position(self) -> tuple[int, int] | None:
        return self.winner.start_byte_span if self.winner is not None else None

    @property
    def source_location(self) -> dict[str, Any] | None:
        """Exact point query for the winning order's start token."""
        span = self.source_span
        if span is None:
            return None
        return {
            "start": span.start,
            "end": span.end,
            "start_byte": span.start_byte,
            "end_byte": span.end_byte,
            "line": span.line,
            "column": span.column,
        }

    def to_dict(self) -> dict[str, Any]:
        winner = self.winner
        return {
            "slot": self.slot,
            "at": self.instant.isoformat(fraction_digits=18, trim=True),
            "winner": winner.order_id if winner else None,
            "winner_source_index": winner.source_index if winner else None,
            "byte_position": _span_bytes(
                winner.start_span if winner is not None else None
            ),
            "alternatives": [alt.to_dict() for alt in self.alternatives],
        }


@dataclass(frozen=True)
class SlotRange:
    """A run of consecutive slots with the same winner."""

    first_slot: int
    end_slot: int
    winner: CalibrationOrder | None
    alternatives: tuple[Alternative, ...] = ()
    plan: SlotPlan | None = field(default=None, repr=False, compare=False)

    @property
    def slot_count(self) -> int:
        return self.end_slot - self.first_slot

    def __len__(self) -> int:
        return self.slot_count

    @property
    def slot(self) -> int:
        return self.first_slot

    @property
    def checkpoint(self) -> int:
        """A resumable cursor pointing at the next slot after this range."""
        return self.end_slot

    @property
    def next_slot(self) -> int:
        return self.end_slot

    @property
    def first_instant(self) -> PreciseDateTime | None:
        if self.plan is None:
            return None
        return self.plan.instant_at(self.first_slot)

    @property
    def end_instant(self) -> PreciseDateTime | None:
        if self.plan is None:
            return None
        return self.plan.instant_at(self.end_slot)

    def to_dict(self) -> dict[str, Any]:
        winner = self.winner
        result: dict[str, Any] = {
            "first_slot": self.first_slot,
            "end_slot": self.end_slot,
            "slot_count": self.slot_count,
            "checkpoint": self.checkpoint,
            "winner": winner.order_id if winner else None,
            "winner_source_index": winner.source_index if winner else None,
            "byte_position": _span_bytes(
                winner.start_span if winner is not None else None
            ),
            "alternatives": [alt.to_dict() for alt in self.alternatives],
        }
        if self.plan is not None:
            result["first_at"] = self.plan.instant_at(self.first_slot).isoformat(
                fraction_digits=18, trim=True
            )
            result["end_at"] = self.plan.instant_at(self.end_slot).isoformat(
                fraction_digits=18, trim=True
            )
        return result


class SlotPlan:
    """A lazily resolvable slot schedule."""

    def __init__(
        self,
        orders: Iterable[CalibrationOrder | Mapping[str, Any]] = (),
        origin: Any = 0,
        step: Any = 1,
        *,
        unit: str = "nanoseconds",
        source_order: Iterable[str] | None = None,
        relative: bool = False,
    ) -> None:
        self.origin = to_attoseconds(origin, unit=unit)
        step_abs = to_attoseconds(step, unit=unit)
        if step_abs <= 0:
            raise CalibrationError("step must be positive")
        self.step = step_abs
        loaded = [
            order
            if isinstance(order, CalibrationOrder)
            else CalibrationOrder(**dict(order))
            for order in orders
        ]
        if relative:
            loaded = [
                CalibrationOrder(
                    order.order_id,
                    self.origin + order.start,
                    self.origin + order.end,
                    priority=order.priority,
                    source_index=order.source_index,
                    start_span=order.start_span,
                    end_span=order.end_span,
                    metadata=order.metadata,
                )
                for order in loaded
            ]
        if source_order is not None:
            positions = {name: index for index, name in enumerate(source_order)}
            loaded = [
                replace_order_source(
                    order,
                    positions.get(order.order_id, order.source_index or 0),
                )
                for order in loaded
            ]
        else:
            loaded = [
                order
                if order.source_index is not None
                else replace_order_source(order, index)
                for index, order in enumerate(loaded)
            ]
        self.orders = tuple(loaded)
        self._by_id = {order.order_id: order for order in self.orders}
        self._intervals = []
        for index, order in enumerate(self.orders):
            first = _ceil_div(order.start - self.origin, self.step)
            end = _ceil_div(order.end - self.origin, self.step)
            if end > first:
                self._intervals.append((first, end, order, index))
        self._events: dict[int, list[tuple[int, CalibrationOrder]]] = {}
        for first, end, order, index in self._intervals:
            self._events.setdefault(first, []).append((1, order))
            self._events.setdefault(end, []).append((-1, order))
        if self._intervals:
            self.bounds = (
                min(item[0] for item in self._intervals),
                max(item[1] for item in self._intervals),
            )
        else:
            self.bounds = (0, 0)

    @classmethod
    def from_nanoseconds(
        cls,
        orders: Iterable[CalibrationOrder | Mapping[str, Any]],
        origin: Any,
        step: Any,
        **kwargs: Any,
    ) -> SlotPlan:
        return cls(orders, origin, step, unit="nanoseconds", **kwargs)

    def instant_at(self, slot: int) -> PreciseDateTime:
        value = self.origin + slot * self.step
        return PreciseDateTime.from_epoch_attoseconds(
            value, fraction_digits=_fraction_digits(self.step) or 9
        )

    def _active(self, slot: int) -> list[CalibrationOrder]:
        return [
            order
            for first, end, order, _ in self._intervals
            if first <= slot < end
        ]

    @staticmethod
    def _choose(
        active: Sequence[CalibrationOrder], slot: int
    ) -> tuple[CalibrationOrder | None, tuple[Alternative, ...]]:
        if not active:
            return None, ()
        winner = min(active, key=lambda order: order.rank)
        alternatives: list[Alternative] = []
        for order in active:
            if order is winner:
                continue
            if order.priority < winner.priority:
                alternatives.append(
                    Alternative(order, slot, "lower approval priority", "priority")
                )
            elif order.source_index > winner.source_index:
                alternatives.append(
                    Alternative(order, slot, "later source order", "source_order")
                )
            else:
                alternatives.append(
                    Alternative(order, slot, "loses source-order tie", "source_order")
                )
        alternatives.sort(key=lambda alt: alt.order.rank)
        return winner, tuple(alternatives)

    def at(self, slot: int) -> SlotResolution:
        """Resolve one slot without scanning the slots before it."""
        winner, alternatives = self._choose(self._active(slot), slot)
        return SlotResolution(slot, self.instant_at(slot), winner, alternatives)

    __getitem__ = at

    def resolve(self, slot: int) -> SlotResolution:
        return self.at(slot)

    def winner_at(self, slot: int) -> CalibrationOrder | None:
        return self.at(slot).winner

    def alternatives_at(self, slot: int) -> tuple[Alternative, ...]:
        return self.at(slot).alternatives

    def slot_at(self, instant: Any, *, unit: str = "attoseconds") -> int:
        """Return the nearest slot index at or after an instant."""
        value = to_attoseconds(instant, unit=unit)
        return _ceil_div(value - self.origin, self.step)

    def at_instant(self, instant: Any, *, unit: str = "attoseconds") -> SlotResolution:
        return self.at(self.slot_at(instant, unit=unit))

    def ranges(
        self,
        start_slot: int | None = None,
        end_slot: int | None = None,
        *,
        checkpoint: int | None = None,
        limit: int | None = None,
    ) -> Iterator[SlotRange]:
        """Yield same-winner ranges in ``[start_slot, end_slot)`` lazily.

        ``checkpoint`` (or ``start_slot``) allows a later call to resume at
        the returned range's ``checkpoint`` attribute. No slot is materialized
        individually.
        """
        first_bound = self.bounds[0] if start_slot is None else int(start_slot)
        last_bound = self.bounds[1] if end_slot is None else int(end_slot)
        if checkpoint is not None:
            first_bound = int(checkpoint)
        if last_bound < first_bound:
            return
        current = first_bound
        active = self._active(current)
        events = sorted(
            slot for slot in self._events if first_bound < slot < last_bound
        )
        emitted = 0
        run_start: int | None = None
        run_winner: CalibrationOrder | None = None
        run_alternatives: tuple[Alternative, ...] = ()

        def flush(end: int) -> SlotRange | None:
            if run_start is None or end <= run_start:
                return None
            return SlotRange(
                run_start, end, run_winner, run_alternatives, plan=self
            )

        for boundary in [*events, last_bound]:
            if boundary > current:
                winner, alternatives = self._choose(active, current)
                if run_start is None:
                    run_start = current
                    run_winner = winner
                    run_alternatives = alternatives
                elif winner is not run_winner:
                    result = flush(current)
                    if result is not None:
                        yield result
                        emitted += 1
                        if limit is not None and emitted >= limit:
                            return
                    run_start = current
                    run_winner = winner
                    run_alternatives = alternatives
            if boundary == last_bound:
                result = flush(boundary)
                if result is not None:
                    yield result
                return
            for delta, order in self._events.get(boundary, ()):
                if delta == 1:
                    active.append(order)
                else:
                    active = [item for item in active if item is not order]
            current = boundary

    iter_ranges = ranges

    def slot_winners(
        self, start_slot: int, end_slot: int, *, limit: int | None = None
    ) -> Iterator[SlotResolution]:
        """Yield individual slot resolutions; use :meth:`ranges` for huge runs."""
        if limit is None:
            limit = end_slot - start_slot
        emitted = 0
        for slot in range(start_slot, end_slot):
            yield self.at(slot)
            emitted += 1
            if emitted >= limit:
                return

    def all_ranges(self) -> tuple[SlotRange, ...]:
        return tuple(self.ranges())

    def count_slots(self) -> int:
        return self.bounds[1] - self.bounds[0]

    @property
    def first_slot(self) -> int:
        return self.bounds[0]

    @property
    def end_slot(self) -> int:
        return self.bounds[1]

    def order(self, order_id: str) -> CalibrationOrder:
        return self._by_id[order_id]

    def to_dict(self, **kwargs: Any) -> dict[str, Any]:
        return {
            "origin": format_instant(self.origin),
            "step_attoseconds": self.step,
            "step_nanoseconds": self.step // NANOSECOND
            if self.step % NANOSECOND == 0
            else None,
            "orders": [order.to_dict() for order in self.orders],
            "ranges": [slot_range.to_dict() for slot_range in self.ranges(**kwargs)],
        }


def replace_order_source(
    order: CalibrationOrder, source_index: int
) -> CalibrationOrder:
    replacement = CalibrationOrder(
        order.order_id,
        order.start,
        order.end,
        priority=order.priority,
        source_index=source_index,
        start_span=order.start_span,
        end_span=order.end_span,
        metadata=order.metadata,
    )
    return replacement


def resolve_slots(
    orders: Iterable[CalibrationOrder | Mapping[str, Any]],
    origin: Any,
    step: Any,
    *,
    unit: str = "nanoseconds",
    start_slot: int | None = None,
    end_slot: int | None = None,
) -> SlotPlan:
    """Build a :class:`SlotPlan` from orders, origin and step."""
    return SlotPlan(orders, origin, step, unit=unit)


def plan_slots(
    orders: Iterable[CalibrationOrder | Mapping[str, Any]],
    origin: Any,
    step: Any,
    **kwargs: Any,
) -> SlotPlan:
    return SlotPlan(orders, origin, step, **kwargs)


def assign_slots(
    orders: Iterable[CalibrationOrder | Mapping[str, Any]],
    origin: Any,
    step: Any,
    **kwargs: Any,
) -> SlotPlan:
    return SlotPlan(orders, origin, step, **kwargs)


slot_winners = resolve_slots
slot_plan = resolve_slots


def _project_interval(
    start: int, end: int, modulus: int
) -> tuple[tuple[int, int], ...]:
    """Project an interval onto ``[0, modulus)`` as residue intervals."""
    if end <= start or modulus <= 0:
        return ()
    low = start % modulus
    last = (end - 1) % modulus
    if start // modulus == (end - 1) // modulus and low <= last:
        return ((low, last + 1),)
    if low <= last:
        return ((low, last + 1),)
    return ((low, modulus), (0, last + 1))


def _merge_intervals(
    intervals: Sequence[tuple[int, int]], modulus: int
) -> tuple[tuple[int, int], ...]:
    clipped: list[tuple[int, int]] = []
    for low, high in intervals:
        low = max(0, low)
        high = min(modulus, high)
        if low < high:
            clipped.append((low, high))
    if not clipped:
        return ()
    clipped.sort()
    merged: list[list[int]] = []
    for low, high in clipped:
        if merged and low <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], high)
        else:
            merged.append([low, high])
    return tuple((low, high) for low, high in merged)


def _complement_intervals(
    intervals: Sequence[tuple[int, int]], modulus: int
) -> tuple[tuple[int, int], ...]:
    merged = _merge_intervals(intervals, modulus)
    allowed: list[tuple[int, int]] = []
    cursor = 0
    for low, high in merged:
        if cursor < low:
            allowed.append((cursor, low))
        cursor = max(cursor, high)
    if cursor < modulus:
        allowed.append((cursor, modulus))
    return tuple(allowed)


@dataclass(frozen=True)
class Cabinet:
    """One cabinet's slot step and signed validity window."""

    cabinet_id: str
    step: int
    window: Window

    def __init__(
        self,
        cabinet_id: str,
        step: Any,
        window: Window | None = None,
        *,
        start: Any | None = None,
        end: Any | None = None,
        unit: str = "nanoseconds",
        base: Any | None = None,
        signature: Any | None = None,
        id: str | None = None,
        name: str | None = None,
    ) -> None:
        cabinet_id = cabinet_id or id or name
        if cabinet_id is None:
            raise CalibrationError("a cabinet id is required")
        step_abs = to_attoseconds(step, unit=unit)
        if step_abs <= 0:
            raise CalibrationError("step must be positive")
        if window is None:
            if signature is not None:
                if start is not None or end is not None:
                    raise CalibrationError("give either signature or start/end")
                if isinstance(signature, Window):
                    window = signature
                elif isinstance(signature, Sequence) and len(signature) == 2:
                    window = Window.from_values(
                        signature[0], signature[1], unit=unit, base=base
                    )
                else:
                    raise CalibrationError("signature must be a window or pair")
            else:
                if start is None or end is None:
                    raise CalibrationError("start and end are required")
                window = Window.from_values(start, end, unit=unit, base=base)
        object.__setattr__(self, "cabinet_id", str(cabinet_id))
        object.__setattr__(self, "step", step_abs)
        object.__setattr__(self, "window", window)

    @classmethod
    def from_nanoseconds(
        cls, cabinet_id: str, step: Any, start: Any, end: Any, **kwargs: Any
    ) -> Cabinet:
        return cls(
            cabinet_id,
            step,
            start=start,
            end=end,
            unit="nanoseconds",
            **kwargs,
        )

    @property
    def id(self) -> str:
        return self.cabinet_id

    @property
    def step_nanoseconds(self) -> int:
        return to_nanoseconds(self.step)

    @property
    def residue_intervals(self) -> tuple[tuple[int, int], ...]:
        """Origin residues modulo ``step`` with exactly one in-window slot.

        A residue ``r`` qualifies when ``[start, end)`` contains exactly one
        value congruent to ``r`` modulo ``step``. The result is a union of
        half-open intervals in ``[0, step)``.
        """
        width = self.window.duration
        step = self.step
        if width <= 0 or width >= 2 * step:
            return ()
        start = self.window.start
        end = self.window.end
        if width <= step:
            return _project_interval(start, end, step)
        # Every residue is hit at least once. A residue is hit twice exactly
        # when it appears in the projection of [start, end - step).
        doubled = _project_interval(start, end - step, step)
        return _complement_intervals(doubled, step)

    @property
    def residue_interval(self) -> tuple[int, int]:
        intervals = self.residue_intervals
        if not intervals:
            return (0, 0)
        return intervals[0]

    def slot_range_in_window(self, origin: int) -> tuple[int, int]:
        """Return the half-open slot-index range covered at an origin."""
        start = self.window.start - origin
        end = self.window.end - origin
        return _ceil_div(start, self.step), _ceil_div(end, self.step)

    def slot_count_in_window(self, origin: int) -> int:
        first, stop = self.slot_range_in_window(origin)
        return stop - first

    def slots_in_window(self, origin: int) -> tuple[int, ...]:
        """Materialize the covered slot indices (small windows only)."""
        first, stop = self.slot_range_in_window(origin)
        if stop - first > 1_000_000:
            raise CalibrationError(
                "window contains too many slots to materialize;"
                " use slot_range_in_window()"
            )
        return tuple(range(first, stop))

    def match(self, origin: int) -> CabinetMatch | None:
        first, stop = self.slot_range_in_window(origin)
        if stop - first != 1:
            return None
        slot = first
        return CabinetMatch(
            self.cabinet_id,
            origin,
            slot,
            PreciseDateTime.from_epoch_attoseconds(
                origin + slot * self.step, fraction_digits=18
            ),
        )


@dataclass(frozen=True)
class CabinetMatch:
    cabinet_id: str
    origin: int
    slot: int
    instant: PreciseDateTime

    @property
    def origin_at(self) -> PreciseDateTime:
        return instant_from_attoseconds(self.origin)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cabinet": self.cabinet_id,
            "origin": format_instant(self.origin),
            "slot": self.slot,
            "at": self.instant.isoformat(fraction_digits=18, trim=True),
        }


@dataclass(frozen=True)
class OriginRange:
    """A contiguous run of permitted common origins."""

    first_index: int
    end_index: int
    base: int
    lattice: int

    @property
    def start(self) -> int:
        return self.base + self.first_index * self.lattice

    @property
    def end(self) -> int:
        return self.base + self.end_index * self.lattice

    @property
    def count(self) -> int:
        return self.end_index - self.first_index

    def __len__(self) -> int:
        return self.count

    @property
    def checkpoint(self) -> int:
        return self.end_index

    def to_dict(self) -> dict[str, Any]:
        return {
            "start": format_instant(self.start),
            "end": format_instant(self.end),
            "count": self.count,
            "checkpoint": self.checkpoint,
        }


class _LatticeResidue:
    """Matching origin indices on ``base + index * lattice``.

    The matching set is periodic. ``runs`` holds canonical half-open index
    intervals within one period, which keeps wide permits compact.
    """

    __slots__ = ("base", "lattice", "period", "runs")

    def __init__(
        self,
        base: int,
        lattice: int,
        modulus: int,
        allowed: Sequence[tuple[int, int]],
    ) -> None:
        if not allowed or modulus <= 0:
            self.period = 1
            self.runs = ()
        else:
            period = modulus // math.gcd(modulus, lattice)
            runs: list[tuple[int, int]] = []
            run_start: int | None = None
            for index in range(period):
                residue = (base + index * lattice) % modulus
                if any(low <= residue < high for low, high in allowed):
                    if run_start is None:
                        run_start = index
                elif run_start is not None:
                    runs.append((run_start, index))
                    run_start = None
            if run_start is not None:
                runs.append((run_start, period))
            self.period = period
            self.runs = tuple(runs)
        self.base = base
        self.lattice = lattice

    @property
    def empty(self) -> bool:
        return not self.runs

    def __bool__(self) -> bool:
        return bool(self.runs)

    def next_ge(self, index: int) -> int | None:
        if not self.runs:
            return None
        period = self.period
        quotient, offset = divmod(index, period)
        best: int | None = None
        for start, end in self.runs:
            candidate = max(offset, start)
            if candidate < end:
                value = quotient * period + candidate
            else:
                value = (quotient + 1) * period + start
            if best is None or value < best:
                best = value
        return best

    def run_end(self, index: int) -> int:
        if not self.runs:
            return index
        period = self.period
        quotient, offset = divmod(index, period)
        for start, end in self.runs:
            candidate = max(offset, start)
            if offset < end and candidate < end:
                return quotient * period + end
        return index + 1


class _PeriodicRanges:
    """Lazily enumerate a periodic interval set over a finite index range."""

    __slots__ = ("base", "lattice", "start_index", "end_index", "period", "runs")

    def __init__(
        self,
        residue: _LatticeResidue,
        start_index: int,
        end_index: int,
    ) -> None:
        self.base = residue.base
        self.lattice = residue.lattice
        self.period = residue.period
        self.runs = residue.runs
        self.start_index = start_index
        self.end_index = end_index

    def __bool__(self) -> bool:
        return bool(self.runs) and self.start_index < self.end_index

    @property
    def checkpoint(self) -> int:
        return self.end_index

    @property
    def count_all(self) -> int:
        return self.count()

    def count(self, limit: int | None = None) -> int:
        if not self.runs or self.start_index >= self.end_index:
            return 0
        span = self.end_index - self.start_index
        if self.runs == ((0, self.period),):
            return min(span, limit) if limit is not None else span
        per_period = sum(end - start for start, end in self.runs)
        blocks = span // self.period
        total = blocks * per_period
        tail_start = self.start_index + blocks * self.period
        for start, end in self.runs:
            low = max(tail_start + start, self.start_index)
            high = min(tail_start + end, self.end_index)
            if low < high:
                total += high - low
        if limit is not None:
            total = min(total, limit)
        return total

    def ranges(
        self,
        limit: int | None = None,
        *,
        checkpoint: int | None = None,
    ) -> Iterator[OriginRange]:
        start_index = self.start_index if checkpoint is None else int(checkpoint)
        if not self.runs or start_index >= self.end_index:
            return
        if self.runs == ((0, self.period),):
            yield OriginRange(
                start_index, self.end_index, self.base, self.lattice
            )
            return
        emitted = 0
        first_block = start_index // self.period
        last_block = (self.end_index - 1) // self.period
        for block in range(first_block, last_block + 1):
            block_start = block * self.period
            for run_start, run_end in self.runs:
                low = max(block_start + run_start, start_index)
                high = min(block_start + run_end, self.end_index)
                if low < high:
                    yield OriginRange(low, high, self.base, self.lattice)
                    emitted += 1
                    if limit is not None and emitted >= limit:
                        return

    def origins(self, limit: int | None = None) -> Iterator[int]:
        emitted = 0
        for origin_range in self.ranges():
            for index in range(origin_range.first_index, origin_range.end_index):
                yield origin_range.base + index * origin_range.lattice
                emitted += 1
                if limit is not None and emitted >= limit:
                    return

    def first(self, default: int | None = None) -> int | None:
        for origin_range in self.ranges(limit=1):
            return origin_range.start
        return default

    def last(self, default: int | None = None) -> int | None:
        last_value = default
        for origin_range in self.ranges():
            last_value = origin_range.end - self.lattice
        return last_value


def _intersect_periodic(
    residues: Sequence[_LatticeResidue],
    *,
    base: int,
    lattice: int,
    start_index: int,
    end_index: int,
    scan_limit: int = 2_000_000,
) -> _PeriodicRanges:
    if not residues or any(item.empty for item in residues) or start_index >= end_index:
        empty = _LatticeResidue(base, lattice, 1, ())
        return _PeriodicRanges(empty, start_index, start_index)
    combined_period = 1
    for item in residues:
        combined_period = combined_period * item.period // math.gcd(
            combined_period, item.period
        )
        if combined_period > scan_limit:
            return _intersect_direct(
                residues, base, lattice, start_index, end_index, scan_limit
            )
    allowed_sets = [
        frozenset(
            residue
            for start, end in item.runs
            for residue in range(start, end)
        )
        for item in residues
    ]
    runs: list[tuple[int, int]] = []
    run_start: int | None = None
    for index in range(combined_period):
        if all(
            index % item.period in allowed
            for item, allowed in zip(residues, allowed_sets)
        ):
            if run_start is None:
                run_start = index
        elif run_start is not None:
            runs.append((run_start, index))
            run_start = None
    if run_start is not None:
        runs.append((run_start, combined_period))
    combined = _LatticeResidue(base, lattice, 1, ())
    combined.period = combined_period
    combined.runs = tuple(runs)
    return _PeriodicRanges(combined, start_index, end_index)


def _intersect_direct(
    residues: Sequence[_LatticeResidue],
    base: int,
    lattice: int,
    start_index: int,
    end_index: int,
    scan_limit: int,
) -> _PeriodicRanges:
    if end_index - start_index > scan_limit:
        raise CalibrationError(
            "origin permit is too wide for the combined cabinet periods"
        )
    allowed_sets = [
        frozenset(
            residue
            for start, end in item.runs
            for residue in range(start, end)
        )
        for item in residues
    ]
    runs: list[tuple[int, int]] = []
    run_start: int | None = None
    for index in range(start_index, end_index):
        if all(
            index % item.period in allowed
            for item, allowed in zip(residues, allowed_sets)
        ):
            if run_start is None:
                run_start = index
        elif run_start is not None:
            runs.append((run_start, index))
            run_start = None
    if run_start is not None:
        runs.append((run_start, end_index))
    span = max(1, end_index - start_index)
    combined = _LatticeResidue(base, lattice, 1, ())
    combined.period = span
    combined.runs = tuple(runs)
    return _PeriodicRanges(combined, start_index, end_index)


class OriginSolution:
    """Candidate origins and per-cabinet matches for co-signing cabinets."""

    def __init__(
        self,
        cabinets: Sequence[Cabinet],
        common: _PeriodicRanges,
        cabinet_ranges: Mapping[str, _PeriodicRanges],
        *,
        lattice: int,
        start: int,
        end: int,
    ) -> None:
        self.cabinets = tuple(cabinets)
        self._common = common
        self._cabinet_ranges = dict(cabinet_ranges)
        self.lattice = lattice
        self.start = start
        self.end = end

    @property
    def can_cosign(self) -> bool:
        return bool(self._common)

    @property
    def origin(self) -> int | None:
        return self._common.first()

    @property
    def selected_origin(self) -> int | None:
        return self.origin

    @property
    def common_origins(self) -> tuple[int, ...]:
        return tuple(self._common.origins())

    def candidate_origins(self, cabinet_id: str) -> tuple[int, ...]:
        ranges = self._cabinet_ranges.get(cabinet_id)
        if ranges is None:
            return ()
        return tuple(ranges.origins())

    def count(self, cabinet_id: str | None = None) -> int:
        ranges = (
            self._common
            if cabinet_id is None
            else self._cabinet_ranges.get(cabinet_id)
        )
        return 0 if ranges is None else ranges.count()

    def count_origins(self, cabinet_id: str | None = None) -> int:
        return self.count(cabinet_id)

    def origins(
        self, *, limit: int | None = None, cabinet_id: str | None = None
    ) -> Iterator[int]:
        """Yield permitted origins lazily, optionally for one cabinet only."""
        ranges = (
            self._common
            if cabinet_id is None
            else self._cabinet_ranges.get(cabinet_id)
        )
        if ranges is None:
            return
        yield from ranges.origins(limit)

    def ranges(
        self,
        *,
        limit: int | None = None,
        cabinet_id: str | None = None,
        checkpoint: int | None = None,
    ) -> Iterator[OriginRange]:
        """Yield resumable origin ranges without expanding every origin.

        Pass a range's ``checkpoint`` back in to continue after it.
        """
        ranges = (
            self._common
            if cabinet_id is None
            else self._cabinet_ranges.get(cabinet_id)
        )
        if ranges is None:
            return
        yield from ranges.ranges(limit, checkpoint=checkpoint)

    iter_ranges = ranges

    def matches(self, origin: int | None = None) -> tuple[CabinetMatch, ...]:
        value = self.origin if origin is None else origin
        if value is None:
            return ()
        result: list[CabinetMatch] = []
        for cabinet in self.cabinets:
            match = cabinet.match(value)
            if match is None:
                continue
            result.append(match)
        return tuple(result)

    def match(self, origin: int | None = None) -> tuple[CabinetMatch, ...]:
        return self.matches(origin)

    def slots(self, origin: int | None = None) -> dict[str, int]:
        return {match.cabinet_id: match.slot for match in self.matches(origin)}

    def winner(
        self,
        orders: Iterable[CalibrationOrder] | SlotPlan,
        origin: int | None = None,
    ) -> CalibrationOrder | None:
        value = self.origin if origin is None else origin
        if value is None:
            return None
        if isinstance(orders, SlotPlan):
            winners = [
                orders.winner_at(match.slot) for match in self.matches(value)
            ]
        else:
            return min(
                (
                    order
                    for order in orders
                    if order.start <= value < order.end
                ),
                key=lambda order: order.rank,
                default=None,
            )
        active = [winner for winner in winners if winner is not None]
        return min(active, key=lambda order: order.rank) if active else None

    def resolved_slots(
        self,
        plan: SlotPlan,
        origin: int | None = None,
    ) -> tuple[SlotResolution, ...]:
        """Resolve the slot of every cabinet at an origin."""
        value = self.origin if origin is None else origin
        if value is None:
            return ()
        return tuple(
            plan.at(match.slot) for match in self.matches(value)
        )

    def winning_orders(
        self,
        plan: SlotPlan,
        origin: int | None = None,
    ) -> tuple[CalibrationOrder, ...]:
        """Orders that win a cabinet slot at an origin, in slot summary order."""
        return tuple(
            resolution.winner
            for resolution in self.resolved_slots(plan, origin)
            if resolution.winner is not None
        )

    def to_dict(self) -> dict[str, Any]:
        origin = self.origin
        return {
            "can_cosign": self.can_cosign,
            "origin": format_instant(origin) if origin is not None else None,
            "common_ranges": [item.to_dict() for item in self.ranges()],
            "common_origins": [
                format_instant(value) for value in self.common_origins
            ],
            "cabinets": {
                cabinet.cabinet_id: {
                    "step": format_instant(cabinet.step),
                    "ranges": [
                        item.to_dict()
                        for item in self.ranges(cabinet_id=cabinet.cabinet_id)
                    ],
                    "origins": [
                        format_instant(value)
                        for value in self.origins(
                            cabinet_id=cabinet.cabinet_id
                        )
                    ],
                    "slots": {
                        format_instant(value): cabinet.match(value).slot
                        for value in self.origins(cabinet_id=cabinet.cabinet_id)
                        if cabinet.match(value) is not None
                    },
                }
                for cabinet in self.cabinets
            },
            "matches": [match.to_dict() for match in self.matches()],
        }


def solve_common_origin(
    cabinets: Iterable[Cabinet | Mapping[str, Any]],
    *,
    origin_start: Any,
    origin_end: Any,
    unit: str = "nanoseconds",
    origin_step: Any = 1,
    select: str = "first",
    limit: int | None = None,
) -> OriginSolution:
    """Find origins where every cabinet sees exactly one slot in its window.

    ``origin_start``/``origin_end`` delimit the permitted origin interval and
    ``origin_step`` is the lattice on which origins are admitted. The result
    is represented as resumable periodic ranges, so a wide permit is not
    expanded in memory.
    """
    loaded: list[Cabinet] = [
        cabinet
        if isinstance(cabinet, Cabinet)
        else Cabinet(**dict(cabinet))
        for cabinet in cabinets
    ]
    start = to_attoseconds(origin_start, unit=unit)
    end = to_attoseconds(origin_end, unit=unit)
    lattice = to_attoseconds(origin_step, unit=unit)
    if lattice <= 0:
        raise CalibrationError("origin_step must be positive")
    if end < start:
        raise CalibrationError("origin range end precedes start")
    start_index = 0
    end_index = _ceil_div(end - start, lattice)
    residues = [
        _LatticeResidue(start, lattice, cabinet.step, cabinet.residue_intervals)
        for cabinet in loaded
    ]
    cabinet_ranges = {
        cabinet.cabinet_id: _PeriodicRanges(residue, start_index, end_index)
        for cabinet, residue in zip(loaded, residues)
    }
    common = _intersect_periodic(
        residues,
        base=start,
        lattice=lattice,
        start_index=start_index,
        end_index=end_index,
    )
    return OriginSolution(
        loaded,
        common,
        cabinet_ranges,
        lattice=lattice,
        start=start,
        end=end,
    )


def solve_origins(
    cabinets: Iterable[Cabinet | Mapping[str, Any]], **kwargs: Any
) -> OriginSolution:
    return solve_common_origin(cabinets, **kwargs)


def common_origins(
    cabinets: Iterable[Cabinet | Mapping[str, Any]], **kwargs: Any
) -> tuple[int, ...]:
    return solve_common_origin(cabinets, **kwargs).common_origins


@dataclass(frozen=True)
class FamilyBatch:
    """A family batch sampled on integer nanoseconds within a window."""

    batch_id: str
    start: int
    end: int
    priority: int = 0
    source_index: int = 0
    start_span: SourceSpan | None = None
    end_span: SourceSpan | None = None

    def __init__(
        self,
        batch_id: str,
        start: Any,
        end: Any,
        *,
        priority: int = 0,
        source_index: int = 0,
        unit: str = "nanoseconds",
        start_span: SourceSpan | None = None,
        end_span: SourceSpan | None = None,
        id: str | None = None,
        name: str | None = None,
    ) -> None:
        batch_id = batch_id or id or name
        if batch_id is None:
            raise CalibrationError("a batch id is required")
        object.__setattr__(self, "batch_id", str(batch_id))
        object.__setattr__(self, "start", to_attoseconds(start, unit=unit))
        object.__setattr__(self, "end", to_attoseconds(end, unit=unit))
        object.__setattr__(self, "priority", int(priority))
        object.__setattr__(self, "source_index", int(source_index))
        object.__setattr__(self, "start_span", start_span)
        object.__setattr__(self, "end_span", end_span)

    @property
    def id(self) -> str:
        return self.batch_id

    def to_order(self) -> CalibrationOrder:
        return CalibrationOrder(
            self.batch_id,
            self.start,
            self.end,
            priority=self.priority,
            source_index=self.source_index,
            start_span=self.start_span,
            end_span=self.end_span,
        )

    def sample(self, origin: Any, step: Any, *, unit: str = "nanoseconds") -> SlotPlan:
        origin_abs = to_attoseconds(origin, unit=unit)
        order = CalibrationOrder(
            self.batch_id,
            origin_abs + self.start,
            origin_abs + self.end,
            priority=self.priority,
            source_index=self.source_index,
            start_span=self.start_span,
            end_span=self.end_span,
        )
        return SlotPlan([order], origin_abs, step, unit=unit)


def _lookup(mapping: Mapping[str, Any], *names: str, default: Any = None) -> Any:
    for name in names:
        if name in mapping:
            return mapping[name]
    return default


def orders_from_document(
    document: Any,
    path: Sequence[str | int] = ("orders",),
    *,
    unit: str = "attoseconds",
) -> tuple[CalibrationOrder, ...]:
    """Extract orders and source spans from a :class:`PreciseDocument`."""
    data = document.data if hasattr(document, "data") else document
    node: Any = data
    for part in path:
        node = node[part]
    if isinstance(node, Mapping):
        node = list(node.values())
    orders: list[CalibrationOrder] = []
    for source_index, item in enumerate(node):
        if not isinstance(item, Mapping):
            raise CalibrationError("an order must be a table")
        order_id = _lookup(item, "id", "order_id", "name", "ref")
        if order_id is None:
            raise CalibrationError("an order has no id")
        start_key = next(
            (key for key in ("start", "begin", "from", "start_ns") if key in item),
            None,
        )
        end_key = next(
            (key for key in ("end", "finish", "to", "end_ns") if key in item),
            None,
        )
        if start_key is None or end_key is None:
            raise CalibrationError(f"order {order_id!r} has no window")
        order_unit = "nanoseconds" if start_key.endswith("_ns") else unit
        for key in (start_key, end_key):
            if isinstance(item[key], str):
                raise CalibrationError(
                    f"order {order_id!r} has a quoted {key!r};"
                    " quoted strings are not calibration instants"
                )
        priority = _lookup(
            item, "priority", "approval_priority", "approval", "rank", default=0
        )
        start_span = end_span = None
        if hasattr(document, "get_location"):
            try:
                start_span = document.get_location(
                    *path, source_index, start_key
                ).span
            except KeyError:
                start_span = None
            try:
                end_span = document.get_location(*path, source_index, end_key).span
            except KeyError:
                end_span = None
        orders.append(
            CalibrationOrder(
                str(order_id),
                item[start_key],
                item[end_key],
                priority=int(priority),
                source_index=source_index,
                unit=order_unit,
                start_span=start_span,
                end_span=end_span,
                metadata=dict(item),
            )
        )
    return tuple(orders)


def plan_from_document(
    document: Any,
    *,
    origin_path: Sequence[str | int] = ("origin",),
    step_path: Sequence[str | int] = ("step",),
    orders_path: Sequence[str | int] = ("orders",),
    unit: str = "nanoseconds",
) -> SlotPlan:
    """Build a slot plan from a parsed precise document."""
    data = document.data if hasattr(document, "data") else document

    def lookup(path: Sequence[str | int], *fallbacks: str) -> Any:
        node: Any = data
        try:
            for part in path:
                node = node[part]
            return node
        except (KeyError, TypeError, IndexError):
            for fallback in fallbacks:
                if fallback in data:
                    return data[fallback]
            raise

    origin = lookup(origin_path, "origin", "epoch", "t0")
    step = lookup(step_path, "step", "step_ns", "stride")
    orders = orders_from_document(document, orders_path)
    return SlotPlan(orders, origin, step, unit=unit)


load_orders = orders_from_document
load_plan = plan_from_document


# Stable aliases for callers that prefer domain-flavoured names.
Order = CalibrationOrder
Calibration = CalibrationOrder
Slot = SlotResolution
SlotSchedule = SlotPlan
CalibrationPlan = SlotPlan
