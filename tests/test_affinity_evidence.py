# -*- coding: UTF-8 -*-
import math
import random

import pytest

from dtaidistance import analyze_affinity_pairs, util_numpy
from dtaidistance.affinity_evidence import (
    STATUS_PARTIAL,
    STATUS_REQUIRED,
    STATUS_SUBOPTIMAL,
    STATUS_UNREACHABLE,
    affinity_value,
    path_score,
)
from dtaidistance.dtw import analyze_affinity_pairs as dtw_analyze

numpyonly = pytest.mark.skipif("util_numpy.test_without_numpy()")


def enumerate_legal_paths(s1, s2, window, penalty, psi, gamma=1.0):
    n, m = len(s1), len(s2)
    psi_1b, psi_1e, psi_2b, psi_2e = psi
    intervals = []
    first_extra = max(0, n - m)
    second_extra = max(0, m - n)
    for i in range(n):
        begin = max(0, i - first_extra - window + 1)
        end = min(m, i + second_extra + window)
        intervals.append((begin, end))

    entries = set()
    for i in range(min(psi_1b + 1, n)):
        if intervals[i][0] <= 0 < intervals[i][1]:
            entries.add((i, 0))
    for j in range(min(psi_2b + 1, m)):
        if intervals[0][0] <= j < intervals[0][1]:
            entries.add((0, j))

    terminals = set()
    for offset in range(min(psi_1e + 1, n)):
        i = n - 1 - offset
        if intervals[i][0] <= m - 1 < intervals[i][1]:
            terminals.add((i, m - 1))
    for offset in range(min(psi_2e + 1, m)):
        j = m - 1 - offset
        if intervals[n - 1][0] <= j < intervals[n - 1][1]:
            terminals.add((n - 1, j))

    results = []
    stack = []
    for entry in sorted(entries):
        stack.append((
            entry,
            (entry,),
            affinity_value(s1[entry[0]], s2[entry[1]], gamma),
        ))

    while stack:
        pair, path, score = stack.pop()
        if pair in terminals:
            results.append((score, path))
        i, j = pair
        moves = (
            (i + 1, j + 1, 0.0),
            (i + 1, j, penalty),
            (i, j + 1, penalty),
        )
        for next_i, next_j, move_penalty in moves:
            if next_i >= n or next_j >= m:
                continue
            begin, end = intervals[next_i]
            if not begin <= next_j < end:
                continue
            next_pair = (next_i, next_j)
            next_score = (
                score
                + affinity_value(s1[next_i], s2[next_j], gamma)
                - move_penalty
            )
            stack.append((next_pair, path + (next_pair,), next_score))

    return results


def expected_status(paths, optimal_score, pair, atol):
    containing = [(score, path) for score, path in paths if pair in path]
    if not containing:
        return STATUS_UNREACHABLE, None, False, False
    best_containing = max(score for score, _ in containing)
    containing_optimal = any(
        abs(score - optimal_score) <= atol for score, _ in containing
    )
    excluding_optimal = any(
        pair not in path and abs(score - optimal_score) <= atol
        for score, path in paths
    )
    if not containing_optimal:
        return STATUS_SUBOPTIMAL, best_containing, False, excluding_optimal
    if excluding_optimal:
        return STATUS_PARTIAL, best_containing, True, True
    return STATUS_REQUIRED, best_containing, True, False


def assert_witness_valid(witness, s1, s2, penalty, gamma, atol):
    path = witness.path
    assert path
    weights = {
        (i, j): affinity_value(s1[i], s2[j], gamma)
        for i in range(len(s1))
        for j in range(len(s2))
    }
    assert path_score(path, weights, penalty) == pytest.approx(
        witness.score, abs=max(atol, 1e-12))
    for previous, current in zip(path, path[1:]):
        delta = (current[0] - previous[0], current[1] - previous[1])
        assert delta in ((1, 1), (1, 0), (0, 1))


