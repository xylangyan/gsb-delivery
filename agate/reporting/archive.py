"""
Compressed, versioned archives for traceable percentile reports.

An archive is stored as compressed segments rather than individual readings.
Each :class:`Segment` covers an inclusive range of original indices for one
source, carries one revision identifier and one constant reading (a segment
whose reading is ``None`` is entirely null; nulls still occupy original
indices).

Versions are immutable. A new version is issued from an existing one by a
mapping order (backup records are matched to master records and then only the
master record counts) or a correction order (the reading and revision at one
original index are replaced; the index itself never changes).

Every inspection of a raw record, compressed segment or index entry is counted
by :class:`ArchiveStore` through :meth:`ArchiveStore.reset_reads` and
:attr:`ArchiveStore.reads`, including items served from cache. Range summaries
are read as whole items. A persistent order-statistics tree keeps both issuing
an order and re-opening a percentile within a logarithmic number of reads.
"""

import random
from bisect import bisect_left, bisect_right

from agate.aggregations.percentiles import (
    CDF_RULE, LEGACY_CDF_RULE, _legacy_percentile_ranks, percentile_ranks,
)
from agate.columns import null_handler
from agate.reporting.provenance import Origin, PercentileResult

#: Maximum number of items that may be inspected in one issue or query.
DEFAULT_READ_LIMIT = 1024

#: Maximum number of current segments one order may touch across both sides.
MAX_SEGMENTS_PER_ORDER = 8


class ReadLimitExceeded(Exception):
    """
    Raised when an operation inspects more than its budget of stored items.
    """


class Segment:
    """
    One compressed segment: a constant reading over an inclusive index range.

    :param source:
        Archive identifier, such as ``'A'``.
    :param start:
        First one-based original index covered by the segment.
    :param end:
        Last one-based original index covered by the segment.
    :param revision:
        Revision identifier for the whole segment.
    :param reading:
        The constant reading. ``None`` means every index in the segment is null.
    """
    __slots__ = ('source', 'start', 'end', 'revision', 'reading')

    def __init__(self, source, start, end, revision, reading):
        if end < start:
            raise ValueError('Segment end must not be before start.')

        self.source = source
        self.start = start
        self.end = end
        self.revision = revision
        self.reading = reading

    @property
    def length(self):
        return self.end - self.start + 1

    @property
    def valid_count(self):
        return 0 if self.reading is None else self.length

    def contains(self, index):
        return self.start <= index <= self.end

    def split_at(self, index, reading, revision):
        """
        Return the segments produced by correcting one index in this segment.

        The corrected index keeps its place; neighboring indices keep their
        original revision and reading.
        """
        pieces = []

        if index > self.start:
            pieces.append(Segment(self.source, self.start, index - 1, self.revision, self.reading))

        pieces.append(Segment(self.source, index, index, revision, reading))

        if index < self.end:
            pieces.append(Segment(self.source, index + 1, self.end, self.revision, self.reading))

        return pieces

    def __eq__(self, other):
        if not isinstance(other, Segment):
            return NotImplemented

        return all(getattr(self, name) == getattr(other, name) for name in self.__slots__)

    def __repr__(self):
        return (
            f'Segment({self.source!r}, {self.start!r}, {self.end!r}, '
            f'{self.revision!r}, {self.reading!r})'
        )


class MappingEntry:
    """
    One backup-to-master correspondence.

    The correspondence only covers the explicitly named master *revision*;
    it stops applying once that master index is corrected.
    """
    __slots__ = ('b_index', 'a_index', 'revision')

    def __init__(self, b_index, a_index, revision):
        self.b_index = b_index
        self.a_index = a_index
        self.revision = revision

    def __eq__(self, other):
        if not isinstance(other, MappingEntry):
            return NotImplemented

        return all(getattr(self, name) == getattr(other, name) for name in self.__slots__)

    def __repr__(self):
        return f'MappingEntry({self.b_index!r}, {self.a_index!r}, {self.revision!r})'


class Correction:
    """
    A correction order: replace reading and revision at one original index.
    """
    __slots__ = ('source', 'index', 'reading', 'revision')

    def __init__(self, source, index, reading, revision):
        self.source = source
        self.index = index
        self.reading = reading
        self.revision = revision

    def __repr__(self):
        return (
            f'Correction({self.source!r}, {self.index!r}, '
            f'{self.reading!r}, {self.revision!r})'
        )


