# external
import pytest

# project
import textdistance


ALG = textdistance.Levenshtein(external=False)


def _apply_alignment(left, right, alignment):
    """Rebuild the right sequence from the left one using the edit script."""
    rebuilt = []
    for left_index, right_index, operation in alignment:
        if operation == 'delete':
            assert right_index is None
            assert 0 <= left_index < len(left)
            continue
        assert 0 <= right_index < len(right)
        if operation == 'insert':
            assert left_index is None
        else:
            assert 0 <= left_index < len(left)
            if operation == 'equal':
                assert left[left_index] == right[right_index]
        rebuilt.append(right[right_index])
    return rebuilt


@pytest.mark.parametrize('left, right, reviewed1, reviewed2, expected', [
    # task example: moving one token around the reviewed anchor costs 2 edits
    (['x', 'A', 'b'], ['A', 'x', 'b'], [1], [0], 2),
    # an insertion between two reviewed tokens stays a single insertion
    (['A', 'B'], ['A', 'x', 'B'], [0, 1], [0, 2], 1),
    # deletions around an anchor are still plain deletions
    (['x', 'A', 'b', 'y'], ['A', 'b'], [1], [0], 2),
    # without reviewed tokens the result is plain Levenshtein
    (['k', 'A', 'b'], ['A', 'x', 'b'], [], [], 2),
    (['a', 'b', 'c'], ['x', 'y', 'z'], [], [], 3),
])
def test_reconcile_distance(left, right, reviewed1, reviewed2, expected):
    result = ALG.reconcile(left, right, reviewed1, reviewed2, budget=expected)
    assert result.distance == expected
    assert _apply_alignment(left, right, result.alignment) == right
    operations = [operation for _, _, operation in result.alignment]
    assert operations.count('replace') + operations.count('delete') + operations.count('insert') == expected
    if not reviewed1 and not reviewed2:
        assert result.distance == ALG(left, right)


def test_task_example_alignment_is_not_two_substitutions():
    result = ALG.reconcile(
        ['x', 'A', 'b'], ['A', 'x', 'b'],
        reviewed1=[1], reviewed2=[0], budget=2,
    )
    assert result.distance == 2
    assert result.anchors == ((1, 0, 'A'),)
    assert result.alignment == (
        (0, None, 'delete'),
        (1, 0, 'equal'),
        (None, 1, 'insert'),
        (2, 2, 'equal'),
    )
    anchor_rows = [row for row in result.alignment if row[2] == 'equal' and row[:2] == (1, 0)]
    assert len(anchor_rows) == 1


def test_budget_exceeded_reports_required_distance():
    with pytest.raises(textdistance.BudgetExceeded) as exc_info:
        ALG.reconcile(
            ['x', 'A', 'b'], ['A', 'x', 'b'],
            reviewed1=[1], reviewed2=[0], budget=1,
        )
    error = exc_info.value
    assert error.budget == 1
    assert error.required == 2
    assert isinstance(error, textdistance.ReconcileError)


def test_anchor_conflict_identifies_the_pair():
    with pytest.raises(textdistance.AnchorConflict) as exc_info:
        ALG.reconcile(
            ['x', 'A', 'b'], ['B', 'x', 'b'],
            reviewed1=[1], reviewed2=[0], budget=99,
        )
    error = exc_info.value
    assert error.pair_index == 0
    assert error.left_token == 'A'
    assert error.right_token == 'B'
    assert isinstance(error, textdistance.ReconcileError)


def test_anchor_conflict_on_second_pair():
    with pytest.raises(textdistance.AnchorConflict) as exc_info:
        ALG.reconcile(
            ['A', 'x', 'C'], ['A', 'y', 'D'],
            reviewed1=[0, 2], reviewed2=[0, 2], budget=99,
        )
    assert exc_info.value.pair_index == 1
    assert (exc_info.value.left_token, exc_info.value.right_token) == ('C', 'D')


def test_reviewed_count_mismatch_is_a_conflict():
    with pytest.raises(textdistance.AnchorConflict):
        ALG.reconcile(['A', 'b'], ['A', 'b'], reviewed1=[0], reviewed2=[], budget=9)


def test_unmarked_equal_token_cannot_stand_in_for_anchor():
    # both reviewed A tokens must pair by review order, not by nearest equal value
    result = ALG.reconcile(['A', 'A'], ['A', 'A'], reviewed1=[0], reviewed2=[1], budget=2)
    assert result.anchors == ((0, 1, 'A'),)
    assert result.distance == 2
    assert _apply_alignment(['A', 'A'], ['A', 'A'], result.alignment) == ['A', 'A']


def test_anchors_cannot_be_inserted_deleted_or_replaced():
    result = ALG.reconcile(
        ['A', 'b', 'C'], ['A', 'x', 'C'],
        reviewed1=[0, 2], reviewed2=[0, 2], budget=1,
    )
    anchor_pairs = {(row[0], row[1]) for row in result.alignment if row[2] == 'equal'}
    assert (0, 0) in anchor_pairs
    assert (2, 2) in anchor_pairs
    assert all(row[2] != 'replace' or (row[0], row[1]) not in {(0, 0), (2, 2)}
               for row in result.alignment)


def test_zero_budget_accepts_only_identical_sequences():
    result = ALG.reconcile(['A', 'b'], ['A', 'b'], [0, 1], [0, 1], budget=0)
    assert result.distance == 0
    assert all(operation == 'equal' for _, _, operation in result.alignment)

    with pytest.raises(textdistance.BudgetExceeded):
        ALG.reconcile(['A', 'b'], ['A', 'c'], [0], [0], budget=0)


def test_reconcile_works_on_plain_strings():
    result = ALG.reconcile('abc', 'axc', reviewed1=[0, 2], reviewed2=[0, 2], budget=1)
    assert result.distance == 1
    assert result.anchors == ((0, 0, 'a'), (2, 2, 'c'))
    assert _apply_alignment(list('abc'), list('axc'), result.alignment) == list('axc')


def test_reconcile_respects_word_tokenization():
    lev = textdistance.Levenshtein(qval=None, external=False)
    result = lev.reconcile(
        'one anchor three', 'one extra anchor three',
        reviewed1=[1], reviewed2=[2], budget=1,
    )
    assert result.distance == 1
    assert result.anchors == ((1, 2, 'anchor'),)


def test_reviewed_positions_are_validated():
    with pytest.raises(ValueError):
        ALG.reconcile(['A'], ['A'], reviewed1=[5], reviewed2=[0], budget=1)
    with pytest.raises(ValueError):
        ALG.reconcile(['A', 'b'], ['A', 'b'], reviewed1=[0, 0], reviewed2=[0, 1], budget=1)


def test_plain_levenshtein_rules_remain_unchanged():
    lev = textdistance.Levenshtein(external=False)
    assert lev.distance('test', 'text') == 1
    assert lev.normalized_distance('test', 'text') == 0.25
    assert lev.normalized_similarity('test', 'text') == 0.75
