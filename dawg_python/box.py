# -*- coding: utf-8 -*-
"""
Whole-box reconciliation for scans stored in an
:class:`~dawg_python.IntCompletionDAWG`.

A scanner writes several part numbers back to back on one line, with no
separator.  Every literal key is interpreted by the current DAWG: a key maps
to one integer part class (aliases may share a class) and the same byte span
always has one meaning.  This module finds every legal way to cut each line
into DAWG keys and checks whether the lines of a whole box can be segmented so
that the totals match the part count and per-class counts issued by the
warehouse.

Design notes
------------
* All boundary math uses raw bytes (UTF-8), so the reported ranges are true
  character/byte boundaries of the original scan.
* Two different literal keys are always two independent occurrences, even when
  they return the same integer.  They are never merged: parts keep their order
  and their own byte range.
* Box-level matching works on reachable *class-count vectors* (sub-multisets
  of the expected multiset) with prefix/suffix feasibility sets, not by
  enumerating full-box explanations.  A single line can therefore be audited
  on its own without first listing every interpretation of the whole box.
* Direct dictionary look-up (``dawg[key]`` / ``dawg.get``) is untouched; this
  module only reads through the same follow/value machinery.
"""
from __future__ import absolute_import, unicode_literals

from collections import Counter, namedtuple

#: Maximum number of concrete cuttings retained for traceability.
SAMPLE_LIMIT = 2
#: Maximum number of distinct clashing totals kept in a conflict report.
CONFLICT_TOTAL_CAP = 64
#: Safety cap on path-expansion work for a single line.
_EXPAND_CAP = 100000


class Part(namedtuple("Part", "part_class start end key")):
    """
    One scanned part occurrence.

    ``part_class`` is the integer the DAWG returns for ``key``; ``start`` and
    ``end`` are the half-open byte offsets of that occurrence inside its line;
    ``key`` is the literal bytes that were matched (the original evidence).
    """
    __slots__ = ()

    def key_text(self, encoding="utf8"):
        return self.key.decode(encoding)


class LineSegmentation(namedtuple("LineSegmentation", "line_index text parts")):
    """A concrete cutting of one line into an ordered tuple of :class:`Part`."""
    __slots__ = ()

    @property
    def classes(self):
        return tuple(part.part_class for part in self.parts)

    @property
    def boundaries(self):
        """Byte positions at which one part ends and the next starts."""
        ends = [part.end for part in self.parts]
        return tuple(ends[:-1])

    def has_boundary(self, position):
        return position in self.boundaries


class CutEvidence(namedtuple(
        "CutEvidence",
        "line_index position present guaranteed left_parts right_parts proofs")):
    """
    Original evidence for a signed cut point.

    ``present`` says some legal cutting has a boundary at ``position``;
    ``guaranteed`` says every legal cutting does.  ``left_parts`` /
    ``right_parts`` are the concrete edges (with literals and byte ranges)
    that can end / start at that position, and ``proofs`` holds up to
    :data:`SAMPLE_LIMIT` traceable segmentations realizing the cut.
    """
    __slots__ = ()


class Conflict(namedtuple(
        "Conflict",
        "expected achievable_totals line_evidence unsegmentable")):
    """
    Evidence produced when no joint whole-box interpretation exists.

    ``expected`` is the required class multiset; ``achievable_totals`` are the
    multisets reachable by independently segmenting every line; ``line_evidence``
    maps each line to the class vectors it can fully produce;
    ``unsegmentable`` lists lines that cannot be fully covered, with the
    furthest reachable byte and the uncovered byte range.
    """
    __slots__ = ()


