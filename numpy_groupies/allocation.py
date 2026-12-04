"""Constrained group codes shared by aggregations along several axes.

The planner in this module answers a question that sits in front of
:func:`numpy_groupies.aggregate`: which non-negative group code does every
original cell take, when each cell may only take one of its approved codes,
and when selected native output cells must hold given values.  The answer is
one integer tensor.  Every aggregation - one along the columns, another along
the rows - reads that same tensor unchanged; there is no second set of codes
for the second axis.

Terms
-----

candidate template
    The approved ``(code, cost)`` pairs of a rectangular block of original
    cells.  A template is immutable and is meant to be shared: many blocks
    point at one template instead of copying its candidates.
block
    A placement of a template at a native ``origin`` on the grid.  It may
    mark selected template positions with a hashable *share key*; positions
    of different blocks that carry the same key take one code together.
output constraint
    A signed native output cell of an aggregation: an axis, ``sum`` or
    ``count``, and a coordinate.  It asks for a value, for occupancy, or for
    both.  For an aggregation along ``axis=1`` of a two-dimensional grid the
    coordinate is ``(row, group)``; along ``axis=0`` it is ``(group, column)``.
original coordinate
    A native position of the input grid, such as ``(1, 0)``.  It is the
    identity the receipts use; a flattened cell number never leaves the
    module.
receipt
    The actual code, cost and output cells of one original coordinate, plus
    the actual ``sum``, ``count`` and occupancy of a native output cell.

Why sum and count are both kept
-------------------------------

A cell whose original value is zero contributes zero to its group's sum but
still occupies a position in it.  The sum of that group can therefore equal
the sum of an empty group, while its count cannot: ``OutputReceipt.count``
and ``OutputReceipt.occupied`` name the difference, and a constraint may ask
for both a value and an occupancy.

Solving
-------

:func:`allocate` searches the approved choices for the lowest total cost.
A cost tie is broken by the original position and then by the order of the
approved candidates: the winning tensor is the lexicographically first one
when the cells are walked in C order and each is compared by the index of
its chosen candidate.  When no arrangement exists, :class:`InfeasibleAllocation`
names the input blocks, original coordinates, and the output cells that
could not hold together.

The two-by-two sheet
--------------------

Four original values of one, codes zero and one.  Code one is free; code
zero costs ``[[0, 1], [2, 4]]`` - the cost table applies to the code-zero
candidate, and the zero-cost column is code one.  Both rows and both columns
must hold exactly one code-zero member, so each aggregation's group zero
sums to one::

    >>> import numpy as np
    >>> from numpy_groupies.allocation import (
    ...     Block, CandidateTemplate, OutputConstraint, allocate,
    ... )
    >>> candidates = np.broadcast_to([0, 1], (2, 2, 2))
    >>> costs = np.array([[[0, 0], [1, 0]], [[2, 0], [4, 0]]], dtype=float)
    >>> template = CandidateTemplate.from_arrays(candidates, costs)
    >>> block = Block((0, 0), template)
    >>> signed = [
    ...     OutputConstraint(axis=1, func="sum", coord=(row, 0), value=1)
    ...     for row in range(2)
    ... ] + [
    ...     OutputConstraint(axis=0, func="sum", coord=(0, column), value=1)
    ...     for column in range(2)
    ... ]
    >>> plan = allocate((block,), values=np.ones((2, 2), dtype=int),
    ...                  constraints=signed)
    >>> plan.codes
    array([[1, 0],
           [0, 1]])
    >>> plan.cost
    3.0

The two zeroes are the top-right and the bottom-left cell.  Pinning the
bottom-right cell to code zero forces the other diagonal, at a cost of four::

    >>> pinned = allocate((block,), values=np.ones((2, 2), dtype=int),
    ...                   constraints=signed, fixed={(1, 1): 0})
    >>> pinned.codes
    array([[0, 1],
           [1, 0]])
    >>> pinned.cost
    4.0
"""

from __future__ import annotations

import math
from collections.abc import Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, TypeAlias, cast

import numpy as np
import numpy.typing as npt

Coord: TypeAlias = tuple[int, ...]
OutputFunc: TypeAlias = Literal["sum", "count"]
OutputKey: TypeAlias = tuple[int, str, Coord]

# The guard on the search: these approval sheets are small, and a mistaken
# enumeration of a large grid should report itself instead of running on.
DEFAULT_MAX_NODES = 2_000_000

# A value of -1 in a candidate table marks a padding slot of a ragged sheet.
PAD_CODE = -1


def _coord(coord: Sequence[int] | int, *, name: str = "coordinate") -> Coord:
    values = (coord,) if isinstance(coord, (int, np.integer)) and not isinstance(coord, bool) else tuple(coord)
    if any(isinstance(value, bool) or not isinstance(value, (int, np.integer)) for value in values):
        raise TypeError(f"{name} must contain integers, got {coord!r}")
    return cast(Coord, tuple(int(value) for value in values))


def _axis(axis: int, ndim: int) -> int:
    if isinstance(axis, bool) or not isinstance(axis, (int, np.integer)):
        raise TypeError(f"axis must be an integer, got {axis!r}")
    axis = int(axis)
    if not -ndim <= axis < ndim:
        raise np.exceptions.AxisError(axis, ndim=ndim)
    return axis % ndim


