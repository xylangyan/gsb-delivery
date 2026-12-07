"""Explicit opt-in precise timestamp verification built on top of ciso8601.

The classic ``ciso8601.parse_datetime`` / ``ciso8601.parse_rfc3339`` entry
points truncate fractional seconds to six digits (microseconds).  That is
fine for display, but reviewers who need to tell the last few nanoseconds
apart would merge distinct measurement points.  This module adds an
explicitly enabled precise entry point:

* the raw label is first validated by the chosen profile (``"iso"`` for the
  regular ciso8601 grammar, ``"rfc3339"`` for the strict one), so any label
  that does not conform to the entry profile fails with the original error;
* the full in-second fraction and the offset are then recovered from the
  original string that actually parsed successfully;
* whole seconds and the fraction are compared strictly in decimal, giving a
  standard UTC value, the declared number of fractional digits, and ordering
  plus fixed-point range queries that keep the original occurrence number.

Equal-time records are never merged: they are delivered in input order.
Labels without a timezone are kept as naive readings with their provenance,
but are never mixed into UTC ordering.

The module also supports exporting a signed batch to a legacy warehouse that
only accepts strict UTC whole-microsecond labels, under a work order that may
permit off-grid labels to snap to the previous or next microsecond grid cell.
The original precise values are always kept alongside the exported labels.
"""

import calendar
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from fractions import Fraction
from math import floor

import ciso8601

__all__ = [
    "PROFILES",
    "PreciseError",
    "PreciseLabel",
    "parse_precise",
    "parse_batch",
    "order",
    "naive_labels",
    "range_query",
    "difference",
    "difference_nanoseconds",
    "Window",
    "make_window",
    "ExportRecord",
    "ExportResult",
    "ExportInfeasible",
    "export_legacy",
    "VerificationReport",
    "verify_export",
]

PROFILES = {
    "iso": ciso8601.parse_datetime,
    "rfc3339": ciso8601.parse_rfc3339,
}

MICROSECONDS_PER_SECOND = 1_000_000
NANOSECONDS_PER_SECOND = 1_000_000_000

_EPOCH = datetime(1970, 1, 1)

# The date portion of any label accepted by ciso8601 never contains a
# fractional separator, so the first '.' or ',' opens the subsecond field.
_FRACTION_RE = re.compile(r"[.,](\d+)")
# The hour is the first two digits after the date/time separator.
_HOUR_RE = re.compile(r"[Tt ](\d{2})")


class PreciseError(ValueError):
    """A label parsed under the profile grammar but cannot be signed precisely."""


@dataclass(frozen=True)
class PreciseLabel:
    """One precisely verified timestamp label.

    ``occurrence`` is the original occurrence number (input order).  For
    aware labels ``utc_second`` is the whole-second UTC instant; the exact
    in-second fraction is kept separately as an exact decimal ``Fraction``
    with ``fraction_digits`` digits exactly as declared on the label.  For
    naive labels ``wall_second`` keeps the as-read calendar reading and
    ``utc_second`` is ``None``.
    """

    raw: str
    profile: str
    occurrence: int
    aware: bool
    utc_second: int | None
    wall_second: int | None
    fraction: Fraction
    fraction_digits: int
    fraction_text: str

    @property
    def key(self):
        """Exact comparison key ``(whole UTC second, in-second fraction)``."""
        if not self.aware:
            raise PreciseError(
                f"naive label {self.raw!r} has no UTC instant; "
                "naive readings are kept for provenance only"
            )
        return (self.utc_second, self.fraction)

    @property
    def utc_value(self):
        """Standard UTC value with the declared fractional digits preserved."""
        if not self.aware:
            raise PreciseError(f"naive label {self.raw!r} has no standard UTC value")
        return _render(self.utc_second, self.fraction_text, "Z")

    @property
    def naive_value(self):
        """The as-read naive calendar reading, with provenance precision."""
        if self.aware:
            raise PreciseError(f"aware label {self.raw!r} has no naive reading")
        return _render(self.wall_second, self.fraction_text, "")


def _render(second, fraction_text, suffix):
    moment = _EPOCH + timedelta(seconds=second)
    text = moment.strftime("%Y-%m-%dT%H:%M:%S")
    if fraction_text:
        text += "." + fraction_text
    return text + suffix