class BoxResult(object):
    """
    Outcome of :func:`reconcile_box`.

    Attributes
    ----------
    status : str
        ``"unique"`` (exactly one whole-box cutting), ``"ambiguous"`` (several
        legal cuttings remain) or ``"conflict"`` (no joint interpretation).
    expected_count : int
        Required number of parts.
    expected_classes : tuple
        Required class multiset as a sorted tuple of integers.
    certain_parts : tuple
        ``(line_index, Part)`` pairs present in every legal whole-box cutting.
    uncertain_parts : tuple
        ``(line_index, Part)`` edges that appear in some legal cutting but not
        all of them -- the points that still need verification.
    cut_evidence : tuple
        :class:`CutEvidence` for each supplied cut point.
    cuttings : tuple
        Up to :data:`SAMPLE_LIMIT` traceable whole-box cuttings; each cutting
        is a tuple with one :class:`LineSegmentation` per line.
    conflict : Conflict or None
    """

    def __init__(self, status, expected_count, expected_classes,
                 certain_parts, uncertain_parts, cut_evidence,
                 cuttings, conflict):
        self.status = status
        self.expected_count = expected_count
        self.expected_classes = expected_classes
        self.certain_parts = tuple(certain_parts)
        self.uncertain_parts = tuple(uncertain_parts)
        self.cut_evidence = tuple(cut_evidence)
        self.cuttings = tuple(cuttings)
        self.conflict = conflict

    @property
    def has_solution(self):
        return self.status != "conflict"

    @property
    def is_unique(self):
        return self.status == "unique"

    def __repr__(self):
        return ("BoxResult(status={0!r}, expected={1!r}, cuttings={2})"
                .format(self.status, list(self.expected_classes),
                        len(self.cuttings)))


def _merge(left, right):
    return tuple(sorted(left + right))


def _is_submultiset(vec, expected_counter):
    if len(vec) > sum(expected_counter.values()):
        return False
    counts = Counter(vec)
    for cls, count in counts.items():
        if count > expected_counter.get(cls, 0):
            return False
    return True


def _normalize_expected(expected_count, expected_classes):
    if isinstance(expected_classes, dict):
        vec = tuple(sorted(
            cls for cls, count in expected_classes.items()
            for _ in range(count)))
    else:
        vec = tuple(sorted(expected_classes))
    if expected_count is not None and expected_count != len(vec):
        raise ValueError(
            "expected_count ({0}) does not match the number of expected "
            "classes ({1})".format(expected_count, len(vec)))
    return vec, Counter(vec)


def _terminal_edges(dawg, raw):
    """All terminal DAWG keys starting at each byte position of ``raw``."""
    dictionary = dawg.dct
    length = len(raw)
    starts = [[] for _ in range(length)]
    for start in range(length):
        index = dictionary.ROOT
        for pos in range(start, length):
            try:
                index = dictionary.follow_char(raw[pos], index)
            except IndexError:
                # A label absent from the packed double-array walks off its
                # end; treat that transition as absent without changing the
                # shared reader's direct look-up behaviour.
                break
            if index is None:
                break
            if dawg._has_value(index):
                starts[start].append(Part(
                    part_class=dictionary.value(index),
                    start=start,
                    end=pos + 1,
                    key=bytes(raw[start:pos + 1]),
                ))
    return starts


def _forward_vectors(starts, length, expected_counter,
                     forbid=None, boundary_forbidden=None):
    """Reachable class-count vectors at every byte position."""
    reach = [set() for _ in range(length + 1)]
    reach[0].add(())
    expansions = 0
    for pos in range(length):
        if not reach[pos]:
            continue
        for part in starts[pos]:
            if forbid is not None and (part.start, part.end) == forbid:
                continue
            if (boundary_forbidden is not None
                    and part.end == boundary_forbidden):
                continue
            addition = (part.part_class,)
            for vec in reach[pos]:
                expansions += 1
                if expansions > _EXPAND_CAP:
                    raise RuntimeError("segmentation search space too large")
                candidate = _merge(vec, addition)
                if _is_submultiset(candidate, expected_counter):
                    reach[part.end].add(candidate)
    return reach


def _backward_vectors(starts, length, expected_counter):
    """Class-count vectors segmentable from each byte position to the end."""
    reach = [set() for _ in range(length + 1)]
    reach[length].add(())
    for pos in range(length - 1, -1, -1):
        for part in starts[pos]:
            addition = (part.part_class,)
            for vec in reach[part.end]:
                candidate = _merge(addition, vec)
                if _is_submultiset(candidate, expected_counter):
                    reach[pos].add(candidate)
    return reach


def _line_view(line):
    if isinstance(line, bytes):
        return line.decode("utf8"), line
    return line, line.encode("utf8")