@numpyonly
def test_required_square_zero_sample_has_two_tied_detours():
    pairs = [(0, 0), (0, 1), (1, 0), (1, 1)]
    report = analyze_affinity_pairs(
        [0, 0], [0, 0], pairs,
        window=2, penalty=0, psi=(0, 0, 0, 0), atol=1e-12,
        compare_existing=True,
    )

    assert report.optimal_score == pytest.approx(3.0, abs=1e-12)
    assert report.pairs[(0, 0)].status == STATUS_REQUIRED
    assert report.pairs[(1, 1)].status == STATUS_REQUIRED

    first_off_diagonal = report.pairs[(0, 1)]
    second_off_diagonal = report.pairs[(1, 0)]
    assert first_off_diagonal.status == STATUS_PARTIAL
    assert second_off_diagonal.status == STATUS_PARTIAL

    assert first_off_diagonal.containing_witness.path == (
        (0, 0), (0, 1), (1, 1))
    assert first_off_diagonal.excluding_witness.path == (
        (0, 0), (1, 0), (1, 1))
    assert second_off_diagonal.containing_witness.path == (
        (0, 0), (1, 0), (1, 1))
    assert second_off_diagonal.excluding_witness.path == (
        (0, 0), (0, 1), (1, 1))

    for evidence in report.pairs.values():
        if evidence.containing_witness is not None:
            assert_witness_valid(
                evidence.containing_witness, [0, 0], [0, 0], 0, 1, 1e-12)
        if evidence.excluding_witness is not None:
            assert_witness_valid(
                evidence.excluding_witness, [0, 0], [0, 0], 0, 1, 1e-12)

    audit = report.matrix_audit
    assert audit is not None
    assert audit.compatible is True
    assert audit.cross_validated is True
    assert audit.score_matches is True
    assert audit.restart_cells == []
    assert audit.tail_issues == []


@numpyonly
def test_open_source_start_sample_has_legal_entry_and_clamp_difference():
    s1 = [3, 0, 0]
    s2 = [0, 0]
    psi = (1, 0, 0, 0)
    pairs = [(0, 0), (0, 1), (1, 0), (1, 1), (2, 0), (2, 1)]
    report = analyze_affinity_pairs(
        s1, s2, pairs,
        window=3, penalty=1, psi=psi, atol=1e-12,
        compare_existing=True,
    )

    assert report.optimal_score == pytest.approx(2.0, abs=1e-12)
    assert report.entries == ((0, 0), (1, 0))
    assert report.terminals == ((2, 1),)

    entry_pair = report.pairs[(1, 0)]
    final_pair = report.pairs[(2, 1)]
    assert entry_pair.status == STATUS_REQUIRED
    assert final_pair.status == STATUS_REQUIRED
    assert entry_pair.containing_witness.path == ((1, 0), (2, 1))
    assert entry_pair.containing_witness.score == pytest.approx(2.0, abs=1e-12)

    first_source_pair = report.pairs[(0, 0)]
    assert first_source_pair.status == STATUS_SUBOPTIMAL
    assert first_source_pair.on_optimal_path is False
    assert first_source_pair.best_containing_score == pytest.approx(
        1.000123409804087, abs=1e-12)

    audit = report.matrix_audit
    assert audit is not None
    assert audit.score_matches is True
    assert audit.compatible is False
    assert audit.cross_validated is False
    assert [tuple(cell["pair"]) for cell in audit.restart_cells] == [(0, 1)]
    assert audit.restart_cells[0]["matrix_coordinate"] == [1, 2]
    assert audit.restart_cells[0]["strict_legal_value"] < 0


def test_cancelling_start_psi_makes_first_source_pair_required():
    s1 = [3, 0, 0]
    s2 = [0, 0]
    pairs = [(0, 0), (1, 0), (1, 1), (2, 1)]
    report = analyze_affinity_pairs(
        s1, s2, pairs,
        window=3, penalty=1, psi=(0, 0, 0, 0), atol=1e-12,
    )

    assert report.entries == ((0, 0),)
    assert report.pairs[(0, 0)].status == STATUS_REQUIRED
    assert report.pairs[(0, 0)].excluding_optimal is False
    assert report.pairs[(1, 0)].status == STATUS_PARTIAL
    assert report.pairs[(1, 1)].status == STATUS_PARTIAL
    assert report.pairs[(2, 1)].status == STATUS_REQUIRED

    paths = enumerate_legal_paths(
        s1, s2, 3, 1, (0, 0, 0, 0))
    best = max(score for score, _ in paths)
    optimal_paths = [path for score, path in paths
                     if abs(score - best) <= 1e-12]
    assert all((0, 0) in path for path in optimal_paths)
    assert any((1, 0) in path and (1, 1) not in path for path in optimal_paths)
    assert any((1, 1) in path and (1, 0) not in path for path in optimal_paths)