def parse_precise(raw, profile="iso", occurrence=0):
    """Validate ``raw`` under ``profile`` and keep its full exact precision.

    Validation errors are the original ciso8601 exceptions, unchanged.  A
    label that the old entry only accepted because it truncated the fraction
    first (a non-zero fraction on the special ``24:00:00`` midnight notation)
    is refused here with :class:`PreciseError`.
    """
    try:
        parser = PROFILES[profile]
    except KeyError:
        raise ValueError(
            f"unknown profile {profile!r}; expected one of {sorted(PROFILES)}"
        ) from None
    dt = parser(raw)

    fraction_match = _FRACTION_RE.search(raw)
    if fraction_match:
        fraction_text = fraction_match.group(1)
        fraction = Fraction(int(fraction_text), 10 ** len(fraction_text))
    else:
        fraction_text = ""
        fraction = Fraction(0)

    hour_match = _HOUR_RE.search(raw)
    if hour_match and hour_match.group(1) == "24" and fraction:
        raise PreciseError(
            f"non-zero fractional second '.{fraction_text}' conflicts with the "
            f"special 24:00:00 midnight notation in {raw!r}; the label cannot "
            "be signed as plain midnight"
        )

    if dt.tzinfo is not None:
        # The C parser already resolved the offset and the Gregorian day
        # (including the 24:00:00 -> next-midnight shift); only its truncated
        # microsecond field is ignored in favour of the exact fraction above.
        return PreciseLabel(
            raw=raw,
            profile=profile,
            occurrence=occurrence,
            aware=True,
            utc_second=calendar.timegm(dt.utctimetuple()),
            wall_second=None,
            fraction=fraction,
            fraction_digits=len(fraction_text),
            fraction_text=fraction_text,
        )
    return PreciseLabel(
        raw=raw,
        profile=profile,
        occurrence=occurrence,
        aware=False,
        utc_second=None,
        wall_second=calendar.timegm(dt.timetuple()),
        fraction=fraction,
        fraction_digits=len(fraction_text),
        fraction_text=fraction_text,
    )


def parse_batch(raws, profile="iso"):
    """Parse a batch, assigning occurrence numbers in input order."""
    return [parse_precise(raw, profile=profile, occurrence=i) for i, raw in enumerate(raws)]


def order(labels):
    """Aware labels sorted by exact instant; equal instants keep input order.

    Naive labels are not mixed into UTC ordering; use :func:`naive_labels`.
    """
    return sorted(
        (label for label in labels if label.aware),
        key=lambda label: (label.utc_second, label.fraction, label.occurrence),
    )


def naive_labels(labels):
    """Naive labels, kept as as-read readings with provenance, in input order."""
    return [label for label in labels if not label.aware]


def _bound_key(bound, profile):
    label = bound if isinstance(bound, PreciseLabel) else parse_precise(bound, profile=profile)
    if not label.aware:
        raise PreciseError(
            f"range bound {label.raw!r} is naive; UTC range queries need aware bounds"
        )
    return label.key


def range_query(labels, lo, hi, profile="iso"):
    """Fixed-point half-open ``[lo, hi)`` range query over aware labels.

    Bounds may be raw labels or :class:`PreciseLabel`.  Matching records are
    delivered in exact-instant order, equal instants in input order.
    """
    lo_key = _bound_key(lo, profile)
    hi_key = _bound_key(hi, profile)
    return [
        label
        for label in order(labels)
        if lo_key <= (label.utc_second, label.fraction) < hi_key
    ]


def difference(a, b):
    """Exact ``a - b`` in seconds (both labels must be aware)."""
    return (a.utc_second - b.utc_second) + (a.fraction - b.fraction)


def difference_nanoseconds(a, b):
    """Exact ``a - b`` in nanoseconds (both labels must be aware)."""
    return difference(a, b) * NANOSECONDS_PER_SECOND