def _enumerate_paths(line_index, text, starts, length, allowed,
                     require_boundary=None, limit=SAMPLE_LIMIT):
    """Bounded concrete segmentations whose class vector is in ``allowed``."""
    results = []
    allowed = set(allowed)
    stack = [(0, (), [])]
    expansions = 0
    while stack and len(results) < limit:
        pos, vec, parts = stack.pop()
        if pos == length:
            if vec in allowed:
                if (require_boundary is None
                        or any(part.end == require_boundary for part in parts)):
                    results.append(
                        LineSegmentation(line_index, text, tuple(parts)))
            continue
        for part in reversed(starts[pos]):
            candidate = _merge(vec, (part.part_class,))
            expansions += 1
            if expansions > _EXPAND_CAP:
                break
            # Keep only prefixes that can still finish inside an allowed vector.
            if not any(_is_submultiset(candidate, Counter(target))
                       for target in allowed):
                continue
            stack.append((part.end, candidate, parts + [part]))
    return results


def _feasible_path_counts(starts, length, feasible_vecs,
                          expected_counter, cap=2):
    """
    Capped number of segmentations reaching the end per class vector.

    Only vectors in ``feasible_vecs`` (those that can participate in a
    whole-box solution) are kept; counts are capped at ``cap`` because only
    "one" versus "several" matters.  Intermediate vectors are pruned to
    sub-multisets of the expected multiset so the table stays bounded.  This
    decides uniqueness exactly without enumerating the concrete cuttings.
    """
    feasible_vecs = frozenset(feasible_vecs)
    reach = [dict() for _ in range(length + 1)]
    reach[0][()] = 1
    for pos in range(length):
        for vec, ways in reach[pos].items():
            for part in starts[pos]:
                candidate = _merge(vec, (part.part_class,))
                if not _is_submultiset(candidate, expected_counter):
                    continue
                bucket = reach[part.end]
                bucket[candidate] = min(cap, bucket.get(candidate, 0) + ways)
    return {
        vec: ways for vec, ways in reach[length].items()
        if vec in feasible_vecs}


def _whole_box_way_counts(per_line_counts, expected_vec, cap=2):
    """Capped number of whole-box cuttings per aggregate class vector."""
    counts = {(): 1}
    expected_counter = Counter(expected_vec)
    for line_counts in per_line_counts:
        updated = {}
        for acc, acc_ways in counts.items():
            for vec, ways in line_counts.items():
                merged = _merge(acc, vec)
                if not _is_submultiset(merged, expected_counter):
                    continue
                updated[merged] = min(
                    cap, updated.get(merged, 0) + acc_ways * ways)
        counts = updated
    return counts


def _iter_segmentations(line_index, text, starts, length, feasible_vecs):
    """
    Lazily yield concrete segmentations whose class vector is feasible.

    Prefixes that cannot extend to any feasible vector are pruned, so a single
    line can be audited without materializing every whole-box explanation.
    """
    feasible_vecs = frozenset(feasible_vecs)
    stack = [(0, (), ())]
    expansions = 0
    while stack:
        pos, vec, parts = stack.pop()
        if pos == length:
            if vec in feasible_vecs:
                yield LineSegmentation(line_index, text, parts)
            continue
        for part in reversed(starts[pos]):
            candidate = _merge(vec, (part.part_class,))
            expansions += 1
            if expansions > _EXPAND_CAP:
                return
            if not any(_is_submultiset(candidate, Counter(target))
                       for target in feasible_vecs):
                continue
            stack.append((part.end, candidate, parts + (part,)))


def _feasible_vectors(line_sets, expected_vec):
    """Prefix/suffix aggregate vectors and per-line feasible vector test."""
    count = len(line_sets)
    prefix = [set() for _ in range(count + 1)]
    prefix[0].add(())
    for i in range(count):
        for acc in prefix[i]:
            for vec in line_sets[i]:
                merged = _merge(acc, vec)
                if _is_submultiset(merged, Counter(expected_vec)):
                    prefix[i + 1].add(merged)

    suffix = [set() for _ in range(count + 1)]
    suffix[count].add(())
    for i in range(count - 1, -1, -1):
        for vec in line_sets[i]:
            for acc in suffix[i + 1]:
                merged = _merge(vec, acc)
                if _is_submultiset(merged, Counter(expected_vec)):
                    suffix[i].add(merged)

    def feasible(line_index, vec):
        for before in prefix[line_index]:
            for after in suffix[line_index + 1]:
                if _merge(_merge(before, vec), after) == expected_vec:
                    return True
        return False

    return prefix, suffix, feasible


