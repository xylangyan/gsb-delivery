# built-in
from itertools import permutations
from math import isclose
from random import Random

# external
import pytest

# project
import textdistance
from textdistance.algorithms.compression_based import Fragment, MergePlan, MergedRun, OrderConflict, Run


ALG = textdistance.RLENCD()


def expand(fragments):
    return ''.join(char * count for char, count in fragments)


def plan_lines(*lines):
    return ALG.merge_plan(
        {occurrence: (char, count)
         for line in lines for occurrence, char, count in line},
        lines=[[occurrence for occurrence, _, _ in line] for line in lines],
    )


def compress(order, runs):
    return ALG._compress(expand([run for occurrence in order for run in runs[occurrence]]))


EXAMPLE = {
    1: (('a', 9),),
    2: (('a', 1),),
    3: (('a', 2), ('b', 1)),
}


def test_worked_example():
    plan = ALG.merge_plan(EXAMPLE, lines=[[1, 2], [3]], first=1)
    assert plan.order == (1, 2, 3)
    assert plan.fragment_sizes == (2, 1, 3)
    assert plan.compressed_size == 4
    assert isclose(plan.distance, 2 / 3)
    assert plan.runs == (
        MergedRun(char='a', count=12, fragments=(1, 2, 3)),
        MergedRun(char='b', count=1, fragments=(3,)),
    )
    assert plan.conflicts == ()


def test_worked_example_with_extra_constraint():
    plan = ALG.merge_plan(EXAMPLE, lines=[[1, 2], [3]], first=1, before=[(3, 2)])
    assert plan.order == (1, 3, 2)
    assert plan.fragment_sizes == (2, 3, 1)
    assert plan.compressed_size == 5
    assert isclose(plan.distance, 1)
    assert plan.runs == (
        MergedRun(char='a', count=11, fragments=(1, 3)),
        MergedRun(char='b', count=1, fragments=(3,)),
        MergedRun(char='a', count=1, fragments=(2,)),
    )


def test_fragment_objects():
    plan = ALG.merge_plan(EXAMPLE, lines=[[1, 2], [3]], first=1)
    assert plan.fragments == (
        Fragment(occurrence=1, runs=(Run(char='a', count=9),)),
        Fragment(occurrence=2, runs=(Run(char='a', count=1),)),
        Fragment(occurrence=3, runs=(Run(char='a', count=2), Run(char='b', count=1))),
    )


def test_matches_entry_without_constraints():
    # Without ordering constraints the new planner must agree with the
    # existing RLENCD entry point, which minimizes over all permutations.
    texts = {
        1: expand(EXAMPLE[1]),
        2: expand(EXAMPLE[2]),
        3: expand(EXAMPLE[3]),
    }
    plan = ALG.merge_plan({1: [('a', 9)], 2: [('a', 1)], 3: [('a', 2), ('b', 1)]})
    assert plan.order == (1, 2, 3)
    assert plan.compressed_size == min(len(ALG._compress(''.join(p))) for p in permutations(texts.values()))
    assert isclose(plan.distance, textdistance.rle_ncd(*texts.values()))


def test_merged_runs_trace_original_fragments():
    plan = ALG.merge_plan(EXAMPLE, lines=[[1, 2], [3]], first=1)
    total = 0
    for run in plan.runs:
        total += run.count
        assert run.fragments
    assert total == 9 + 1 + 3
    compressed = ''.join(
        str(run.count) + run.char if run.count > 2 else
        run.char if run.count == 1 else
        2 * run.char
        for run in plan.runs
    )
    assert compressed == ALG._compress('a' * 12 + 'b')


def _brute(lines, before=(), first=None):
    runs = {occurrence: fragments for line in lines for occurrence, fragments in line}
    order_all = list(runs)
    best = None
    for permutation in permutations(order_all):
        if any(permutation.index(earlier) >= permutation.index(later) for earlier, later in before):
            continue
        if first is not None and permutation[0] != first:
            continue
        legal = all(
            [permutation.index(occurrence) for occurrence, _ in line] == sorted(
                permutation.index(occurrence) for occurrence, _ in line)
            for line in lines
        )
        if not legal:
            continue
        size = len(ALG._compress(''.join(expand(runs[occurrence]) for occurrence in permutation)))
        candidate = (size, permutation)
        if best is None or candidate < best:
            best = candidate
    return best


