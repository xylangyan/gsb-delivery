"""Approval sheets shared by aggregations along two axes.

The module under test plans one code tensor for every approved choice.  The
tests pin the worked two-by-two sheet of the request - one code-zero member
per row and per column, a total of three, and four when the bottom-right
cell is pinned - and then the properties the sheet promises:
a single shared tensor, native coordinates, native broadcasting and memory
order, the distinction between an empty group and a zero-valued member, and
an account of a sheet that cannot be satisfied.
"""

import numpy as np
import pytest

import numpy_groupies as npg
import numpy_groupies.npg_numpy as npg_numpy
from numpy_groupies.allocation import (
    Block,
    Candidate,
    CandidateTemplate,
    Conflict,
    InfeasibleAllocation,
    OutputConstraint,
    allocate,
)


def _sheet(values=None, *, order="C"):
    """The two-by-two approval sheet of the request.

    Four original values of one, codes zero and one approved everywhere, code
    one free, and code zero costing ``[[0, 1], [2, 4]]``.  Both rows and both
    columns must hold exactly one code-zero member.
    """
    candidates = np.broadcast_to([0, 1], (2, 2, 2))
    costs = np.array([[[0, 0], [1, 0]], [[2, 0], [4, 0]]], dtype=float)
    template = CandidateTemplate.from_arrays(candidates, costs)
    block = Block((0, 0), template)
    signed = [OutputConstraint(axis=1, func="sum", coord=(row, 0), value=1) for row in range(2)]
    signed += [OutputConstraint(axis=0, func="sum", coord=(0, column), value=1) for column in range(2)]
    if values is None:
        values = np.ones((2, 2), dtype=int)
    return block, values, signed, template


def test_the_worked_sheet_costs_three():
    """The anti-diagonal is the cheapest arrangement and costs three.

    The two zeroes at the top-right and the bottom-left cost ``1 + 2``; the
    free ones at the other two positions add nothing.  The diagonal cannot
    satisfy one zero per row and per column, so this is also the only
    arrangement at that price.
    """
    block, values, signed, _template = _sheet()
    plan = allocate((block,), values=values, constraints=signed)
    np.testing.assert_array_equal(plan.codes, [[1, 0], [0, 1]])
    assert plan.cost == 3


def test_pinning_the_bottom_right_costs_four():
    """With the bottom-right cell at code zero, the diagonal is the only choice."""
    block, values, signed, _template = _sheet()
    plan = allocate((block,), values=values, constraints=signed, fixed={(1, 1): 0})
    np.testing.assert_array_equal(plan.codes, [[0, 1], [1, 0]])
    assert plan.cost == 4


def test_total_cost_is_the_sum_of_every_original_choice():
    """The plan's cost is the sum of the approved costs of its original cells."""
    block, values, signed, _template = _sheet()
    plan = allocate((block,), values=values, constraints=signed)
    total = sum(candidate.cost for _index, candidate in plan.selected.values())
    assert total == plan.cost
    assert [plan.selected[(0, 1)], plan.selected[(1, 0)]] == [
        (0, Candidate(0, 1.0)),
        (0, Candidate(0, 2.0)),
    ]


@pytest.mark.parametrize("axis", [1, -1])
def test_both_rows_and_columns_come_from_the_same_tensor(axis):
    """Both aggregations pass the one solved tensor, never a re-coded copy.

    The row aggregation of the plan and the same aggregation handed the
    tensor directly answer identically, cell for cell.
    """
    block, values, signed, _template = _sheet()
    plan = allocate((block,), values=values, constraints=signed)
    direct = npg_numpy.aggregate(plan.codes, values, func="sum", axis=axis, size=2, fill_value=0)
    np.testing.assert_array_equal(plan.aggregate(axis=axis, backend=npg_numpy), direct)
    counted = npg_numpy.aggregate(plan.codes, values, func="count", axis=axis, size=2)
    np.testing.assert_array_equal(plan.aggregate(axis=axis, backend=npg_numpy, func="count"), counted)


def test_native_output_coordinates_name_the_axis():
    """An output constraint names the cell in the native coordinates of its axis.

    ``axis=1`` puts the group last - ``(row, group)`` - and ``axis=0`` puts
    it first - ``(group, column)``.  The receipt of the signed cell carries
    the original coordinates that fell into it.
    """
    block, values, signed, _template = _sheet()
    plan = allocate((block,), values=values, constraints=signed)
    row = plan.output(axis=1, func="sum", coord=(0, 0))
    assert row.sources == ((0, 1),)
    column = plan.output(axis=0, func="sum", coord=(0, 0))
    assert column.sources == ((1, 0),)
    # the normalizing axis updates the coordinate's group entry only
    assert plan.output(axis=-1, func="sum", coord=(0, 1)).value == 1