def _unpruned_forward(starts, length, cap=CONFLICT_TOTAL_CAP):
    """
    Reachable class vectors at every position without expected-count pruning.

    Used for conflict evidence so that totals which overflow the warehouse
    multiset (the actual reason no joint interpretation fits) are preserved.
    The number of distinct vectors per position is bounded to stay finite.
    """
    reach = [set() for _ in range(length + 1)]
    reach[0].add(())
    for pos in range(length):
        for part in starts[pos]:
            target = reach[part.end]
            for vec in reach[pos]:
                candidate = _merge(vec, (part.part_class,))
                if candidate not in target and len(target) < cap:
                    target.add(candidate)
    return reach


def _build_conflict(expected_vec, line_data):
    line_evidence = []
    unsegmentable = []
    all_local_sets = []
    for line_index, (_, _, starts, length, _, _) in enumerate(line_data):
        reach = _unpruned_forward(starts, length)
        local = reach[length]
        all_local_sets.append(local)
        line_evidence.append((line_index, tuple(sorted(local))))
        if not local:
            furthest = max(
                (pos for pos in range(length + 1) if reach[pos]),
                default=0)
            unsegmentable.append(
                (line_index, furthest, (furthest, length)))

    # Unpruned whole-box totals: these are the component counts that clash
    # with the expected multiset, kept (capped) as traceable evidence.
    achievable = {()}
    for local in all_local_sets:
        updated = set()
        for acc in achievable:
            for vec in local:
                merged = _merge(acc, vec)
                if merged not in updated and len(updated) < CONFLICT_TOTAL_CAP:
                    updated.add(merged)
        achievable = updated
        if not achievable:
            break

    return Conflict(
        expected=expected_vec,
        achievable_totals=tuple(sorted(achievable)),
        line_evidence=tuple(line_evidence),
        unsegmentable=tuple(unsegmentable),
    )


def _sample_cuttings(line_data, feasible_per_line, expected_vec,
                     suffix, limit=SAMPLE_LIMIT):
    """
    Lazily materialize up to ``limit`` expected-matching whole-box cuttings.

    Per-line segmentations are produced on demand by generators and the search
    stops as soon as enough cuttings are found, so auditing a long box never
    requires listing every full-box interpretation.
    """
    count = len(line_data)
    expected_counter = Counter(expected_vec)
    chosen = []
    built = []

    def extend(line_index, acc):
        if len(chosen) >= limit:
            return
        if line_index == count:
            if acc == expected_vec:
                chosen.append(tuple(built))
            return
        text, _, starts, length, _, _ = line_data[line_index]
        # A fresh generator per branch so backtracking restarts the line
        # instead of reusing an exhausted iterator.
        for segmentation in _iter_segmentations(
                line_index, text, starts, length,
                feasible_per_line[line_index]):
            merged = _merge(acc, segmentation.classes)
            if not _is_submultiset(merged, expected_counter):
                continue
            viable = any(
                _merge(merged, tail) == expected_vec
                for tail in suffix[line_index + 1])
            if not viable:
                continue
            built.append(segmentation)
            extend(line_index + 1, merged)
            built.pop()
            if len(chosen) >= limit:
                return

    extend(0, ())
    return chosen


