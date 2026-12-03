# -*- coding: utf-8 -*-
"""
Tests for whole-box reconciliation (:mod:`dawg_python.box`).

The C ``dawg`` extension is unavailable here, so DAWGs are built with the
test-only dawgdic writer in :mod:`tests.dawg_build` and read back through the
production :class:`dawg_python.IntCompletionDAWG` code path.  An independent
brute-force segmenter is used as a reference for certainty and cut-point
evidence so the checks do not just restate the implementation.
"""
from __future__ import absolute_import, unicode_literals

import os
from collections import Counter
from itertools import product

import pytest

import dawg_python
from dawg_python.box import SAMPLE_LIMIT, reconcile_box
from tests.dawg_build import build_dawg_bytes


KEYS_BASE = {"A": 7, "AB": 7, "BC": 8, "C": 9}
KEYS_WITH_B = dict(KEYS_BASE, B=8)


@pytest.fixture
def dawg_factory(tmp_path):
    def _factory(mapping):
        path = os.path.join(str(tmp_path), "test.dawg")
        with open(path, "wb") as handle:
            handle.write(build_dawg_bytes(mapping))
        return dawg_python.IntCompletionDAWG().load(path)
    return _factory


def _lookup(dawg, raw_bytes):
    """Class for an exact byte key, treating reader edge cases as misses."""
    try:
        return dawg.get(raw_bytes)
    except IndexError:
        return None


def brute_force_segments(dawg, text):
    """Every full segmentation of one line (independent reference)."""
    raw = text.encode("utf8")
    length = len(raw)
    partial = {0: [()]}
    for start in range(length):
        for seg in list(partial.get(start, ())):
            for end in range(start + 1, length + 1):
                cls = _lookup(dawg, bytes(raw[start:end]))
                if cls is None:
                    continue
                edge = (start, end, bytes(raw[start:end]), cls)
                partial.setdefault(end, []).append(seg + (edge,))
    return partial.get(length, [])


def brute_force_box(dawg, lines, expected_vec):
    """All expected-matching whole-box cuttings and derived evidence."""
    per_line = [brute_force_segments(dawg, line) for line in lines]
    solutions = []
    for combo in product(*per_line):
        flattened = tuple(sorted(cls for seg in combo for _, _, _, cls in seg))
        if flattened == tuple(sorted(expected_vec)):
            solutions.append(combo)

    def edge_set(combo):
        return {(li, start, end, key)
                for li, seg in enumerate(combo)
                for start, end, key, _ in seg}

    if not solutions:
        return None

    intersection = set.intersection(*(edge_set(c) for c in solutions))
    union = set.union(*(edge_set(c) for c in solutions))
    return {
        "solutions": solutions,
        "certain": intersection,
        "uncertain": union - intersection,
    }


def _result_edge_set(entries):
    return {(li, part.start, part.end, part.key) for li, part in entries}


def test_builder_is_readable_by_production_reader(dawg_factory):
    dawg = dawg_factory(KEYS_WITH_B)
    for key, value in KEYS_WITH_B.items():
        assert dawg[key] == value
    assert sorted(dawg.items()) == sorted(KEYS_WITH_B.items())
    assert dawg.prefixes("ABC") == ["A", "AB"]
    assert dawg.keys("B") == ["B", "BC"]


def test_scenario_one_unique_ab_c_and_bc(dawg_factory):
    dawg = dawg_factory(KEYS_BASE)
    result = reconcile_box(dawg, ["ABC", "BC"], 3, {7: 1, 8: 1, 9: 1},
                           cut_points=[(0, 2)])

    assert result.status == "unique"
    assert result.is_unique and result.has_solution
    assert result.expected_classes == (7, 8, 9)

    line0, line1 = result.cuttings[0]
    assert [(p.key_text(), p.part_class) for p in line0.parts] == [
        ("AB", 7), ("C", 9)]
    assert [(p.key_text(), p.part_class) for p in line1.parts] == [("BC", 8)]
    # AB keeps its real original byte span.
    assert line0.parts[0].key == b"AB" and line0.parts[0].start == 0
    assert line0.parts[0].end == 2

    assert _result_edge_set(result.certain_parts) == {
        (0, 0, 2, b"AB"), (0, 2, 3, b"C"), (1, 0, 2, b"BC")}
    assert result.uncertain_parts == ()

    cut = result.cut_evidence[0]
    assert cut.present and cut.guaranteed
    assert cut.left_parts[0].key == b"AB"
    assert cut.right_parts[0].key == b"C"
    assert len(cut.proofs) == 1


