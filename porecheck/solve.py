"""Enumerate the fillings consistent with the registry and judge percolation.

A filling assigns pore/solid to every fine voxel that the surviving
originals leave undetermined. Connectivity is face-sharing only: two pore
voxels connect when they share a face (6-neighbourhood), never through an
edge or a corner.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from itertools import combinations

from .model import LabCoord, Lattice

NEIGHBOURS = ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1))


def enumerate_fillings(lattice: Lattice, limit: int | None = None):
    """Yield every assignment of the constrained undetermined voxels.

    Each yielded dict maps a lab coordinate to 1 (pore) or 0 (solid) for
    every voxel named by a coarse count constraint. Voxels outside any
    constraint are free and are handled by the caller.
    """
    constraints = lattice.constraints
    for constraint in constraints:
        if not 0 <= constraint.required <= len(constraint.voxels):
            return  # registry counts are mutually inconsistent

    assignment: dict[LabCoord, int] = {}

    def place(index: int):
        if limit is not None and len(results) >= limit:
            return
        if index == len(constraints):
            results.append(dict(assignment))
            return
        constraint = constraints[index]
        chosen = [v for v in constraint.voxels if assignment.get(v) == 1]
        open_voxels = [v for v in constraint.voxels if v not in assignment]
        need = constraint.required - len(chosen)
        if need < 0 or need > len(open_voxels):
            return
        for picks in combinations(open_voxels, need):
            pick_set = set(picks)
            for voxel in open_voxels:
                assignment[voxel] = 1 if voxel in pick_set else 0
            place(index + 1)
            for voxel in open_voxels:
                del assignment[voxel]

    results: list[dict[LabCoord, int]] = []
    place(0)
    return results


def pore_set(lattice: Lattice, filling: dict[LabCoord, int], free_value: int = 0):
    """Full pore set for a filling; free voxels take ``free_value``."""
    pores = {lab for lab, (value, _) in lattice.determined.items() if value == 1}
    pores.update(lab for lab, value in filling.items() if value == 1)
    if free_value:
        pores.update(lattice.free_voxels())
    return pores


def percolates(
    pores: set[LabCoord],
    shape: LabCoord,
    face_axis: int = 0,
) -> bool:
    """True when face-sharing pore voxels join the two faces on ``face_axis``."""
    starts = [lab for lab in pores if lab[face_axis] == 0]
    target = shape[face_axis] - 1
    seen = set(starts)
    queue = deque(starts)
    while queue:
        lab = queue.popleft()
        if lab[face_axis] == target:
            return True
        for delta in NEIGHBOURS:
            nxt = (lab[0] + delta[0], lab[1] + delta[1], lab[2] + delta[2])
            if nxt in pores and nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return False


def common_path(
    pore_sets: list[set[LabCoord]],
    shape: LabCoord,
    face_axis: int = 0,
) -> list[LabCoord] | None:
    """A single fine path valid on every filling, if one exists.

    Such a path must run through voxels that are pores in every filling,
    so it exists exactly when the intersection of the pore sets percolates.
    """
    if not pore_sets:
        return None
    always = set.intersection(*pore_sets)
    starts = [lab for lab in always if lab[face_axis] == 0]
    target = shape[face_axis] - 1
    seen = {lab: None for lab in starts}
    queue = deque(starts)
    while queue:
        lab = queue.popleft()
        if lab[face_axis] == target:
            path = [lab]
            while seen[path[-1]] is not None:
                path.append(seen[path[-1]])
            return path[::-1]
        for delta in NEIGHBOURS:
            nxt = (lab[0] + delta[0], lab[1] + delta[1], lab[2] + delta[2])
            if nxt in always and nxt not in seen:
                seen[nxt] = lab
                queue.append(nxt)
    return None


@dataclass
class Verdict:
    """Intake conclusion for one piece.

    status: ``"connected"`` (every consistent filling percolates),
        ``"not_connected"`` (none does), ``"insufficient"`` (the surviving
        material allows both) or ``"inconsistent"`` (registry counts clash).
    common_path: for ``connected``, one fine path valid on every filling,
        or None when the fillings agree on percolation but share no single
        path -- the distinction is kept, not collapsed.
    """

    status: str
    fillings: list[dict[LabCoord, int]] = field(default_factory=list)
    percolating: list[bool] = field(default_factory=list)
    common_path: list[LabCoord] | None = None
    note: str = ""


def evaluate(lattice: Lattice, face_axis: int = 0) -> Verdict:
    """Decide connected / not connected / insufficient for the lattice."""
    fillings = enumerate_fillings(lattice)
    if not fillings:
        return Verdict(status="inconsistent", note="registry counts clash")

    # "Connected" must hold even with free voxels solid; "not connected"
    # must hold even with free voxels pore.
    min_sets = [pore_set(lattice, f, free_value=0) for f in fillings]
    max_sets = [pore_set(lattice, f, free_value=1) for f in fillings]
    flags_min = [percolates(s, lattice.shape, face_axis) for s in min_sets]
    flags_max = [percolates(s, lattice.shape, face_axis) for s in max_sets]

    if all(flags_min):
        path = common_path(min_sets, lattice.shape, face_axis)
        note = (
            "every consistent filling percolates"
            if path is not None
            else "every consistent filling percolates, but no single fine "
            "path is common to all of them"
        )
        return Verdict("connected", fillings, flags_min, path, note)
    if not any(flags_max):
        return Verdict(
            "not_connected",
            fillings,
            flags_max,
            None,
            "no consistent filling percolates",
        )
    return Verdict(
        "insufficient",
        fillings,
        flags_max,
        None,
        "surviving material allows both percolating and "
        "non-percolating fillings",
    )
