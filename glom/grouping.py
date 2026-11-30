"""
Group mode
"""

import random

from boltons.typeutils import make_sentinel

from .core import glom, MODE, SKIP, STOP, TargetRegistry, Path, T, BadSpec, _MISSING


ACC_TREE = make_sentinel('ACC_TREE')
ACC_TREE.__doc__ = """
tree of accumulators for aggregation;
structure roughly corresponds to the result,
but is not 1:1; instead the main purpose is to ensure
data is kept until the Group() finishes executing
"""

CUR_AGG = make_sentinel('CUR_AGG')
CUR_AGG.__doc__ = """
the spec which is currently performing aggregation --
useful for specs that want to work in either "aggregate"
mode, or "spec" mode depending on if they are in Group mode
or not; this sentinel in the Scope allows a spec to decide
if it is "closest" to the Group and so should behave
like an aggregate, or if it is further away and so should
have normal spec behavior.
"""


def target_iter(target, scope):
    iterate = scope[TargetRegistry].get_handler('iterate', target, path=scope[Path])

    try:
        iterator = iterate(target)
    except Exception as e:
        raise TypeError('failed to iterate on instance of type %r at %r (got %r)'
                        % (target.__class__.__name__, Path(*scope[Path]), e))
    return iterator


class Group:
    """supports nesting grouping operations --
    think of a glom-style recursive boltons.iterutils.bucketize

    the "branches" of a Group spec are dicts;
    the leaves are lists, or an Aggregation object
    an Aggregation object is any object that defines the
    method agg(target, accumulator)

    For example, here we get a map of even and odd counts::

    >>> glom(range(10), Group({T % 2: T}))
    {0: 8, 1: 9}

    And here we create a `"bucketized"
    <https://boltons.readthedocs.io/en/latest/iterutils.html#boltons.iterutils.bucketize>`_
    map of even and odd numbers::

    >>> glom(range(10), Group({T % 2: [T]}))
    {0: [0, 2, 4, 6, 8], 1: [1, 3, 5, 7, 9]}

    target is the current target, accumulator is a dict
    maintained by Group mode

    unlike Iter(), Group() converts an iterable target
    into a single result; Iter() converts an iterable
    target into an iterable result

    """
    def __init__(self, spec):
        self.spec = spec

    def glomit(self, target, scope):
        scope[MODE] = GROUP
        scope[CUR_AGG] = None  # reset aggregation tripwire for sub-specs
        scope[ACC_TREE] = {}

        # handle the basecase where the spec stops immediately
        # TODO: something smarter
        if type(self.spec) in (dict, list):
            ret = type(self.spec)()
        else:
            ret = None

        for t in target_iter(target, scope):
            last, ret = ret, scope[glom](t, self.spec, scope)
            if ret is STOP:
                return last
        return ret

    def __repr__(self):
        cn = self.__class__.__name__
        return f'{cn}({self.spec!r})'


def GROUP(target, spec, scope):
    """
    Group mode dispatcher; also sentinel for current mode = group
    """
    recurse = lambda spec: scope[glom](target, spec, scope)
    tree = scope[ACC_TREE]  # current accumulator support structure
    if callable(getattr(spec, "agg", None)):
        return spec.agg(target, tree)
    elif callable(spec):
        return spec(target)
    _spec_type = type(spec)
    if _spec_type not in (dict, list):
        raise BadSpec("Group mode expected dict, list, callable, or"
                      " aggregator, not: %r" % (spec,))
    _spec_id = id(spec)
    try:
        acc = tree[_spec_id]  # current accumulator
    except KeyError:
        acc = tree[_spec_id] = _spec_type()
    if _spec_type is dict:
        done = True
        for keyspec, valspec in spec.items():
            if tree.get(keyspec, None) is STOP:
                continue
            key = recurse(keyspec)
            if key is SKIP:
                done = False  # SKIP means we still want more vals
                continue
            if key is STOP:
                tree[keyspec] = STOP
                continue
            if key not in acc:
                # TODO: guard against key == id(spec)
                tree[key] = {}
            scope[ACC_TREE] = tree[key]
            result = recurse(valspec)
            if result is STOP:
                tree[keyspec] = STOP
                continue
            done = False  # SKIP or returning a value means we still want more vals
            if result is not SKIP:
                acc[key] = result
        if done:
            return STOP
        return acc
    elif _spec_type is list:
        for valspec in spec:
            if type(valspec) is dict:
                # doesn't make sense due to arity mismatch. did you mean [Auto({...})] ?
                raise BadSpec('dicts within lists are not'
                              ' allowed while in Group mode: %r' % spec)
            result = recurse(valspec)
            if result is STOP:
                return STOP
            if result is not SKIP:
                acc.append(result)
        return acc
    raise ValueError(f"{_spec_type} not a valid spec type for Group mode")  # pragma: no cover