def test_scenario_two_four_parts_forces_a_and_returns_two_cuttings(dawg_factory):
    dawg = dawg_factory(KEYS_WITH_B)
    result = reconcile_box(dawg, ["ABC", "BC"], 4, {7: 1, 8: 2, 9: 1})

    assert result.status == "ambiguous"
    # Alias AB is ruled out on line 0: only A can give the single class-7 part.
    assert _result_edge_set(result.certain_parts) == {(0, 0, 1, b"A")}

    cutting_signatures = sorted(
        tuple((p.key_text(), p.part_class) for seg in cutting for p in seg.parts)
        for cutting in result.cuttings)
    assert (("A", 7), ("BC", 8), ("B", 8), ("C", 9)) in cutting_signatures
    assert (("A", 7), ("B", 8), ("C", 9), ("BC", 8)) in cutting_signatures
    assert len(result.cuttings) == SAMPLE_LIMIT

    # Both named readings are represented: A/BC on line 0 and B/C on line 1.
    flat = [
        (seg.line_index, tuple(p.key_text() for p in seg.parts))
        for cutting in result.cuttings for seg in cutting
    ]
    assert (0, ("A", "BC")) in flat
    assert (1, ("B", "C")) in flat


def test_scenario_three_two_abc_lines_swap(dawg_factory):
    dawg = dawg_factory(KEYS_WITH_B)
    result = reconcile_box(dawg, ["ABC", "ABC"], 4, {7: 2, 8: 1, 9: 1})

    assert result.status == "ambiguous"
    # No single line can be decided: A vs AB is unresolved on both lines.
    assert result.certain_parts == ()
    uncertain = _result_edge_set(result.uncertain_parts)
    for line_index in (0, 1):
        assert (line_index, 0, 1, b"A") in uncertain
        assert (line_index, 0, 2, b"AB") in uncertain

    # The two traceable cuttings swap A/BC and AB/C between the lines.
    readings = [
        tuple(tuple(p.key_text() for p in seg.parts)
              for seg in cutting)
        for cutting in result.cuttings
    ]
    assert (("A", "BC"), ("AB", "C")) in readings
    assert (("AB", "C"), ("A", "BC")) in readings


def test_aliases_remain_independent_occurrences(dawg_factory):
    # A and AB both map to 7 but must be counted as two separate parts.
    dawg = dawg_factory(KEYS_WITH_B)
    result = reconcile_box(dawg, ["AAB"], 2, {7: 2})
    assert result.status == "unique"
    parts = result.cuttings[0][0].parts
    assert [p.key_text() for p in parts] == ["A", "AB"]
    assert [p.part_class for p in parts] == [7, 7]
    assert [(p.start, p.end) for p in parts] == [(0, 1), (1, 3)]


def test_conflict_reports_clashing_counts_and_line_evidence(dawg_factory):
    dawg = dawg_factory(KEYS_BASE)
    result = reconcile_box(dawg, ["ABC", "BC"], 3, {7: 2, 8: 1})

    assert result.status == "conflict"
    assert not result.has_solution
    assert result.cuttings == () and result.certain_parts == ()
    conflict = result.conflict
    assert conflict.expected == (7, 7, 8)
    # Unpruned whole-box totals actually reachable: line0 {(7,8),(7,9)}
    # combined with line1 (8,) -> both clash with the expected multiset.
    totals = [tuple(v) for v in conflict.achievable_totals]
    assert (7, 8, 8) in totals
    assert (7, 8, 9) in totals
    # Per-line component counts are still exposed as original evidence.
    line_totals = dict(conflict.line_evidence)
    assert tuple(sorted(tuple(v) for v in line_totals[0])) == ((7, 8), (7, 9))
    assert tuple(tuple(v) for v in line_totals[1]) == ((8,),)


def test_unsegmentable_line_reports_furthest_reach(dawg_factory):
    dawg = dawg_factory(KEYS_BASE)
    result = reconcile_box(dawg, ["AX", "BC"], 3, {7: 1, 8: 1, 9: 1})

    assert result.status == "conflict"
    unsegmentable = dict(
        (line_index, (furthest, uncovered))
        for line_index, furthest, uncovered in result.conflict.unsegmentable)
    assert unsegmentable[0] == (1, (1, 2))  # 'A' consumed, 'X' blocks the rest