@dataclass(frozen=True)
class Candidate:
    """One approved choice of an original cell: a non-negative code and a cost."""

    code: int
    cost: float = 0.0

    def __post_init__(self) -> None:
        if isinstance(self.code, bool) or not isinstance(self.code, (int, np.integer)):
            raise TypeError(f"candidate code must be an integer, got {self.code!r}")
        if int(self.code) < 0:
            raise ValueError(f"candidate code must be non-negative, got {self.code!r}")
        try:
            cost = float(self.cost)
        except (TypeError, ValueError) as error:
            raise TypeError(f"candidate cost must be a number, got {self.cost!r}") from error
        if not math.isfinite(cost) or cost < 0:
            raise ValueError(f"candidate cost must be finite and non-negative, got {self.cost!r}")
        object.__setattr__(self, "code", int(self.code))
        object.__setattr__(self, "cost", cost)


@dataclass(frozen=True)
class CandidateTemplate:
    """The approved candidates of a block, held once and shared by blocks.

    ``cells`` holds one non-empty sequence of candidates per template position,
    in C order.  Build a regular table with :meth:`from_arrays` or a ragged one
    with :meth:`from_cells`.
    """

    shape: Coord
    cells: tuple[tuple[Candidate, ...], ...]

    def __post_init__(self) -> None:
        shape = _coord(self.shape, name="template shape")
        if any(size <= 0 for size in shape):
            raise ValueError(f"template dimensions must be positive, got {shape!r}")
        if len(self.cells) != math.prod(shape):
            raise ValueError(f"template of shape {shape} needs {math.prod(shape)} cells, got {len(self.cells)}")
        normalized: list[tuple[Candidate, ...]] = []
        for index, candidates in enumerate(self.cells):
            if not candidates:
                raise ValueError(f"template cell {index} has no candidates")
            for candidate in candidates:
                if not isinstance(candidate, Candidate):
                    raise TypeError(f"template cell {index} holds {candidate!r}, not a Candidate")
            codes = [candidate.code for candidate in candidates]
            if len(set(codes)) != len(codes):
                raise ValueError(f"template cell {index} approves a code more than once: {codes!r}")
            normalized.append(tuple(candidates))
        object.__setattr__(self, "shape", shape)
        object.__setattr__(self, "cells", tuple(normalized))

    def __len__(self) -> int:
        return len(self.cells)

    @property
    def ndim(self) -> int:
        return len(self.shape)

    def at(self, coord: Sequence[int]) -> tuple[Candidate, ...]:
        """The candidates of one native template coordinate."""
        coord = _coord(coord, name="template coordinate")
        if len(coord) != self.ndim:
            raise ValueError(f"template coordinate {coord!r} does not match shape {self.shape!r}")
        return self.cells[int(np.ravel_multi_index(coord, self.shape, order="C"))]

    @classmethod
    def from_cells(
        cls,
        cells: Sequence[Sequence[Candidate | tuple[int, float]]],
        shape: Sequence[int],
    ) -> CandidateTemplate:
        """A ragged template, one candidate sequence per position in C order."""
        normalized = [
            tuple(candidate if isinstance(candidate, Candidate) else Candidate(*candidate) for candidate in cell)
            for cell in cells
        ]
        return cls(_coord(shape, name="template shape"), tuple(normalized))

    @classmethod
    def from_arrays(
        cls,
        codes: npt.ArrayLike,
        costs: npt.ArrayLike,
        *,
        invalid: int = PAD_CODE,
    ) -> CandidateTemplate:
        """A regular table of shape ``grid + (n,)`` of approved codes and costs.

        A code of ``invalid`` marks a padding slot; ragged rows of differing
        length can therefore share one rectangular table.  Padding keeps its
        place in the candidate order, but is not a candidate - the real ones
        keep the order they have in the table.
        """
        code_array = np.asarray(codes)
        cost_array = np.asarray(costs, dtype=float)
        if code_array.ndim < 1:
            raise ValueError("codes must have at least one dimension")
        if code_array.shape != cost_array.shape:
            raise ValueError(f"codes and costs must have one shape, got {code_array.shape} and {cost_array.shape}")
        if code_array.dtype.kind not in "iu":
            raise TypeError(f"codes must be integers, got dtype {code_array.dtype}")
        if code_array.shape[-1] == 0:
            raise ValueError("codes must hold at least one candidate per cell")
        grid_shape = cast(Coord, tuple(int(size) for size in code_array.shape[:-1]))
        flat_codes = code_array.reshape((-1, code_array.shape[-1]))
        flat_costs = cost_array.reshape((-1, code_array.shape[-1]))
        cells = []
        for index, (code_row, cost_row) in enumerate(zip(flat_codes, flat_costs, strict=True)):
            candidates = tuple(
                Candidate(int(code), float(cost))
                for code, cost in zip(code_row, cost_row, strict=True)
                if int(code) != invalid
            )
            if not candidates:
                raise ValueError(f"template cell {index} has no candidate")
            cells.append(candidates)
        return cls(grid_shape, tuple(cells))


