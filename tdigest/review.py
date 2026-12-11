"""
Exact review tooling for t-digests that only retained centroid means and counts.

All boundary arithmetic uses :class:`fractions.Fraction`, so open/closed
endpoints never depend on printed float precision. The ordinary float based
``TDigest.percentile`` and ``TDigest.cdf`` entry points are unchanged; this
module adds an exact, cached view of the same piecewise-linear percentile
convention.
"""
from fractions import Fraction


def _fraction(value):
    if isinstance(value, Fraction):
        return value
    return Fraction(value)


class CurveCentroid(object):
    """A centroid participating in the exact percentile curve."""

    __slots__ = ('index', 'mean', 'count', 'raw_mean', 'raw_count')

    def __init__(self, index, mean, count):
        self.index = index
        self.raw_mean = mean
        self.raw_count = count
        self.mean = _fraction(mean)
        self.count = _fraction(count)

    def __eq__(self, other):
        return (
            isinstance(other, CurveCentroid)
            and self.index == other.index
            and self.mean == other.mean
            and self.count == other.count
        )

    def __repr__(self):
        return 'CurveCentroid(index=%d, mean=%s, count=%s)' % (
            self.index, self.mean, self.count)


class CentroidEvidence(object):
    """A centroid that actually generates a level-set piece.

    ``weight`` is the exact interpolation weight on the centroid at the
    solution rank (``None`` for whole intervals).
    """

    __slots__ = ('index', 'mean', 'count', 'weight', 'source')

    def __init__(self, centroid, weight, source=None):
        self.index = centroid.index
        self.mean = centroid.mean
        self.count = centroid.count
        self.weight = weight
        self.source = source

    def __eq__(self, other):
        return (
            isinstance(other, CentroidEvidence)
            and self.index == other.index
            and self.mean == other.mean
            and self.count == other.count
            and self.weight == other.weight
            and self.source == other.source
        )

    def __repr__(self):
        return ('CentroidEvidence(index=%d, mean=%s, count=%s, weight=%s, '
                'source=%r)') % (
            self.index, self.mean, self.count, self.weight, self.source)


class PercentilePart(object):
    """Base class for level-set pieces on the percentile domain."""

    is_point = False
    is_interval = False

    def __init__(self, centroids=None, value=None,
                 rank=None, lower_rank=None, upper_rank=None):
        self.centroids = tuple(centroids or ())
        self.value = value
        self.rank = rank
        self.lower_rank = lower_rank
        self.upper_rank = upper_rank

    def _evidence_key(self):
        return tuple((c.source, c.index, c.mean, c.count, c.weight)
                     for c in self.centroids)


class PercentilePoint(PercentilePart):

    is_point = True

    def __init__(self, percent, rank, centroids=None, value=None):
        super(PercentilePoint, self).__init__(
            centroids, value, rank=_fraction(rank) if rank is not None else None)
        self.percent = _fraction(percent)

    def __eq__(self, other):
        return (
            isinstance(other, PercentilePoint)
            and self.percent == other.percent
            and self.rank == other.rank
            and self.value == other.value
            and self._evidence_key() == other._evidence_key()
        )

    def __repr__(self):
        return 'PercentilePoint(percent=%s, rank=%s, value=%s)' % (
            self.percent, self.rank, self.value)