def test_original_coordinates_are_the_public_identity():
    """A cell receipt is looked up by its original coordinate, not a flat number."""
    block, values, signed, _template = _sheet()
    plan = allocate((block,), values=values, constraints=signed)
    receipt = plan.receipt((0, 1))
    assert receipt.coord == (0, 1)
    assert receipt.code == 0
    assert receipt.cost == 1
    assert receipt.candidate_index == 0
    assert receipt.outputs == ((0, "sum", (0, 1)), (1, "sum", (0, 0)))
    assert set(plan.receipts()) == {(0, 0), (0, 1), (1, 0), (1, 1)}


def test_zero_value_member_is_occupied_while_the_sum_is_empty():
    """A zero-valued original cell joins its group without changing the sum.

    The count is the witness: the output cell's sum equals that of an empty
    group, and its count and occupancy do not.
    """
    values = np.ones((2, 2), dtype=int)
    values[0, 1] = 0
    block, _values, signed, _template = _sheet(values)
    # The zero original cell is the only one that can satisfy a zero sum; the
    # occupancy is what pins it into group zero rather than leaving the group
    # empty.
    shifted = [
        OutputConstraint(axis=1, func="sum", coord=(0, 0), value=0, occupied=True),
        OutputConstraint(axis=0, func="sum", coord=(0, 1), value=0, occupied=True),
    ]
    plan = allocate((block,), values=values, constraints=shifted)
    cell = plan.output(axis=1, func="sum", coord=(0, 0))
    assert cell.sum == 0
    assert cell.count == 1
    assert cell.occupied
    # the count of the same cell is exactly the number of sources
    assert plan.output(axis=1, func="count", coord=(0, 0)).value == 1


def test_a_count_can_distinguish_what_the_sum_cannot():
    """A constraint may ask for both the sum and the occupancy of one cell.

    A group with one zero member and an empty group both sum to zero, so
    ``occupied`` is what a signed output can ask for instead.
    """
    values = np.ones((2, 2), dtype=int)
    values[0, 1] = 0
    block, _values, signed, _template = _sheet(values)
    constraints = [
        OutputConstraint(axis=1, func="sum", coord=(0, 0), value=0, occupied=True),
        OutputConstraint(axis=0, func="sum", coord=(0, 1), value=0, occupied=True),
    ]
    plan = allocate((block,), values=values, constraints=constraints)
    assert plan.output(axis=1, func="sum", coord=(0, 0)).occupied
    assert plan.output(axis=0, func="sum", coord=(0, 1)).occupied


def test_broadcast_value_shape_and_both_orders():
    """A natively broadcast code tensor, in C and F order.

    The approval sheet is one row of two cells; the native values are a
    two-by-two grid the codes broadcast to, which is an aggregation form
    the package supports.  Both memory orders answer the same tensor and
    both axes name their output cells natively.
    """
    template = CandidateTemplate.from_cells(
        [[Candidate(0, 0), Candidate(1, 0)], [Candidate(0, 0), Candidate(1, 0)]],
        (1, 2),
    )
    for order in ("C", "F"):
        values = np.ones((2, 2), dtype=int, order=order)
        plan = allocate(
            (Block((0, 0), template),),
            values=values,
            constraints=[OutputConstraint(axis=0, func="sum", coord=(0, 1), value=2)],
        )
        assert plan.codes.shape == (1, 2)
        result = plan.aggregate(axis=0, backend=npg_numpy, order=order)
        assert result.shape == (2, 2)
        reference = npg_numpy.aggregate(plan.codes, values, func="sum", axis=0, size=2, order=order)
        np.testing.assert_array_equal(result, reference)