@dataclass(frozen=True)
class Block:
    """A placement of one shared template on the grid.

    ``origin`` is the native coordinate of the template's ``(0, ..., 0)``
    corner.  ``shared`` maps selected *local* template coordinates to a
    hashable key; positions carrying the same key across blocks take one code
    together.  The block does not copy the template's candidates.
    """

    origin: Coord
    template: CandidateTemplate
    shared: Mapping[Coord, Hashable] = field(default_factory=dict)

    def __post_init__(self) -> None:
        origin = _coord(self.origin, name="block origin")
        if len(origin) != self.template.ndim:
            raise ValueError(f"block origin {origin!r} does not match template shape {self.template.shape!r}")
        normalized: dict[Coord, Hashable] = {}
        for coord, key in self.shared.items():
            local = _coord(coord, name="shared template coordinate")
            if len(local) != self.template.ndim:
                raise ValueError(f"shared coordinate {local!r} does not match template shape {self.template.shape!r}")
            if any(index < 0 or index >= size for index, size in zip(local, self.template.shape, strict=True)):
                raise ValueError(f"shared coordinate {local!r} is outside the template")
            if not isinstance(key, Hashable):
                raise TypeError(f"share key {key!r} is not hashable")
            normalized[local] = key
        object.__setattr__(self, "origin", origin)
        object.__setattr__(self, "shared", normalized)

    @property
    def shape(self) -> Coord:
        return self.template.shape

    def placed(self) -> Iterable[tuple[Coord, tuple[Candidate, ...], Hashable | None]]:
        """Every placed position: global coordinate, candidates, share key."""
        for flat, candidates in enumerate(self.template.cells):
            local = cast(Coord, tuple(int(i) for i in np.unravel_index(flat, self.template.shape, order="C")))
            global_coord = cast(
                Coord, tuple(origin + offset for origin, offset in zip(self.origin, local, strict=True))
            )
            yield global_coord, candidates, self.shared.get(local)


@dataclass(frozen=True)
class OutputConstraint:
    """A signed native output cell of an aggregation.

    ``axis`` is the axis handed to :func:`aggregate` (negative axes are
    normalized), ``func`` is ``"sum"`` or ``"count"``, and ``coord`` is the
    coordinate in that result.  ``value`` asks that the result answer it;
    ``occupied`` asks whether the cell holds at least one original position.
    """

    axis: int
    func: OutputFunc
    coord: Coord
    value: int | float | None = None
    occupied: bool | None = None

    def __post_init__(self) -> None:
        if self.func not in ("sum", "count"):
            raise ValueError(f"func must be 'sum' or 'count', got {self.func!r}")
        if self.value is None and self.occupied is None:
            raise ValueError("an output constraint needs a value, an occupancy, or both")
        if self.value is not None and not isinstance(self.value, (int, float, np.integer, np.floating)):
            raise TypeError(f"constraint value must be a number, got {self.value!r}")
        if self.value is not None and not math.isfinite(float(self.value)):
            raise ValueError(f"constraint value must be finite, got {self.value!r}")
        if self.occupied is not None and not isinstance(self.occupied, (bool, np.bool_)):
            raise TypeError(f"occupied must be a bool, got {self.occupied!r}")
        object.__setattr__(self, "coord", _coord(self.coord))
        if self.occupied is not None:
            object.__setattr__(self, "occupied", bool(self.occupied))

    @property
    def key(self) -> OutputKey:
        return self.axis, self.func, self.coord


@dataclass(frozen=True)
class OutputReceipt:
    """The actual answer at one native output cell of an aggregation.

    ``sum`` and ``count`` are both kept.  ``occupied`` is true exactly when
    ``count`` is positive, so a zero-valued member is distinguishable from an
    empty group even when both sums are zero.  ``sources`` are the original
    coordinates of that cell.
    """

    axis: int
    func: str
    coord: Coord
    value: int | float
    sum: int | float
    count: int
    occupied: bool
    sources: tuple[Coord, ...]

    @property
    def key(self) -> OutputKey:
        return self.axis, self.func, self.coord


@dataclass(frozen=True)
class CellReceipt:
    """The chosen candidate of one original coordinate and its output cells."""

    coord: Coord
    block: int
    candidate_index: int
    code: int
    cost: float
    outputs: tuple[OutputKey, ...]


@dataclass(frozen=True)
class Conflict:
    """Why no arrangement satisfies the approval sheet.

    ``blocks`` and ``coords`` are input positions involved.  For a failure of
    signed outputs, ``outputs`` names the actual cells that cannot all hold
    and ``constraints`` holds their declarations.  A structural failure -
    uncovered or doubly covered cells, a pin outside the approvals, or a
    share key with no common code - has no output list.
    """

    message: str
    blocks: tuple[int, ...] = ()
    coords: tuple[Coord, ...] = ()
    outputs: tuple[OutputKey, ...] = ()
    constraints: tuple[OutputConstraint, ...] = ()


class InfeasibleAllocation(ValueError):
    """No code tensor satisfies the approval sheet and the signed outputs."""

    def __init__(self, conflict: Conflict) -> None:
        super().__init__(conflict.message)
        self.conflict = conflict


# ---------------------------------------------------------------------------
# the materialized problem


@dataclass(frozen=True)
class _Cell:
    coord: Coord
    block: int
    candidates: tuple[Candidate, ...]
    share: Hashable | None


@dataclass(frozen=True)
class _Option:
    code: int
    cost: float
    indices: tuple[tuple[Coord, int], ...]  # candidate index per participating cell


@dataclass(frozen=True)
class _Variable:
    cells: tuple[_Cell, ...]
    options: tuple[_Option, ...]


