from itertools import product

import numpy as np
from numpy import arange, array, intp
from pytest import raises

from hypothesis import given, assume
from hypothesis.strategies import integers, lists, one_of, sampled_from

from ..overlap import preview_writes, MemoryLimitExceeded
from ..chunking import ChunkSize

from .helpers import prod, slices, ints

def _apply_numpy(shape, writes):
    """Assign a sheet number to every element with NumPy's own semantics."""
    a = np.full(shape, -1, dtype=np.int64)
    errors = []
    for sheet, idx in enumerate(writes):
        try:
            value = np.full(np.asarray(np.zeros(shape)[idx]).shape, sheet)
            a[idx] = value
        except Exception as e:
            errors.append((sheet, e))
    return a, errors

def _apply_preview(preview):
    a = np.full(preview.shape, -1, dtype=np.int64)
    for occurrence in preview.occurrences:
        a[occurrence.cell] = occurrence.sheet
    return a

def test_preview_cross_sheet_conflict_and_last_write():
    preview = preview_writes((4, 4), ChunkSize((2, 2)), [
        ([0], [1]),
        ([1], [1]),
        ([[0], [0]], [[1], [1]]),
    ])
    assert preview.shape == (4, 4)
    assert [s.status for s in preview.sheets] == ['ok'] * 3
    assert [s.count for s in preview.sheets] == [1, 1, 2]

    conflict = preview.conflicts[0]
    assert conflict.cell == (0, 1)
    assert conflict.serials == (0, 2, 3)
    assert conflict.kind == 'cross-sheet'
    assert conflict.final.serial == 3
    assert preview.final_writer((0, 1)) is conflict.final
    assert preview.occurrences[0].overwritten_by is conflict.final
    assert preview.occurrences[0].survives is False

def test_preview_within_sheet_duplicate():
    preview = preview_writes((6, 6), ChunkSize((2, 2)), [
        (array([3, 3, 3]), array([3, 3, 3])),
    ])
    assert len(preview.conflicts) == 1
    conflict = preview.conflicts[0]
    assert conflict.cell == (3, 3)
    assert conflict.kind == 'within-sheet'
    assert conflict.serials == (0, 1, 2)
    assert preview.occurrences[0].survives is False
    assert preview.occurrences[1].survives is False
    assert preview.occurrences[2].survives is True

def test_preview_shared_chunk_without_shared_element():
    preview = preview_writes((4, 4), ChunkSize((2, 2)), [
        ([0], [2]),
        ([0], [3]),
    ])
    assert preview.candidate_chunks == frozenset({(0, 1)})
    assert preview.conflict_chunks == frozenset()
    assert preview.conflicts == ()
    assert preview.chunk_of((0, 2)) == (0, 1)
    assert preview.chunk_of((0, 3)) == (0, 1)

def test_preview_empty_and_error_sheets_are_verifiable():
    preview = preview_writes((4, 4), ChunkSize((2, 2)), [
        ([],),
        ([0], [0]),
        (array([0, 1]), array([2, 3, 4])),
    ])
    assert [s.status for s in preview.sheets] == ['empty', 'ok', 'error']
    assert preview.sheets[0].count == 0
    assert preview.sheets[2].count == 0
    assert isinstance(preview.sheets[2].error, IndexError)
    # The valid sheet is still evaluated.
    assert preview.final_writer((0, 0)).sheet == 1

def test_preview_does_not_allocate_the_full_shape():
    shape = (10**12, 10**12, 10**12)
    preview = preview_writes(shape, (10**6, 10**6, 10**6), [
        ([10**12 - 1], [10**12 - 5], [7]),
        ([10**12 - 1], [10**12 - 5], [7]),
    ])
    assert len(preview.occurrences) == 2
    conflict = preview.conflicts[0]
    assert conflict.cell == (10**12 - 1, 10**12 - 5, 7)
    assert conflict.chunk == (999999, 999999, 0)
    assert preview.occurrences_at(conflict.cell)[-1].serial == 1
    assert preview.final_writer(conflict.cell).sheet == 1
    # The chunk query is arithmetic and does not materialize anything.
    assert preview.chunk_of((123, 456, 789)) == (0, 0, 0)

def test_preview_memory_limit():
    # Far too many selected elements for 64 MiB.
    with raises(MemoryLimitExceeded):
        preview_writes((10**6, 10**6), (100, 100), [slice(None), slice(None)])

    # A small limit can also be enforced explicitly.
    with raises(MemoryLimitExceeded):
        preview_writes((1000,), (1,), [slice(None)], memory_limit=1024)

    # A large limit allows it.
    preview = preview_writes((1000,), (1,), [slice(None)], memory_limit=10*2**20)
    assert len(preview.occurrences) == 1000

def test_preview_huge_but_narrow():
    # A shape of 10**24 elements with a tiny selected region must not take
    # time or memory proportional to the full shape.
    import time
    start = time.time()
    preview = preview_writes((10**12, 10**12), (10**6, 10**6), [
        (slice(0, 2), slice(0, 3)),
        (slice(0, 2), slice(0, 3)),
    ])
    assert time.time() - start < 5
    assert len(preview.occurrences) == 12
    assert len(preview.conflicts) == 6

def test_preview_empty_array_with_large_slice_is_sparse():
    # An empty integer array selects nothing even though it shares a tuple
    # with a slice over a huge axis. The preview must not walk that axis.
    preview = preview_writes((10**12,), (1,), [([],), (0,)])
    assert [s.status for s in preview.sheets] == ['empty', 'ok']
    assert preview.sheets[0].count == 0
    assert preview.sheets[1].count == 1


