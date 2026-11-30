"""Offline reconciliation of water-meter readings to daily reports.

This module is intentionally separate from the point-date conversions in
:mod:`pyluach.dates`.  A meter reading is a half-open interval
``[start, end)`` with one total.  The same interval may need to be reported
on two different day boundaries:

* civil days, which change at local midnight, and
* Hebrew days, which change at the locally supplied sunset.

Both reports must be derived from one allocation of the original readings.
The module therefore treats every reading as a constraint on a shared
timeline.  It can:

* list the exact attainable range of a bucket without assuming a uniform
  rate,
* split a reading uniformly when the source explicitly says it may be
  split that way, using real elapsed time across DST transitions,
* test proposed civil and Hebrew daily totals together, and
* report every output together with the original readings and segment
  evidence that support it.

All arithmetic is exact.  Totals are converted to :class:`fractions.Fraction`
and the resulting linear system is solved as a system of difference
constraints.  No external dependency is required.

Half-open intervals
-------------------
Every interval is ``[start, end)``.  The instant at ``end`` belongs to the
next interval, never to both.  Local times are displayed with their UTC
offset, and elapsed time is always measured on the UTC timeline.  This is
important on a fall-back DST day, where subtracting two local wall-clock
datetimes can be an hour short.

No implicit uniform split
-------------------------
By default a reading only supplies its total.  Without an explicit uniform
instruction the module does not invent a rate: it reports the attainable
minimum and maximum for each requested bucket.  Set ``uniform=True`` on a
:class:`Reading` only when the source explicitly permits proportional
splitting.

Missing sunsets
---------------
A Hebrew-day boundary is never guessed.  If the sunset receipt for a civil
date is absent, every Hebrew bucket that needs that boundary is marked
unavailable.  In particular, the previous day's sunset is not reused.  Civil
buckets remain available and can still be reported.

Examples
--------
The small cross-midnight example from the specification::

    >>> from datetime import date, datetime
    >>> from zoneinfo import ZoneInfo
    >>> from pyluach import dates
    >>> from pyluach.reconcile import Reading, Reconciler, Sunset

    >>> tz = ZoneInfo('Asia/Jerusalem')
    >>> sunsets = {
    ...     date(2026, 5, 31): Sunset(
    ...         date(2026, 5, 31),
    ...         datetime(2026, 5, 31, 17, 0, tzinfo=tz), 'receipt'),
    ...     date(2026, 6, 1): Sunset(
    ...         date(2026, 6, 1),
    ...         datetime(2026, 6, 1, 17, 0, tzinfo=tz), 'receipt'),
    ...     date(2026, 6, 2): Sunset(
    ...         date(2026, 6, 2),
    ...         datetime(2026, 6, 2, 17, 0, tzinfo=tz), 'receipt'),
    ... }
    >>> reading = Reading('M-1', datetime(2026, 6, 1, 16, 0, tzinfo=tz),
    ...                   datetime(2026, 6, 2, 2, 0, tzinfo=tz), 20,
    ...                   note='meter card')
    >>> rec = Reconciler(tz, [reading], sunsets=sunsets)
    >>> heb1 = dates.GregorianDate(2026, 6, 1).to_heb()
    >>> heb2 = dates.GregorianDate(2026, 6, 2).to_heb()
    >>> [(r.minimum, r.maximum) for r in rec.ranges(
    ...     civil_dates=[date(2026, 6, 1), date(2026, 6, 2)],
    ...     hebrew_dates=[heb1, heb2])]  # doctest: +NORMALIZE_WHITESPACE
    [(Fraction(0, 1), Fraction(20, 1)), (Fraction(0, 1), Fraction(20, 1)),
     (Fraction(0, 1), Fraction(20, 1)), (Fraction(0, 1), Fraction(20, 1))]
    >>> checked = rec.check_reports(
    ...     {date(2026, 6, 1): 17, date(2026, 6, 2): 3},
    ...     {heb1: 17, heb2: 3})
    >>> checked.status
    'feasible'
    >>> provisional = rec.allocate(
    ...     civil_dates=[date(2026, 6, 1), date(2026, 6, 2)],
    ...     hebrew_dates=[heb1, heb2])
    >>> provisional.civil_totals[date(2026, 6, 1)].determined
    False
    >>> allocation = rec.allocate(
    ...     civil_totals={date(2026, 6, 1): 17, date(2026, 6, 2): 3},
    ...     hebrew_totals={heb1: 17, heb2: 3})
    >>> allocation.civil()[date(2026, 6, 1)]
    Fraction(17, 1)
    >>> allocation.hebrew()[heb2]
    Fraction(3, 1)
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from numbers import Integral, Rational
from typing import (
    Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union,
)

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - Python 3.8 has zoneinfo via backport
    ZoneInfo = None

from pyluach import dates


__all__ = [
    'Reading',
    'SegmentReading',
    'Sunset',
    'Bucket',
    'BucketRange',
    'AllocatedSegment',
    'AllocatedTotal',
    'Allocation',
    'Conflict',
    'CheckResult',
    'Reconciler',
    'InfeasibleError',
]


Amount = Union[int, float, Decimal, Fraction]


def _amount(value: Amount) -> Fraction:
    """Return an exact amount, rejecting negative values."""
    return _exact(value, 'Meter amount')


def _exact(value: Amount, description: str = 'Amount') -> Fraction:
    """Return an exact signed amount for an existing observation."""
    if isinstance(value, bool):
        raise TypeError(f'A boolean is not a valid {description.lower()}.')
    if isinstance(value, Fraction):
        result = value
    elif isinstance(value, Decimal):
        result = Fraction(value)
    elif isinstance(value, Integral):
        result = Fraction(int(value))
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f'{description}s must be finite.')
        result = Fraction(str(value))
    elif isinstance(value, Rational):
        result = Fraction(value.numerator, value.denominator)
    else:
        raise TypeError(f'Unsupported amount type: {type(value)!r}')
    return result


def _display_amount(value: Optional[Fraction]) -> Optional[Union[int, float]]:
    if value is None:
        return None
    if value.denominator == 1:
        return int(value)
    return float(value)


def _fraction_string(value: Optional[Fraction]) -> Optional[str]:
    return None if value is None else str(value)


def _timedelta_fraction(value: timedelta) -> Fraction:
    """Return an exact duration in seconds."""
    microseconds = (
        (value.days * 86400 + value.seconds) * 1000000
        + value.microseconds
    )
    return Fraction(microseconds, 1000000)


def _is_date_only(value) -> bool:
    return isinstance(value, date) and not isinstance(value, datetime)


@dataclass(frozen=True)
class Reading:
    """An original meter reading over a half-open interval.

    Parameters
    ----------
    source : str
        Identifier or label of the original reading.
    start, end : datetime
        Half-open interval ``[start, end)``.  Aware datetimes are preferred.
        Naive datetimes are interpreted in the reconciler's timezone.
    total : int, float, Decimal, or Fraction
        The exact total for the whole interval.  It must be non-negative.
    uniform : bool, optional
        ``True`` only when the source explicitly permits a uniform split of
        this interval.  The default is ``False``, meaning no rate is assumed.
    note : str, optional
        Free-form evidence note.

    Notes
    -----
    A reading with ``uniform=True`` is split in proportion to real elapsed
    time, not local wall-clock time.  Thus an interval crossing a fall-back
    DST transition uses the extra hour.
    """

    source: str
    start: datetime
    end: datetime
    total: Amount
    uniform: bool = False
    note: str = ''

    def __post_init__(self):
        total = _amount(self.total)
        if total < 0:
            raise ValueError('Meter amounts cannot be negative.')
        object.__setattr__(self, 'total', total)
        if not self.source:
            raise ValueError('A reading must have a source label.')
        if not isinstance(self.start, datetime) \
                or not isinstance(self.end, datetime):
            raise TypeError(
                'Reading start and end must be datetime instances.'
            )

    @property
    def interval(self) -> str:
        return f'[{self.start.isoformat()}, {self.end.isoformat()})'


@dataclass(frozen=True)
class SegmentReading:
    """A quality-control re-submitted amount for a real sub-interval.

    The segment must lie inside one of the original readings.  It is an
    additional observation, not a replacement for the reading total.
    """

    source: str
    start: datetime
    end: datetime
    total: Amount
    note: str = ''

    def __post_init__(self):
        total = _amount(self.total)
        if total < 0:
            raise ValueError('Meter amounts cannot be negative.')
        object.__setattr__(self, 'total', total)
        if not self.source:
            raise ValueError('A segment reading must have a source label.')
        if not isinstance(self.start, datetime) \
                or not isinstance(self.end, datetime):
            raise TypeError(
                'Segment start and end must be datetime instances.'
            )

    @property
    def interval(self) -> str:
        return f'[{self.start.isoformat()}, {self.end.isoformat()})'


@dataclass(frozen=True)
class Sunset:
    """The local sunset receipt for one civil date.

    ``at=None`` records an explicitly missing receipt.  A date with no
    ``Sunset`` object at all is also treated as missing.  Neither case is
    ever filled in from a neighbouring date.
    """

    civil_date: date
    at: Optional[datetime]
    source: str = ''

    def __post_init__(self):
        if not _is_date_only(self.civil_date):
            raise TypeError('Sunset.civil_date must be a date.')
        if self.at is not None and not isinstance(self.at, datetime):
            raise TypeError('Sunset.at must be a datetime or None.')
        if self.at is None and not self.source:
            object.__setattr__(self, 'source', 'missing sunset receipt')

    @property
    def missing(self) -> bool:
        return self.at is None


@dataclass(frozen=True)
class Bucket:
    """A report bucket before amounts are attached.

    ``kind`` is ``'civil'``, ``'hebrew'``, or ``'custom'``.  A Hebrew bucket
    whose boundary receipt is missing has ``available=False`` and
    ``start``/``end`` set to ``None``.
    """

    kind: str
    label: object
    start: Optional[datetime]
    end: Optional[datetime]
    available: bool = True
    reason: str = ''
    boundary_evidence: Tuple[str, ...] = ()

    @property
    def interval(self) -> Optional[str]:
        if self.start is None or self.end is None:
            return None
        return f'[{self.start.isoformat()}, {self.end.isoformat()})'


@dataclass(frozen=True)
class BucketRange:
    """The exact attainable range for one bucket."""

    bucket: Bucket
    minimum: Optional[Fraction]
    maximum: Optional[Fraction]
    available: bool
    reason: str
    readings: Tuple[Reading, ...]
    segments: Tuple[SegmentReading, ...]
    evidence: Tuple[str, ...]
    minimum_unbounded: bool = False
    maximum_unbounded: bool = False

    @property
    def exact(self) -> bool:
        return (
            self.available
            and not self.minimum_unbounded
            and not self.maximum_unbounded
            and self.minimum is not None
            and self.minimum == self.maximum
        )

    def to_dict(self) -> dict:
        return {
            'kind': self.bucket.kind,
            'label': str(self.bucket.label),
            'interval': self.bucket.interval,
            'available': self.available,
            'reason': self.reason,
            'minimum': _display_amount(self.minimum),
            'maximum': _display_amount(self.maximum),
            'minimum_fraction': _fraction_string(self.minimum),
            'maximum_fraction': _fraction_string(self.maximum),
            'minimum_unbounded': self.minimum_unbounded,
            'maximum_unbounded': self.maximum_unbounded,
            'readings': [
                {
                    'source': reading.source,
                    'interval': reading.interval,
                    'total': _display_amount(reading.total),
                    'total_fraction': str(reading.total),
                    'uniform': reading.uniform,
                    'note': reading.note,
                }
                for reading in self.readings
            ],
            'segments': [
                {
                    'source': segment.source,
                    'interval': segment.interval,
                    'total': _display_amount(segment.total),
                    'total_fraction': str(segment.total),
                    'note': segment.note,
                }
                for segment in self.segments
            ],
            'evidence': list(self.evidence),
        }


@dataclass(frozen=True)
class AllocatedSegment:
    """One atomic interval in the single shared allocation."""

    start: datetime
    end: datetime
    amount: Fraction
    source: str = ''
    evidence: Tuple[str, ...] = ()

    @property
    def interval(self) -> str:
        return f'[{self.start.isoformat()}, {self.end.isoformat()})'


@dataclass(frozen=True)
class AllocatedTotal:
    """One bucket's value in the single shared allocation.

    ``minimum`` and ``maximum`` are the exact attainable bounds.  When they
    differ, the allocation picked one representative value but the report is
    evidence-constrained, not uniquely determined.
    """

    bucket: Bucket
    amount: Optional[Fraction]
    minimum: Optional[Fraction]
    maximum: Optional[Fraction]
    available: bool = True
    reason: str = ''
    evidence: Tuple[str, ...] = ()

    @property
    def determined(self) -> bool:
        return (
            self.available
            and self.amount is not None
            and self.minimum is not None
            and self.minimum == self.maximum
        )

    def to_dict(self) -> dict:
        return {
            'kind': self.bucket.kind,
            'label': str(self.bucket.label),
            'interval': self.bucket.interval,
            'available': self.available,
            'reason': self.reason,
            'amount': _display_amount(self.amount),
            'amount_fraction': _fraction_string(self.amount),
            'minimum': _display_amount(self.minimum),
            'maximum': _display_amount(self.maximum),
            'determined': self.determined,
            'evidence': list(self.evidence),
        }


@dataclass(frozen=True)
class Allocation:
    """One concrete allocation used by both daily reports."""

    segments: Tuple[AllocatedSegment, ...]
    totals: Tuple[AllocatedTotal, ...]
    unavailable_hebrew: Mapping[dates.HebrewDate, str]
    sources: Tuple[str, ...]

    @property
    def civil_totals(self) -> Dict[date, AllocatedTotal]:
        return {
            item.bucket.label: item for item in self.totals
            if item.bucket.kind == 'civil'
        }

    @property
    def hebrew_totals(self) -> Dict[dates.HebrewDate, AllocatedTotal]:
        return {
            item.bucket.label: item for item in self.totals
            if item.bucket.kind == 'hebrew' and item.available
        }

    def civil(self) -> Dict[date, Fraction]:
        return {
            key: value.amount for key, value in self.civil_totals.items()
        }

    def hebrew(self) -> Dict[dates.HebrewDate, Fraction]:
        return {
            key: value.amount for key, value in self.hebrew_totals.items()
        }

    def to_dict(self) -> dict:
        return {
            'segments': [
                {
                    'interval': segment.interval,
                    'amount': _display_amount(segment.amount),
                    'amount_fraction': str(segment.amount),
                    'source': segment.source,
                }
                for segment in self.segments
            ],
            'totals': [item.to_dict() for item in self.totals],
            'civil_totals': {
                key.isoformat(): value.to_dict()
                for key, value in self.civil_totals.items()
            },
            'hebrew_totals': {
                str(key): value.to_dict()
                for key, value in self.hebrew_totals.items()
            },
            'unavailable_hebrew': dict(self.unavailable_hebrew),
            'sources': list(self.sources),
        }


@dataclass(frozen=True)
class Conflict:
    """One constraint implicated in an infeasible proposal."""

    kind: str
    source: str
    amount: Fraction
    start: Optional[datetime] = None
    end: Optional[datetime] = None
    label: object = None
    detail: str = ''

    def to_dict(self) -> dict:
        return {
            'kind': self.kind,
            'source': self.source,
            'amount': _display_amount(self.amount),
            'amount_fraction': str(self.amount),
            'start': None if self.start is None else self.start.isoformat(),
            'end': None if self.end is None else self.end.isoformat(),
            'label': None if self.label is None else str(self.label),
            'detail': self.detail,
        }


@dataclass(frozen=True)
class CheckResult:
    """The result of checking one or two proposed daily reports.

    ``status`` is ``'feasible'``, ``'infeasible'``, or ``'indeterminate'``.
    The per-table statuses show what can still be delivered when the other
    table has a missing sunset boundary.
    """

    status: str
    civil_status: str
    hebrew_status: str
    conflicts: Tuple[Conflict, ...]
    missing_boundaries: Tuple[str, ...]
    ranges: Tuple[BucketRange, ...] = ()
    conflicting_sums: Tuple[str, ...] = ()
    touched: Tuple[Conflict, ...] = ()

    @property
    def feasible(self) -> bool:
        return self.status == 'feasible'

    def to_dict(self) -> dict:
        return {
            'status': self.status,
            'civil_status': self.civil_status,
            'hebrew_status': self.hebrew_status,
            'conflicts': [conflict.to_dict() for conflict in self.conflicts],
            'conflicting_sums': list(self.conflicting_sums),
            'touched': [item.to_dict() for item in self.touched],
            'missing_boundaries': list(self.missing_boundaries),
            'ranges': [item.to_dict() for item in self.ranges],
        }


class InfeasibleError(ValueError):
    """Raised when no shared allocation can satisfy the observations."""

    def __init__(self, result: CheckResult):
        self.result = result
        super().__init__(self._message(result))

    @staticmethod
    def _message(result: CheckResult) -> str:
        parts = [f'No shared allocation ({result.status}).']
        if result.missing_boundaries:
            parts.append(
                'Missing: ' + '; '.join(result.missing_boundaries) + '.'
            )
        if result.conflicts:
            conflicts = ', '.join(
                f'{item.kind} {item.source}={item.amount}'
                for item in result.conflicts
            )
            parts.append('Conflicting observations: ' + conflicts + '.')
        return ' '.join(parts)


@dataclass(frozen=True)
class _Constraint:
    i: int
    j: int
    amount: Fraction
    evidence: Conflict

    def __hash__(self):
        return hash((self.i, self.j, self.amount, self.evidence))


class _Problem:
    """A difference-constraint model over atomic intervals."""

    def __init__(self, reconciler: 'Reconciler', buckets: Sequence[Bucket]):
        self.reconciler = reconciler
        self.buckets = list(buckets)
        cuts = set()
        for reading in reconciler.readings:
            cuts.add(reconciler._utc(reading.start))
            cuts.add(reconciler._utc(reading.end))
        for segment in reconciler.segments:
            cuts.add(reconciler._utc(segment.start))
            cuts.add(reconciler._utc(segment.end))
        for bucket in self.buckets:
            if (bucket.available and bucket.start is not None
                    and bucket.end is not None):
                cuts.add(reconciler._utc(bucket.start))
                cuts.add(reconciler._utc(bucket.end))
        if len(cuts) < 2:
            raise ValueError('At least one non-empty interval is required.')
        self.cuts = sorted(cuts)
        self.index = {cut: i for i, cut in enumerate(self.cuts)}
        self.constraints: List[_Constraint] = []
        self.edges: List[Tuple[int, int, Fraction]] = []
        self._build()

    def _add_monotonic(self):
        for i in range(len(self.cuts) - 1):
            # S_i - S_{i+1} <= 0, i.e. volumes are non-negative.
            self.edges.append((i + 1, i, Fraction(0)))

    def _add_equality(self, i: int, j: int, amount: Fraction,
                      evidence: Conflict):
        constraint = _Constraint(i, j, amount, evidence)
        self.constraints.append(constraint)
        self.edges.append((i, j, amount))
        self.edges.append((j, i, -amount))

    def _build(self):
        self._add_monotonic()
        covered = []
        for reading in self.reconciler.readings:
            start = self.reconciler._utc(reading.start)
            end = self.reconciler._utc(reading.end)
            covered.append((start, end))
            i = self.index[start]
            j = self.index[end]
            self._add_equality(
                i, j, reading.total,
                Conflict(
                    kind='reading', source=reading.source,
                    amount=reading.total, start=reading.start, end=reading.end,
                    detail='original reading total',
                ),
            )
            if reading.uniform:
                total_duration = _timedelta_fraction(end - start)
                if total_duration == 0:
                    raise ValueError(
                        f'Uniform reading {reading.source} has zero duration.'
                    )
                for k in range(i, j):
                    duration = _timedelta_fraction(
                        self.cuts[k + 1] - self.cuts[k]
                    )
                    if duration == 0:
                        continue
                    share = reading.total * duration / total_duration
                    self._add_equality(
                        k, k + 1, share,
                        Conflict(
                            kind='uniform_segment', source=reading.source,
                            amount=share,
                            start=self.cuts[k].astimezone(self.reconciler.tz),
                            end=self.cuts[k + 1].astimezone(
                                self.reconciler.tz
                            ),
                            detail='explicit uniform split by elapsed time',
                        ),
                    )
        for segment in self.reconciler.segments:
            start = self.reconciler._utc(segment.start)
            end = self.reconciler._utc(segment.end)
            i = self.index[start]
            j = self.index[end]
            self._add_equality(
                i, j, segment.total,
                Conflict(
                    kind='segment', source=segment.source,
                    amount=segment.total, start=segment.start, end=segment.end,
                    detail='quality-control re-submitted segment',
                ),
            )
        # The supplied readings are the accounted universe.  Time not covered
        # by any reading carries no reported volume; this keeps a bucket that
        # extends beyond the readings from acquiring phantom amounts.
        for k in range(len(self.cuts) - 1):
            start = self.cuts[k]
            end = self.cuts[k + 1]
            midpoint = start + (end - start) / 2
            if not any(
                begin <= midpoint < finish for begin, finish in covered
            ):
                self._add_equality(
                    k, k + 1, Fraction(0),
                    Conflict(
                        kind='uncovered', source='no reading covers this time',
                        amount=Fraction(0),
                        start=start.astimezone(self.reconciler.tz),
                        end=end.astimezone(self.reconciler.tz),
                        detail=(
                            'accounted volume outside supplied readings '
                            'is zero'
                        ),
                    ),
                )

    def _shortest_paths(
            self, edges: Optional[
                Iterable[Tuple[int, int, Fraction]]] = None):
        n = len(self.cuts)
        dist: List[List[Optional[Fraction]]] = [[None] * n for _ in range(n)]
        for i in range(n):
            dist[i][i] = Fraction(0)
        source = self.edges if edges is None else edges
        for i, j, weight in source:
            if dist[i][j] is None or weight < dist[i][j]:
                dist[i][j] = weight
        for k in range(n):
            row_k = dist[k]
            for i in range(n):
                row_i = dist[i]
                if row_i[k] is None:
                    continue
                ik = row_i[k]
                for j in range(n):
                    if row_k[j] is None:
                        continue
                    candidate = ik + row_k[j]
                    if row_i[j] is None or candidate < row_i[j]:
                        row_i[j] = candidate
        return dist

    def feasible(
            self, constraints: Optional[Sequence[_Constraint]] = None
    ) -> bool:
        if constraints is None:
            edges = self.edges
        else:
            edges = [(i + 1, i, Fraction(0))
                     for i in range(len(self.cuts) - 1)]
            for constraint in constraints:
                edges.append((constraint.i, constraint.j, constraint.amount))
                edges.append((constraint.j, constraint.i, -constraint.amount))
        dist = self._shortest_paths(edges)
        return all(dist[i][i] is None or dist[i][i] >= 0
                   for i in range(len(self.cuts)))

    def solution(self) -> List[Fraction]:
        """Return one feasible cumulative allocation.

        A super-source with zero-cost edges to every cut produces a feasible
        potential vector.  Shifting it so the first cut is zero leaves all
        differences unchanged and makes the atomic volumes non-negative.
        """
        n = len(self.cuts)
        dist = [Fraction(0)] * n
        edges = list(self.edges)
        for _ in range(n):
            changed = False
            for i, j, weight in edges:
                candidate = dist[i] + weight
                if candidate < dist[j]:
                    dist[j] = candidate
                    changed = True
            if not changed:
                break
        shift = dist[0]
        return [value - shift for value in dist]

    def range_for(
            self, bucket: Bucket,
            constraints: Optional[Sequence[_Constraint]] = None,
    ) -> Tuple[Optional[Fraction], Optional[Fraction], bool, bool]:
        if not bucket.available or bucket.start is None or bucket.end is None:
            return None, None, False, False
        i = self.index[self.reconciler._utc(bucket.start)]
        j = self.index[self.reconciler._utc(bucket.end)]
        if i == j:
            return Fraction(0), Fraction(0), False, False
        if constraints is None:
            dist = self._shortest_paths()
        else:
            edges = [(k + 1, k, Fraction(0))
                     for k in range(len(self.cuts) - 1)]
            for constraint in constraints:
                edges.append((constraint.i, constraint.j, constraint.amount))
                edges.append((constraint.j, constraint.i, -constraint.amount))
            dist = self._shortest_paths(edges)
        max_value = dist[i][j]
        min_value = None if dist[j][i] is None else -dist[j][i]
        return min_value, max_value, min_value is None, max_value is None

    def infeasible_subset(self) -> List[_Constraint]:
        """Return an irreducible infeasible subset of the constraints."""
        current = list(self.constraints)
        for constraint in list(current):
            trial = [item for item in current if item is not constraint]
            if not self.feasible(trial):
                current = trial
        return current

    def certificate(self, subset: Sequence[_Constraint]):
        """Return the two incompatible sides of an infeasible subset.

        The equalities plus non-negativity edges form a cycle whose signed
        weights do not sum to zero.  Positive and negative edges in that
        cycle are the two totals that cannot hold together.
        """
        n = len(self.cuts)
        edges = []
        for i in range(n - 1):
            evidence = Conflict(
                kind='nonnegativity', source='non-negative volumes',
                amount=Fraction(0),
                start=self.cuts[i].astimezone(self.reconciler.tz),
                end=self.cuts[i + 1].astimezone(self.reconciler.tz),
                detail='volumes cannot be negative',
            )
            edges.append((i + 1, i, Fraction(0),
                          _Constraint(i + 1, i, Fraction(0), evidence)))
        for constraint in subset:
            edges.append((constraint.i, constraint.j,
                          constraint.amount, constraint))
            edges.append((constraint.j, constraint.i,
                          -constraint.amount, constraint))
        dist = [Fraction(0)] * n
        previous = [None] * n
        changed_node = None
        for _ in range(n + 1):
            changed_node = None
            for i, j, weight, constraint in edges:
                candidate = dist[i] + weight
                if candidate < dist[j]:
                    dist[j] = candidate
                    previous[j] = (i, weight, constraint)
                    changed_node = j
            if changed_node is None:
                break
        if changed_node is None:
            return (), ()
        node = changed_node
        for _ in range(n):
            if previous[node] is None:
                return (), ()
            node = previous[node][0]
        cycle = []
        start = node
        while True:
            step = previous[node]
            if step is None:
                return (), ()
            i, weight, constraint = step
            cycle.append((weight, constraint))
            node = i
            if node == start:
                break
        positive = []
        negative = []
        for weight, constraint in cycle:
            target = positive if weight > 0 else negative
            if constraint not in target:
                target.append(constraint)
        positive.sort(key=lambda item: (item.i, item.j))
        negative.sort(key=lambda item: (item.i, item.j))
        return tuple(positive), tuple(negative)


class Reconciler:
    """Reconcile one meter's readings to civil-day and Hebrew-day reports.

    Parameters
    ----------
    tz : str or tzinfo
        Timezone used for civil midnights, sunset receipts, and display.
    readings : sequence of Reading
        Original readings.  Their intervals must not overlap.
    segments : sequence of SegmentReading, optional
        Quality-control amounts for real sub-intervals.  Each must lie
        inside one original reading.
    sunsets : mapping of date to Sunset or sequence of Sunset, optional
        Local sunset receipts.  A missing date or ``Sunset(..., None)``
        makes every Hebrew bucket needing that boundary unavailable.
    """

    def __init__(self, tz, readings: Sequence[Reading],
                 segments: Sequence[SegmentReading] = (),
                 sunsets: Union[Mapping[date, Sunset], Sequence[Sunset]] = ()):
        if isinstance(tz, str):
            if ZoneInfo is None:  # pragma: no cover
                raise ImportError('zoneinfo is required for string timezones')
            tz = ZoneInfo(tz)
        self.tz = tz
        self.readings = tuple(
            sorted(readings, key=lambda item: self._utc(item.start))
        )
        if not self.readings:
            raise ValueError('At least one original reading is required.')
        self.segments = tuple(
            sorted(segments, key=lambda item: self._utc(item.start))
        )
        if isinstance(sunsets, Mapping):
            sunset_items = list(sunsets.values())
        else:
            sunset_items = list(sunsets)
        self.sunsets: Dict[date, Sunset] = {}
        for sunset in sunset_items:
            if sunset.civil_date in self.sunsets:
                raise ValueError(
                    f'Duplicate sunset receipt for {sunset.civil_date}.'
                )
            self.sunsets[sunset.civil_date] = sunset
        self._validate()

    def _utc(self, value: datetime) -> datetime:
        if value.tzinfo is None:
            value = self._naive_local(value)
        return value.astimezone(timezone.utc)

    def _naive_local(self, value: datetime) -> datetime:
        """Attach the timezone, refusing to guess a repeated wall time."""
        first = value.replace(tzinfo=self.tz, fold=0)
        second = value.replace(tzinfo=self.tz, fold=1)
        if first.utcoffset() != second.utcoffset():
            raise ValueError(
                f'{value.isoformat()} is an ambiguous local time; '
                'attach an aware datetime with fold=0 or fold=1.'
            )
        return first

    def _local(self, value: datetime) -> datetime:
        return self._utc(value).astimezone(self.tz)

    def _local_midnight(self, day: date) -> datetime:
        local = datetime.combine(day, time.min, tzinfo=self.tz)
        return self._validate_local(local, f'midnight of {day.isoformat()}')

    @staticmethod
    def _validate_local(local: datetime, description: str) -> datetime:
        """Reject nonexistent local times; keep ambiguous ones explicit."""
        utc = local.astimezone(timezone.utc)
        back = utc.astimezone(local.tzinfo)
        if back.replace(tzinfo=None) != local.replace(tzinfo=None):
            raise ValueError(f'{description} is not a valid local time.')
        return local

    def _validate(self):
        for previous, current in zip(self.readings, self.readings[1:]):
            if self._utc(current.start) < self._utc(previous.end):
                raise ValueError(
                    'Readings overlap: '
                    f'{previous.source} and {current.source}.'
                )
        for reading in self.readings:
            if self._utc(reading.end) <= self._utc(reading.start):
                raise ValueError(
                    f'Reading {reading.source} has a non-positive interval. '
                    'Across a fall-back transition pass aware datetimes with '
                    'the intended fold.'
                )
        for segment in self.segments:
            if self._utc(segment.end) <= self._utc(segment.start):
                raise ValueError(
                    f'Segment {segment.source} has a non-positive interval.'
                )
            if not any(
                self._utc(reading.start) <= self._utc(segment.start)
                and self._utc(segment.end) <= self._utc(reading.end)
                for reading in self.readings
            ):
                raise ValueError(
                    f'Segment {segment.source} is not inside an '
                    'original reading.'
                )
        for sunset in self.sunsets.values():
            if sunset.at is None:
                continue
            local = self._local(sunset.at)
            if local.date() != sunset.civil_date:
                raise ValueError(
                    f'Sunset receipt for {sunset.civil_date} falls on '
                    f'{local.date()}.'
                )
            self._validate_local(
                local, f'sunset of {sunset.civil_date.isoformat()}'
            )

    def _sunset(self, day: date) -> Tuple[Optional[datetime], str]:
        receipt = self.sunsets.get(day)
        if receipt is None:
            return None, f'missing sunset receipt for {day.isoformat()}'
        if receipt.at is None:
            return None, (
                f'missing sunset receipt for {day.isoformat()} '
                f'({receipt.source})'
            )
        return (
            self._local(receipt.at),
            receipt.source or f'sunset {day.isoformat()}',
        )

    def civil_bucket(self, day: date) -> Bucket:
        """Return the civil bucket ``[midnight, next midnight)`` for a date.

        Raises
        ------
        ValueError
            If a local midnight does not exist in the reconciler's timezone.
            The caller must then supply explicit :meth:`span_bucket`
            boundaries; the module does not invent one.
        """
        if not _is_date_only(day):
            raise TypeError('civil_bucket expects a datetime.date.')
        start = self._local_midnight(day)
        end = self._local_midnight(day + timedelta(days=1))
        return Bucket(
            kind='civil', label=day, start=start, end=end,
            boundary_evidence=(
                f'midnight {day.isoformat()}',
                f'midnight {(day + timedelta(days=1)).isoformat()}',
            ),
        )

    def hebrew_bucket(self, hebrew_date: dates.HebrewDate) -> Bucket:
        """Return the sunset-to-sunset bucket for a Hebrew date.

        A Hebrew date begins at sunset on the preceding civil date and ends
        at sunset on its own civil date.  If either receipt is missing the
        bucket is unavailable; no neighbouring boundary is substituted.
        """
        if not isinstance(hebrew_date, dates.HebrewDate):
            raise TypeError(
                'hebrew_bucket expects a pyluach.dates.HebrewDate.'
            )
        civil = hebrew_date.to_greg().to_pydate()
        start, start_source = self._sunset(civil - timedelta(days=1))
        end, end_source = self._sunset(civil)
        evidence = (f'start: {start_source}', f'end: {end_source}')
        if start is None or end is None:
            missing = []
            if start is None:
                missing.append(f'sunset {civil - timedelta(days=1)}')
            if end is None:
                missing.append(f'sunset {civil}')
            return Bucket(
                kind='hebrew', label=hebrew_date, start=None, end=None,
                available=False,
                reason='missing boundary: ' + ', '.join(missing),
                boundary_evidence=evidence,
            )
        return Bucket(
            kind='hebrew', label=hebrew_date, start=start, end=end,
            boundary_evidence=evidence,
        )

    def span_bucket(self, start: datetime, end: datetime,
                    label: object = None) -> Bucket:
        """Return a custom half-open bucket, useful for sunset splits."""
        if self._utc(end) <= self._utc(start):
            raise ValueError('A bucket must have a positive interval.')
        return Bucket(
            kind='custom', label=label if label is not None else 'span',
            start=self._local(start), end=self._local(end),
            boundary_evidence=('explicit interval',),
        )

    def _bucket_for_key(self, key, hebrew: bool) -> Bucket:
        if isinstance(key, Bucket):
            return key
        if hebrew:
            if isinstance(key, dates.HebrewDate):
                return self.hebrew_bucket(key)
            if isinstance(key, dates.GregorianDate):
                key = key.to_pydate()
            if _is_date_only(key):
                gregorian = dates.GregorianDate(*key.timetuple()[:3])
                return self.hebrew_bucket(gregorian.to_heb())
            raise TypeError(f'Unsupported Hebrew bucket key: {key!r}')
        if isinstance(key, dates.GregorianDate):
            key = key.to_pydate()
        if _is_date_only(key):
            return self.civil_bucket(key)
        raise TypeError(f'Unsupported civil bucket key: {key!r}')

    def _intersections(self, bucket: Bucket):
        if not bucket.available or bucket.start is None or bucket.end is None:
            return (), ()
        start = self._utc(bucket.start)
        end = self._utc(bucket.end)
        readings = tuple(
            reading for reading in self.readings
            if (self._utc(reading.start) < end
                and start < self._utc(reading.end))
        )
        segments = tuple(
            segment for segment in self.segments
            if (self._utc(segment.start) < end
                and start < self._utc(segment.end))
        )
        return readings, segments

    def _range(self, problem: _Problem, bucket: Bucket,
               constraints=None) -> BucketRange:
        readings, segments = self._intersections(bucket)
        if not bucket.available:
            return BucketRange(
                bucket=bucket, minimum=None, maximum=None, available=False,
                reason=bucket.reason, readings=readings, segments=segments,
                evidence=bucket.boundary_evidence,
            )
        minimum, maximum, min_unbounded, max_unbounded = \
            problem.range_for(bucket, constraints)
        evidence = list(bucket.boundary_evidence)
        for reading in readings:
            evidence.append(
                f'reading {reading.source}: {reading.interval} '
                f'= {reading.total}'
            )
        for segment in segments:
            evidence.append(
                f'segment {segment.source}: {segment.interval} '
                f'= {segment.total}'
            )
        return BucketRange(
            bucket=bucket, minimum=minimum, maximum=maximum, available=True,
            reason='no uniform split is assumed' if (
                any(not reading.uniform for reading in readings)
                and minimum != maximum
            ) else '',
            readings=readings, segments=segments, evidence=tuple(evidence),
            minimum_unbounded=min_unbounded, maximum_unbounded=max_unbounded,
        )

    def ranges(self, civil_dates: Sequence[date] = (),
               hebrew_dates: Sequence[dates.HebrewDate] = (),
               buckets: Sequence[Bucket] = ()) -> List[BucketRange]:
        """Return exact attainable ranges for the requested buckets.

        Each range is subject to all original readings, all quality-control
        segments, and the other requested buckets.  Without an explicit
        uniform reading, an individual bucket can range from zero through
        the total of any reading that covers it.

        ``civil_dates`` accepts ``datetime.date`` or
        ``dates.GregorianDate``.  ``hebrew_dates`` accepts
        ``dates.HebrewDate``, ``dates.GregorianDate``, or ``datetime.date``;
        the latter two mean the Hebrew date of that civil day.
        """
        all_buckets = [
            self._bucket_for_key(day, hebrew=False) for day in civil_dates
        ]
        all_buckets.extend(
            self._bucket_for_key(day, hebrew=True) for day in hebrew_dates
        )
        all_buckets.extend(buckets)
        problem = _Problem(self, all_buckets)
        return [self._range(problem, bucket) for bucket in all_buckets]

    def _add_proposals(
            self, problem: _Problem,
            proposals: Sequence[Tuple[Bucket, Fraction]]):
        for bucket, amount in proposals:
            if (not bucket.available or bucket.start is None
                    or bucket.end is None):
                continue
            i = problem.index[self._utc(bucket.start)]
            j = problem.index[self._utc(bucket.end)]
            kind = 'proposed_hebrew' if bucket.kind == 'hebrew' else (
                'proposed_civil' if bucket.kind == 'civil'
                else 'proposed_bucket'
            )
            problem._add_equality(
                i, j, amount,
                Conflict(
                    kind=kind, source=str(bucket.label), amount=amount,
                    start=bucket.start, end=bucket.end,
                    label=bucket.label,
                    detail='proposed daily report total',
                ),
            )

    def _prepare_check(self, proposals: Sequence[Tuple[Bucket, Fraction]]):
        buckets = [bucket for bucket, _ in proposals]
        problem = _Problem(self, buckets)
        problem.evidence_constraints = tuple(problem.constraints)
        self._add_proposals(problem, proposals)
        return problem

    def _check(self, proposals: Sequence[Tuple[Bucket, Fraction]],
               table_of: Mapping[str, str]):
        missing = []
        for bucket, _ in proposals:
            if not bucket.available and bucket.reason not in missing:
                missing.append(bucket.reason)
        available = [(bucket, amount) for bucket, amount in proposals
                     if bucket.available]
        problem = self._prepare_check(available)
        ranges = tuple(
            self._range(problem, bucket, problem.evidence_constraints)
            for bucket, _ in available
        )
        status = 'feasible'
        conflicts = ()
        conflict_subset = ()
        if not problem.feasible():
            status = 'infeasible'
            conflict_subset = tuple(problem.infeasible_subset())
            conflicts = tuple(item.evidence for item in conflict_subset)
        elif missing:
            status = 'indeterminate'
        table_status = {}
        for kind, name in table_of.items():
            table_items = [item for item in available if item[0].kind == kind]
            absent = any(
                bucket.kind == kind and not bucket.available
                for bucket, _ in proposals
            )
            if absent:
                table_status[name] = 'indeterminate'
            elif not table_items:
                table_status[name] = 'feasible'
            else:
                trial = _Problem(self, [bucket for bucket, _ in table_items])
                self._add_proposals(trial, table_items)
                table_status[name] = (
                    'feasible' if trial.feasible() else 'infeasible'
                )
        return CheckResult(
            status=status,
            civil_status=table_status.get('civil', status),
            hebrew_status=table_status.get('hebrew', status),
            conflicts=conflicts, missing_boundaries=tuple(missing),
            ranges=ranges,
            conflicting_sums=self._conflicting_sums(problem, conflict_subset),
            touched=self._touched(conflict_subset),
        )

    def _touched(
            self, subset: Sequence['_Constraint']
    ) -> Tuple[Conflict, ...]:
        """Return the original readings and segments inside a conflict."""
        result = []
        seen = set()
        windows = []
        for constraint in subset:
            item = constraint.evidence
            if item.start is not None and item.end is not None:
                windows.append((item.start, item.end))
            if item.kind not in ('reading', 'segment', 'uniform_segment'):
                continue
            key = (item.kind, item.source)
            if key in seen:
                continue
            seen.add(key)
            match = self._match_observation(item)
            if match is not None:
                result.append(match)
        for reading in self.readings:
            start = self._utc(reading.start)
            end = self._utc(reading.end)
            if any(
                self._utc(begin) < end and start < self._utc(finish)
                for begin, finish in windows
            ):
                key = ('reading', reading.source)
                if key not in seen:
                    seen.add(key)
                    result.append(self._observation(reading))
        for segment in self.segments:
            start = self._utc(segment.start)
            end = self._utc(segment.end)
            if any(
                self._utc(begin) < end and start < self._utc(finish)
                for begin, finish in windows
            ):
                key = ('segment', segment.source)
                if key not in seen:
                    seen.add(key)
                    result.append(self._observation(segment))
        return tuple(result)

    def _match_observation(self, item: Conflict):
        for reading in self.readings:
            if reading.source == item.source:
                return self._observation(reading)
        for segment in self.segments:
            if segment.source == item.source:
                return self._observation(segment)
        return None

    @staticmethod
    def _observation(observation) -> Conflict:
        kind = 'reading' if isinstance(observation, Reading) else 'segment'
        detail = observation.note or (
            'original reading' if kind == 'reading'
            else 'quality-control segment'
        )
        return Conflict(
            kind=kind, source=observation.source,
            amount=observation.total, start=observation.start,
            end=observation.end, detail=detail,
        )

    @staticmethod
    def _conflicting_sums(problem: '_Problem',
                          subset: Sequence['_Constraint']) -> Tuple[str, ...]:
        """Describe the two incompatible totals in a conflict cycle."""
        if not subset:
            return ()
        positive, negative = problem.certificate(subset)

        def describe(side):
            terms = [
                f'{item.evidence.source}={item.evidence.amount}'
                for item in side
                if item.evidence.kind not in ('nonnegativity', 'uncovered')
            ]
            return ' + '.join(terms) if terms else '0'

        if positive and negative:
            return (f'{describe(positive)} != {describe(negative)}',)
        amounts = sorted({item.evidence.amount for item in subset})
        if len(amounts) < 2:
            return ()
        return (' + '.join(str(item) for item in amounts) + ' incompatible',)

    def check_reports(self, civil_totals: Optional[Mapping] = None,
                      hebrew_totals: Optional[Mapping] = None) -> CheckResult:
        """Check proposed civil and Hebrew daily totals together.

        Parameters
        ----------
        civil_totals : mapping, optional
            Keys may be ``datetime.date``, ``dates.GregorianDate``, or a
            :class:`Bucket`; values are totals.
        hebrew_totals : mapping, optional
            Keys may be ``dates.HebrewDate``, ``datetime.date``, or a
            :class:`Bucket`; values are totals.

        Returns
        -------
        CheckResult
            ``status`` is feasible only when one shared allocation satisfies
            every available proposal.  Missing sunset receipts make the
            affected table indeterminate; the other table can still be
            feasible and deliverable.
        """
        civil = [
            (self._bucket_for_key(key, hebrew=False), _amount(value))
            for key, value in (civil_totals or {}).items()
        ]
        hebrew = [
            (self._bucket_for_key(key, hebrew=True), _amount(value))
            for key, value in (hebrew_totals or {}).items()
        ]
        return self._check(
            civil + hebrew, {'civil': 'civil', 'hebrew': 'hebrew'}
        )

    def check_totals(
            self, totals: Sequence[Tuple[Bucket, Amount]]
    ) -> CheckResult:
        """Check arbitrary bucket totals against the shared allocation."""
        proposals = [(bucket, _amount(amount)) for bucket, amount in totals]
        return self._check(proposals, {})

    def allocate(self, civil_dates: Sequence[date] = (),
                 hebrew_dates: Sequence[dates.HebrewDate] = (),
                 buckets: Sequence[Bucket] = (),
                 civil_totals: Optional[Mapping] = None,
                 hebrew_totals: Optional[Mapping] = None) -> Allocation:
        """Return one shared allocation and both daily tables from it.

        If no dates are supplied, all civil dates touched by the readings and
        all corresponding Hebrew dates with complete sunset receipts are
        reported.  ``civil_totals`` and ``hebrew_totals`` optionally pin
        specific daily totals (for example a pair of reports already accepted
        by :meth:`check_reports`) so the returned allocation is the one that
        realizes them.

        Raises
        ------
        InfeasibleError
            If the pinned totals cannot be realized by one shared allocation,
            or if a pinned Hebrew date has a missing sunset receipt.
        """
        civil = list(civil_dates)
        hebrew = list(hebrew_dates)
        if not civil and not hebrew and not buckets \
                and not civil_totals and not hebrew_totals:
            first = self._local(self.readings[0].start).date()
            last = self._local(self.readings[-1].end).date()
            day = first
            while day <= last:
                civil.append(day)
                day += timedelta(days=1)
            for day in civil:
                hebrew.append(
                    dates.GregorianDate(*day.timetuple()[:3]).to_heb()
                )
        all_buckets = [
            self._bucket_for_key(day, hebrew=False) for day in civil
        ]
        all_buckets.extend(
            self._bucket_for_key(day, hebrew=True) for day in hebrew
        )
        all_buckets.extend(buckets)
        fixed = []
        pinned = [
            (key, amount, False)
            for key, amount in (civil_totals or {}).items()
        ]
        pinned.extend(
            (key, amount, True)
            for key, amount in (hebrew_totals or {}).items()
        )
        for key, amount, is_hebrew in pinned:
            bucket = self._bucket_for_key(key, hebrew=is_hebrew)
            if not bucket.available:
                raise InfeasibleError(CheckResult(
                    status='indeterminate', civil_status='indeterminate',
                    hebrew_status='indeterminate', conflicts=(),
                    missing_boundaries=(bucket.reason,),
                ))
            fixed.append((bucket, _amount(amount)))
            all_buckets.append(bucket)
        seen = set()
        unique = []
        for bucket in all_buckets:
            marker = (bucket.kind, str(bucket.label), bucket.interval)
            if marker not in seen:
                seen.add(marker)
                unique.append(bucket)
        problem = _Problem(self, unique)
        evidence_constraints = tuple(problem.constraints)
        self._add_proposals(problem, fixed)
        if not problem.feasible():
            subset = problem.infeasible_subset()
            raise InfeasibleError(CheckResult(
                status='infeasible', civil_status='infeasible',
                hebrew_status='infeasible',
                conflicts=tuple(item.evidence for item in subset),
                missing_boundaries=(),
                conflicting_sums=self._conflicting_sums(problem, subset),
                touched=self._touched(subset),
            ))
        cumulative = problem.solution()
        atomic = []
        amounts = []
        for k in range(len(problem.cuts) - 1):
            amount = cumulative[k + 1] - cumulative[k]
            amounts.append(amount)
            atomic.append(AllocatedSegment(
                start=problem.cuts[k].astimezone(self.tz),
                end=problem.cuts[k + 1].astimezone(self.tz),
                amount=amount,
                source=self._source_at(problem.cuts[k], problem.cuts[k + 1]),
                evidence=self._segment_evidence(
                    problem.cuts[k], problem.cuts[k + 1]
                ),
            ))

        def allocated(bucket: Bucket) -> AllocatedTotal:
            item = self._range(problem, bucket, evidence_constraints)
            amount = self._bucket_total(bucket, problem.cuts, amounts)
            return AllocatedTotal(
                bucket=bucket, amount=amount, minimum=item.minimum,
                maximum=item.maximum, available=item.available,
                reason=item.reason, evidence=item.evidence,
            )

        totals = []
        seen = set()
        for bucket in unique:
            marker = (bucket.kind, str(bucket.label), bucket.interval)
            if marker in seen:
                continue
            seen.add(marker)
            totals.append(allocated(bucket))
        unavailable = {
            item.bucket.label: item.reason for item in totals
            if item.bucket.kind == 'hebrew' and not item.available
        }
        return Allocation(
            segments=tuple(atomic), totals=tuple(totals),
            unavailable_hebrew=unavailable,
            sources=tuple(reading.source for reading in self.readings),
        )

    def _source_at(self, start: datetime, end: datetime) -> str:
        midpoint = start + (end - start) / 2
        for reading in self.readings:
            if self._utc(reading.start) <= midpoint < self._utc(reading.end):
                return reading.source
        return ''

    def _segment_evidence(self, start: datetime,
                          end: datetime) -> Tuple[str, ...]:
        evidence = []
        for segment in self.segments:
            if (self._utc(segment.start) <= start
                    and end <= self._utc(segment.end)):
                evidence.append(
                    f'segment {segment.source}: {segment.interval} '
                    f'= {segment.total}'
                )
        return tuple(evidence)

    def _bucket_total(self, bucket: Bucket, cuts: Sequence[datetime],
                      amounts: Sequence[Fraction]) -> Optional[Fraction]:
        if not bucket.available or bucket.start is None or bucket.end is None:
            return None
        start = self._utc(bucket.start)
        end = self._utc(bucket.end)
        total = Fraction(0)
        for k, amount in enumerate(amounts):
            if start <= cuts[k] and cuts[k + 1] <= end:
                total += amount
        return total