def reconcile_box(dawg, lines, expected_count, expected_classes,
                  cut_points=None):
    """
    Reconcile a whole box of back-to-back scans.

    Parameters
    ----------
    dawg : IntCompletionDAWG
        Interprets every literal key; direct look-up behaviour is unchanged.
    lines : iterable of str or bytes
        One raw scan line per element, kept in order.
    expected_count : int
        Number of parts the whole box should contain.
    expected_classes : dict or sequence
        Either ``{part_class: count}`` or a multiset sequence of classes.
    cut_points : iterable of (line_index, byte_position), optional
        Already signed cut points whose original evidence must be reported.

    Returns
    -------
    BoxResult
    """
    expected_vec, expected_counter = _normalize_expected(
        expected_count, expected_classes)

    line_views = [_line_view(line) for line in lines]
    cut_points = list(cut_points or [])
    for line_index, position in cut_points:
        if not 0 <= line_index < len(line_views):
            raise ValueError(
                "cut point line index {0} out of range ({1} lines)"
                .format(line_index, len(line_views)))
        line_length = len(line_views[line_index][1])
        if not 0 < position < line_length:
            raise ValueError(
                "cut point byte position {0} must be an internal boundary of "
                "line {1} (length {2})".format(position, line_index,
                                                line_length))

    line_data = []
    local_sets = []
    for line_index, (text, raw) in enumerate(line_views):
        byte_raw = bytearray(raw)
        starts = _terminal_edges(dawg, byte_raw)
        forward = _forward_vectors(starts, len(byte_raw), expected_counter)
        backward = _backward_vectors(starts, len(byte_raw), expected_counter)
        line_data.append(
            (text, byte_raw, starts, len(byte_raw), forward, backward))
        local_sets.append(forward[len(byte_raw)])

    prefix, suffix, feasible = _feasible_vectors(local_sets, expected_vec)

    if expected_vec not in prefix[len(line_views)]:
        conflict = _build_conflict(expected_vec, line_data)
        return BoxResult(
            status="conflict",
            expected_count=len(expected_vec),
            expected_classes=expected_vec,
            certain_parts=(),
            uncertain_parts=(),
            cut_evidence=(),
            cuttings=(),
            conflict=conflict,
        )

    feasible_per_line = []
    appearing_edges = []
    per_line_counts = []
    for line_index, (_, raw, starts, length, forward, backward) in enumerate(line_data):
        feasible_vecs = frozenset(
            vec for vec in forward[length] if feasible(line_index, vec))
        feasible_per_line.append(feasible_vecs)
        per_line_counts.append(
            _feasible_path_counts(
                starts, length, feasible_vecs, expected_counter))

        edges = []
        for pos in range(length):
            for part in starts[pos]:
                appears = any(
                    _merge(_merge(before, (part.part_class,)), after)
                    in feasible_vecs
                    for before in forward[pos]
                    for after in backward[part.end])
                if appears:
                    edges.append(part)
        appearing_edges.append(edges)

    certain_parts = []
    uncertain_parts = []
    for line_index, (_, raw, starts, length, _, _) in enumerate(line_data):
        feasible_vecs = feasible_per_line[line_index]
        for part in appearing_edges[line_index]:
            avoided = _forward_vectors(
                starts, length, expected_counter,
                forbid=(part.start, part.end))
            if avoided[length].isdisjoint(feasible_vecs):
                certain_parts.append((line_index, part))
            else:
                uncertain_parts.append((line_index, part))

    cut_evidence = []
    for line_index, position in cut_points:
        _, raw, starts, length, _, _ = line_data[line_index]
        feasible_vecs = feasible_per_line[line_index]
        left_parts = tuple(
            part for part in appearing_edges[line_index]
            if part.end == position)
        right_parts = tuple(
            part for part in appearing_edges[line_index]
            if part.start == position)
        present = bool(left_parts)
        no_boundary = _forward_vectors(
            starts, length, expected_counter, boundary_forbidden=position)
        guaranteed = present and no_boundary[length].isdisjoint(feasible_vecs)
        proofs = tuple(_enumerate_paths(
            line_index, line_views[line_index][0], starts, length,
            feasible_vecs, require_boundary=position))
        cut_evidence.append(CutEvidence(
            line_index=line_index,
            position=position,
            present=present,
            guaranteed=guaranteed,
            left_parts=left_parts,
            right_parts=right_parts,
            proofs=proofs,
        ))

    way_counts = _whole_box_way_counts(per_line_counts, expected_vec)
    whole_box_ways = way_counts.get(expected_vec, 0)

    cuttings = _sample_cuttings(
        line_data, feasible_per_line, expected_vec, suffix)
    if whole_box_ways == 1:
        status = "unique"
    else:
        status = "ambiguous"

    return BoxResult(
        status=status,
        expected_count=len(expected_vec),
        expected_classes=expected_vec,
        certain_parts=certain_parts,
        uncertain_parts=uncertain_parts,
        cut_evidence=cut_evidence,
        cuttings=cuttings,
        conflict=None,
    )