def _cover(
    blocks: Sequence[Block],
    shape: Coord | None,
) -> tuple[Coord, dict[Coord, _Cell]]:
    if not blocks:
        raise InfeasibleAllocation(Conflict("no approval block was given"))
    ndim = blocks[0].template.ndim
    for index, block in enumerate(blocks):
        if block.template.ndim != ndim:
            raise InfeasibleAllocation(
                Conflict(
                    f"block {index} has {block.template.ndim} dimensions, block 0 has {ndim}",
                    blocks=(index,),
                )
            )
    if shape is None:
        shape = tuple(max(block.origin[dim] + block.shape[dim] for block in blocks) for dim in range(ndim))
    shape = _coord(shape, name="grid shape")
    if any(size < 0 for size in shape):
        raise ValueError(f"grid dimensions must be non-negative, got {shape!r}")

    placed: dict[Coord, list[_Cell]] = {}
    for block_index, block in enumerate(blocks):
        for coord, candidates, share in block.placed():
            if len(coord) != len(shape) or any(c < 0 or c >= shape[d] for d, c in enumerate(coord)):
                raise InfeasibleAllocation(
                    Conflict(
                        f"block {block_index} places a cell at {coord!r}, outside the grid {shape!r}",
                        blocks=(block_index,),
                        coords=(coord,),
                    )
                )
            placed.setdefault(coord, []).append(_Cell(coord, block_index, candidates, share))
    missing = [coord for coord in np.ndindex(shape) if coord not in placed]
    overlaps = [coord for coord, cells in placed.items() if len(cells) > 1]
    if missing or overlaps:
        parts = []
        if missing:
            parts.append(f"{len(missing)} grid cells have no approved candidate, first {tuple(missing[0])!r}")
        if overlaps:
            parts.append(f"{len(overlaps)} grid cells are placed more than once, first {tuple(overlaps[0])!r}")
        first = overlaps[0] if overlaps else missing[0]
        involved = placed.get(first, ())
        raise InfeasibleAllocation(
            Conflict(
                "; ".join(parts),
                blocks=tuple(sorted({cell.block for cell in involved})),
                coords=tuple(sorted({tuple(coord) for coord in missing[:1] + overlaps[:1]})),
            )
        )
    return shape, {coord: cells[0] for coord, cells in placed.items()}


def _variables(covered: Mapping[Coord, _Cell]) -> list[_Variable]:
    """Merge shared cells into one decision and sort the decisions by position."""
    grouped: dict[Hashable, list[_Cell]] = {}
    for coord in sorted(covered):
        cell = covered[coord]
        key: Hashable = ("cell", coord) if cell.share is None else ("share", cell.share)
        grouped.setdefault(key, []).append(cell)

    variables = []
    for key in sorted(grouped, key=lambda item: (grouped[item][0].coord, repr(item))):
        cells = tuple(sorted(grouped[key], key=lambda cell: cell.coord))
        # only codes approved by every participating cell are options
        by_code: dict[int, list[tuple[_Cell, int, Candidate]]] = {}
        for cell in cells:
            for index, candidate in enumerate(cell.candidates):
                by_code.setdefault(candidate.code, []).append((cell, index, candidate))
        options = []
        for code, entries in by_code.items():
            if len(entries) != len(cells):
                continue
            ordered = sorted(entries, key=lambda entry: entry[0].coord)
            options.append(
                _Option(
                    code=code,
                    cost=float(sum(entry[2].cost for entry in ordered)),
                    indices=tuple((entry[0].coord, entry[1]) for entry in ordered),
                )
            )
        if not options:
            raise InfeasibleAllocation(
                Conflict(
                    f"the shared positions {[cell.coord for cell in cells]!r} have no common approved code",
                    blocks=tuple(sorted({cell.block for cell in cells})),
                    coords=tuple(cell.coord for cell in cells),
                )
            )
        # the first cell's candidate order decides the options' order
        options.sort(key=lambda option: next(index for coord, index in option.indices if coord == cells[0].coord))
        variables.append(_Variable(cells, tuple(options)))
    return variables


def _pin(
    variables: Sequence[_Variable],
    covered: Mapping[Coord, _Cell],
    fixed: Mapping[Sequence[int], int],
) -> list[_Variable]:
    pinned: dict[Coord, int] = {}
    for raw_coord, code in fixed.items():
        coord = _coord(raw_coord, name="fixed coordinate")
        if isinstance(code, bool) or not isinstance(code, (int, np.integer)):
            raise TypeError(f"fixed code must be an integer, got {code!r}")
        if coord not in covered:
            raise InfeasibleAllocation(
                Conflict(f"fixed coordinate {coord!r} is not covered by a block", coords=(coord,))
            )
        cell = covered[coord]
        if not any(candidate.code == int(code) for candidate in cell.candidates):
            raise InfeasibleAllocation(
                Conflict(
                    f"fixed code {int(code)} is not approved at {coord!r}",
                    blocks=(cell.block,),
                    coords=(coord,),
                )
            )
        pinned[coord] = int(code)
    if not pinned:
        return list(variables)

    result = []
    for variable in variables:
        codes = {pinned[cell.coord] for cell in variable.cells if cell.coord in pinned}
        if len(codes) > 1:
            raise InfeasibleAllocation(
                Conflict(
                    "shared positions are pinned to different codes",
                    blocks=tuple(sorted({cell.block for cell in variable.cells})),
                    coords=tuple(cell.coord for cell in variable.cells),
                )
            )
        allowed = codes.pop() if codes else None
        options = variable.options if allowed is None else tuple(
            option for option in variable.options if option.code == allowed
        )
        if not options:
            raise InfeasibleAllocation(
                Conflict(
                    f"the fixed code {allowed} leaves no option for the shared positions at "
                    f"{[cell.coord for cell in variable.cells]!r}",
                    blocks=tuple(sorted({cell.block for cell in variable.cells})),
                    coords=tuple(cell.coord for cell in variable.cells),
                )
            )
        result.append(_Variable(variable.cells, options))
    return result