class _ValueNode:
    """
    Persistent treap node: one distinct reading value with its segments.

    ``entries`` holds ``(source, segment, count)`` tuples in tie-sort order
    (source number, then segment start). ``cumulative`` mirrors the running
    count across those entries so a rank can be found by binary search.
    """
    __slots__ = ('value', 'entries', 'cumulative', 'node_count', 'priority', 'left', 'right', 'tree_count')

    def __init__(self, value, entries, priority, left=None, right=None):
        self.value = value
        self.entries = tuple(entries)
        self.priority = priority
        self.left = left
        self.right = right
        self._pull()

    def _pull(self):
        counts = [entry[2] for entry in self.entries]
        cumulative = []
        total = 0

        for count in counts:
            total += count
            cumulative.append(total)

        self.cumulative = tuple(cumulative)
        self.node_count = total
        self.tree_count = total + _count(self.left) + _count(self.right)


def _count(node):
    return node.tree_count if node is not None else 0


class _OrderStatTree:
    """
    Persistent randomized treap keyed by reading value.

    Every mutation returns a new root; roots retained by older versions stay
    valid. Each node or entry touched is reported through the charge callback
    as one inspected index item.
    """
    def __init__(self, charge):
        self._charge = charge

    def total(self, root):
        return _count(root)

    def upsert_entry(self, root, value, entry, source_rank):
        if root is None:
            return _ValueNode(value, [entry], random.random())

        self._charge()

        if value == root.value:
            entries = [item for item in root.entries if not _same_segment(item[1], entry[1])]
            entries.append(entry)
            entries.sort(key=lambda item: (source_rank(item[0]), item[1].start))
            node = _ValueNode(value, entries, root.priority, root.left, root.right)
            return node

        if null_safe_lt(value, root.value):
            left = self.upsert_entry(root.left, value, entry, source_rank)
            node = _ValueNode(root.value, root.entries, root.priority, left, root.right)

            if left.priority > node.priority:
                return self._rotate_right(node)

            return node

        right = self.upsert_entry(root.right, value, entry, source_rank)
        node = _ValueNode(root.value, root.entries, root.priority, root.left, right)

        if right.priority > node.priority:
            return self._rotate_left(node)

        return node

    def remove_segment(self, root, segment):
        if root is None:
            return None

        self._charge()

        if segment.reading == root.value:
            entries = [item for item in root.entries if not _same_segment(item[1], segment)]

            if not entries:
                return self._merge(root.left, root.right)

            return _ValueNode(root.value, entries, root.priority, root.left, root.right)

        if null_safe_lt(segment.reading, root.value):
            left = self.remove_segment(root.left, segment)
            return _ValueNode(root.value, root.entries, root.priority, left, root.right)

        right = self.remove_segment(root.right, segment)
        return _ValueNode(root.value, root.entries, root.priority, root.left, right)

    def locate(self, root, rank):
        """
        Return ``(source, segment, offset_within_segment)`` for a valid rank.
        """
        node = root

        while node is not None:
            self._charge()

            left_count = _count(node.left)

            if rank <= left_count:
                node = node.left
                continue

            if rank <= left_count + node.node_count:
                offset = rank - left_count
                return self._locate_entry(node, offset)

            rank -= left_count + node.node_count
            node = node.right

        raise RuntimeError('Rank could not be located in the value index.')

    def _locate_entry(self, node, offset):
        low, high = 0, len(node.cumulative) - 1

        while low < high:
            mid = (low + high) // 2
            self._charge()

            if node.cumulative[mid] < offset:
                low = mid + 1
            else:
                high = mid

        self._charge()

        previous = node.cumulative[low - 1] if low else 0
        source, segment, _ = node.entries[low]
        within = offset - previous

        return source, segment, within

    def _merge(self, left, right):
        if left is None:
            return right

        if right is None:
            return left

        self._charge()

        if left.priority > right.priority:
            return _ValueNode(left.value, left.entries, left.priority, left.left, self._merge(left.right, right))

        return _ValueNode(right.value, right.entries, right.priority, self._merge(left, right.left), right.right)

    def _rotate_right(self, node):
        left = node.left
        return _ValueNode(left.value, left.entries, left.priority, left.left,
                          _ValueNode(node.value, node.entries, node.priority, left.right, node.right))

    def _rotate_left(self, node):
        right = node.right
        return _ValueNode(right.value, right.entries, right.priority,
                          _ValueNode(node.value, node.entries, node.priority, node.left, right.left), right.right)