class First:
    """
    holds onto the first value

    >>> glom([1, 2, 3], Group(First()))
    1
    """
    __slots__ = ()

    def agg(self, target, tree):
        if self not in tree:
            tree[self] = STOP
            return target
        return STOP

    def __repr__(self):
        return '%s()' % self.__class__.__name__


class Avg:
    """
    takes the numerical average of all values;
    raises exception on non-numeric value

    >>> glom([1, 2, 3], Group(Avg()))
    2.0
    """
    __slots__ = ()

    def agg(self, target, tree):
        try:
            avg_acc = tree[self]
        except KeyError:
            # format is [sum, count]
            avg_acc = tree[self] = [0.0, 0]
        avg_acc[0] += target
        avg_acc[1] += 1
        return avg_acc[0] / avg_acc[1]

    def __repr__(self):
        return '%s()' % self.__class__.__name__


class Max:
    """
    takes the maximum of all values;
    raises exception on values that are not comparable

    >>> glom([1, 2, 3], Group(Max()))
    3
    """
    __slots__ = ()

    def agg(self, target, tree):
        if self not in tree or target > tree[self]:
            tree[self] = target
        return tree[self]

    def __repr__(self):
        return '%s()' % self.__class__.__name__


class Min:
    """
    takes the minimum of all values;
    raises exception on values that are not comparable

    >>> glom([1, 2, 3], Group(Min()))
    1
    """
    __slots__ = ()

    def agg(self, target, tree):
        if self not in tree or target < tree[self]:
            tree[self] = target
        return tree[self]

    def __repr__(self):
        return '%s()' % self.__class__.__name__


class Sample:
    """takes a random sample of the values

    >>> glom([1, 2, 3], Group(Sample(2)))  # doctest: +SKIP
    [1, 3]
    >>> glom(range(5000), Group(Sample(2)))  # doctest: +SKIP
    [272, 2901]

    The advantage of this over :func:`random.sample` is that this can
    take an arbitrarily-sized, potentially-very-long streaming input
    and returns a fixed-size output. Note that this does not stream
    results out, so your streaming input must have finite length.
    """
    __slots__ = ('size',)

    def __init__(self, size):
        self.size = size

    def agg(self, target, tree):
        # simple reservoir sampling scheme
        # https://en.wikipedia.org/wiki/Reservoir_sampling#Simple_algorithm
        if self not in tree:
            tree[self] = [0, []]
        num_seen, sample = tree[self]
        if len(sample) < self.size:
            sample.append(target)
        else:
            pos = random.randint(0, num_seen)
            if pos < self.size:
                sample[pos] = target
        tree[self][0] += 1
        return sample

    def __repr__(self):
        return f'{self.__class__.__name__}({self.size!r})'



class Limit:
    """
    Limits the number of values passed to sub-accumulator

    >>> glom([1, 2, 3], Group(Limit(2)))
    [1, 2]

    To override the default untransformed list output, set the subspec kwarg:

    >>> glom(range(10), Group(Limit(3, subspec={(lambda x: x % 2): [T]})))
    {0: [0, 2], 1: [1]}

    You can even nest Limits in other ``Group`` specs:

    >>> glom(range(10), Group(Limit(5, {(lambda x: x % 2): Limit(2)})))
    {0: [0, 2], 1: [1, 3]}

    """
    __slots__ = ('n', 'subspec')

    def __init__(self, n, subspec=_MISSING):
        if subspec is _MISSING:
            subspec = [T]
        self.n = n
        self.subspec = subspec

    def glomit(self, target, scope):
        if scope[MODE] is not GROUP:
            raise BadSpec("Limit() only valid in Group mode")
        tree = scope[ACC_TREE]  # current accumulator support structure
        if self not in tree:
            tree[self] = [0, {}]
        scope[ACC_TREE] = tree[self][1]
        tree[self][0] += 1
        if tree[self][0] > self.n:
            return STOP
        return scope[glom](target, self.subspec, scope)

    def __repr__(self):
        return f'{self.__class__.__name__}({self.n!r}, {self.subspec!r})'


MISSING_READING = make_sentinel('MISSING_READING')
MISSING_READING.__doc__ = """
sentinel returned by a value spec to mark an explicit missing
measurement; unlike a normal reading, a missing reading terminates
the station's open segment but never starts a new one
"""


