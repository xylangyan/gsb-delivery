"""Absolute-time window engine for the inter-library exchange dispatch.

Every candidate window is normalised to one absolute clock (UTC).  Local
wall-clock opening ranges from site timezones are projected onto UTC with
:mod:`zoneinfo`, so a 40-minute handoff is checked against the *whole*
duration of every party's open range.

The key rule for the cross-midnight case: the common opening of all parties
is a union of disjoint contiguous components.  A booking must be contained
inside **one** component; fragments are never pooled or stitched together.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Sequence

from zoneinfo import ZoneInfo

UTC = timezone.utc
WINDOW_MINUTES = 40


def parse_utc(value: str | datetime) -> datetime:
    """Parse an ISO-8601 instant (``Z`` or offset) and return aware UTC."""
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def local_wall_to_utc(wall: str, tz_name: str) -> datetime:
    """Interpret a naive local wall-clock ``YYYY-MM-DDTHH:MM`` in ``tz_name``.

    The wall string may already name the next calendar day (used for ranges
    that cross local midnight), so no date arithmetic is guessed here.
    """
    naive = datetime.fromisoformat(wall)
    if naive.tzinfo is not None:
        raise ValueError(f"local wall time must be naive: {wall!r}")
    return naive.replace(tzinfo=ZoneInfo(tz_name)).astimezone(UTC)


def to_local_wall(instant_utc: datetime, tz_name: str) -> str:
    """Format a UTC instant as ``YYYY-MM-DD HH:MM`` wall time in a zone."""
    return instant_utc.astimezone(ZoneInfo(tz_name)).strftime("%Y-%m-%d %H:%M")


@dataclass(frozen=True)
class Interval:
    """Half-open absolute interval ``[start, end)`` on the UTC clock."""

    start: datetime
    end: datetime
    label: str | None = None

    def __post_init__(self) -> None:
        if self.end <= self.start:
            raise ValueError(f"interval end must be after start: {self}")
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("interval endpoints must be timezone-aware")
        object.__setattr__(self, "start", self.start.astimezone(UTC))
        object.__setattr__(self, "end", self.end.astimezone(UTC))

    @property
    def minutes(self) -> int:
        return int((self.end - self.start).total_seconds() // 60)

    def overlaps(self, other: "Interval") -> bool:
        """Positive-duration overlap (touching endpoints do not overlap)."""
        return self.start < other.end and other.start < self.end

    def overlap(self, other: "Interval") -> "Interval | None":
        if not self.overlaps(other):
            return None
        return Interval(max(self.start, other.start), min(self.end, other.end))

    def contains(self, other: "Interval") -> bool:
        """True when ``other`` is fully inside this interval (endpoints ok)."""
        return self.start <= other.start and other.end <= self.end

    def as_iso(self) -> dict[str, str]:
        return {
            "start_utc": self.start.isoformat().replace("+00:00", "Z"),
            "end_utc": self.end.isoformat().replace("+00:00", "Z"),
            "duration_min": self.minutes,
        }


def merge_components(intervals: Iterable[Interval]) -> list[Interval]:
    """Merge overlapping (or merely adjacent) intervals into components."""
    ordered = sorted(intervals, key=lambda iv: iv.start)
    merged: list[Interval] = []
    for iv in ordered:
        if not merged:
            merged.append(iv)
            continue
        last = merged[-1]
        if iv.start <= last.end:
            merged[-1] = Interval(last.start, max(last.end, iv.end))
        else:
            merged.append(iv)
    return merged


def intersect_unions(union_a: Sequence[Interval], union_b: Sequence[Interval]) -> list[Interval]:
    """Intersect two interval unions; returns disjoint contiguous components."""
    result: list[Interval] = []
    for a in merge_components(union_a):
        for b in merge_components(union_b):
            hit = a.overlap(b)
            if hit is not None:
                result.append(hit)
    return merge_components(result)


def common_open_components(site_open_unions: Sequence[Sequence[Interval]]) -> list[Interval]:
    """Intersect the opening unions of all participating sites.

    With two or more sites the result can be several disjoint fragments
    (e.g. one venue's night shift crossing midnight vs another site's
    split daytime windows).  Each fragment is a contiguous component.
    """
    if not site_open_unions:
        return []
    common = list(site_open_unions[0])
    for union in site_open_unions[1:]:
        common = intersect_unions(common, union)
    return merge_components(common)


@dataclass
class AvailabilityEvidence:
    """Result of checking one appointment against one party's calendar."""

    party_role: str
    site_id: str
    timezone: str
    appointment: Interval
    ok: bool
    covering_open: Interval | None = None
    closure_hits: list[Interval] = field(default_factory=list)
    local_start: str = ""
    local_end: str = ""
    detail: str = ""

    def to_dict(self) -> dict:
        return {
            "party_role": self.party_role,
            "site_id": self.site_id,
            "timezone": self.timezone,
            "appointment_utc": self.appointment.as_iso(),
            "local_start": self.local_start,
            "local_end": self.local_end,
            "available_full_duration": self.ok,
            "covering_open_utc": self.covering_open.as_iso() if self.covering_open else None,
            "closure_overlaps_utc": [iv.as_iso() for iv in self.closure_hits],
            "detail": self.detail,
        }


