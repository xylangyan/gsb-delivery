"""Joint subscription planner for replicated gridded sources.

Two gridded sources (for example two tide-gauge grids published by
different providers) can describe the same logical stations while
ordering their axes differently, and a station may occupy two physical
positions in one grid when it was re-reported.  Some cells may be read
from either source while others are exclusive to one.  Every source
limits the size of a single rectangular request, the number of
requests it accepts, and the total number of cells that may actually
be read from it.

Picking the apparently better source cell by cell paints the plan into
a corner: once the actually required cells are known, the rectangles
that remain within the limits can no longer cover the cells that only
the other source may serve.  This module therefore plans all sources
jointly and only then emits the per-source rectangles of the finished
product.  Shared cells are served from the source with calibration
priority whenever the limits allow it; when everything else is equal,
the plan with the fewest requests wins.
"""

from itertools import product as _cartesian

__all__ = [
    "CellResult",
    "GridSource",
    "InfeasiblePlan",
    "Product",
    "Rectangle",
    "SubscriptionPlanner",
]

_MAX_REPAIR_STEPS = 1000
_MAX_IMPROVE_PASSES = 100


class InfeasiblePlan(RuntimeError):
    """Raised when the subscriptions cannot be served within the limits.

    Attributes
    ----------
    stuck_cells : list of tuple of int
        Logical cells that could not be covered without exceeding a
        source limit.
    limits : dict
        Per-source snapshot of the actual limits together with the
        number of cells still demanding service when planning stopped.
    """

    def __init__(self, message, stuck_cells, limits):
        super().__init__(message)
        self.stuck_cells = [tuple(cell) for cell in stuck_cells]
        self.limits = {name: dict(info) for name, info in limits.items()}


class GridSource:
    """One physical grid a subscription may be served from.

    Parameters
    ----------
    name : str
    axes : tuple of str
        Storage order of the axes.  Must be a permutation of the
        logical axis names known to the planner; two sources may order
        the same axes differently.
    coordinates : dict of str to sequence
        Physical coordinate value for every position along each axis.
        A repeated value means the station was re-reported and occupies
        two physical positions in this grid.
    values : dict
        ``{physical_cell: value}`` where physical cells are index
        tuples in the source's own axis order.
    missing : iterable, optional
        Physical cells the provider truly has no data for.
    permitted : iterable, optional
        Logical cells this source is allowed to serve.  ``None`` means
        every cell whose coordinates exist in the grid.
    calibration_priority : bool
        Shared cells are served from a source with calibration
        priority whenever the limits allow it.
    max_rectangle_cells : int
        Maximum number of cells a single rectangular request may span.
    max_calls : int
        Maximum number of requests the source accepts.
    cell_budget : int
        Total number of cells that may actually be read.
    """

    def __init__(
        self,
        name,
        axes,
        coordinates,
        values,
        missing=(),
        permitted=None,
        calibration_priority=False,
        max_rectangle_cells=0,
        max_calls=0,
        cell_budget=0,
    ):
        self.name = name
        self.axes = tuple(axes)
        self.coordinates = {k: tuple(v) for k, v in coordinates.items()}
        self.values = {tuple(k): v for k, v in values.items()}
        self.missing = frozenset(tuple(c) for c in missing)
        if permitted is not None:
            permitted = frozenset(tuple(c) for c in permitted)
        self.permitted = permitted
        self.calibration_priority = bool(calibration_priority)
        self.max_rectangle_cells = int(max_rectangle_cells)
        self.max_calls = int(max_calls)
        self.cell_budget = int(cell_budget)

    def __repr__(self):
        return f"GridSource({self.name!r}, axes={self.axes!r})"