@dataclass(frozen=True)
class Window:
    """A UTC half-open ``[lo, hi)`` window with exact decimal bounds."""

    lo_second: int
    lo_fraction: Fraction
    hi_second: int
    hi_fraction: Fraction
    lo_raw: str
    hi_raw: str

    @property
    def bounds(self):
        return (self.lo_raw, self.hi_raw)

    @property
    def lo_micros(self):
        return self.lo_second * MICROSECONDS_PER_SECOND + self.lo_fraction * MICROSECONDS_PER_SECOND

    @property
    def hi_micros(self):
        return self.hi_second * MICROSECONDS_PER_SECOND + self.hi_fraction * MICROSECONDS_PER_SECOND

    def contains(self, second, fraction):
        return (self.lo_second, self.lo_fraction) <= (second, fraction) < (
            self.hi_second,
            self.hi_fraction,
        )

    def contains_micros(self, micros):
        return self.lo_micros <= micros < self.hi_micros


def make_window(lo, hi, profile="iso"):
    """Build a UTC half-open window from raw labels or :class:`PreciseLabel`."""
    lo_label = lo if isinstance(lo, PreciseLabel) else parse_precise(lo, profile=profile)
    hi_label = hi if isinstance(hi, PreciseLabel) else parse_precise(hi, profile=profile)
    for label in (lo_label, hi_label):
        if not label.aware:
            raise PreciseError(f"window bound {label.raw!r} is naive; windows need UTC bounds")
    return Window(
        lo_second=lo_label.utc_second,
        lo_fraction=lo_label.fraction,
        hi_second=hi_label.utc_second,
        hi_fraction=hi_label.fraction,
        lo_raw=lo_label.raw,
        hi_raw=hi_label.raw,
    )


@dataclass(frozen=True)
class ExportRecord:
    """One exported legacy label; the original precise value is kept alongside."""

    occurrence: int
    exported: str
    original: PreciseLabel
    shift: Fraction  # exported minus original, in microseconds

    @property
    def shift_nanoseconds(self):
        return self.shift * 1_000


@dataclass(frozen=True)
class ExportResult:
    records: tuple
    windows: tuple  # echoed UTC half-open bounds, as (lo_raw, hi_raw) pairs


class ExportInfeasible(PreciseError):
    """No signing satisfies the work order; the original precise file is kept.

    Carries the actually stuck occurrence numbers, the involved windows and
    the original labels.
    """

    def __init__(self, occurrences, windows, labels):
        self.occurrences = tuple(occurrences)
        self.windows = tuple(windows)
        self.labels = tuple(labels)
        super().__init__(
            "no feasible microsecond signing; keeping the original precise file. "
            f"stuck occurrences: {list(self.occurrences)}, "
            f"windows: {list(self.windows)}, labels: {list(self.labels)}"
        )


def _format_micros(cell):
    moment = _EPOCH + timedelta(microseconds=cell)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond:06d}Z"