class PercentileInterval(PercentilePart):

    is_interval = True

    def __init__(self, lower, upper, lower_rank, upper_rank,
                 lower_closed, upper_closed, centroids=None, value=None):
        super(PercentileInterval, self).__init__(
            centroids, value,
            lower_rank=_fraction(lower_rank) if lower_rank is not None else None,
            upper_rank=_fraction(upper_rank) if upper_rank is not None else None)
        self.lower = _fraction(lower)
        self.upper = _fraction(upper)
        self.lower_closed = bool(lower_closed)
        self.upper_closed = bool(upper_closed)

    def __eq__(self, other):
        return (
            isinstance(other, PercentileInterval)
            and self.lower == other.lower
            and self.upper == other.upper
            and self.lower_rank == other.lower_rank
            and self.upper_rank == other.upper_rank
            and self.lower_closed == other.lower_closed
            and self.upper_closed == other.upper_closed
            and self.value == other.value
            and self._evidence_key() == other._evidence_key()
        )

    def __repr__(self):
        left = '[' if self.lower_closed else '('
        right = ']' if self.upper_closed else ')'
        return 'PercentileInterval(%s%s, %s%s, value=%s)' % (
            left, self.lower, self.upper, right, self.value)


def _union_evidence(parts):
    seen = {}
    for part in parts:
        evidence = getattr(part, 'centroids', part)
        for item in evidence:
            key = (item.source, item.index)
            present = seen.get(key)
            if present is None or (present.weight is None
                                   and item.weight is not None):
                seen[key] = item
    return tuple(seen[key] for key in sorted(seen))


def _canonical_parts(parts):
    """Merge adjacent pieces; open shared boundaries stay split."""
    def sort_key(part):
        if part.is_point:
            return (part.percent, 0)
        return (part.lower, 1)

    merged = []
    for part in sorted(parts, key=sort_key):
        if not merged:
            merged.append(part)
            continue
        combined = _try_merge(merged[-1], part)
        if combined is None:
            merged.append(part)
        else:
            merged[-1] = combined
    return tuple(merged)


def _try_merge(left, right):
    if left.is_point and right.is_point:
        if left.percent == right.percent:
            return PercentilePoint(
                left.percent, left.rank,
                _union_evidence((left, right)),
                left.value if left.value == right.value else None)
        return None

    if left.is_point and right.is_interval:
        if left.percent == right.lower and right.lower_closed:
            return PercentileInterval(
                right.lower, right.upper,
                right.lower_rank, right.upper_rank,
                True, right.upper_closed,
                _union_evidence((left, right)),
                left.value if left.value == right.value else None)
        return None

    if left.is_interval and right.is_point:
        if right.percent == left.upper and left.upper_closed:
            return PercentileInterval(
                left.lower, left.upper,
                left.lower_rank, left.upper_rank,
                left.lower_closed, True,
                _union_evidence((left, right)),
                left.value if left.value == right.value else None)
        return None

    if (left.is_interval and right.is_interval
            and left.upper == right.lower):
        if not left.upper_closed or not right.lower_closed:
            return None
        return PercentileInterval(
            left.lower, right.upper,
            left.lower_rank, right.upper_rank,
            left.lower_closed, right.upper_closed,
            _union_evidence((left, right)),
            left.value if left.value == right.value else None)

    return None


class PercentileDomain(object):
    """An immutable union of isolated points and flagged intervals."""

    def __init__(self, parts=()):
        self.parts = _canonical_parts(tuple(parts))

    @classmethod
    def window(cls, lower, upper, lower_closed=True, upper_closed=True):
        lower = _fraction(lower)
        upper = _fraction(upper)
        if lower > upper:
            return cls(())
        if lower == upper:
            if lower_closed and upper_closed:
                return cls((PercentilePoint(lower, None),))
            return cls(())
        return cls((PercentileInterval(
            lower, upper, None, None, lower_closed, upper_closed),))

    @property
    def points(self):
        return tuple(part for part in self.parts if part.is_point)

    @property
    def intervals(self):
        return tuple(part for part in self.parts if part.is_interval)

    def __bool__(self):
        return bool(self.parts)

    __nonzero__ = __bool__

    def __len__(self):
        return len(self.parts)

    def __iter__(self):
        return iter(self.parts)

    def __eq__(self, other):
        return isinstance(other, PercentileDomain) and self.parts == other.parts

    def __repr__(self):
        return 'PercentileDomain(%r)' % (self.parts,)

    def __contains__(self, percent):
        percent = _fraction(percent)
        for part in self.parts:
            if part.is_point:
                if part.percent == percent:
                    return True
                continue
            if part.lower < percent < part.upper:
                return True
            if percent == part.lower and part.lower_closed:
                return True
            if percent == part.upper and part.upper_closed:
                return True
        return False

    def intersection(self, other):
        parts = []
        for left in self.parts:
            for right in other.parts:
                parts.extend(_overlap_parts(left, right))
        return PercentileDomain(parts)