def _same_segment(left, right):
    return (
        left.source == right.source
        and left.start == right.start
        and left.end == right.end
    )


def null_safe_lt(left, right):
    return null_handler(left) < null_handler(right)


class Version:
    """
    An immutable, queryable state of the two archives.
    """
    def __init__(self, version_id, parent_id, source_order, segments, mappings, corrections,
                 suppressed, tree_root, starts, rule=CDF_RULE, ordering=None):
        self.version_id = version_id
        self.parent_id = parent_id
        self.source_order = tuple(source_order)
        self.segments = segments
        self.mappings = tuple(mappings)
        self.corrections = tuple(corrections)
        self.suppressed = frozenset(suppressed)
        self.suppressed_sorted = tuple(sorted(suppressed))
        self.tree_root = tree_root
        self._starts = starts
        self.rule = rule
        self.ordering = ordering

    def source_rank(self, source):
        return self.source_order.index(source)


class ArchiveStore:
    """
    Holds every version of a pair of compressed archives.

    :param read_limit:
        Per-scenario budget for inspected raw records, segments and index
        entries. Cached items count toward the budget.
    """
    def __init__(self, read_limit=DEFAULT_READ_LIMIT):
        self.read_limit = read_limit
        self.reads = 0
        self.versions = {}
        self._enforce_budget = True
        self._tree = _OrderStatTree(self._charge)

    def reset_reads(self):
        """
        Start a new read-budget scenario.

        Call this before issuing an order (the issue plus the first percentile
        return share one budget) or before re-opening a version for a query.
        """
        self.reads = 0

    def begin_operation(self):
        self.reset_reads()

    def _charge(self, amount=1):
        self.reads += amount

        if self._enforce_budget and self.reads > self.read_limit:
            raise ReadLimitExceeded(
                f'Read budget of {self.read_limit} exceeded at {self.reads} inspected items.'
            )

    def _read_segment(self, segment):
        self._charge()
        return segment

    def create_initial_version(self, segments_by_source, version_id='v0',
                               rule=CDF_RULE, ordering=None):
        """
        Build the first version. The initial build is allowed one full pass
        over every segment; the read counter resets afterwards.
        """
        self.reset_reads()
        self._enforce_budget = False

        source_order = tuple(segments_by_source.keys())
        segments = {}
        starts = {}

        for source in source_order:
            source_segments = tuple(sorted(segments_by_source[source], key=lambda segment: segment.start))
            self._validate_ranges(source, source_segments)

            for segment in source_segments:
                self._read_segment(segment)

            segments[source] = source_segments
            starts[source] = tuple(segment.start for segment in source_segments)

        root = None
        rank_lookup = {source: rank for rank, source in enumerate(source_order)}

        for source in source_order:
            for segment in segments[source]:
                if segment.reading is None:
                    continue

                root = self._tree.upsert_entry(
                    root, segment.reading,
                    (source, segment, segment.valid_count),
                    rank_lookup.__getitem__,
                )

        version = Version(
            version_id, None, source_order, segments, (), (), frozenset(),
            root, starts, rule, ordering,
        )
        self.versions[version_id] = version
        self._enforce_budget = True
        self.reset_reads()

        return version

    def issue_mapping(self, parent_id, entries, version_id):
        """
        Issue a mapping order from an existing version.

        Each backup index may correspond to at most one master index and vice
        versa. The master revisions named must be current. After the order
        takes effect, matched backup records no longer count; only the master
        records do.
        """
        parent = self.versions[parent_id]
        master = parent.source_order[0]
        backup = parent.source_order[1]

        mappings = list(parent.mappings)
        covered_b = {entry.b_index for entry in mappings}
        covered_a = {entry.a_index for entry in mappings}
        touched_segments = set()

        for entry in entries:
            if entry.b_index in covered_b or entry.a_index in covered_a:
                raise ValueError('Each backup index and master index may take part in at most one correspondence.')

            master_segment = self._segment_at(parent, master, entry.a_index)
            backup_segment = self._segment_at(parent, backup, entry.b_index)
            touched_segments.add(id(master_segment))
            touched_segments.add(id(backup_segment))

            if master_segment.revision != entry.revision:
                raise ValueError(
                    f'Mapping names revision {entry.revision!r} but master index {entry.a_index} '
                    f'is at revision {master_segment.revision!r}.'
                )

            covered_b.add(entry.b_index)
            covered_a.add(entry.a_index)
            mappings.append(entry)

        if len(touched_segments) > MAX_SEGMENTS_PER_ORDER:
            raise ValueError('An order may touch at most eight current segments across both sides.')

        suppressed = set(parent.suppressed)
        root = parent.tree_root

        for entry in entries:
            suppressed.add(entry.b_index)
            root = self._rebuild_backup_segment(parent, root, entry.b_index, suppressed)

        version = Version(
            version_id, parent_id, parent.source_order, parent.segments,
            tuple(mappings), parent.corrections, frozenset(suppressed),
            root, parent._starts, parent.rule, parent.ordering,
        )
        self.versions[version_id] = version

        return version

    def issue_correction(self, parent_id, source, index, reading, revision, version_id):
        """
        Issue a correction order. The original index is preserved; only the
        reading and revision at that index are replaced.

        Any backup correspondence whose master index is corrected loses force,
        and the affected backup records count independently again. Other
        correspondences remain in effect.
        """
        parent = self.versions[parent_id]
        target = self._segment_at(parent, source, index)

        pieces = target.split_at(index, reading, revision)
        restored = []

        if source == parent.source_order[0]:
            restored = [
                entry.b_index
                for entry in parent.mappings
                if entry.a_index == index
            ]

        touched = 1 + len({
            (segment.source, segment.start, segment.end)
            for segment in (
                self._segment_at(parent, parent.source_order[1], backup_index)
                for backup_index in restored
            )
        })

        if touched > MAX_SEGMENTS_PER_ORDER:
            raise ValueError('An order may touch at most eight current segments across both sides.')

        rebuilt_segments = self._replace_segment(parent, source, target, pieces)

        segments = dict(parent.segments)
        segments[source] = rebuilt_segments
        starts = dict(parent._starts)
        starts[source] = tuple(segment.start for segment in rebuilt_segments)

        suppressed = set(parent.suppressed)

        if source == parent.source_order[0]:
            for backup_index in restored:
                suppressed.discard(backup_index)

        root = parent.tree_root
        root = self._tree.remove_segment(root, target)
        self._read_segment(target)

        for piece in pieces:
            self._read_segment(piece)

            count = self._effective_count(piece, source, parent, tuple(sorted(suppressed)))

            if count <= 0:
                continue

            root = self._tree.upsert_entry(
                root, piece.reading,
                (source, piece, count),
                parent.source_rank,
            )

        if source == parent.source_order[0]:
            for backup_index in restored:
                root = self._rebuild_backup_segment(parent, root, backup_index, suppressed, segments)

        corrections = parent.corrections + (Correction(source, index, reading, revision),)

        version = Version(
            version_id, parent_id, parent.source_order, segments,
            parent.mappings, corrections, frozenset(suppressed),
            root, starts, parent.rule, parent.ordering,
        )
        self.versions[version_id] = version

        return version

    def percentile(self, version_id, percentile, rule=CDF_RULE):
        """
        Return the traceable :class:`PercentileResult` for one percentile.

        Only range-summary index items and the one or two covering segments
        are inspected, regardless of archive length. The pre-fix
        ``cdf-legacy`` rule may be named to re-open old reports.
        """
        version = self.versions[version_id]

        if not 0 <= percentile <= 100:
            raise ValueError('Percentile must be between 0 and 100.')

        total_valid = self.valid_total(version_id)

        if total_valid == 0:
            return PercentileResult.empty(percentile, rule, version.ordering)

        if percentile == 0:
            low_rank = high_rank = 1
        elif percentile == 100:
            low_rank = high_rank = total_valid
        elif rule == LEGACY_CDF_RULE:
            low_rank, high_rank = _legacy_percentile_ranks(total_valid, percentile)
        else:
            low_rank, high_rank = percentile_ranks(total_valid, percentile)

        low_source, low_segment, low_within = self._tree.locate(version.tree_root, low_rank)
        low_index = self._effective_index(version, low_source, low_segment, low_within)
        self._read_segment(low_segment)
        low_origin = Origin(low_source, low_index, low_segment.revision)
        value = low_segment.reading

        if low_rank == high_rank:
            mode = 'single'
            origins = [low_origin]
        else:
            mode = 'midpoint'
            high_source, high_segment, high_within = self._tree.locate(version.tree_root, high_rank)
            high_index = self._effective_index(version, high_source, high_segment, high_within)
            self._read_segment(high_segment)
            high_origin = Origin(high_source, high_index, high_segment.revision)
            value = (value + high_segment.reading) / 2
            origins = [low_origin, high_origin]

        return PercentileResult(
            percentile=percentile,
            value=value,
            total_valid=total_valid,
            mode=mode,
            origins=origins,
            low_rank=low_rank,
            high_rank=high_rank,
            rule=rule,
            ordering=version.ordering,
        )

    def valid_total(self, version_id):
        return _count(self.versions[version_id].tree_root)

    def materialize(self, version_id):
        """
        Expand every segment into individual effective records and sort them.

        Intended for short archives, whose values and sources are defined by
        this fully restored, version-rule ordering. Returns a tuple of
        ``(reading, Origin)`` pairs excluding null readings.
        """
        version = self.versions[version_id]
        rank_lookup = {source: rank for rank, source in enumerate(version.source_order)}
        records = []

        self._enforce_budget = False

        try:
            for source in version.source_order:
                for segment in version.segments[source]:
                    self._read_segment(segment)

                    if segment.reading is None:
                        continue

                    for index in range(segment.start, segment.end + 1):
                        if source != version.source_order[0] and index in version.suppressed:
                            continue

                        records.append((
                            segment.reading,
                            Origin(source, index, segment.revision),
                        ))
        finally:
            self._enforce_budget = True

        records.sort(key=lambda pair: (null_handler(pair[0]), rank_lookup[pair[1].source], pair[1].index))

        return tuple(records)

    def _segment_at(self, version, source, index):
        starts = version._starts[source]
        pos = bisect_right(starts, index) - 1
        self._charge()

        if pos < 0:
            raise ValueError(f'Index {index} is not present in source {source!r}.')

        segment = version.segments[source][pos]

        if not segment.contains(index):
            raise ValueError(f'Index {index} is not present in source {source!r}.')

        self._read_segment(segment)

        return segment

    def _rebuild_backup_segment(self, parent, root, backup_index, suppressed, segments_override=None):
        """
        Re-index the backup segment holding one index after its count changes.
        """
        segments = segments_override if segments_override is not None else parent.segments
        backup = parent.source_order[1]
        starts = parent._starts[backup]
        pos = bisect_right(starts, backup_index) - 1
        self._charge()
        segment = segments[backup][pos]
        self._read_segment(segment)

        if segment.reading is None:
            return root

        root = self._tree.remove_segment(root, segment)

        count = self._effective_count(segment, backup, parent, tuple(sorted(suppressed)))

        if count <= 0:
            return root

        return self._tree.upsert_entry(
            root, segment.reading,
            (backup, segment, count),
            parent.source_rank,
        )

    def _effective_count(self, segment, source, version, suppressed_sorted):
        if segment.reading is None:
            return 0

        if source == version.source_order[0]:
            return segment.valid_count

        left = bisect_left(suppressed_sorted, segment.start)
        right = bisect_right(suppressed_sorted, segment.end)
        self._charge()

        return segment.valid_count - (right - left)

    def _effective_index(self, version, source, segment, within):
        """
        Resolve the *within*-th effective index of a segment.

        Suppressed backup indices occupy an original index but do not count,
        so the effective index is found by skipping them.
        """
        if source == version.source_order[0] or not version.suppressed_sorted:
            return segment.start + within - 1

        suppressed = version.suppressed_sorted
        left = bisect_left(suppressed, segment.start)
        right = bisect_right(suppressed, segment.end)
        hidden = suppressed[left:right]

        index = segment.start + within - 1

        for hidden_index in hidden:
            self._charge()

            if hidden_index <= index:
                index += 1
            else:
                break

        return index

    def _replace_segment(self, parent, source, target, pieces):
        rebuilt = []

        for segment in parent.segments[source]:
            if _same_segment(segment, target):
                rebuilt.extend(pieces)
            else:
                rebuilt.append(segment)

        return tuple(rebuilt)

    @staticmethod
    def _validate_ranges(source, segments):
        if not segments:
            raise ValueError(f'Source {source!r} must contain at least one segment.')

        if segments[0].start != 1:
            raise ValueError(f'Source {source!r} must start at original index 1.')

        for previous, current in zip(segments, segments[1:]):
            if current.start != previous.end + 1:
                raise ValueError(f'Source {source!r} has a gap or overlap between its segments.')
