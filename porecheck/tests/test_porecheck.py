"""Tests for the porecheck intake tool."""

import numpy as np
import pytest

from porecheck.model import Block, Lattice
from porecheck.solve import evaluate
from porecheck.small_sample import end_columns
from porecheck.witness import verify_witness, write_witness


def build_stage(width, middle_counts):
    lattice = Lattice()
    for block in end_columns(width):
        lattice.add_block(block)
    data = np.array(middle_counts, dtype=np.int8).reshape(-1, 1, 1)
    lattice.add_block(
        Block("main-coarse", "coarse", (1, 0, 0), data, cell_shape=(1, 2, 1))
    )
    return lattice


def side_scan_block():
    # Rows/columns swapped relative to the main file, scan starts in the
    # middle of the piece; covers the top row of columns x=1 and x=2.
    return Block(
        "side-scan",
        "coarse",
        (1, 0, 0),
        np.array([[[1]]]),
        axes=(1, 0, 2),
        cell_shape=(1, 2, 1),
    )


def test_stage_one_connected_without_common_path():
    verdict = evaluate(build_stage(3, [1]))
    assert verdict.status == "connected"
    assert len(verdict.fillings) == 2
    assert all(verdict.percolating)
    assert verdict.common_path is None


def test_stage_two_insufficient():
    verdict = evaluate(build_stage(4, [1, 1]))
    assert verdict.status == "insufficient"
    assert len(verdict.fillings) == 4
    assert sum(verdict.percolating) == 2


def test_stage_three_not_connected():
    lattice = build_stage(4, [1, 1])
    lattice.add_block(side_scan_block())
    verdict = evaluate(lattice)
    assert verdict.status == "not_connected"
    assert len(verdict.fillings) == 2
    assert not any(verdict.percolating)


def test_side_scan_lands_on_middle_columns_not_left_end():
    lattice = Lattice()
    lattice.add_block(side_scan_block())
    (constraint,) = lattice.constraints
    assert set(constraint.voxels) == {(1, 0, 0), (2, 0, 0)}


def test_axes_permutation_is_honoured():
    block = Block(
        "swapped",
        "coarse",
        (0, 0, 0),
        np.array([[[1]]]),
        axes=(1, 0, 2),
        cell_shape=(3, 1, 1),
    )
    lattice = Lattice()
    lattice.add_block(block)
    (constraint,) = lattice.constraints
    # Array axis 0 (length 3) maps to lab y, not lab x.
    assert set(constraint.voxels) == {(0, 0, 0), (0, 1, 0), (0, 2, 0)}


def test_oblique_edge_cell_counts_only_registered_coverage():
    coverage = np.zeros((2, 2, 1), dtype=bool)
    coverage[0, 0, 0] = True
    coverage[1, 1, 0] = True
    block = Block(
        "oblique",
        "coarse",
        (0, 0, 0),
        np.array([[[1]]]),
        cell_shape=(2, 2, 1),
        coverage=coverage,
    )
    lattice = Lattice()
    lattice.add_block(block)
    (constraint,) = lattice.constraints
    assert set(constraint.voxels) == {(0, 0, 0), (1, 1, 0)}


def test_conflicting_fine_blocks_rejected():
    lattice = Lattice()
    lattice.add_block(Block("a", "fine", (0, 0, 0), np.ones((1, 1, 1), np.int8)))
    with pytest.raises(ValueError, match="disagree"):
        lattice.add_block(Block("b", "fine", (0, 0, 0), np.zeros((1, 1, 1), np.int8)))


def test_inconsistent_counts_detected():
    lattice = Lattice()
    lattice.add_block(
        Block("main-coarse", "coarse", (0, 0, 0), np.array([[[3]]]),
              cell_shape=(1, 2, 1))
    )
    verdict = evaluate(lattice)
    assert verdict.status == "inconsistent"


def test_witness_roundtrip(tmp_path):
    lattice = build_stage(4, [1, 1])
    verdict = evaluate(lattice)
    assert verdict.status == "insufficient"
    for case, wanted in (("percolating", True), ("non_percolating", False)):
        filling = next(
            f for f, p in zip(verdict.fillings, verdict.percolating) if p == wanted
        )
        path = write_witness(lattice, filling, case, tmp_path / f"{case}.mrc")
        report = verify_witness(lattice, path)
        assert report["ok"], report["checks"]


def test_witness_covers_only_missing_segment(tmp_path):
    lattice = build_stage(4, [1, 1])
    verdict = evaluate(lattice)
    filling = verdict.fillings[0]
    path = write_witness(lattice, filling, "percolating", tmp_path / "w.mrc")
    import mrcfile

    with mrcfile.open(path) as mrc:
        # Only the two undetermined middle columns, not the whole 4-wide piece.
        assert mrc.data.shape == (1, 2, 2)
        assert (int(mrc.header.nxstart), int(mrc.header.nystart),
                int(mrc.header.nzstart)) == (1, 0, 0)