def test_shared_template_positions_choose_one_code_together():
    """Blocks point at one template, and a share key joins positions across blocks.

    The two-by-two template is placed twice on a four-by-two grid.  The
    top-left position of each block carries share key ``"same"``: whatever
    code one takes, the other takes too, so the shared decision has both
    approvals and pays both costs once each.
    """
    template = CandidateTemplate.from_cells(
        [[Candidate(0, 1), Candidate(1, 0)]] * 4,
        (2, 2),
    )
    blocks = (
        Block((0, 0), template, shared={(0, 0): "same"}),
        Block((2, 0), template, shared={(0, 0): "same"}),
    )
    values = np.ones((4, 2), dtype=int)
    plan = allocate(blocks, values=values)
    assert plan.codes[0, 0] == plan.codes[2, 0]
    # no constraint: each position takes its free candidate
    np.testing.assert_array_equal(plan.codes, np.ones((4, 2), dtype=int))
    # both blocks emitted as plain numpy arrays of their own template shape
    emitted = plan.emitted_blocks()
    assert len(emitted) == 2
    np.testing.assert_array_equal(emitted[0], plan.codes[0:2, :])
    np.testing.assert_array_equal(emitted[1], plan.codes[2:4, :])
    for block in emitted:
        assert isinstance(block, np.ndarray) and block.dtype.kind == "i"


def test_shared_key_without_a_common_code_is_infeasible():
    """A share key is useless when the participants approve no common code."""
    left = CandidateTemplate.from_cells([[Candidate(0, 0)]], (1,))
    right = CandidateTemplate.from_cells([[Candidate(1, 0)]], (1,))
    blocks = (
        Block((0,), left, shared={(0,): "join"}),
        Block((1,), right, shared={(0,): "join"}),
    )
    with pytest.raises(InfeasibleAllocation) as excinfo:
        allocate(blocks, values=np.ones(2, dtype=int))
    conflict = excinfo.value.conflict
    assert conflict.coords == ((0,), (1,))
    assert conflict.outputs == ()


def test_no_tensor_names_the_outputs_that_cannot_hold():
    """An unsatisfiable sheet reports the actual output cells and positions.

    Two rows must each have a group-zero sum of one, but every approved
    value of the first row is zero: no arrangement can make that row's
    group-zero sum one.  The conflict names the row aggregation cell.
    """
    template = CandidateTemplate.from_cells([[Candidate(0, 1), Candidate(1, 0)]] * 4, (2, 2))
    block = Block((0, 0), template)
    values = np.ones((2, 2), dtype=int)
    values[0, :] = 0
    constraints = [
        OutputConstraint(axis=1, func="sum", coord=(0, 0), value=1),
        OutputConstraint(axis=1, func="sum", coord=(1, 0), value=1),
    ]
    with pytest.raises(InfeasibleAllocation) as excinfo:
        allocate((block,), values=values, constraints=constraints)
    conflict = excinfo.value.conflict
    assert conflict.blocks == (0,)
    # the first row is the contradiction: every approved code there puts a
    # zero into group zero, so the row's group zero can never sum to one
    assert conflict.coords == ((0, 0), (0, 1))
    assert conflict.outputs == ((1, "sum", (0, 0)),)
    assert all(isinstance(constraint, OutputConstraint) for constraint in conflict.constraints)


def test_uncovered_grid_names_the_missing_position():
    """A grid with a hole cannot be planned, and the hole is named."""
    template = CandidateTemplate.from_cells([[Candidate(0, 0)]], (1, 1))
    with pytest.raises(InfeasibleAllocation) as excinfo:
        allocate((Block((0, 0), template),), values=np.ones((2, 2)), shape=(2, 2))
    conflict = excinfo.value.conflict
    assert conflict.coords[0] in {(0, 1), (1, 0), (1, 1)}
    assert "no approved candidate" in conflict.message


def test_pin_outside_the_approval_is_refused():
    """A fixed code the cell does not approve is an infeasible sheet."""
    block, values, signed, _template = _sheet()
    with pytest.raises(InfeasibleAllocation) as excinfo:
        allocate((block,), values=values, constraints=signed, fixed={(0, 0): 2})
    assert excinfo.value.conflict.coords == ((0, 0),)


def test_the_tie_rule_walks_positions_then_candidate_order():
    """Two equal-cost arrangements resolve to the lexicographically first one.

    With both zeroes free, every arrangement with one zero in each row and
    column is feasible and costs nothing.  The two candidates at ``(0, 0)``
    are listed code 0 first, so the winning tensor takes code 0 there; the
    rest follows in C order.
    """
    candidates = np.broadcast_to([0, 1], (2, 2, 2))
    costs = np.zeros((2, 2, 2))
    template = CandidateTemplate.from_arrays(candidates, costs)
    signed = [OutputConstraint(axis=1, func="sum", coord=(row, 0), value=1) for row in range(2)]
    signed += [OutputConstraint(axis=0, func="sum", coord=(0, column), value=1) for column in range(2)]
    plan = allocate((Block((0, 0), template),), values=np.ones((2, 2), dtype=int), constraints=signed)
    np.testing.assert_array_equal(plan.codes, [[0, 1], [1, 0]])
    assert plan.cost == 0