def _point_in_interval(point, interval):
    if interval.lower < point.percent < interval.upper:
        return True
    if point.percent == interval.lower:
        return interval.lower_closed
    if point.percent == interval.upper:
        return interval.upper_closed
    return False


def _encode_truth_runs(events, point_truth, gap_truth,
                       point_builder, interval_builder):
    """Run-length encode truth values into isolated points and intervals."""
    parts = []
    index = 0
    while index < len(events):
        if index < len(gap_truth) and gap_truth[index]:
            end_index = index
            while end_index < len(gap_truth) and gap_truth[end_index]:
                end_index += 1
            parts.append(interval_builder(
                index, end_index,
                point_truth[index], point_truth[end_index]))
            index = end_index
            continue
        if point_truth[index]:
            parts.append(point_builder(index))
        index += 1
    return parts


def _overlap_parts(left, right):
    evidence = _union_evidence((left, right))
    if left.is_point and right.is_point:
        if left.percent == right.percent:
            return [PercentilePoint(
                left.percent, None, evidence,
                left.value if left.value == right.value else None)]
        return []

    if left.is_point and right.is_interval:
        if _point_in_interval(left, right):
            return [PercentilePoint(left.percent, None, evidence, left.value)]
        return []

    if left.is_interval and right.is_point:
        if _point_in_interval(right, left):
            return [PercentilePoint(right.percent, None, evidence, right.value)]
        return []

    lower = max(left.lower, right.lower)
    upper = min(left.upper, right.upper)
    if lower > upper:
        return []

    lower_closed = (
        (left.lower_closed if lower == left.lower else True)
        and (right.lower_closed if lower == right.lower else True))
    upper_closed = (
        (left.upper_closed if upper == left.upper else True)
        and (right.upper_closed if upper == right.upper else True))

    if lower == upper:
        if lower_closed and upper_closed:
            return [PercentilePoint(lower, None, evidence)]
        return []

    return [PercentileInterval(
        lower, upper, None, None,
        lower_closed, upper_closed, evidence,
        left.value if left.value == right.value else None)]


class RankSegment(object):
    """A piece of the percentile curve in cumulative-count (rank) units."""

    __slots__ = ('start', 'end', 'value_start', 'value_end',
                 'centroids', 'start_closed', 'end_closed')

    def __init__(self, start, end, value_start, value_end, centroids,
                 start_closed=True, end_closed=True):
        self.start = _fraction(start)
        self.end = _fraction(end)
        self.value_start = _fraction(value_start)
        self.value_end = _fraction(value_end)
        self.centroids = tuple(centroids)
        self.start_closed = bool(start_closed)
        self.end_closed = bool(end_closed)

    @property
    def is_flat(self):
        return self.value_start == self.value_end

    def value_at(self, rank):
        rank = _fraction(rank)
        if self.is_flat:
            return self.value_start
        span = self.end - self.start
        position = (rank - self.start) / span
        return self.value_start + position * (self.value_end - self.value_start)

    def rank_of(self, value):
        value = _fraction(value)
        if self.is_flat:
            return self.start if value == self.value_start else None
        if value < min(self.value_start, self.value_end):
            return None
        if value > max(self.value_start, self.value_end):
            return None
        span = self.end - self.start
        rank = self.start + (value - self.value_start) * span / (
            self.value_end - self.value_start)
        if self.start <= rank <= self.end:
            return rank
        return None