class CellResult:
    """How one logical cell of a product is served.

    ``coordinate`` is the physical position actually read in the
    serving source (in that source's axis order); ``duplicates`` holds
    further physical positions of the same station when it was
    re-reported.  ``missing`` is True when the provider truly has no
    data for the cell; the value is then None.
    """

    __slots__ = ("source", "coordinate", "duplicates", "value", "missing")

    def __init__(self, source, coordinate, duplicates, value, missing):
        self.source = source
        self.coordinate = tuple(coordinate)
        self.duplicates = tuple(tuple(c) for c in duplicates)
        self.value = value
        self.missing = bool(missing)

    def __eq__(self, other):
        return (
            isinstance(other, CellResult)
            and self.source == other.source
            and self.coordinate == other.coordinate
            and self.duplicates == other.duplicates
            and self.value == other.value
            and self.missing == other.missing
        )

    def __repr__(self):
        return (
            f"CellResult(source={self.source!r}, coordinate={self.coordinate!r}, "
            f"duplicates={self.duplicates!r}, value={self.value!r}, "
            f"missing={self.missing!r})"
        )


class Rectangle:
    """One actual request against a source, in the source's axis order.

    ``ranges`` holds one ``(start, stop)`` pair per source axis, both
    inclusive, and ``cells`` is the number of cells the rectangle
    spans.
    """

    __slots__ = ("source", "axes", "ranges", "cells")

    def __init__(self, source, axes, ranges, cells):
        self.source = source
        self.axes = tuple(axes)
        self.ranges = tuple(tuple(r) for r in ranges)
        self.cells = int(cells)

    def __eq__(self, other):
        return (
            isinstance(other, Rectangle)
            and self.source == other.source
            and self.axes == other.axes
            and self.ranges == other.ranges
            and self.cells == other.cells
        )

    def __repr__(self):
        return (
            f"Rectangle(source={self.source!r}, axes={self.axes!r}, "
            f"ranges={self.ranges!r}, cells={self.cells!r})"
        )


class Product:
    """A feasible joint plan.

    Only permitted cells appear in ``cells``.  Cells inside the
    subscription window that the provider truly lacks are reported in
    ``missing_cells``; grid cells that no subscription covers are
    reported separately in ``uncovered_cells``.  ``requests`` holds
    the actual rectangles per source, each within the source's limits,
    and ``usage`` summarizes how much of each limit the plan consumes.
    """

    def __init__(
        self, id, axes, cells, requests, missing_cells, uncovered_cells, usage
    ):
        self.id = id
        self.axes = axes
        self.cells = cells
        self.requests = requests
        self.missing_cells = frozenset(missing_cells)
        self.uncovered_cells = frozenset(uncovered_cells)
        self.usage = usage

    def __repr__(self):
        return (
            f"Product(id={self.id!r}, cells={len(self.cells)}, "
            f"missing={len(self.missing_cells)})"
        )


def _box_size(box):
    lo, hi = box
    size = 1
    for low, high in zip(lo, hi):
        size *= high - low + 1
    return size


def _box_cells(box):
    lo, hi = box
    return _cartesian(*[range(low, high + 1) for low, high in zip(lo, hi)])


def _grow(seed, available, max_size=None):
    """Grow the largest box around ``seed`` filled with available cells.

    The box never spans more than ``max_size`` cells, so the cover of a
    set directly models the single-rectangle size limit of a source.
    """
    lo = list(seed)
    hi = list(seed)

    def fits():
        box = (tuple(lo), tuple(hi))
        if max_size is not None and _box_size(box) > max_size:
            return False
        return all(c in available for c in _box_cells(box))

    changed = True
    while changed:
        changed = False
        for axis in range(len(seed)):
            if lo[axis] > 0:
                lo[axis] -= 1
                if fits():
                    changed = True
                else:
                    lo[axis] += 1
            hi[axis] += 1
            if fits():
                changed = True
            else:
                hi[axis] -= 1
    return tuple(lo), tuple(hi)


def _cover(cells, max_size=None):
    """Cover ``cells`` with maximal boxes using a deterministic greedy pass."""
    remaining = set(cells)
    boxes = []
    while remaining:
        best = None
        best_size = -1
        for seed in sorted(remaining):
            box = _grow(seed, remaining, max_size)
            size = _box_size(box)
            if size > best_size:
                best, best_size = box, size
        boxes.append(best)
        remaining.difference_update(_box_cells(best))
    return boxes