def check_party_availability(
    appointment: Interval,
    party_role: str,
    site_id: str,
    tz_name: str,
    open_intervals: Sequence[Interval],
    closure_intervals: Sequence[Interval] = (),
) -> AvailabilityEvidence:
    """Verify the whole appointment lies inside open time and clear of closures.

    Half-open semantics: an appointment ending exactly at an opening/closure
    boundary is accepted for the duration it occupies.  Any positive overlap
    with a signed closure invalidates the full-duration guarantee.
    """
    local_start = to_local_wall(appointment.start, tz_name)
    local_end = to_local_wall(appointment.end, tz_name)

    covering = next(
        (open_iv for open_iv in merge_components(open_intervals) if open_iv.contains(appointment)),
        None,
    )
    closure_hits = [
        hit
        for closure in closure_intervals
        if (hit := appointment.overlap(closure)) is not None
    ]

    if covering is None:
        detail = "预约整段未落在该馆任一连续开放区间内（零散片段不得拼时）"
        ok = False
    elif closure_hits:
        detail = "预约与已签实际停办区间存在正长度重叠，整段可用性不成立"
        ok = False
    else:
        detail = "预约 40 分钟整段包含在连续开放区间内，且不触碰停办签单"
        ok = True

    return AvailabilityEvidence(
        party_role=party_role,
        site_id=site_id,
        timezone=tz_name,
        appointment=appointment,
        ok=ok,
        covering_open=covering,
        closure_hits=closure_hits,
        local_start=local_start,
        local_end=local_end,
        detail=detail,
    )


def find_contiguous_slot(
    components: Sequence[Interval],
    duration_minutes: int = WINDOW_MINUTES,
    preferred: Interval | None = None,
) -> Interval | None:
    """Find a ``duration`` block wholly inside one common-open component.

    If ``preferred`` is given and fits inside a single component it is
    returned (the approved candidate handed to the dispatch).  Otherwise the
    first fitting component's left edge is used.  Never combines fragments.
    """
    need = timedelta(minutes=duration_minutes)
    fitting = [comp for comp in merge_components(components) if comp.end - comp.start >= need]
    if preferred is not None:
        for comp in fitting:
            if comp.contains(preferred):
                return preferred
        return None
    if not fitting:
        return None
    comp = fitting[0]
    return Interval(comp.start, comp.start + need)


def interval_conflict(left: Interval, right: Interval) -> Interval | None:
    """Return the positive overlap proving two bookings collide."""
    return left.overlap(right)


def courier_double_bookings(
    assignments: Sequence[tuple[str, str, Interval]],
) -> list[dict]:
    """Check one shared courier across ``(transfer_id, window_id, interval)``.

    Returns every overlapping pair; back-to-back windows (touching endpoints)
    are allowed because the windows are half-open and consecutive.
    """
    conflicts: list[dict] = []
    for i in range(len(assignments)):
        for j in range(i + 1, len(assignments)):
            tid_a, wid_a, iv_a = assignments[i]
            tid_b, wid_b, iv_b = assignments[j]
            hit = interval_conflict(iv_a, iv_b)
            if hit is not None:
                conflicts.append(
                    {
                        "courier_conflict": True,
                        "order_a": tid_a,
                        "window_a": wid_a,
                        "interval_a_utc": iv_a.as_iso(),
                        "order_b": tid_b,
                        "window_b": wid_b,
                        "interval_b_utc": iv_b.as_iso(),
                        "overlap_utc": hit.as_iso(),
                        "overlap_minutes": hit.minutes,
                    }
                )
    return conflicts