# ---------------------------------------------------------------------------
# native output cells


def _output_shape(values_shape: Coord, axis: int, group_size: int) -> Coord:
    return cast(Coord, values_shape[:axis] + (group_size,) + values_shape[axis + 1 :])


def _constraint_output_shape(
    constraint: OutputConstraint,
    values_shape: Coord,
    group_size: int,
) -> tuple[int, Coord]:
    axis = _axis(constraint.axis, len(values_shape))
    shape = _output_shape(values_shape, axis, group_size)
    if len(constraint.coord) != len(shape):
        raise ValueError(
            f"output coordinate {constraint.coord!r} has {len(constraint.coord)} dimensions, "
            f"expected {len(shape)} for axis {constraint.axis} of a {len(values_shape)}-dimensional input"
        )
    if any(index < 0 or index >= size for index, size in zip(constraint.coord, shape, strict=True)):
        raise ValueError(f"output coordinate {constraint.coord!r} is outside the output shape {shape!r}")
    return axis, shape


class _Outputs:
    """The aggregation answers of one code tensor, in native coordinates."""

    def __init__(self, codes: npt.NDArray[np.integer], values: npt.NDArray[np.generic], group_size: int) -> None:
        self.codes = codes
        self.values = values
        self.group_size = group_size
        self.codes_shape = cast(Coord, tuple(int(size) for size in codes.shape))
        # A grid smaller than the native values broadcasts first: numpy's
        # rule, which is also what aggregate applies
        self.shape = cast(Coord, tuple(int(size) for size in np.broadcast_shapes(codes.shape, values.shape)))
        self.labels = np.broadcast_to(codes, self.shape)
        self.cache: dict[tuple[Any, ...], OutputReceipt] = {}

    def receipt(self, axis: int, func: str, coord: Coord) -> OutputReceipt:
        # The code tensor is rewritten between search branches, so a cached
        # receipt is valid only for the codes it was computed from.  The
        # bytes of the tensor are the exact key - the planner's own result
        # is fetched from the same cache with those very bytes.
        state = cast(npt.NDArray[np.integer], self.codes.copy()).tobytes()
        key = (axis, func, coord, state)
        cached = self.cache.get(key)
        if cached is not None:
            return cached
        axis = _axis(axis, len(self.shape))
        if func not in ("sum", "count"):
            raise ValueError(f"the receipt knows 'sum' and 'count', got {func!r}")
        shape = _output_shape(self.shape, axis, self.group_size)
        if len(coord) != len(shape):
            raise ValueError(f"output coordinate {coord!r} does not match output shape {shape!r}")
        if any(index < 0 or index >= size for index, size in zip(coord, shape, strict=True)):
            raise ValueError(f"output coordinate {coord!r} is outside the output shape {shape!r}")

        group = coord[axis]
        # The other entries of the output coordinate are fixed; the axis
        # entry is the group.  Move the axis to the front and take the
        # remaining coordinates, which leaves the vector along the axis -
        # every original position that can fall into this output cell.
        side = coord[:axis] + coord[axis + 1 :]
        moved_labels = np.moveaxis(self.labels, axis, 0)
        moved_values = np.moveaxis(self.values, axis, 0)
        labels_line = moved_labels[(slice(None),) + side]
        values_line = moved_values[(slice(None),) + side]
        positions = np.flatnonzero(labels_line == group)
        source_values = values_line[positions]
        sources = []
        for position in positions.tolist():
            source = list(side)
            source.insert(axis, int(position))
            # A broadcast plan tensor repeats one label over several native
            # cells; the original coordinate the plan knows is the position
            # modulo the tensor's own extent.
            source = [index % extent for index, extent in zip(source, self.codes_shape, strict=True)]
            sources.append(cast(Coord, tuple(int(value) for value in source)))
        total = sum(_number(value) for value in source_values)
        count = len(sources)
        value = total if func == "sum" else count
        receipt = OutputReceipt(
            axis=axis,
            func=func,
            coord=coord,
            value=value,
            sum=total,
            count=count,
            occupied=count > 0,
            sources=tuple(sources),
        )
        # the search walks many branches; keep the cache to the cells the
        # planner can ask for again, not to every branch ever evaluated
        if len(self.cache) >= 4096:
            self.cache.clear()
        self.cache[key] = receipt
        return receipt


def _number(value: Any) -> int | float:
    if isinstance(value, (bool, np.bool_, int, np.integer)):
        return int(value)
    return float(value)


def _matches(receipt: OutputReceipt, constraint: OutputConstraint) -> bool:
    if constraint.value is not None:
        wanted, got = constraint.value, receipt.value
        if isinstance(wanted, (int, np.integer)) and isinstance(got, (int, np.integer)):
            if int(got) != int(wanted):
                return False
        elif not math.isclose(float(got), float(wanted), rel_tol=0.0, abs_tol=1e-9):
            return False
    if constraint.occupied is not None and receipt.occupied != constraint.occupied:
        return False
    return True


