# built-in
from itertools import combinations
from math import isclose

# external
import pytest

# project
import textdistance


ALIASES = {('A', 'X'), ('A', 'Y'), ('B', 'X')}


def brute_force_maximum(left, right, aliases):
    symmetric = set(aliases) | {(right_token, left_token) for left_token, right_token in aliases}
    edges = {
        (left_index, right_index)
        for left_index, left_token in enumerate(left)
        for right_index, right_token in enumerate(right)
        if left_token == right_token or (left_token, right_token) in symmetric
    }
    for size in range(min(len(left), len(right)), 0, -1):
        for selected in combinations(edges, size):
            if len({left_index for left_index, _ in selected}) == size:
                if len({right_index for _, right_index in selected}) == size:
                    return size
    return 0


def test_maximum_cardinality_avoids_greedy_trap():
    result = textdistance.Tversky(ks=[1, 1]).match(['A', 'B', 'A'], ['X', 'Y'], ALIASES)
    assert len(result.pairs) == 2
    assert result.pairs == ((0, 1), (1, 0))
    assert result.left_unmatched == (2,)
    assert result.right_unmatched == ()
    assert isclose(result.similarity, 2 / 3)


def test_stable_evidence_prefers_earliest_left_occurrence():
    result = textdistance.Tversky(ks=[1, 1]).match(['A', 'A'], ['A'])
    assert result.pairs == ((0, 0),)
    assert result.left_unmatched == (1,)


def test_control_has_no_transitive_alias():
    both = textdistance.Tversky(ks=[1, 1]).match(['A', 'B'], ['X'], ALIASES)
    assert both.pairs == ((0, 0),)
    assert both.left_unmatched == (1,)
    assert isclose(both.similarity, 1 / 2)

    no_edge = textdistance.Tversky(ks=[1, 1]).match(['A', 'B'], ['X'], {('A', 'X')})
    assert no_edge.pairs == ((0, 0),)
    assert no_edge.left_unmatched == (1,)

    different_side = textdistance.Tversky(ks=[1, 1]).match(['B', 'A'], ['X'], ALIASES)
    assert different_side.pairs == ((0, 0),)
    assert different_side.left_unmatched == (1,)


def test_swapped_sides_recompute_directionality():
    forward = textdistance.Tversky(ks=[3, 1]).match(['A', 'B', 'A'], ['X', 'Y'], ALIASES)
    backward = textdistance.Tversky(ks=[3, 1]).match(['X', 'Y'], ['A', 'B', 'A'], ALIASES)

    assert forward.pairs == ((0, 1), (1, 0))
    assert backward.pairs == ((0, 1), (1, 0))
    assert forward.left_unmatched == (2,)
    assert forward.right_unmatched == ()
    assert backward.left_unmatched == ()
    assert backward.right_unmatched == (2,)
    assert isclose(forward.similarity, 2 / (2 + 3 * 1))
    assert isclose(backward.similarity, 2 / (2 + 1 * 1))


def test_equal_tokens_match_without_aliases():
    result = textdistance.Tversky(ks=[1, 1]).match(['A', 'B'], ['B', 'A'])
    assert result.pairs == ((0, 1), (1, 0))
    assert result.left_unmatched == ()
    assert result.right_unmatched == ()
    assert isclose(result.similarity, 1.0)


def test_each_occurrence_matches_once():
    result = textdistance.Tversky(ks=[1, 1]).match(['A', 'A', 'A'], ['A'])
    assert result.pairs == ((0, 0),)
    assert result.left_unmatched == (1, 2)
    assert isclose(result.similarity, 1 / 3)


def test_aliases_accept_mapping_and_predicate():
    mapping = textdistance.Tversky(ks=[1, 1]).match(
        ['A', 'B', 'A'],
        ['X', 'Y'],
        {'A': {'X', 'Y'}, 'B': {'X'}},
    )
    assert mapping.pairs == ((0, 1), (1, 0))

    predicate = textdistance.Tversky(ks=[1, 1]).match(
        ['A', 'B', 'A'],
        ['X', 'Y'],
        lambda left, right: (left, right) in ALIASES,
    )
    assert predicate.pairs == ((0, 1), (1, 0))


def test_report_and_score_only_entry_points():
    report = textdistance.Tversky(ks=[1, 1]).match(['A', 'B'], ['X'], ALIASES)
    assert textdistance.Tversky(ks=[1, 1]).bag_similarity(['A', 'B'], ['X'], ALIASES) == report.similarity
    assert textdistance.Tversky(ks=[1, 1]).similarity_bag(['A', 'B'], ['X'], ALIASES) == report.similarity
    assert textdistance.TverskyBag(ks=[1, 1])(['A', 'B'], ['X'], ALIASES) == report.similarity
    assert tuple(report) == (report.pairs, report.left_unmatched, report.right_unmatched, report.similarity)
    assert report == tuple(report)
    assert report == dict(report)
    assert report['pairs'] == report.pairs
    assert report['score'] == report.similarity
    assert float(report) == report.similarity
    assert textdistance.Tversky(ks=[1, 1]).match_bag(['A', 'B'], ['X'], ALIASES) == report


def test_constructor_level_aliases_and_bag_mode():
    configured = textdistance.Tversky(ks=[1, 1], aliases=ALIASES)
    assert configured(['A', 'B', 'A'], ['X', 'Y']).pairs == ((0, 1), (1, 0))

    explicitly_bagged = textdistance.Tversky(ks=[1, 1], bag=True)
    assert explicitly_bagged(['A', 'B'], ['B', 'A']).pairs == ((0, 1), (1, 0))

    legacy = textdistance.Tversky(ks=[1, 1])
    assert legacy.bag is False
    assert legacy('test', 'text') == 0.6


def test_alpha_beta_override():
    result = textdistance.Tversky(ks=[2, 3]).match(['A', 'B', 'A'], ['X', 'Y'], ALIASES, alpha=4, beta=5)
    assert isclose(result.similarity, 2 / (2 + 4 * 1 + 5 * 0))


def test_set_mode_keeps_first_occurrence():
    tokens = textdistance.Tversky(ks=[1, 1], as_set=True).match(['A', 'A', 'B'], ['A', 'B', 'B'])
    assert tokens.pairs == ((0, 0), (2, 1))
    assert tokens.left_unmatched == ()
    assert tokens.right_unmatched == ()
    assert isclose(tokens.similarity, 1.0)

    unmatched = textdistance.Tversky(ks=[1, 1], as_set=True).match('aaa', 'a')
    assert unmatched.pairs == ((0, 0),)
    assert unmatched.left_unmatched == ()
    assert unmatched.right_unmatched == ()


@pytest.mark.parametrize('left, right', [
    (['A', 'B'], ['X', 'Y']),
    (['A', 'B', 'A'], ['X', 'Y']),
    (['A', 'B', 'A', 'C'], ['X', 'Y', 'A']),
])
def test_cardinality_matches_brute_force(left, right):
    result = textdistance.Tversky(ks=[1, 1]).match(left, right, ALIASES)
    assert len(result.pairs) == brute_force_maximum(left, right, ALIASES)


def test_legacy_tversky_is_unchanged():
    assert textdistance.Tversky(ks=[1, 1])('test', 'text') == 0.6
    assert textdistance.tversky('test', 'text') == 0.6
    assert textdistance.Tversky(ks=[1, 1], as_set=True)('test', 'text') == 0.5
    assert textdistance.Tversky(ks=[.5, .5])('test', 'text') == 0.75