@pytest.mark.parametrize('seed', range(40))
def test_against_brute_force(seed):
    rnd = Random(seed)
    lines = []
    occurrence = 0
    for _ in range(rnd.choice((1, 2, 3))):
        line = []
        for _ in range(rnd.randint(1, 3)):
            occurrence += 1
            char = rnd.choice('abc')
            count = rnd.randint(1, 12)
            if rnd.random() < 0.4:
                fragments = ((char, count), (rnd.choice('abc'), rnd.randint(1, 12)))
                if fragments[0][0] == fragments[1][0]:
                    fragments = (fragments[0],)
            else:
                fragments = ((char, count),)
            line.append((occurrence, fragments))
        lines.append(line)
    total = sum(len(line) for line in lines)
    if total > 8:
        return
    before = ()
    if total > 1 and rnd.random() < 0.5:
        a, b = rnd.sample(range(1, total + 1), 2)
        before = ((a, b),)
    first = rnd.randint(1, total) if rnd.random() < 0.3 else None
    occurrences = {occurrence: fragments for line in lines for occurrence, fragments in line}
    plan = ALG.merge_plan(
        occurrences,
        lines=[[occurrence for occurrence, _ in line] for line in lines],
        before=before,
        first=first,
    )
    expected = _brute(lines, before=before, first=first)
    if expected is None:
        assert plan.conflicts or plan.order is None
        return
    assert plan.conflicts == ()
    assert plan.order == expected[1]
    assert plan.compressed_size == expected[0]


def test_tie_breaks_lexicographically():
    # Both orders compress to "aa"; the lexicographically first sequence wins
    # regardless of dictionary insertion order.
    plan = ALG.merge_plan({2: [('a', 1)], 1: [('a', 1)]}, lines=[[1, 2]])
    assert plan.order == (1, 2)
    plan = ALG.merge_plan({1: [('a', 1)], 2: [('a', 1)]}, lines=[[2], [1]])
    assert plan.order == (1, 2)


def test_conflicts_are_reported_separately():
    plan = ALG.merge_plan(
        {1: [('a', 1)], 2: [('b', 1)]},
        lines=[[1, 2]],
        before=[(2, 1)],
    )
    assert plan.order is None and plan.compressed_size is None and plan.distance is None
    assert plan.conflicts == (
        OrderConflict(earlier=1, later=2, reason='line 0'),
        OrderConflict(earlier=2, later=1, reason='before'),
    )


def test_transitive_conflict():
    plan = ALG.merge_plan(
        {1: [('a', 1)], 2: [('b', 1)], 3: [('c', 1)]},
        lines=[[1, 2, 3]],
        before=[(3, 1)],
    )
    assert plan.order is None
    assert {conflict.reason for conflict in plan.conflicts} == {'line 0', 'before'}


def test_billion_counts_stay_compact():
    plan = ALG.merge_plan(
        {1: [('Z', 4_000_000_000)], 2: [('Z', 3_000_000_000)], 3: [('q', 1)]},
        lines=[[1, 2], [3]],
    )
    assert plan.order == (1, 2, 3)
    assert plan.runs[0] == MergedRun(char='Z', count=7_000_000_000, fragments=(1, 2))
    assert plan.compressed_size == len('7000000000Z') + 1
    # fragment sizes: 4e9 -> 11, 3e9 -> 11, single 'q' -> 1
    assert isclose(plan.distance, (len('7000000000Z') + 1 - 1 * 2) / 11)


def test_empty_fragments():
    plan = ALG.merge_plan({1: [], 2: [('a', 1)]})
    assert plan.order == (1, 2)
    assert plan.fragment_sizes == (0, 1)
    assert plan.compressed_size == 1
    assert plan.distance == 1
    assert ALG.merge_plan({}) == MergePlan((), (), (), 0, 0, (), ())


@pytest.mark.parametrize('occurrences, kwargs, error', [
    ({1: [('aa', 1)]}, {}, ValueError),
    ({1: [('a', 0)]}, {}, ValueError),
    ({1: [('a', 1)]}, {'first': 2}, ValueError),
    ({1: [('a', 1)]}, {'before': [(1, 2)]}, ValueError),
])
def test_invalid_input(occurrences, kwargs, error):
    with pytest.raises(error):
        ALG.merge_plan(occurrences, **kwargs)


def test_qval_must_be_one():
    with pytest.raises(ValueError):
        textdistance.RLENCD(qval=2).merge_plan({1: [('a', 1)]})