# ---------------------------------------------------------------------------
# search


def _search(
    variables: Sequence[_Variable],
    outputs: _Outputs,
    constraints: Sequence[OutputConstraint],
    *,
    covered: Mapping[Coord, _Cell],
    max_nodes: int,
) -> tuple[dict[Coord, _Option], float]:
    """Lowest total cost first, then the original-position/candidate tie rule.

    The traversal walks the decisions in the tie order: template variables by
    their first original coordinate, options by the candidate order at that
    coordinate.  The first feasible solution is therefore the lexicographically
    first one at its own cost; branches whose partial cost has already
    exceeded the best cost are cut, but equal-cost branches still get their
    turn and can win on the tie rule.
    """
    if not constraints:
        chosen: dict[Coord, _Option] = {}
        total = 0.0
        for variable in variables:
            option = min(variable.options, key=lambda item: item.cost)
            total += option.cost
            chosen.update({cell.coord: option for cell in variable.cells})
        return chosen, total

    # The cheapest cost any completion can still reach below a decision
    # index: the remaining options' smallest costs.  A branch whose partial
    # cost plus that floor exceeds the best cost cannot win, and the floor
    # never cuts a branch that could still tie.
    tail_floor = [0.0] * (len(variables) + 1)
    for index in range(len(variables) - 1, -1, -1):
        tail_floor[index] = tail_floor[index + 1] + min(option.cost for option in variables[index].options)

    best_cost = math.inf
    best_chosen: dict[Coord, _Option] | None = None
    participating: set[OutputKey] = set()
    nodes = 0
    prefix_coords: list[Coord] = []
    prefix_options: list[_Option] = []

    def visit(index: int, cost: float) -> None:
        nonlocal best_cost, best_chosen, nodes
        if best_chosen is not None and cost + tail_floor[index] > best_cost:
            return
        nodes += 1
        if nodes > max_nodes:
            raise InfeasibleAllocation(
                Conflict(
                    f"the search exceeded {max_nodes} nodes without resolving the approval sheet",
                    coords=tuple(sorted(cell.coord for variable in variables for cell in variable.cells)),
                )
            )
        if index == len(variables):
            outputs.codes[...] = -1
            for coord, option in zip(prefix_coords, prefix_options, strict=True):
                outputs.codes[coord] = option.code
            bad = [
                constraint
                for constraint in constraints
                if not _matches(outputs.receipt(*constraint.key), constraint)
            ]
            participating.update(constraint.key for constraint in constraints)
            if bad:
                return
            # equal cost still lets a later lexicographic branch win; only a
            # strictly worse branch is useless from here on
            if cost < best_cost:
                best_cost = cost
                best_chosen = {
                    coord: option for coord, option in zip(prefix_coords, prefix_options, strict=True)
                }
            return
        variable = variables[index]
        for option in variable.options:
            prefix_coords.extend(cell.coord for cell in variable.cells)
            prefix_options.append(option)
            visit(index + 1, cost + option.cost)
            del prefix_coords[-len(variable.cells):]
            prefix_options.pop()

    visit(0, 0.0)
    if best_chosen is None:
        # Shrink an observed failure to a minimal set that still cannot hold:
        # dropping a cell whose removal restores feasibility leaves a core no
        # larger than the actual contradiction needs.
        core = _minimal_core(variables, outputs, constraints)

        def affected(candidates: Sequence[OutputConstraint]) -> set[Coord]:
            # Every original position that could ever fall into the cell,
            # whether any arrangement actually puts one there or not: the
            # side coordinates are fixed, and the aggregated axis runs over
            # its whole extent.
            coordinates: set[Coord] = set()
            shape = outputs.shape
            for constraint in candidates:
                axis = _axis(constraint.axis, len(shape))
                side = constraint.coord[:axis] + constraint.coord[axis + 1 :]
                for position in range(shape[axis]):
                    source = list(side)
                    source.insert(axis, position)
                    coordinates.add(cast(Coord, tuple(int(value) for value in source)))
            return coordinates

        coords = tuple(sorted(cell.coord for variable in variables for cell in variable.cells))
        if core:
            coords = tuple(sorted(affected(core)))
        blocks = tuple(sorted({covered[coord].block for coord in coords if coord in covered}))
        outputs_keys = tuple(sorted(constraint.key for constraint in core)) or tuple(sorted(participating))
        raise InfeasibleAllocation(
            Conflict(
                "no arrangement satisfies the signed output cells",
                blocks=blocks,
                coords=coords,
                outputs=outputs_keys,
                constraints=core,
            )
        )
    return best_chosen, best_cost


def _satisfiable(
    variables: Sequence[_Variable],
    outputs: _Outputs,
    constraints: Sequence[OutputConstraint],
) -> bool:
    """Whether some tensor satisfies these signed cells.

    The bounded search of the planner answers it: every branch is visited
    until one complete tensor matches.  The node limit reports a sheet too
    large to resolve; a failure of the search and a failing branch are then
    both no proof of satisfiability, and the core shrink keeps the cell.
    """
    try:
        # A shrunk core keeps the planner's branch order; the coverage map
        # is only used to name the blocks of a final conflict.
        _search(variables, outputs, constraints, covered={}, max_nodes=DEFAULT_MAX_NODES)
    except InfeasibleAllocation:
        return False
    return True