def _better_best(best_len, best_start, run_len, run_start):
    # longest run wins; on a tie, the earliest start wins
    if run_len is None:
        return best_len, best_start
    if (best_len is None or run_len > best_len
            or (run_len == best_len
                and (best_start is None or run_start < best_start))):
        return run_len, run_start
    return best_len, best_start


class SegStatsResult:
    """Constant-size, mergeable per-station result of :class:`SegStats`.

    A result holds only head/tail candidates, the open segment (if
    any), the segment straddling the first row (if any), and a fixed
    set of completed-segment statistics. It never retains the raw
    rows, so a month's worth of shards can be merged without
    buffering the month's data.

    Summary attributes:

    - ``segment_count``: number of *completed* segments (the open
      segment is not counted until something terminates it)
    - ``longest_length``: sample count of the longest completed
      segment, or ``0`` when none completed
    - ``longest_start``: start timestamp of the longest segment;
      ties resolve to the earliest start
    - ``segment_max_average``: mean of each completed segment's
      maximum value, or ``None`` when none completed
    - ``open_length`` / ``open_max`` / ``open_start``: the still-open
      segment (``0`` / ``None`` when no segment is open)
    - ``first`` / ``last``: ``(timestamp, value)`` candidates for the
      first and last row seen for the station
    """
    __slots__ = ('max_interval', 'has_rows',
                 'first_ts', 'first_value', 'last_ts', 'last_value',
                 'head_run', 'head_closed', 'tail_run',
                 'seg_count', 'seg_sum_max', 'best_len', 'best_start')

    def __init__(self, max_interval=None):
        self.max_interval = max_interval
        self.has_rows = False
        self.first_ts = self.first_value = None
        self.last_ts = self.last_value = None
        # head_run: the segment containing this shard's first row,
        # frozen to a (length, max_value, start) tuple once it closes;
        # tail_run: the currently open segment, or None
        self.head_run = None
        self.head_closed = False
        self.tail_run = None
        # completed segments other than a (possibly frozen) head_run
        self.seg_count = 0
        self.seg_sum_max = 0.0
        self.best_len = None
        self.best_start = None

    @classmethod
    def empty(cls, max_interval=None):
        return cls(max_interval=max_interval)

    def _fold(self, run):
        run_len, run_max, run_start = run
        self.seg_count += 1
        self.seg_sum_max += run_max
        self.best_len, self.best_start = _better_best(
            self.best_len, self.best_start, run_len, run_start)

    def add_row(self, ts, value, is_missing, is_anomalous):
        """Fold one row already classified for this station."""
        first_row = self.last_ts is None
        if first_row:
            self.has_rows = True
            self.first_ts, self.first_value = ts, value
        gap = (not first_row and self.max_interval is not None
               and (ts - self.last_ts) > self.max_interval)

        run = self.tail_run
        if run is not None and (gap or is_missing or not is_anomalous):
            # a normal reading, an explicit missing reading, or an
            # exceeded interval terminates the open segment; rows from
            # other stations never reach this station's accumulator
            if run is self.head_run:
                self.head_run, self.head_closed = run, True
            else:
                self._fold(run)
            self.tail_run = run = None

        if is_anomalous:
            if run is None:
                run = (1, value, ts)
                self.tail_run = run
                if first_row:
                    self.head_run, self.head_closed = run, False
            else:
                run = (run[0] + 1,
                       value if value > run[1] else run[1],
                       run[2])
                self.tail_run = run
                if self.head_run is not None and not self.head_closed:
                    self.head_run = run

        self.last_ts, self.last_value = ts, value
        return self

    @property
    def first(self):
        if not self.has_rows:
            return None
        return (self.first_ts, self.first_value)

    @property
    def last(self):
        if not self.has_rows:
            return None
        return (self.last_ts, self.last_value)

    @property
    def open_length(self):
        return self.tail_run[0] if self.tail_run is not None else 0

    @property
    def open_max(self):
        return self.tail_run[1] if self.tail_run is not None else None

    @property
    def open_start(self):
        return self.tail_run[2] if self.tail_run is not None else None

    @property
    def segment_count(self):
        return self.seg_count + (1 if self.head_closed else 0)

    @property
    def segment_max_sum(self):
        return self.seg_sum_max + (self.head_run[1] if self.head_closed else 0.0)

    @property
    def segment_max_average(self):
        count = self.segment_count
        if not count:
            return None
        return self.segment_max_sum / count

    @property
    def longest_length(self):
        length, _ = self._longest()
        return length or 0

    @property
    def longest_start(self):
        _, start = self._longest()
        return start

    def _longest(self):
        best_len, best_start = self.best_len, self.best_start
        if self.head_closed:
            best_len, best_start = _better_best(
                best_len, best_start, self.head_run[0], self.head_run[2])
        return best_len, best_start

    def finalize(self):
        """Return a copy with the open segment (if any) closed.

        Shard results keep their trailing segment open so it can join
        the next shard; call this once, after every shard has been
        merged, to count the final segment as completed.
        """
        finalized = self.__class__(max_interval=self.max_interval)
        finalized.has_rows = self.has_rows
        finalized.first_ts, finalized.first_value = self.first_ts, self.first_value
        finalized.last_ts, finalized.last_value = self.last_ts, self.last_value
        finalized.head_run, finalized.head_closed = self.head_run, self.head_closed
        finalized.seg_count = self.seg_count
        finalized.seg_sum_max = self.seg_sum_max
        finalized.best_len, finalized.best_start = self.best_len, self.best_start
        finalized.tail_run = None
        if self.tail_run is not None:
            if self.head_run is not None and not self.head_closed:
                finalized.head_run, finalized.head_closed = self.tail_run, True
            else:
                finalized._fold(self.tail_run)
        return finalized

    @classmethod
    def merge(cls, left, right):
        """Merge two adjacent shard results in time order (left first).

        A shard with no rows for a station (``has_rows`` false) is the
        identity: it never fabricates a missing reading, so an open
        segment survives it untouched. The merge is associative --
        folding shards left or right yields exactly the result of one
        pass over the rows in original order.
        """
        if left is None or not left.has_rows:
            return right if right is not None else cls()
        if right is None or not right.has_rows:
            return left

        merged = cls(max_interval=left.max_interval)
        merged.has_rows = True
        merged.first_ts, merged.first_value = left.first_ts, left.first_value
        merged.last_ts, merged.last_value = right.last_ts, right.last_value

        # the first row of the combined stream is left's first row;
        # its head segment status carries over until boundary logic
        # freezes an still-open head below
        merged.head_run, merged.head_closed = left.head_run, left.head_closed

        merged.seg_count = left.seg_count + right.seg_count
        merged.seg_sum_max = left.seg_sum_max + right.seg_sum_max
        merged.best_len, merged.best_start = _better_best(
            left.best_len, left.best_start,
            right.best_len, right.best_start)

        left_tail = left.tail_run
        right_head = right.head_run
        gap = (left.max_interval is not None
               and (right.first_ts - left.last_ts) > left.max_interval)
        # right's head segment is bridgeable only when it actually
        # starts on right's first row; a shard that opened on a
        # normal/missing row has already terminated left's segment
        right_opens_anomalous = (
            right_head is not None and right_head[2] == right.first_ts)

        left_head_open = (left.head_run is not None and not left.head_closed
                          and left_tail is left.head_run)

        if (left_tail is not None and right_opens_anomalous and not gap):
            # the boundary rows are contiguous anomalous readings, so
            # the two segments join into one
            joined = (left_tail[0] + right_head[0],
                      max(left_tail[1], right_head[1]),
                      left_tail[2])
            if right.head_closed:
                if left_head_open:
                    merged.head_run, merged.head_closed = joined, True
                else:
                    merged._fold(joined)
                merged.tail_run = right.tail_run
            else:
                merged.tail_run = joined
                if left_head_open:
                    merged.head_run, merged.head_closed = joined, False
        else:
            # gap, a normal/missing boundary row, or no segment to join
            if left_tail is not None:
                if left_head_open:
                    merged.head_run, merged.head_closed = left_tail, True
                else:
                    merged._fold(left_tail)
            if right.head_closed:
                merged._fold(right.head_run)
            merged.tail_run = right.tail_run

        return merged

    def __add__(self, other):
        if not isinstance(other, SegStatsResult):
            return NotImplemented
        return self.merge(self, other)

    def _state(self):
        return (self.max_interval, self.has_rows, self.first_ts,
                self.first_value, self.last_ts, self.last_value,
                self.head_run, self.head_closed, self.tail_run,
                self.seg_count, self.seg_sum_max,
                self.best_len, self.best_start)

    def __eq__(self, other):
        if not isinstance(other, SegStatsResult):
            return NotImplemented
        return self._state() == other._state()

    def __repr__(self):
        return ('SegStatsResult(segment_count=%r, longest_length=%r, '
                'longest_start=%r, segment_max_average=%r, '
                'open_length=%r)' % (self.segment_count, self.longest_length,
                                     self.longest_start,
                                     self.segment_max_average,
                                     self.open_length))


