"""Machine clocks, real-time intervals and audit-point arithmetic.

The archive never observes "true" time directly.  Every node only knows its
own clock, and the archive stores a bounded clock model for each node::

    local_clock = true_time + offset,      offset in [low, high]

A packet timestamp is therefore a *local* reading.  Translating it back to
true time is an interval::

    true_low  = local_low  - offset_high
    true_high = local_high - offset_low

The catalog only combines evidence when those intervals have a common,
consistent explanation.  Nothing in this module assumes a machine clock is
correct.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Optional, Sequence, Union

TimeLike = Union[str, int, float, datetime]


def parse_time(value: TimeLike) -> float:
    """Parse a timestamp into POSIX seconds (UTC).

    Strings without a timezone are interpreted as UTC, never as the machine's
    local timezone.  Archive packets are expected to carry explicit ``Z`` or
    an UTC offset.
    """
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, (int, float)):
        return float(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("empty timestamp")
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"invalid timestamp {value!r}") from exc
    else:
        raise TypeError(f"unsupported timestamp type {type(value)!r}")

    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).timestamp()


def format_time(value: float) -> str:
    """Format POSIX seconds as a UTC ISO-8601 string with microseconds."""
    moment = datetime.fromtimestamp(float(value), tz=timezone.utc)
    return moment.isoformat(timespec="microseconds").replace("+00:00", "Z")


def parse_time_range(value: Any) -> tuple[float, float]:
    """Parse a point or a ``[low, high]`` pair of timestamps."""
    if value is None:
        raise ValueError("timestamp range is required")
    if isinstance(value, Interval):
        return value.low, value.high
    if isinstance(value, (str, int, float, datetime)):
        moment = parse_time(value)
        return moment, moment
    if isinstance(value, Sequence) and not isinstance(value, (bytes, str)):
        if len(value) != 2:
            raise ValueError("timestamp range must have exactly two entries")
        low = parse_time(value[0])
        high = parse_time(value[1])
        if low > high:
            raise ValueError("timestamp range is inverted")
        return low, high
    raise TypeError(f"unsupported timestamp range {value!r}")


@dataclass(frozen=True)
class Interval:
    """A closed real-time interval in POSIX seconds."""

    low: float
    high: float

    def __post_init__(self) -> None:
        if self.low > self.high:
            raise ValueError("interval low must not exceed high")

    def overlaps(self, other: "Interval") -> bool:
        """Return whether the two closed intervals share an instant."""
        return self.low <= other.high and other.low <= self.high

    def intersect(self, other: "Interval") -> Optional["Interval"]:
        """Return the shared interval, or ``None`` when disjoint."""
        low = max(self.low, other.low)
        high = min(self.high, other.high)
        return Interval(low, high) if low <= high else None

    def hull(self, other: "Interval") -> "Interval":
        """Return the smallest interval containing both."""
        return Interval(min(self.low, other.low), max(self.high, other.high))

    def hull_many(self, others: Iterable["Interval"]) -> "Interval":
        """Return the smallest interval containing all given intervals."""
        result = self
        for other in others:
            result = result.hull(other)
        return result

    def contains(self, moment: float) -> bool:
        """Return whether an instant lies in this interval."""
        return self.low <= moment <= self.high

    def expand(self, seconds: float) -> "Interval":
        """Return this interval widened by *seconds* on both sides."""
        return Interval(self.low - seconds, self.high + seconds)

    def to_json(self) -> dict[str, str]:
        """Serialize as ISO timestamps."""
        return {"low": format_time(self.low), "high": format_time(self.high)}

    @classmethod
    def from_json(cls, value: Mapping[str, Any]) -> "Interval":
        """Deserialize an interval object."""
        return cls(parse_time(value["low"]), parse_time(value["high"]))

    @classmethod
    def around(cls, value: Any) -> "Interval":
        """Parse a point or pair from packet JSON."""
        low, high = parse_time_range(value)
        return cls(low, high)


@dataclass(frozen=True)
class ClockModel:
    """Bounded model of one machine's clock.

    ``offset`` is ``local - true``.  Either give ``offset`` plus
    ``uncertainty`` (symmetric bound) or explicit ``offset_low`` /
    ``offset_high``.  ``drift`` (seconds per second) widens the bound according
    to distance from ``reference``; it defaults to zero.
    """

    offset_low: float = 0.0
    offset_high: float = 0.0
    drift: float = 0.0
    reference: Optional[float] = None
    assumed_exact: bool = False

    def __post_init__(self) -> None:
        if self.offset_low > self.offset_high:
            raise ValueError("clock offset_low must not exceed offset_high")
        if self.drift < 0:
            raise ValueError("clock drift must not be negative")

    @classmethod
    def symmetric(
            cls,
            offset: float,
            uncertainty: float,
            *,
            drift: float = 0.0,
            reference: Optional[TimeLike] = None,
    ) -> "ClockModel":
        """Build a model from an offset and a symmetric uncertainty."""
        if uncertainty < 0:
            raise ValueError("clock uncertainty must not be negative")
        return cls(
            offset_low=offset - uncertainty,
            offset_high=offset + uncertainty,
            drift=drift,
            reference=(
                parse_time(reference) if reference is not None else None
            ),
        )

    @classmethod
    def from_json(
            cls,
            value: Optional[Mapping[str, Any]],
            *,
            assume_exact: bool = True,
    ) -> "ClockModel":
        """Parse a clock object from an archive document.

        ``assume_exact`` only applies when no clock object is supplied.  An
        explicit object with no uncertainty is a declared exact bound, which is
        still an assumption recorded in the catalog, not an observed truth.
        """
        if value is None:
            return cls(assumed_exact=assume_exact)
        if "offset_low" in value or "offset_high" in value:
            low = float(value.get("offset_low", 0.0))
            high = float(value.get("offset_high", 0.0))
        else:
            offset = float(value.get("offset", 0.0))
            uncertainty = float(value.get("uncertainty", 0.0))
            low, high = offset - uncertainty, offset + uncertainty
        drift = float(value.get("drift", value.get("drift_seconds", 0.0)))
        reference = value.get("reference")
        return cls(
            offset_low=low,
            offset_high=high,
            drift=drift,
            reference=(
                parse_time(reference) if reference is not None else None
            ),
            assumed_exact=bool(value.get("assumed_exact", False)),
        )

    def _drift_error(self, local_low: float, local_high: float) -> float:
        if self.drift == 0:
            return 0.0
        if self.reference is None:
            raise ValueError(
                "non-zero clock drift requires a reference local time")
        return self.drift * max(
            abs(local_low - self.reference),
            abs(local_high - self.reference),
        )

    def to_real(self, local_low: float, local_high: float) -> Interval:
        """Translate a local clock interval into a true-time interval."""
        if local_low > local_high:
            raise ValueError("local clock interval is inverted")
        error = self._drift_error(local_low, local_high)
        return Interval(
            local_low - self.offset_high - error,
            local_high - self.offset_low + error,
        )

    def to_json(self) -> dict[str, Any]:
        """Serialize this model."""
        value: dict[str, Any] = {
            "offset_low": self.offset_low,
            "offset_high": self.offset_high,
        }
        if self.drift:
            value["drift"] = self.drift
        if self.reference is not None:
            value["reference"] = format_time(self.reference)
        value["assumed_exact"] = self.assumed_exact
        return value


@dataclass
class ClockRegistry:
    """Clock models keyed by machine name, with a packet-level override."""

    machines: dict[str, ClockModel] = field(default_factory=dict)
    default: ClockModel = field(default_factory=ClockModel)
    warnings: list[str] = field(default_factory=list)

    @classmethod
    def from_json(
            cls,
            value: Optional[Mapping[str, Any]] = None,
    ) -> "ClockRegistry":
        """Build a registry from a ``machines`` mapping."""
        registry = cls()
        for name, clock in (value or {}).items():
            registry.machines[str(name)] = ClockModel.from_json(clock)
        return registry

    def resolve(
            self,
            machine: Optional[str],
            override: Optional[Mapping[str, Any]] = None,
    ) -> ClockModel:
        """Resolve the clock model for a packet."""
        if override is not None:
            return ClockModel.from_json(override)
        if machine is None:
            return self.default
        clock = self.machines.get(machine)
        if clock is None:
            self.warnings.append(
                f"no clock model for machine {machine!r}; its local clock "
                "was treated as UTC with zero uncertainty"
            )
            clock = self.default
        return clock

    def to_json(self) -> dict[str, Any]:
        """Serialize all declared machine clocks."""
        return {name: clock.to_json() for name, clock in self.machines.items()}


def interval_for_observation(
        clock: ClockModel,
        sent: Optional[Any],
        received: Optional[Any],
) -> Interval:
    """Translate a request/response observation to real time.

    The state described by a response was true somewhere between the request
    being sent and the response being received.  When both bounds are known we
    use their hull; otherwise the receive window alone is used.
    """
    local_low: Optional[float] = None
    local_high: Optional[float] = None
    if sent is not None:
        local_low, local_high = parse_time_range(sent)
    if received is not None:
        r_low, r_high = parse_time_range(received)
        local_low = r_low if local_low is None else min(local_low, r_low)
        local_high = r_high if local_high is None else max(local_high, r_high)
    if local_low is None or local_high is None:
        raise ValueError("packet needs a sent or received timestamp")
    return clock.to_real(local_low, local_high)


def event_interval(
        clock: ClockModel,
        value: Any,
        *,
        observation: Optional[Interval] = None,
) -> Interval:
    """Translate a server-generated event timestamp (e.g. LastModified).

    Returns the instant range of the event in true time.  An event may be
    older than the response that reports it; it may not be *later* than the
    response observation, which is a real-time (not local-clock) comparison.
    """
    local_low, local_high = parse_time_range(value)
    result = clock.to_real(local_low, local_high)
    if observation is not None and result.low > observation.high:
        raise ValueError(
            "response event time is later than the response observation")
    return result


def point_interval(value: Any) -> Interval:
    """Parse an audit point (instant or uncertainty window)."""
    low, high = parse_time_range(value)
    return Interval(low, high)


def combine_intervals(intervals: Iterable[Interval]) -> Optional[Interval]:
    """Return the intersection of all intervals, if non-empty."""
    result: Optional[Interval] = None
    for interval in intervals:
        result = interval if result is None else result.intersect(interval)
        if result is None:
            return None
    return result