class PercentileCurve(object):
    """Exact piecewise-linear percentile curve of one digest.

    ``centroids`` is an ordered sequence of ``(mean, count)`` pairs. The
    construction is linear in the number of centroids and is cached on the
    owning :class:`TDigest`, so serving additional work orders never re-reads
    the centroid store and never scans a percentile grid.
    """

    _anonymous_sources = 0

    def __init__(self, centroids, source=None):
        entries = tuple(
            CurveCentroid(index, mean, count)
            for index, (mean, count) in enumerate(centroids))
        if not entries:
            raise ValueError('cannot review an empty t-digest')
        if source is None:
            source = 'curve-%d' % PercentileCurve._anonymous_sources
            PercentileCurve._anonymous_sources += 1
        self.source = source
        self.centroids = entries
        self.n = sum((centroid.count for centroid in entries), Fraction(0))
        self.knots = self._build_knots(entries)
        self.segments = self._build_segments(entries)

    @staticmethod
    def _build_knots(entries):
        cumulative = Fraction(0)
        knots = []
        for centroid in entries:
            knots.append((cumulative + centroid.count / 2, centroid.mean))
            cumulative += centroid.count
        return tuple(knots)

    def _build_segments(self, entries):
        if len(entries) == 1:
            only = entries[0]
            return [RankSegment(0, self.n, only.mean, only.mean, entries)]

        segments = []
        first_rank, first_mean = self.knots[0]
        second_rank, second_mean = self.knots[1]
        head_slope = ((second_mean - first_mean)
                      / (second_rank - first_rank))
        head_value_at_zero = first_mean - head_slope * first_rank
        segments.append(RankSegment(
            0, second_rank, head_value_at_zero, second_mean,
            (entries[0], entries[1]),
            start_closed=False, end_closed=True))

        for index in range(1, len(self.knots) - 1):
            left_rank, left_mean = self.knots[index]
            right_rank, right_mean = self.knots[index + 1]
            segments.append(RankSegment(
                left_rank, right_rank, left_mean, right_mean,
                (entries[index], entries[index + 1])))

        last_rank, last_mean = self.knots[-1]
        segments.append(RankSegment(
            last_rank, self.n, last_mean, last_mean,
            (entries[-1],)))
        return segments

    def rank_to_percent(self, rank):
        return _fraction(rank) * 100 / self.n

    def percent_to_rank(self, percent):
        return _fraction(percent) * self.n / 100

    def breakpoints(self):
        """Percentile breakpoints, including 0 and 100."""
        events = {Fraction(0), Fraction(100)}
        for rank, _ in self.knots:
            events.add(self.rank_to_percent(rank))
        return events

    def _segment_at(self, rank):
        rank = _fraction(rank)
        for segment in self.segments:
            if segment.start < rank < segment.end:
                return segment
            if rank == segment.start and segment.start_closed:
                return segment
            if rank == segment.end and segment.end_closed:
                return segment
        return self.segments[0]

    def value_at_rank(self, rank):
        """Exact value of the percentile curve at a cumulative-count rank."""
        rank = _fraction(rank)
        if len(self.centroids) == 1:
            return self.centroids[0].mean
        if rank == 0:
            return self.centroids[0].mean
        tail = self.segments[-1]
        if rank >= tail.start:
            return tail.value_start
        for segment in self.segments:
            if segment.start <= rank <= segment.end:
                return segment.value_at(rank)
        return segment.value_at(rank)

    def value_at_percent(self, percent):
        return self.value_at_rank(self.percent_to_rank(percent))

    def _evidence_at(self, rank):
        rank = _fraction(rank)
        if rank == 0 and len(self.centroids) > 1:
            return (CentroidEvidence(self.centroids[0], Fraction(1),
                                     self.source),)
        segment = self._segment_at(rank)
        if segment.is_flat or segment.start == segment.end:
            return tuple(CentroidEvidence(centroid, None, self.source)
                         for centroid in segment.centroids)
        span = segment.end - segment.start
        left_weight = (segment.end - rank) / span
        right_weight = (rank - segment.start) / span
        left, right = segment.centroids
        return (CentroidEvidence(left, left_weight, self.source),
                CentroidEvidence(right, right_weight, self.source))

    def _interval_evidence(self, lower_rank, upper_rank):
        seen = {}
        for segment in self.segments:
            if segment.end < lower_rank or segment.start > upper_rank:
                continue
            for centroid in segment.centroids:
                seen.setdefault(
                    (self.source, centroid.index),
                    CentroidEvidence(centroid, None, self.source))
        return tuple(seen[key] for key in sorted(seen))

    def _solve_rank_domain(self, predicate, boundary_values=()):
        events = {Fraction(0), self.n}
        for rank, _ in self.knots:
            events.add(rank)
        for segment in self.segments:
            for boundary in boundary_values:
                rank = segment.rank_of(boundary)
                if rank is not None and segment.start < rank < segment.end:
                    events.add(rank)
        events = sorted(events)

        point_truth = [predicate(self.value_at_rank(rank))
                       for rank in events]
        gap_truth = []
        for left_rank, right_rank in zip(events[:-1], events[1:]):
            middle = (left_rank + right_rank) / 2
            gap_truth.append(predicate(self.value_at_rank(middle)))

        def build_point(index):
            rank = events[index]
            return PercentilePoint(
                self.rank_to_percent(rank), rank,
                self._evidence_at(rank), self.value_at_rank(rank))

        def build_interval(start_index, end_index,
                           start_closed, end_closed):
            start_rank = events[start_index]
            end_rank = events[end_index]
            return PercentileInterval(
                self.rank_to_percent(start_rank),
                self.rank_to_percent(end_rank),
                start_rank, end_rank,
                start_closed, end_closed,
                self._interval_evidence(start_rank, end_rank))

        return PercentileDomain(_encode_truth_runs(
            events, point_truth, gap_truth,
            build_point, build_interval))

    def invert(self, value):
        """All percentiles at which the curve equals ``value``.

        Returns a :class:`PercentileDomain` of isolated points and closed
        intervals, each carrying the centroid evidence that produces it.
        """
        value = _fraction(value)
        domain = self._solve_rank_domain(
            lambda candidate: candidate == value, (value,))
        annotated = []
        for part in domain.parts:
            if part.is_interval:
                annotated.append(PercentileInterval(
                    part.lower, part.upper,
                    part.lower_rank, part.upper_rank,
                    part.lower_closed, part.upper_closed,
                    part.centroids, value))
            else:
                annotated.append(part)
        return PercentileDomain(annotated)

    def domain_for_values(self, low=None, high=None,
                          low_closed=True, high_closed=True):
        """Percentiles whose curve value lies in a (possibly open) value range."""
        low = None if low is None else _fraction(low)
        high = None if high is None else _fraction(high)
        boundaries = tuple(
            bound for bound in (low, high) if bound is not None)

        def predicate(value):
            if low is not None:
                if value < low or (not low_closed and value == low):
                    return False
            if high is not None:
                if value > high or (not high_closed and value == high):
                    return False
            return True

        return self._solve_rank_domain(predicate, boundaries)

    _RELATIONS = {
        '<': lambda difference: difference < 0,
        '<=': lambda difference: difference <= 0,
        '>': lambda difference: difference > 0,
        '>=': lambda difference: difference >= 0,
        '==': lambda difference: difference == 0,
        '!=': lambda difference: difference != 0,
    }

    def compare(self, other, relation):
        """Percentiles where ``f_self(p) relation f_other(p)`` holds."""
        if relation not in self._RELATIONS:
            raise ValueError('unsupported relation: %s' % relation)
        predicate = self._RELATIONS[relation]

        events = set(self.breakpoints())
        events.update(other.breakpoints())
        ordered = sorted(events)
        for left, right in zip(ordered[:-1], ordered[1:]):
            root = self._difference_root(other, left, right)
            if root is not None and left < root < right:
                events.add(root)
        events = sorted(events)

        point_truth = [
            predicate(self.value_at_percent(percent)
                      - other.value_at_percent(percent))
            for percent in events]
        gap_truth = []
        for left, right in zip(events[:-1], events[1:]):
            middle = (left + right) / 2
            difference = (self.value_at_percent(middle)
                          - other.value_at_percent(middle))
            if difference == 0:
                third = left + (right - left) / 3
                difference = (self.value_at_percent(third)
                              - other.value_at_percent(third))
            gap_truth.append(predicate(difference))

        def build_point(index):
            percent = events[index]
            evidence = _union_evidence((
                self._evidence_at(self.percent_to_rank(percent)),
                other._evidence_at(other.percent_to_rank(percent))))
            return PercentilePoint(percent, None, evidence)

        def build_interval(start_index, end_index,
                           start_closed, end_closed):
            start_percent = events[start_index]
            end_percent = events[end_index]
            evidence = _union_evidence((
                self._interval_evidence(
                    self.percent_to_rank(start_percent),
                    self.percent_to_rank(end_percent)),
                other._interval_evidence(
                    other.percent_to_rank(start_percent),
                    other.percent_to_rank(end_percent))))
            return PercentileInterval(
                start_percent, end_percent, None, None,
                start_closed, end_closed, evidence)

        return PercentileDomain(_encode_truth_runs(
            events, point_truth, gap_truth,
            build_point, build_interval))

    def _difference_root(self, other, left, right):
        left_value = (self.value_at_percent(left)
                      - other.value_at_percent(left))
        right_value = (self.value_at_percent(right)
                       - other.value_at_percent(right))
        if left_value == right_value:
            if left_value == 0:
                return left
            return None
        if (left_value < 0 < right_value) or (right_value < 0 < left_value):
            return left + (right - left) * (-left_value) / (
                right_value - left_value)
        return None