class SegStats:
    """Group-mode aggregator tracking runs of over-threshold readings
    per station, with mergeable per-shard state.

    A *segment* is a run of consecutive anomalous readings for one
    station. The next reading for the same station extends the run
    when it is still over *threshold* and no more than *max_interval*
    after the station's previous reading. A normal reading, an
    explicit missing reading (:data:`MISSING_READING`), or an
    exceeded interval terminates the station's open segment; rows
    from other stations have no effect on it.

    Args:

       threshold: value a reading must exceed to be anomalous; a
          constant number, or a glom spec evaluated per row.
       max_interval: maximum allowed timestamp delta between two of
          the station's readings; a larger delta breaks the segment.
       ts: spec for the row timestamp (defaults to ``T['ts']``).
       value: spec for the reading (defaults to ``T['temp']``);
          return :data:`MISSING_READING` to mark an explicit miss.
       missing: marker treated as an explicit missing reading.

    Each segment records its sample count and maximum value. The
    per-station :class:`SegStatsResult` summarizes completed segments
    and can be merged across shards with
    :meth:`SegStatsResult.merge` or :func:`merge_seg_shards`::

        >>> spec = Group({T['station']: SegStats(30, 10)})
        >>> rows = [{'station': 'A', 'ts': 0, 'temp': 35},
        ...         {'station': 'A', 'ts': 1, 'temp': 31},
        ...         {'station': 'A', 'ts': 2, 'temp': MISSING_READING},
        ...         {'station': 'A', 'ts': 3, 'temp': 40},
        ...         {'station': 'A', 'ts': 4, 'temp': 37}]
        >>> res = glom(rows, spec)['A'].finalize()
        >>> res.segment_count, res.longest_length, res.longest_start
        (2, 2, 0)
        >>> res.segment_max_average
        37.5
    """
    __slots__ = ('threshold', 'max_interval', 'ts', 'value', 'missing',
                 '_const_threshold')

    def __init__(self, threshold, max_interval, ts=None, value=None,
                 missing=MISSING_READING):
        if ts is None:
            ts = T['ts']
        if value is None:
            value = T['temp']
        self.threshold = threshold
        self.max_interval = max_interval
        self.ts = ts
        self.value = value
        self.missing = missing
        self._const_threshold = (
            isinstance(threshold, (int, float)) and not isinstance(threshold, bool))

    def glomit(self, target, scope):
        if scope[MODE] is not GROUP:
            raise BadSpec("SegStats() only valid in Group mode")
        tree = scope[ACC_TREE]
        acc = tree.get(self)
        if acc is None:
            acc = tree[self] = SegStatsResult.empty(self.max_interval)

        ts = scope[glom](target, self.ts, scope)
        raw_value = scope[glom](target, self.value, scope)
        if raw_value is self.missing:
            is_missing, is_anomalous = True, False
        else:
            is_missing = False
            if self._const_threshold:
                threshold = self.threshold
            else:
                threshold = scope[glom](target, self.threshold, scope)
            is_anomalous = raw_value > threshold
        acc.add_row(ts, raw_value, is_missing, is_anomalous)
        return acc

    def __repr__(self):
        cn = self.__class__.__name__
        return f'{cn}({self.threshold!r}, {self.max_interval!r})'


def merge_seg_shards(left, right):
    """Merge two station-keyed maps of :class:`SegStatsResult` shards.

    Stations absent from one side contribute an empty result rather
    than a fabricated missing reading, and the union of station keys
    is returned. Associative with :class:`SegStatsResult` semantics,
    so shard files can be folded in any parenthesization::

        >>> spec = Group({T['station']: SegStats(30, 10)})
        >>> shard_one = glom([{'station': 'A', 'ts': 0, 'temp': 35}], spec)
        >>> shard_two = glom([{'station': 'B', 'ts': 0, 'temp': 32}], spec)
        >>> sorted(merge_seg_shards(shard_one, shard_two))
        ['A', 'B']
    """
    left = left or {}
    right = right or {}
    merged = {}
    for station in set(left) | set(right):
        merged[station] = SegStatsResult.merge(
            left.get(station), right.get(station))
    return merged


def finalize_seg_shards(shards):
    """Finalize every station's :class:`SegStatsResult` in a shard map,
    closing each station's still-open segment at end of stream.
    """
    return {station: result.finalize()
            for station, result in (shards or {}).items()}