def test_preview_names_mapping():
    preview = preview_writes((4, 4), (2, 2), {
        'a': ([0], [0]),
        'b': ([0], [0]),
    })
    assert [s.name for s in preview.sheets] == ['a', 'b']
    assert preview.sheet('a').status == 'ok'
    assert preview.occurrences_for_sheet('b')[0].serial == 1
    assert preview.final_writer((0, 0)).sheet == 'b'
    with raises(KeyError):
        preview.sheet('c')

def test_preview_names_sequence():
    preview = preview_writes((4, 4), (2, 2), [([0], [0]), ([1], [1])],
                             names=['first', 'second'])
    assert [s.name for s in preview.sheets] == ['first', 'second']
    with raises(ValueError):
        preview_writes((4, 4), (2, 2), [1, 2], names=['only'])

def test_preview_chunk_size_must_match_shape():
    with raises(ValueError):
        preview_writes((4, 4), (2,), [0])

def test_preview_reverse_and_boolean_match_numpy():
    shape = (4, 4)
    writes = [
        (slice(None), slice(None, None, -1)),
        (array([True, False, True, False]), 2),
        ([0, 1], [3, 0]),
    ]
    expected, errors = _apply_numpy(shape, writes)
    assert not errors
    preview = preview_writes(shape, (2, 2), writes)
    assert np.array_equal(_apply_preview(preview), expected)

def test_preview_reverse_slice_conflict():
    preview = preview_writes((5,), (2,), [
        slice(None, None, -1),
        [0, 1],
    ])
    # Cells 0 and 1 are written twice, by the reversed sheet first.
    assert [c.cell for c in preview.conflicts] == [(0,), (1,)]
    assert all(c.kind == 'cross-sheet' for c in preview.conflicts)
    assert all(c.final.sheet == 1 for c in preview.conflicts)
    assert preview.occurrences[0].cell == (4,)
    assert preview.occurrences_at((0,))[0].sheet == 0

def test_preview_no_false_conflict_between_reverse_and_forward():
    # A reversed sheet and a forward sheet that touch the same chunks but
    # never the same element must not be reported as a conflict.
    preview = preview_writes((6,), (3,), [
        slice(5, 3, -1),
        slice(0, 3),
    ])
    assert preview.candidate_chunks == frozenset()
    assert preview.conflicts == ()

def test_preview_reverse_within_sheet_duplicate_and_final_impact():
    # A reversed slice visits chunks in decreasing order, but within each
    # chunk the elements are visited in the order the slice produces them.
    # The final writer of each cell must be the last occurrence in that order.
    shape = (5,)
    preview = preview_writes(shape, (2,), [
        slice(None, None, -1),
        [4, 4],
    ])
    assert [o.cell for o in preview.occurrences] == [(4,), (3,), (2,), (1,), (0,), (4,), (4,)]
    assert [o.serial for o in preview.occurrences] == list(range(7))
    conflict = preview.conflicts[0]
    assert conflict.cell == (4,)
    assert conflict.serials == (0, 5, 6)
    assert conflict.final.serial == 6
    assert preview.occurrences[0].survives is False
    assert preview.occurrences[5].survives is False
    assert preview.occurrences[6].survives is True


def test_preview_broadcast_failure_leaves_others_evaluated():
    preview = preview_writes((4, 4), (2, 2), [
        (array([0, 1]), array([2, 3, 4])),
        ([0], [0]),
        ([0], [0]),
    ])
    assert [s.status for s in preview.sheets] == ['error', 'ok', 'ok']
    assert preview.final_writer((0, 0)).sheet == 2

def test_preview_scalar_booleans_mixed_with_arrays():
    shape = (4, 4)
    writes = [
        (array([2, 3]), True),
        (True, array([2, 3])),
        (False, [0]),
        ([True, False, True, False], True),
    ]
    expected, errors = _apply_numpy(shape, writes)
    assert not errors
    preview = preview_writes(shape, (2, 2), writes)
    assert np.array_equal(_apply_preview(preview), expected)

def test_preview_occurrence_numbering():
    preview = preview_writes((3, 3), (1, 1), [
        (slice(2, 0, -1), 0),
        (1, slice(2, 0, -1)),
    ])
    assert [(o.serial, o.sheet, o.position, o.cell)
            for o in preview.occurrences] == [
        (0, 0, 0, (2, 0)),
        (1, 0, 1, (1, 0)),
        (2, 1, 0, (1, 2)),
        (3, 1, 1, (1, 1)),
    ]

_random_values = [
    slice(None), slice(None, None, -1), slice(0, 4, 2), 0, -1,
    [0, 1], [0, 0], [], [True, False, True, False],
    array([True, True, False, False]),
]

@given(
    shape=sampled_from([(4,), (5,), (4, 4), (3, 5)]),
    sheets=lists(sampled_from(_random_values), min_size=1, max_size=4),
)
def test_preview_matches_numpy(shape, sheets):
    writes = []
    for sheet in sheets:
        if len(shape) == 1:
            writes.append(sheet)
        else:
            # Only use scalar second components in multi-dimensional shapes.
            writes.append((sheet, sheet) if not isinstance(sheet, np.ndarray)
                          or sheet.ndim == 1 else (sheet,))
    expected, errors = _apply_numpy(shape, writes)
    assume(not errors)
    preview = preview_writes(shape, tuple(1 for _ in shape), writes)
    assert np.array_equal(_apply_preview(preview), expected)