def export_legacy(labels, groups, windows=(), permit_snap=True):
    """Sign a batch onto the strict UTC whole-microsecond legacy grid.

    ``labels`` are aware :class:`PreciseLabel` records; ``groups`` lists the
    signed same-device event order as lists of label indices — every record
    of an equal-time group must land on one common grid cell, and distinct
    groups must remain strictly ordered.  ``windows`` are :class:`Window`
    instances already sent to the legacy warehouse; each record's membership
    in every window must be identical to its precise original's.  Labels
    exactly on the grid are never moved; off-grid labels may take the
    previous or next grid cell when the work order permits (``permit_snap``).

    Among feasible signings, the one with the smallest total absolute shift
    of the batch wins; ties prefer the earlier registered grid cell.  Raises
    :class:`ExportInfeasible` when no signing exists.
    """
    labels = list(labels)
    windows = tuple(windows)
    for label in labels:
        if not label.aware:
            raise PreciseError(
                f"naive label {label.raw!r} cannot be exported to the strict UTC grid"
            )
    if not labels:
        return ExportResult(records=(), windows=tuple(w.bounds for w in windows))
    flat = [index for group in groups for index in group]
    if sorted(flat) != list(range(len(labels))):
        raise ValueError("groups must cover every label exactly once, in signed event order")

    exact_micros = [
        label.utc_second * MICROSECONDS_PER_SECOND + label.fraction * MICROSECONDS_PER_SECOND
        for label in labels
    ]

    def candidates(index):
        exact = exact_micros[index]
        if exact.denominator == 1:
            base = (int(exact),)  # exactly on the grid: must not be moved
        elif permit_snap:
            base = (floor(exact), floor(exact) + 1)
        else:
            base = ()
        return tuple(
            cell
            for cell in base
            if all(
                window.contains_micros(cell)
                == window.contains(labels[index].utc_second, labels[index].fraction)
                for window in windows
            )
        )

    allowed = [candidates(index) for index in range(len(labels))]

    def stuck(group_indexes):
        indices = sorted({index for g in group_indexes for index in groups[g]})
        involved = [
            window.bounds
            for window in windows
            if any(
                window.contains(labels[index].utc_second, labels[index].fraction)
                for index in indices
            )
        ]
        raise ExportInfeasible(
            occurrences=[labels[index].occurrence for index in indices],
            windows=involved,
            labels=[labels[index].raw for index in indices],
        )

    group_cells = []
    for g, members in enumerate(groups):
        common = set(allowed[members[0]])
        for index in members[1:]:
            common &= set(allowed[index])
        if not common:
            stuck([g])
        group_cells.append(sorted(common))

    def cost(g, cell):
        return sum(abs(cell - exact_micros[index]) for index in groups[g])

    # Dynamic program over the strictly increasing group chain.  The
    # lexicographic path tie-break prefers the earlier registered grid cell.
    frontier = {cell: (cost(0, cell), (cell,)) for cell in group_cells[0]}
    for g in range(1, len(groups)):
        nxt = {}
        for cell in group_cells[g]:
            best = None
            for prev_cell, (prev_cost, prev_path) in frontier.items():
                if prev_cell < cell:
                    option = (prev_cost + cost(g, cell), prev_path + (cell,))
                    if best is None or option < best:
                        best = option
            if best is not None:
                nxt[cell] = best
        if not nxt:
            stuck([g - 1, g])
        frontier = nxt
    _, path = min(frontier.values())

    assigned = {}
    for g, cell in enumerate(path):
        for index in groups[g]:
            assigned[index] = cell
    records = tuple(
        ExportRecord(
            occurrence=labels[index].occurrence,
            exported=_format_micros(assigned[index]),
            original=labels[index],
            shift=Fraction(assigned[index]) - exact_micros[index],
        )
        for index in range(len(labels))
    )
    return ExportResult(records=records, windows=tuple(w.bounds for w in windows))


@dataclass(frozen=True)
class VerificationReport:
    ok: bool
    memberships: tuple  # per window: occurrences whose stored label falls inside
    group_deltas: tuple  # per consecutive group pair: real gap in nanoseconds
    problems: tuple


def verify_export(result, groups, windows=()):
    """Read the actually stored labels back through the strict entry point.

    Window membership and real time differences are computed from the stored
    RFC 3339 labels themselves (exact whole microseconds), never from the old
    ciso8601 default truncation of the original labels.
    """
    cells = {}
    for record in result.records:
        dt = ciso8601.parse_rfc3339(record.exported)
        cells[record.occurrence] = (
            calendar.timegm(dt.utctimetuple()) * MICROSECONDS_PER_SECOND + dt.microsecond
        )

    problems = []
    group_cells = [
        [cells[result.records[index].occurrence] for index in group] for group in groups
    ]
    for g, cell_group in enumerate(group_cells):
        if len(set(cell_group)) != 1:
            problems.append(f"equal-time group {g} was split across grid cells")
    deltas = []
    for g in range(len(group_cells) - 1):
        gap = min(group_cells[g + 1]) - max(group_cells[g])
        deltas.append(Fraction(gap) * 1_000)
        if gap <= 0:
            problems.append(f"groups {g} and {g + 1} lost their strict order")

    memberships = []
    for window in windows:
        inside = tuple(
            record.occurrence
            for record in result.records
            if window.contains_micros(cells[record.occurrence])
        )
        memberships.append(inside)
        for record in result.records:
            expected = window.contains(
                record.original.utc_second, record.original.fraction
            )
            actual = window.contains_micros(cells[record.occurrence])
            if expected != actual:
                problems.append(
                    f"occurrence {record.occurrence} changed membership in "
                    f"window {window.bounds}"
                )
    return VerificationReport(
        ok=not problems,
        memberships=tuple(memberships),
        group_deltas=tuple(deltas),
        problems=tuple(problems),
    )
