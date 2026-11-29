"""Thin small-sample intake check, in three stages.

Lab axes: x = column (left to right), y = row (0 = top, 1 = bottom),
z = layer (the sample is one layer thick). The two faces under test are
the left (x = 0) and right (x = max) faces. Connectivity is face-sharing
only.

Stage 1 -- one middle column, exactly one pore in it. Both end columns
    are determined (side fine scans): both rows pore. Whether the middle
    pore sits in the top or the bottom row the piece percolates, but the
    two fillings share no single fine path.

Stage 2 -- two middle columns, one pore each, before the side scan
    arrives. Same row -> percolates, split rows -> does not: the material
    is insufficient, so one witness volume per case is filed.

Stage 3 -- the side scan arrives. Its file has rows and columns swapped
    relative to the main registration and its scan starts in the middle of
    the piece, so it is placed by its registered origin and axes, not by
    array index. It covers the top row of the two middle columns and
    counts exactly one pore there. Now the piece is certainly not
    percolating.

Run with: python -m porecheck.small_sample
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from .model import Block, Lattice
from .solve import evaluate
from .witness import verify_witness, write_witness

OUTPUT_DIR = Path(__file__).resolve().parent.parent / "outputs"


def end_columns(width: int) -> list[Block]:
    """Side fine scans: both rows of both end columns are determined pores."""
    column = np.ones((1, 2, 1), dtype=np.int8)
    return [
        Block("side-fine-left", "fine", (0, 0, 0), column),
        Block("side-fine-right", "fine", (width - 1, 0, 0), column),
    ]


def stage_one() -> None:
    lattice = Lattice()
    for block in end_columns(3):
        lattice.add_block(block)
    lattice.add_block(
        Block(
            "main-coarse",
            "coarse",
            (1, 0, 0),
            np.array([[[1]]]),
            cell_shape=(1, 2, 1),
        )
    )
    verdict = evaluate(lattice)
    print("Stage 1: one middle column, exactly one pore")
    print(f"  conclusion: {verdict.status} ({verdict.note})")
    print(f"  consistent fillings: {len(verdict.fillings)}")
    if verdict.common_path is None:
        print("  common path: none -- the distinction is kept")
    else:
        print(f"  common path: {verdict.common_path}")
    print()


def stage_two() -> Lattice:
    lattice = Lattice()
    for block in end_columns(4):
        lattice.add_block(block)
    lattice.add_block(
        Block(
            "main-coarse",
            "coarse",
            (1, 0, 0),
            np.array([[[1]], [[1]]]),
            cell_shape=(1, 2, 1),
        )
    )
    verdict = evaluate(lattice)
    print("Stage 2: two middle columns, one pore each, before the side scan")
    print(f"  conclusion: {verdict.status} ({verdict.note})")
    print(f"  consistent fillings: {len(verdict.fillings)}, "
          f"percolating: {sum(verdict.percolating)}")

    OUTPUT_DIR.mkdir(exist_ok=True)
    for case, wanted in (("percolating", True), ("non_percolating", False)):
        filling = next(
            f for f, p in zip(verdict.fillings, verdict.percolating) if p == wanted
        )
        path = write_witness(lattice, filling, case, OUTPUT_DIR / f"stage2_{case}.mrc")
        report = verify_witness(lattice, path)
        print(f"  witness {path.name}: verified={report['ok']} "
              f"({len(report['checks'])} checks)")
    print()
    return lattice


def stage_three(lattice: Lattice) -> None:
    # The side scan's file has rows and columns swapped relative to the
    # main registration (axes=(1, 0, 2)) and its scan starts in the middle
    # of the piece (origin x=1). Placing its first cell by array index on
    # the left end would put the count on the wrong columns.
    lattice.add_block(
        Block(
            "side-scan",
            "coarse",
            (1, 0, 0),
            np.array([[[1]]]),
            axes=(1, 0, 2),
            cell_shape=(1, 2, 1),
        )
    )
    verdict = evaluate(lattice)
    print("Stage 3: side scan registered (swapped axes, middle origin), "
          "top row of the middle columns holds exactly one pore")
    print(f"  conclusion: {verdict.status} ({verdict.note})")
    print(f"  consistent fillings: {len(verdict.fillings)}")
    print()


def provenance_report(lattice: Lattice) -> None:
    print("Provenance for duty review (fine cell <- registered originals):")
    for lab, sources in sorted(lattice.voxel_sources().items()):
        print(f"  {lab}: {', '.join(sources)}")


def main() -> None:
    stage_one()
    lattice = stage_two()
    stage_three(lattice)
    provenance_report(lattice)


if __name__ == "__main__":
    main()