class PublishGroup(object):
    """One feasible paired publication of two digests.

    Iterating yields ``(a_percentile, directed_gap)`` where the gap is
    ``b_percentile - a_percentile`` in percentage points. Point pieces
    collapse to plain :class:`Fraction` values.
    """

    def __init__(self, a_part, b_part, gap_lower, gap_upper,
                 gap_lower_closed, gap_upper_closed):
        self.a_part = a_part
        self.b_part = b_part
        self.gap_lower = _fraction(gap_lower)
        self.gap_upper = _fraction(gap_upper)
        self.gap_lower_closed = bool(gap_lower_closed)
        self.gap_upper_closed = bool(gap_upper_closed)

    @property
    def a_percentile(self):
        if self.a_part.is_point:
            return self.a_part.percent
        return self.a_part

    @property
    def b_percentile(self):
        if self.b_part.is_point:
            return self.b_part.percent
        return self.b_part

    @property
    def gap(self):
        if self.gap_lower == self.gap_upper:
            return self.gap_lower
        return PercentileInterval(
            self.gap_lower, self.gap_upper, None, None,
            self.gap_lower_closed, self.gap_upper_closed)

    def __iter__(self):
        yield self.a_percentile
        yield self.gap

    def __eq__(self, other):
        if isinstance(other, PublishGroup):
            other = tuple(other)
        if isinstance(other, tuple):
            return tuple(self) == other
        return NotImplemented

    def __repr__(self):
        return 'PublishGroup(a=%r, b=%r, gap=%s)' % (
            self.a_percentile, self.b_percentile, self.gap)