def _minimal_core(
    variables: Sequence[_Variable],
    outputs: _Outputs,
    constraints: Sequence[OutputConstraint],
) -> tuple[OutputConstraint, ...]:
    """Drop the signed cells one at a time while the rest stay unsatisfiable."""
    core = list(constraints)
    changed = True
    while changed:
        changed = False
        for candidate in list(core):
            reduced = [constraint for constraint in core if constraint is not candidate]
            if not reduced:
                continue
            if not _satisfiable(variables, outputs, reduced):
                core = reduced
                changed = True
                break
    return tuple(core)



# ---------------------------------------------------------------------------
# the plan


def _values_array(values: npt.ArrayLike | None, codes_shape: Coord) -> tuple[npt.NDArray[np.generic], Coord]:
    """The values of the plan, and the native shape their aggregation has.

    A scalar broadcasts over the code grid; an array keeps its own native
    shape as long as the code grid broadcasts to it.  The grid itself is
    solved cell by cell - the approval sheet is the grid - while the
    aggregation applies numpy's broadcasting to the same tensor, so a
    value array may carry more cells than the grid without a second
    candidate tensor being made.
    """
    if values is None:
        return np.ones(codes_shape, dtype=np.intp), codes_shape
    array = np.asarray(values)
    if array.ndim == 0:
        return np.full(codes_shape, array, dtype=array.dtype), codes_shape
    if array.ndim != len(codes_shape):
        raise ValueError(
            f"values of shape {array.shape!r} have {array.ndim} dimensions; the code grid {codes_shape!r} "
            "has one row of labels per dimension of the aggregation"
        )
    try:
        broadcast_shape = np.broadcast_shapes(codes_shape, array.shape)
    except ValueError as error:
        raise ValueError(f"code grid {codes_shape!r} cannot broadcast to values shape {array.shape!r}") from error
    if broadcast_shape != tuple(array.shape):
        raise ValueError(
            f"the code grid {codes_shape!r} broadcasts to {broadcast_shape!r}, not to the values shape {array.shape!r}"
        )
    if array.dtype.kind not in "biuf":
        raise TypeError(f"values must be numeric, got dtype {array.dtype}")
    return array, cast(Coord, tuple(int(size) for size in array.shape))


@dataclass(frozen=True)
class AllocationPlan:
    """A solved code tensor, its total cost, and native-coordinate receipts.

    ``codes`` is the one tensor both aggregations read.  :meth:`aggregate`
    passes it unchanged, so an aggregation along one axis and another along
    another axis see the same approved choices.  :meth:`output`, :meth:`receipt`
    and :meth:`receipts` answer the native coordinates.
    """

    codes: npt.NDArray[np.integer]
    cost: float
    values: npt.NDArray[np.generic]
    group_size: int
    blocks: tuple[Block, ...]
    candidates: Mapping[Coord, tuple[Candidate, ...]]
    selected: Mapping[Coord, tuple[int, Candidate]]
    constraints: tuple[OutputConstraint, ...]
    _cells: tuple[CellReceipt, ...] = field(repr=False, compare=False)
    _receipts: Mapping[OutputKey, OutputReceipt] = field(repr=False, compare=False)
    _outputs: _Outputs = field(repr=False, compare=False)

    @property
    def shape(self) -> Coord:
        return cast(Coord, self.codes.shape)

    @property
    def ndim(self) -> int:
        return self.codes.ndim

    def aggregate(
        self,
        values: npt.ArrayLike | None = None,
        *,
        axis: int,
        func: Literal["sum", "count"] = "sum",
        order: Literal["C", "F"] = "C",
        backend: Any = None,
        **kwargs: Any,
    ) -> npt.NDArray[np.generic]:
        """Aggregate the same ``codes`` tensor along ``axis``.

        ``values`` default to the plan's values.  ``func`` is the native
        ``sum`` or ``count`` (the package calls the count ``len`` and also
        accepts ``count``).  ``backend`` defaults to the package's best
        ``aggregate``; pass ``numpy_groupies.npg_numpy`` to force the ordinary
        NumPy backend.  The tensor is never re-coded per axis.
        """
        if values is None:
            values = self.values
        if func not in ("sum", "count"):
            raise ValueError(f"the plan aggregates 'sum' or 'count', got {func!r}")
        from numpy_groupies import aggregate as package_aggregate

        aggregate = package_aggregate if backend is None else backend.aggregate
        return cast(
            npt.NDArray[np.generic],
            aggregate(self.codes, values, func=func, axis=axis, size=self.group_size, order=order, **kwargs),
        )

    def output(self, axis: int, func: str, coord: Sequence[int]) -> OutputReceipt:
        """The actual native output cell of an aggregation over the plan."""
        return self._outputs.receipt(int(axis), func, _coord(coord))

    def outputs(self, axis: int | None = None, func: str | None = None) -> dict[OutputKey, OutputReceipt]:
        """Actual output receipts, optionally narrowed by axis and function.

        The signed cells are all present.  For the other cells of an output
        that the signed constraints touch, :meth:`output` computes one on
        request; this method does not enumerate the whole result.
        """
        result = {}
        for key, receipt in self._receipts.items():
            if axis is None and func is None:
                result[key] = receipt
                continue
            wanted_axis = None if axis is None else _axis(axis, len(self.shape))
            if (wanted_axis is None or receipt.axis == wanted_axis) and (func is None or receipt.func == func):
                result[key] = receipt
        return result

    def receipt(self, coord: Sequence[int]) -> CellReceipt:
        """The combined receipt of one original native coordinate."""
        coordinate = _coord(coord)
        for cell in self._cells:
            if cell.coord == coordinate:
                return cell
        raise KeyError(f"no original coordinate {coordinate!r} in the plan")

    def receipts(self) -> dict[Coord, CellReceipt]:
        """The combined receipts of every original coordinate."""
        return {cell.coord: cell for cell in self._cells}

    def emitted_blocks(self) -> tuple[npt.NDArray[np.integer], ...]:
        """One plain NumPy code slice per input block, in the template's shape."""
        emitted = []
        for block in self.blocks:
            low = block.origin
            high = tuple(origin + size for origin, size in zip(block.origin, block.shape, strict=True))
            emitted.append(
                self.codes[tuple(slice(start, stop) for start, stop in zip(low, high, strict=True))].copy()
            )
        return tuple(emitted)

    # the emitted blocks under a name matching the request's wording
    @property
    def block_codes(self) -> tuple[npt.NDArray[np.integer], ...]:
        return self.emitted_blocks()