def test_signed_cut_point_evidence_present_and_absent(dawg_factory):
    dawg = dawg_factory(KEYS_WITH_B)
    result = reconcile_box(dawg, ["ABC", "BC"], 4, {7: 1, 8: 2, 9: 1},
                           cut_points=[(0, 1), (0, 2), (1, 1)])
    by_position = {(c.line_index, c.position): c for c in result.cut_evidence}

    assert by_position[(0, 1)].present and by_position[(0, 1)].guaranteed
    # Position 2 on line 0 only happens for A/B/C, not A/BC -> not guaranteed.
    assert by_position[(0, 2)].present and not by_position[(0, 2)].guaranteed
    # Position 1 on line 1 (B/C vs BC) is likewise optional.
    assert by_position[(1, 1)].present and not by_position[(1, 1)].guaranteed


def test_unicode_byte_boundaries(dawg_factory):
    # Precomposed e-acute is two UTF-8 bytes, so byte offsets stay byte-accurate.
    ea = "\u00e9A"  # bytes \xc3\xa9A -> 3 bytes
    dawg = dawg_factory({ea: 7, "A": 7, "B": 8})
    result = reconcile_box(dawg, [ea + "B"], 2, {7: 1, 8: 1})
    assert result.status == "unique"
    first, second = (part for _, part in result.certain_parts)
    assert first.key_text() == ea and (first.start, first.end) == (0, 3)
    assert second.key_text() == "B" and (second.start, second.end) == (3, 4)


def test_direct_lookup_behaviour_preserved(dawg_factory):
    dawg = dawg_factory(KEYS_BASE)
    assert dawg["AB"] == 7
    assert dawg.get("BC") == 8
    assert dawg.get("AA") is None  # in-alphabet miss still returns default
    with pytest.raises(KeyError):
        dawg["AC"]
    assert "AB" in dawg


def test_expected_count_mismatch_raises(dawg_factory):
    dawg = dawg_factory(KEYS_BASE)
    with pytest.raises(ValueError):
        reconcile_box(dawg, ["ABC"], 3, {7: 1})  # count 3 but one class given


def test_invalid_cut_points_raise(dawg_factory):
    dawg = dawg_factory(KEYS_BASE)
    with pytest.raises(ValueError):
        reconcile_box(dawg, ["ABC"], 2, {7: 1, 8: 1}, cut_points=[(5, 1)])
    with pytest.raises(ValueError):
        reconcile_box(dawg, ["ABC"], 2, {7: 1, 8: 1}, cut_points=[(0, 0)])
    with pytest.raises(ValueError):
        reconcile_box(dawg, ["ABC"], 2, {7: 1, 8: 1}, cut_points=[(0, 3)])


def test_cuttings_are_capped_for_large_ambiguous_box(dawg_factory):
    mapping = {"A": 1, "AA": 1, "AB": 2, "B": 2, "BC": 3, "C": 3}
    dawg = dawg_factory(mapping)
    # 'AAAABC' has many cuttings; the result must stay traceable, not exhaustive.
    result = reconcile_box(dawg, ["AAAABC", "ABC"], 5, {1: 2, 2: 1, 3: 2})
    assert result.has_solution
    assert len(result.cuttings) <= SAMPLE_LIMIT
    for cutting in result.cuttings:
        flat = tuple(sorted(
            part.part_class for seg in cutting for part in seg.parts))
        assert flat == (1, 1, 2, 3, 3)


def test_repeated_alias_tiling_is_counted_not_enumerated(dawg_factory):
    # A and AA are two literals sharing class 1. 'A'*8 has Fibonacci(9)=34
    # tilings; fixing six class-1 parts means exactly two AA dominoes, i.e.
    # choose(6, 2)=15 matching whole-box cuttings -- yet only samples are kept.
    dawg = dawg_factory({"A": 1, "AA": 1})
    result = reconcile_box(dawg, ["A" * 8], 6, {1: 6})

    assert result.status == "ambiguous"
    assert len(result.cuttings) == SAMPLE_LIMIT
    for cutting in result.cuttings:
        parts = cutting[0].parts
        assert len(parts) == 6
        assert sorted(p.part_class for p in parts) == [1] * 6
        # Each cutting really tiles the original bytes end to end.
        assert parts[0].start == 0 and parts[-1].end == 8
        for earlier, later in zip(parts, parts[1:]):
            assert earlier.end == later.start
    # No edge is in all fifteen tilings, so nothing is certain on this line.
    assert result.certain_parts == ()
    assert result.uncertain_parts


def test_large_tiling_box_stays_bounded(dawg_factory):
    # 'A'*20 has Fibonacci(21)=10946 tilings; fourteen parts -> six dominoes,
    # choose(14, 6)=3003 matching cuttings. The DP must not enumerate them.
    dawg = dawg_factory({"A": 1, "AA": 1})
    result = reconcile_box(dawg, ["A" * 20], 14, {1: 14})

    assert result.status == "ambiguous"
    assert len(result.cuttings) == SAMPLE_LIMIT
    for cutting in result.cuttings:
        assert len(cutting[0].parts) == 14