def test_negative_axis_constraint_normalizes_the_group_entry():
    """A constraint signed with ``axis=-1`` is the ``axis=1`` cell.

    The group entry is the last one on both, so the normalized receipt is the
    same object's cell and the aggregate reads the same tensor.
    """
    block, values, signed, _template = _sheet()
    negative = [OutputConstraint(axis=-1, func="sum", coord=(row, 0), value=1) for row in range(2)]
    plan = allocate(
        (block,),
        values=values,
        constraints=negative + signed[2:],
    )
    np.testing.assert_array_equal(plan.codes, [[1, 0], [0, 1]])
    assert plan.cost == 3
    assert plan.output(axis=-1, func="sum", coord=(0, 0)).coord == (0, 0)
    # the stored constraint carries the normalized axis, not the spelling
    assert plan.constraints[0].axis == 1


def test_receipts_are_the_same_values_in_both_memory_orders():
    """The slots of the signed cells stay the same under a Fortran tensor."""
    for order in ("C", "F"):
        block, values, signed, _template = _sheet()
        plan = allocate((block,), values=values, constraints=signed, order=order)
        if order == "F":
            assert plan.codes.flags.f_contiguous
        else:
            assert plan.codes.flags.c_contiguous
        for constraint in signed:
            receipt = plan.output(constraint.axis, constraint.func, constraint.coord)
            assert receipt.value == constraint.value


def test_emitted_blocks_are_plain_arrays_the_numpy_backend_reads():
    """Every emitted block is an ordinary integer array of its template shape.

    The blocks are slices of the one shared tensor - no object wrapper, no
    per-broadcast copy - and the ordinary NumPy aggregate consumes each of
    them directly.
    """
    template = CandidateTemplate.from_cells([[Candidate(0, 1), Candidate(1, 0)]] * 4, (2, 2))
    blocks = (Block((0, 0), template), Block((0, 2), template))
    plan = allocate(blocks, values=np.ones((2, 4), dtype=int))
    emitted = plan.emitted_blocks()
    assert emitted[0].shape == (2, 2)
    assert emitted[1].shape == (2, 2)
    for block in emitted:
        assert np.ndarray is type(block)
        npg_numpy.aggregate(block.ravel(), np.ones(block.size), func="sum", size=2)


def test_candidate_template_is_one_object_shared_by_blocks():
    """Blocks point at one template instead of holding candidate copies."""
    template = CandidateTemplate.from_arrays(np.broadcast_to([0, 1], (2, 2, 2)), np.zeros((2, 2, 2)))
    first = Block((0, 0), template)
    second = Block((0, 2), template)
    assert first.template is second.template
    assert first.template is template
    # the emitted block of each is still a distinct array of its own position
    plan = allocate((first, second), values=np.ones((2, 4), dtype=int))
    assert plan.emitted_blocks()[0].shape == plan.emitted_blocks()[1].shape == (2, 2)


def test_larger_tie_sheet_matches_a_brute_force_enumeration():
    """A three-by-three all-zero sheet resolves to the lexicographically first tensor.

    Every row and column needs one zero member.  All 729 arrangements cost
    zero, so the answer is the first one in C order of the original
    coordinates and candidate order: the main diagonal.  The independent
    enumeration below agrees.
    """
    import itertools

    n = 3
    codes = np.broadcast_to([0, 1], (n, n, 2))
    costs = np.zeros((n, n, 2))
    template = CandidateTemplate.from_arrays(codes, costs)
    constraints = [OutputConstraint(axis=1, func="sum", coord=(row, 0), value=1) for row in range(n)]
    constraints += [OutputConstraint(axis=0, func="sum", coord=(0, column), value=1) for column in range(n)]
    plan = allocate((Block((0, 0), template),), values=np.ones((n, n), dtype=int), constraints=constraints)

    expected = None
    for permutation in itertools.permutations(range(n)):
        candidate = np.ones((n, n), dtype=int)
        for row, column in enumerate(permutation):
            candidate[row, column] = 0
        key = tuple(int(value) for value in candidate.ravel())
        if expected is None or key < expected:
            expected = key
    assert tuple(int(value) for value in plan.codes.ravel()) == expected
    assert plan.cost == 0