class SubscriptionPlanner:
    """Plans how overlapping subscriptions are served jointly by sources.

    Subscriptions are windows over a shared logical grid.  Where
    windows overlap, the same original cell is only charged once
    against the source budgets.  ``plan`` assigns every subscribed
    cell to a source that is permitted to serve it and groups the
    cells of each source into the actual rectangles of the product.
    Products are kept in the planner and remain retrievable with
    ``get_product`` even when a later plan turns out infeasible.
    """

    def __init__(self, axes, sources, subscriptions=None):
        self.axes = {name: tuple(values) for name, values in axes.items()}
        self._axis_names = tuple(self.axes)
        for name, values in self.axes.items():
            if len(set(values)) != len(values):
                raise ValueError(f"logical axis {name!r} has duplicate coordinates")
        self.shape = tuple(len(values) for values in self.axes.values())
        self.sources = {}
        self._index = {}
        for source in sources:
            self._add_source(source)
        self._subscriptions = []
        self._products = {}
        self._next_product_id = 1
        for window in subscriptions or ():
            self.subscribe(window)

    def _add_source(self, source):
        if source.name in self.sources:
            raise ValueError(f"duplicate source name {source.name!r}")
        if sorted(source.axes) != sorted(self._axis_names):
            raise ValueError(
                f"source {source.name!r} axes {source.axes!r} are not a "
                f"permutation of the logical axes {self._axis_names!r}"
            )
        index = {}
        for axis in self._axis_names:
            if axis not in source.coordinates:
                raise ValueError(
                    f"source {source.name!r} has no coordinates for axis {axis!r}"
                )
            positions = {}
            for pos, value in enumerate(source.coordinates[axis]):
                positions.setdefault(value, []).append(pos)
            index[axis] = positions
        self.sources[source.name] = source
        self._index[source.name] = index

    @property
    def product_ids(self):
        """Ids of all products planned so far, oldest first."""
        return tuple(self._products)

    def subscribe(self, window):
        """Register a subscription window and return its id.

        ``window`` maps logical axis names to ``slice`` objects in
        index space (stop exclusive, as usual in Python).  Axes that
        are not mentioned are subscribed in full.  Overlapping windows
        are allowed; the overlap is only charged once when planning.
        """
        normalized = {}
        for axis, slc in window.items():
            if axis not in self.axes:
                raise KeyError(f"unknown logical axis {axis!r}")
            if not isinstance(slc, slice):
                raise TypeError(f"window for axis {axis!r} must be a slice")
            normalized[axis] = slc
        self._subscriptions.append(normalized)
        return len(self._subscriptions) - 1

    def get_product(self, product_id):
        """Return a previously planned product.

        Old products stay available even after a later plan fails.
        """
        return self._products[product_id]

    def plan(self):
        """Assign subscribed cells to sources and return the product.

        Raises
        ------
        InfeasiblePlan
            When no assignment can serve every subscribed cell within
            the actual limits.  The exception carries the stuck cells
            and the per-source limits; no source is read beyond its
            budget and previously planned products are untouched.
        """
        required = set()
        for window in self._subscriptions:
            required |= self._window_cells(window)
        if not required:
            raise ValueError("nothing subscribed")
        permitted = {
            name: self._permitted(source) for name, source in self.sources.items()
        }
        candidates = {
            cell: [name for name in self.sources if cell in permitted[name]]
            for cell in required
        }
        stuck = sorted(cell for cell, cand in candidates.items() if not cand)
        if stuck:
            raise InfeasiblePlan(
                "no source is permitted to serve some subscribed cells",
                stuck,
                self._limits(required, permitted),
            )
        assignment = self._assign(candidates)
        return self._build_product(required, assignment)

    # -- subscription and source geometry ----------------------------

    def _window_cells(self, window):
        ranges = []
        for axis, size in zip(self._axis_names, self.shape):
            slc = window.get(axis, slice(None))
            ranges.append(range(*slc.indices(size)))
        return set(_cartesian(*ranges))

    def _positions(self, source, cell):
        """All physical positions of a logical cell in a source."""
        slots = [None] * len(cell)
        for axis, logical_index in zip(self._axis_names, cell):
            value = self.axes[axis][logical_index]
            hits = self._index[source.name][axis].get(value)
            if not hits:
                return []
            slots[source.axes.index(axis)] = hits
        return sorted(_cartesian(*slots))

    def _permitted(self, source):
        if source.permitted is not None:
            allowed = set(source.permitted)
        else:
            allowed = set(_cartesian(*[range(n) for n in self.shape]))
        return {cell for cell in allowed if self._positions(source, cell)}

    def _read(self, source, positions):
        """Pick the physical position to read and its value.

        Re-reported duplicates are tried in order; the cell is only
        reported missing when the provider truly has no data at any
        of its physical positions.
        """
        for pos in positions:
            if pos in source.missing:
                continue
            if pos in source.values:
                return pos, source.values[pos], False
        return positions[0], None, True

    def _physical_cells(self, source, logical_cells):
        cells = set()
        for cell in logical_cells:
            read, _, _ = self._read(source, self._positions(source, cell))
            cells.add(read)
        return cells

    # -- joint assignment ---------------------------------------------

    def _cells_by_source(self, assignment):
        grouped = {name: set() for name in self.sources}
        for cell, name in assignment.items():
            grouped[name].add(cell)
        return grouped

    @staticmethod
    def _cap(source):
        return source.max_rectangle_cells if source.max_rectangle_cells > 0 else None

    def _violation(self, source, logical_cells):
        physical = self._physical_cells(source, logical_cells)
        excess = max(0, len(physical) - source.cell_budget)
        boxes = _cover(physical, self._cap(source))
        excess += max(0, len(boxes) - source.max_calls)
        return excess

    def _violations(self, assignment):
        grouped = self._cells_by_source(assignment)
        return {
            name: self._violation(source, grouped[name])
            for name, source in self.sources.items()
        }

    def _feasible(self, assignment):
        return all(v == 0 for v in self._violations(assignment).values())

    def _total_boxes(self, assignment):
        grouped = self._cells_by_source(assignment)
        return sum(
            len(_cover(self._physical_cells(source, grouped[name]), self._cap(source)))
            for name, source in self.sources.items()
        )

    def _assign(self, candidates):
        priority = next(
            (name for name, s in self.sources.items() if s.calibration_priority),
            None,
        )
        preferred = priority or next(iter(self.sources))
        assignment = {}
        for cell, cand in candidates.items():
            assignment[cell] = preferred if preferred in cand else cand[0]
        self._repair(assignment, candidates)
        for _ in range(_MAX_IMPROVE_PASSES):
            changed = False
            if priority is not None:
                changed |= self._reclaim(assignment, candidates, priority)
            changed |= self._swap_pass(assignment, candidates)
            if not changed:
                break
        return assignment

    def _repair(self, assignment, candidates):
        for _ in range(_MAX_REPAIR_STEPS):
            violations = self._violations(assignment)
            if all(v == 0 for v in violations.values()):
                return
            worst = max(violations, key=lambda n: (violations[n], n))
            move = self._best_move(worst, assignment, candidates, violations)
            if move is None:
                grouped = self._cells_by_source(assignment)
                raise InfeasiblePlan(
                    f"source {worst!r} cannot cover its cells within its limits",
                    sorted(grouped[worst]),
                    self._limits(set(assignment), None, assignment),
                )
            cell, alt = move
            assignment[cell] = alt
        raise InfeasiblePlan(
            "could not find a feasible assignment",
            sorted(assignment),
            self._limits(set(assignment), None, assignment),
        )

    def _best_move(self, name, assignment, candidates, violations):
        grouped = self._cells_by_source(assignment)
        current_total = sum(violations.values())
        best = None
        for cell in sorted(grouped[name]):
            if len(candidates[cell]) < 2:
                continue
            for alt in candidates[cell]:
                if alt == name:
                    continue
                trial = dict(assignment)
                trial[cell] = alt
                trial_grouped = self._cells_by_source(trial)
                vn = self._violation(self.sources[name], trial_grouped[name])
                va = self._violation(self.sources[alt], trial_grouped[alt])
                new_total = (
                    current_total - violations[name] - violations.get(alt, 0) + vn + va
                )
                if new_total < current_total:
                    cells_name = self._physical_cells(
                        self.sources[name], trial_grouped[name]
                    )
                    cells_alt = self._physical_cells(
                        self.sources[alt], trial_grouped[alt]
                    )
                    boxes = len(
                        _cover(cells_name, self._cap(self.sources[name]))
                    ) + len(_cover(cells_alt, self._cap(self.sources[alt])))
                    key = (new_total, boxes, cell, alt)
                    if best is None or key < best[0]:
                        best = (key, cell, alt)
        if best is None:
            return None
        return best[1], best[2]

    def _reclaim(self, assignment, candidates, priority):
        """Move shared cells back to the priority source when possible."""
        changed = False
        for cell in sorted(assignment):
            if assignment[cell] == priority or priority not in candidates[cell]:
                continue
            trial = dict(assignment)
            trial[cell] = priority
            if self._feasible(trial):
                assignment[cell] = priority
                changed = True
        return changed

    def _swap_pass(self, assignment, candidates):
        """Swap shared cells between sources to reduce the request count.

        A swap never changes how many shared cells the calibration
        priority source serves, so it only applies when everything
        else is equal and strictly fewer requests result.
        """
        names = list(self.sources)
        current_boxes = self._total_boxes(assignment)
        for i, first in enumerate(names):
            for second in names[i + 1 :]:
                cells_first = sorted(
                    c
                    for c, s in assignment.items()
                    if s == first and len(candidates[c]) > 1
                )
                cells_second = sorted(
                    c
                    for c, s in assignment.items()
                    if s == second and len(candidates[c]) > 1
                )
                for cell_first in cells_first:
                    for cell_second in cells_second:
                        if second not in candidates[cell_first]:
                            continue
                        if first not in candidates[cell_second]:
                            continue
                        trial = dict(assignment)
                        trial[cell_first] = second
                        trial[cell_second] = first
                        if not self._feasible(trial):
                            continue
                        if self._total_boxes(trial) < current_boxes:
                            assignment[cell_first] = second
                            assignment[cell_second] = first
                            return True
        return False

    # -- product ------------------------------------------------------

    def _limits(self, required, permitted, assignment=None):
        limits = {}
        for name, source in self.sources.items():
            if assignment is not None:
                pending = sum(1 for s in assignment.values() if s == name)
            elif permitted is not None:
                pending = len(required & permitted[name])
            else:
                pending = 0
            limits[name] = {
                "max_calls": source.max_calls,
                "max_rectangle_cells": source.max_rectangle_cells,
                "cell_budget": source.cell_budget,
                "pending_cells": pending,
            }
        return limits

    def _build_product(self, required, assignment):
        cells = {}
        missing = set()
        for cell in sorted(required):
            source = self.sources[assignment[cell]]
            positions = self._positions(source, cell)
            read, value, is_missing = self._read(source, positions)
            duplicates = tuple(pos for pos in positions if pos != read)
            cells[cell] = CellResult(source.name, read, duplicates, value, is_missing)
            if is_missing:
                missing.add(cell)
        grouped = self._cells_by_source(assignment)
        requests = {}
        usage = {}
        for name, source in self.sources.items():
            physical = self._physical_cells(source, grouped[name])
            boxes = _cover(physical, self._cap(source))
            rectangles = [
                Rectangle(
                    name,
                    source.axes,
                    tuple((lo[i], hi[i]) for i in range(len(lo))),
                    _box_size((lo, hi)),
                )
                for lo, hi in boxes
            ]
            requests[name] = rectangles
            usage[name] = {
                "cells": len(physical),
                "calls": len(rectangles),
                "largest_rectangle": max((_box_size(b) for b in boxes), default=0),
                "cell_budget": source.cell_budget,
                "max_calls": source.max_calls,
                "max_rectangle_cells": source.max_rectangle_cells,
            }
        axes = {}
        for i, axis in enumerate(self._axis_names):
            indices = [cell[i] for cell in required]
            axes[axis] = self.axes[axis][min(indices) : max(indices) + 1]
        all_cells = set(_cartesian(*[range(n) for n in self.shape]))
        product = Product(
            id=self._next_product_id,
            axes=axes,
            cells=cells,
            requests=requests,
            missing_cells=missing,
            uncovered_cells=all_cells - required,
            usage=usage,
        )
        self._next_product_id += 1
        self._products[product.id] = product
        return product