def test_one_line_auditable_without_enumerating_box(dawg_factory):
    # A very ambiguous first line plus an isolated second line: the certain
    # class-2 part on line 1 and the cut evidence on line 0 must be derivable
    # by count/DP, regardless of how many full-box cuttings exist.
    dawg = dawg_factory({"A": 1, "AA": 1, "B": 2})
    result = reconcile_box(
        dawg, ["A" * 8, "B"], 7, {1: 6, 2: 1}, cut_points=[(0, 4)])

    assert result.status == "ambiguous"
    assert len(result.cuttings) == SAMPLE_LIMIT
    certain = _result_edge_set(result.certain_parts)
    assert (1, 0, 1, b"B") in certain

    cut = result.cut_evidence[0]
    assert (cut.line_index, cut.position) == (0, 4)
    assert cut.present  # some tiling has a boundary at byte 4
    assert len(cut.proofs) <= SAMPLE_LIMIT
    for proof in cut.proofs:
        assert proof.has_boundary(4)


@pytest.mark.parametrize("mapping,lines,expected", [
    (KEYS_BASE, ["ABC", "BC"], (7, 8, 9)),
    (KEYS_WITH_B, ["ABC", "BC"], (7, 8, 8, 9)),
    (KEYS_WITH_B, ["ABC", "ABC"], (7, 7, 8, 9)),
    (KEYS_WITH_B, ["AAB", "BC"], (7, 7, 8)),
    ({"A": 1, "AA": 1, "AB": 2, "B": 2, "BC": 3, "C": 3},
     ["AAAABC", "ABC"], (1, 1, 2, 3, 3)),
    ({"A": 1, "AA": 1, "AB": 2, "B": 2, "BC": 3, "C": 3},
     ["AB", "CC"], (1, 2, 3)),  # second line cannot be fully covered
    ({"A": 1, "AA": 1}, ["A" * 6], (1, 1, 1, 1)),  # Fibonacci tilings
    ({"A": 1, "AA": 1, "B": 2},
     ["A" * 6, "B"], (1, 1, 1, 1, 2)),
])
def test_matches_independent_brute_force(dawg_factory, mapping, lines, expected):
    dawg = dawg_factory(mapping)
    result = reconcile_box(dawg, lines, len(expected),
                           dict(Counter(expected)))
    reference = brute_force_box(dawg, lines, expected)

    if reference is None:
        assert result.status == "conflict"
        return

    assert result.has_solution
    # Uniqueness must match the true number of distinct concrete cuttings,
    # decided by capped counting rather than by how many samples were kept.
    distinct_solutions = len(reference["solutions"])
    assert result.status == (
        "unique" if distinct_solutions == 1 else "ambiguous")
    assert len(result.cuttings) <= min(distinct_solutions, SAMPLE_LIMIT)

    assert _result_edge_set(result.certain_parts) == reference["certain"]
    assert _result_edge_set(result.uncertain_parts) == reference["uncertain"]

    # Every returned cutting is a real expected-matching whole-box cutting.
    reference_signatures = {
        tuple((li, start, end, key)
              for li, seg in enumerate(combo)
              for start, end, key, _ in seg)
        for combo in reference["solutions"]
    }
    for cutting in result.cuttings:
        signature = tuple(sorted(
            (seg.line_index, part.start, part.end, part.key)
            for seg in cutting for part in seg.parts))
        assert signature in reference_signatures


@pytest.mark.parametrize("cut_line,cut_pos", [(0, 1), (0, 2), (1, 1)])
def test_cut_evidence_matches_brute_force(dawg_factory, cut_line, cut_pos):
    dawg = dawg_factory(KEYS_WITH_B)
    lines = ["ABC", "BC"]
    expected = (7, 8, 8, 9)
    result = reconcile_box(dawg, lines, 4, {7: 1, 8: 2, 9: 1},
                           cut_points=[(cut_line, cut_pos)])
    reference = brute_force_box(dawg, lines, expected)

    def has_boundary(combo):
        seg = combo[cut_line]
        return any(end == cut_pos for _, end, _, _ in seg[:-1])

    flags = [has_boundary(combo) for combo in reference["solutions"]]
    evidence = result.cut_evidence[0]
    assert evidence.present == any(flags)
    assert evidence.guaranteed == all(flags)