def _part_bounds(part):
    if part.is_point:
        return part.percent, part.percent, True, True
    return (part.lower, part.upper,
            part.lower_closed, part.upper_closed)


def shift_publish_groups(a_curve, b_curve, window, b_value,
                         max_offset, strict=False):
    """Solve a directional shift work order.

    Constraints: ``a`` percentile inside ``window``; ``b`` curve fixed at
    ``b_value``; ``f_a <= f_b`` (or strict ``<``); ``p_b >= p_a``; and
    ``p_b - p_a <= max_offset`` percentage points. Returns feasible
    :class:`PublishGroup` objects, each iterable as ``(p_a, directed_gap)``.
    """
    b_value = _fraction(b_value)
    cap = _fraction(max_offset)
    a_domain = a_curve.domain_for_values(
        high=b_value, high_closed=not strict)
    a_domain = a_domain.intersection(
        PercentileDomain.window(_fraction(window[0]), _fraction(window[1])))
    b_domain = b_curve.invert(b_value)

    groups = []
    for a_part in a_domain:
        for b_part in b_domain:
            group = _feasible_cell(a_part, b_part, cap)
            if group is not None:
                groups.append(group)
    return groups


def _feasible_cell(a_part, b_part, cap):
    a_low, a_high, a_low_closed, a_high_closed = _part_bounds(a_part)
    b_low, b_high, b_low_closed, b_high_closed = _part_bounds(b_part)

    shifted_low = b_low - cap
    lower = max(a_low, shifted_low)
    upper = min(a_high, b_high)
    if lower > upper:
        return None

    if lower == shifted_low:
        lower_closed = b_low_closed
    else:
        lower_closed = a_low_closed
    if lower == a_low and lower == shifted_low:
        lower_closed = a_low_closed and b_low_closed
    upper_closed = a_high_closed and b_high_closed
    if lower == upper and not (lower_closed and upper_closed):
        return None

    if lower == upper:
        a_cell = PercentilePoint(
            lower, None, _union_evidence((a_part,)))
    else:
        a_cell = PercentileInterval(
            lower, upper, None, None, lower_closed, upper_closed,
            _union_evidence((a_part,)))

    b_cell_lower = max(b_low, lower)
    b_cell_upper = min(b_high, upper + cap)
    if b_cell_lower == b_cell_upper:
        b_cell = PercentilePoint(
            b_cell_lower, None, _union_evidence((b_part,)))
    else:
        b_cell = PercentileInterval(
            b_cell_lower, b_cell_upper, None, None,
            b_low_closed, b_high_closed,
            _union_evidence((b_part,)))

    gap_minimum = max(Fraction(0), b_low - a_high)
    gap_maximum = min(cap, b_high - a_low)
    gap_min_closed = True
    if gap_minimum == b_low - a_high and gap_minimum != 0:
        gap_min_closed = b_low_closed and a_high_closed
    gap_max_closed = True
    if gap_maximum == b_high - a_low and gap_maximum != cap:
        gap_max_closed = b_high_closed and a_low_closed
    return PublishGroup(
        a_cell, b_cell, gap_minimum, gap_maximum,
        gap_min_closed, gap_max_closed)


def _constraint_domain(curve, value, value_range, closed):
    if value is not None:
        return curve.invert(_fraction(value))
    if value_range is not None:
        low, high = value_range
        return curve.domain_for_values(
            _fraction(low), _fraction(high), closed[0], closed[1])
    return PercentileDomain.window(0, 100)


def joint_publish_domain(a_curve, b_curve,
                         a_value=None, a_range=None,
                         b_value=None, b_range=None,
                         a_closed=(True, True), b_closed=(True, True)):
    """Percentiles jointly publishable under per-side value constraints.

    Both digests publish the same percentile; each side is restricted either
    to an exact value or a (possibly open) value range. Total counts need not
    match because comparison happens on the shared 0-100 percentile domain.
    """
    a_domain = _constraint_domain(
        a_curve, a_value, a_range, a_closed)
    b_domain = _constraint_domain(
        b_curve, b_value, b_range, b_closed)
    return a_domain.intersection(b_domain)