@numpyonly
def test_multiple_optimal_paths_share_required_central_pair():
    s1 = [0, 0, 0]
    s2 = [0, 0, 0]
    psi = (0, 0, 0, 0)
    paths = enumerate_legal_paths(s1, s2, 2, 0, psi)
    best = max(score for score, _ in paths)
    optimal = [path for score, path in paths if abs(score - best) <= 1e-12]
    central_paths = [path for path in optimal if (1, 1) in path]
    assert len(central_paths) >= 2
    assert all((1, 1) in path for path in optimal)

    report = analyze_affinity_pairs(
        s1, s2, [(1, 1)], window=2, penalty=0, psi=psi, atol=1e-12,
        compare_existing=True)
    evidence = report.pairs[(1, 1)]
    assert evidence.status == STATUS_REQUIRED
    assert evidence.on_optimal_path is True
    assert (1, 1) in evidence.containing_witness.path
    assert evidence.containing_witness.score == pytest.approx(5.0, abs=1e-12)
    assert evidence.best_excluding_score == pytest.approx(4.0, abs=1e-12)
    audit = report.matrix_audit
    assert audit is not None
    assert audit.compatible is True
    assert audit.cross_validated is True
    assert audit.existing_score == pytest.approx(5.0, abs=1e-12)


@numpyonly
def test_independent_tail_psi_audit_reports_existing_infinite_selection():
    report = analyze_affinity_pairs(
        [0, 0], [0, 0], [(1, 0), (1, 1)],
        window=2, penalty=0, psi=(0, 0, 0, 1), atol=1e-12,
        compare_existing=True,
    )
    audit = report.matrix_audit
    assert audit is not None
    assert audit.existing_score == math.inf
    assert audit.score_matches is False
    assert any(issue["type"] == "existing_score_nonfinite"
               for issue in audit.tail_issues)
    assert report.pairs[(1, 0)].reachable_on_complete_path is True


@numpyonly
def test_audit_reports_original_psi_boundary_failure():
    report = analyze_affinity_pairs(
        [3], [0, -1], [(0, 0)],
        window=2, penalty=0, psi=(2, 0, 1, 1), atol=1e-12,
        compare_existing=True,
    )
    audit = report.matrix_audit
    assert audit is not None
    assert audit.compatible is False
    assert audit.cross_validated is False
    assert any(issue["type"] == "existing_affinity_unavailable"
               for issue in audit.tail_issues)
    assert report.pairs[(0, 0)].reachable_on_complete_path is True


def test_dtw_module_reexports_analyzer():
    assert dtw_analyze is analyze_affinity_pairs
    assert callable(analyze_affinity_pairs)


@pytest.mark.parametrize("seed", range(80))
def test_random_small_cases_match_independent_enumeration(seed):
    rng = random.Random(59948 + seed)
    n = rng.randint(1, 5)
    m = rng.randint(1, 5)
    s1 = [rng.choice([0, 1, 2, -1, 3]) for _ in range(n)]
    s2 = [rng.choice([0, 1, 2, -1, 3]) for _ in range(m)]
    window = rng.choice([1, 2, 3, 4, 6])
    penalty = rng.choice([0.0, 0.25, 0.5, 1.0])
    psi = tuple(rng.choice([0, 0, 1, 2]) for _ in range(4))
    atol = 1e-9

    paths = enumerate_legal_paths(s1, s2, window, penalty, psi)
    if not paths:
        pytest.skip("No complete legal path for this random boundary setting")
    best = max(score for score, _ in paths)

    pairs = [(i, j) for i in range(n) for j in range(m)]
    pairs.extend([(-1, 0), (n, m), (n, 0)])
    report = analyze_affinity_pairs(
        s1, s2, pairs, window=window, penalty=penalty, psi=psi, atol=atol)

    assert report.optimal_score == pytest.approx(best, abs=1e-8)
    for pair in pairs:
        evidence = report.pairs[pair]
        expected, best_containing, on_optimal, excluding_optimal = (
            expected_status(paths, best, pair, atol)
        )
        assert evidence.status == expected, (
            seed, s1, s2, window, penalty, psi, pair,
            evidence.status, expected, best)
        assert evidence.on_optimal_path is on_optimal
        assert evidence.excluding_optimal is excluding_optimal
        if best_containing is not None:
            assert evidence.best_containing_score == pytest.approx(
                best_containing, abs=1e-8)
        if evidence.containing_witness is not None:
            witness = evidence.containing_witness
            assert pair in witness.path
            assert_witness_valid(witness, s1, s2, penalty, 1.0, atol)
        if evidence.excluding_witness is not None:
            witness = evidence.excluding_witness
            assert pair not in witness.path
            assert witness.score == pytest.approx(best, abs=1e-8)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