def allocate(
    blocks: Sequence[Block],
    *,
    values: npt.ArrayLike | None = None,
    constraints: Sequence[OutputConstraint] = (),
    fixed: Mapping[Sequence[int], int] | None = None,
    group_size: int | None = None,
    shape: Sequence[int] | None = None,
    order: Literal["C", "F"] = "C",
    max_nodes: int = DEFAULT_MAX_NODES,
) -> AllocationPlan:
    """Choose one code tensor for every approved aggregation.

    ``blocks`` place the shared candidate templates on the grid.  ``values``
    are the original readings (a scalar broadcasts over the grid).  The
    ``constraints`` are signed native output cells.  ``fixed`` pins original
    coordinates to a code.  ``group_size`` is the number of groups in the
    results and defaults to one more than the highest approved code.
    """
    shape_hint = None if shape is None else _coord(shape, name="grid shape")
    grid_shape, covered = _cover(blocks, shape_hint)
    values_array, _values_shape = _values_array(values, grid_shape)
    if group_size is None:
        group_size = 1 + max(candidate.code for cell in covered.values() for candidate in cell.candidates)
    if isinstance(group_size, bool) or not isinstance(group_size, (int, np.integer)):
        raise TypeError(f"group_size must be an integer, got {group_size!r}")
    group_size = int(group_size)
    if group_size <= 0:
        raise ValueError(f"group_size must be positive, got {group_size}")
    for coord, cell in covered.items():
        for candidate in cell.candidates:
            if candidate.code >= group_size:
                raise InfeasibleAllocation(
                    Conflict(
                        f"approved code {candidate.code} at {coord!r} is outside group_size {group_size}",
                        blocks=(cell.block,),
                        coords=(coord,),
                    )
                )

    variables = _variables(covered)
    variables = _pin(variables, covered, fixed or {})

    normalized = []
    for constraint in constraints:
        _axis_value, _shape = _constraint_output_shape(constraint, cast(Coord, values_array.shape), group_size)
        normalized.append(
            OutputConstraint(
                axis=_axis(constraint.axis, values_array.ndim),
                func=constraint.func,
                coord=constraint.coord,
                value=constraint.value,
                occupied=constraint.occupied,
            )
        )
    constraints = tuple(normalized)

    codes = np.full(grid_shape, -1, dtype=np.intp, order=order)
    outputs = _Outputs(codes, values_array, group_size)
    chosen, total = _search(variables, outputs, constraints, covered=covered, max_nodes=max_nodes)

    # write the winning tensor once more, in full, then collect receipts
    codes[...] = -1
    selected: dict[Coord, tuple[int, Candidate]] = {}
    for variable in variables:
        option = chosen[variable.cells[0].coord]
        indices = dict(option.indices)
        for cell in variable.cells:
            codes[cell.coord] = option.code
            index = indices[cell.coord]
            selected[cell.coord] = (index, cell.candidates[index])

    references: dict[Coord, list[OutputKey]] = {coord: [] for coord in covered}
    output_map: dict[OutputKey, OutputReceipt] = {}
    for constraint in constraints:
        receipt = outputs.receipt(*constraint.key)
        output_map[constraint.key] = receipt
        for source in receipt.sources:
            if source in references and constraint.key not in references[source]:
                references[source].append(constraint.key)
    cells = tuple(
        CellReceipt(
            coord=coord,
            block=covered[coord].block,
            candidate_index=selected[coord][0],
            code=selected[coord][1].code,
            cost=selected[coord][1].cost,
            outputs=tuple(sorted(references[coord])),
        )
        for coord in sorted(covered)
    )
    return AllocationPlan(
        codes=codes,
        cost=float(total),
        values=values_array,
        group_size=group_size,
        blocks=tuple(blocks),
        candidates={coord: covered[coord].candidates for coord in covered},
        selected=selected,
        constraints=constraints,
        _cells=cells,
        _receipts=output_map,
        _outputs=outputs,
    )


__all__ = [
    "AllocationPlan",
    "Block",
    "Candidate",
    "CandidateTemplate",
    "CellReceipt",
    "Conflict",
    "InfeasibleAllocation",
    "OutputConstraint",
    "OutputReceipt",
    "allocate",
]
