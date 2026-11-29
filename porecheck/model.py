"""Registry of surviving scan blocks and assembly onto the lab fine grid.

Every block is registered with its entity id, the axis permutation that
maps the file's array axes onto the lab axes, the scan origin (in lab fine
voxels) and the fine-voxel coverage of each cell. Placement always uses
the registered origin and axes, never the array index alone: a side scan
whose rows and columns are swapped and whose scan starts in the middle of
the piece must land on the middle, not on the left end.

Obliquely cut edge cells only count over their registered coverage, so a
block may carry a fine-grained coverage mask; counts outside the mask are
not part of the registration.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

LabCoord = tuple[int, int, int]


@dataclass(frozen=True)
class Block:
    """One registered original (coarse count block or fine scan block).

    Attributes:
        block_id: Entity id from the registry, used for provenance.
        kind: ``"coarse"`` (data holds pore counts per cell) or ``"fine"``
            (data holds determined 0/1 pore values, one per fine voxel).
        origin: Lab fine-voxel coordinate where array index (0, 0, 0) lands.
        axes: Permutation mapping array axis i to lab axis ``axes[i]``.
            Lab axes are 0=x (column), 1=y (row), 2=z (layer).
        cell_shape: Fine voxels covered per cell along each *array* axis.
            (1, 1, 1) for fine blocks.
        data: 3-D array in array-axis order. Counts for coarse blocks,
            determined 0/1 values for fine blocks.
        coverage: Optional boolean array of the block's full fine footprint
            (in array-axis order). False marks fine voxels outside the
            registered coverage (e.g. obliquely cut edge cells); those
            voxels are excluded from the cell's count.
    """

    block_id: str
    kind: str
    origin: LabCoord
    data: np.ndarray
    axes: tuple[int, int, int] = (0, 1, 2)
    cell_shape: tuple[int, int, int] = (1, 1, 1)
    coverage: np.ndarray | None = None

    def __post_init__(self) -> None:
        if self.kind not in ("coarse", "fine"):
            raise ValueError(f"unknown block kind {self.kind!r}")
        if sorted(self.axes) != [0, 1, 2]:
            raise ValueError(f"axes must be a permutation of (0, 1, 2): {self.axes}")
        data = np.asarray(self.data)
        if data.ndim != 3:
            raise ValueError("block data must be 3-D")
        object.__setattr__(self, "data", data)
        if self.kind == "fine" and self.cell_shape != (1, 1, 1):
            raise ValueError("fine blocks must have cell_shape (1, 1, 1)")
        if self.coverage is not None:
            coverage = np.asarray(self.coverage, dtype=bool)
            expected = tuple(
                data.shape[i] * self.cell_shape[i] for i in range(3)
            )
            if coverage.shape != expected:
                raise ValueError(
                    f"coverage shape {coverage.shape} != fine footprint {expected}"
                )
            object.__setattr__(self, "coverage", coverage)

    def iter_cells(self):
        """Yield (cell_index, [lab fine coords in registered coverage])."""
        cs = self.cell_shape
        for index in np.ndindex(self.data.shape):
            voxels = []
            for offset in np.ndindex(cs):
                fine_index = tuple(index[i] * cs[i] + offset[i] for i in range(3))
                if self.coverage is not None and not self.coverage[fine_index]:
                    continue
                lab = [0, 0, 0]
                for axis in range(3):
                    lab[self.axes[axis]] = self.origin[self.axes[axis]] + fine_index[axis]
                voxels.append(tuple(lab))
            yield index, voxels


@dataclass
class Constraint:
    """A coarse cell's count over its still-undetermined fine voxels."""

    block_id: str
    cell_index: tuple[int, int, int]
    voxels: tuple[LabCoord, ...]
    required: int


@dataclass
class Lattice:
    """The assembled lab fine grid: determined voxels plus count constraints."""

    determined: dict[LabCoord, tuple[int, str]] = field(default_factory=dict)
    constraints: list[Constraint] = field(default_factory=list)
    blocks: list[Block] = field(default_factory=list)
    shape: LabCoord = (0, 0, 0)

    def add_block(self, block: Block) -> None:
        for index, voxels in block.iter_cells():
            if block.kind == "fine":
                for lab in voxels:
                    value = int(block.data[index])
                    previous = self.determined.get(lab)
                    if previous is not None and previous[0] != value:
                        raise ValueError(
                            f"fine blocks disagree at {lab}: "
                            f"{previous[1]} says {previous[0]}, "
                            f"{block.block_id} says {value}"
                        )
                    self.determined[lab] = (value, block.block_id)
            else:
                required = int(block.data[index])
                undetermined = []
                for lab in voxels:
                    known = self.determined.get(lab)
                    if known is None:
                        undetermined.append(lab)
                    else:
                        required -= known[0]
                self.constraints.append(
                    Constraint(block.block_id, index, tuple(undetermined), required)
                )
            for lab in voxels:
                self.shape = tuple(
                    max(self.shape[a], lab[a] + 1) for a in range(3)
                )
        self.blocks.append(block)

    def free_voxels(self) -> list[LabCoord]:
        """Voxels inside the grid that nothing determines or constrains."""
        constrained = set()
        for constraint in self.constraints:
            constrained.update(constraint.voxels)
        return [
            lab
            for lab in np.ndindex(self.shape)
            if lab not in self.determined and lab not in constrained
        ]

    def voxel_sources(self) -> dict[LabCoord, list[str]]:
        """Provenance: which registered blocks speak for each fine voxel."""
        sources: dict[LabCoord, list[str]] = {}
        for lab, (_, block_id) in self.determined.items():
            sources.setdefault(lab, []).append(block_id)
        for constraint in self.constraints:
            for lab in constraint.voxels:
                sources.setdefault(lab, []).append(constraint.block_id)
        return sources
