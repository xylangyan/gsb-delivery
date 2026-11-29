"""Pore percolation intake check.

Rebuilds what can be known about fine pore voxels from the surviving
registrations (coarse MRC count blocks, side fine-scan blocks and coarse
scans with a different origin), then decides whether two faces of the
physical piece are joined by a through pore. Connectivity is face-sharing
only (6-neighbourhood); edge or corner contact does not count.
"""

from .model import Block, Constraint, Lattice
from .solve import Verdict, evaluate, percolates
from .witness import verify_witness, write_witness

__all__ = [
    "Block",
    "Constraint",
    "Lattice",
    "Verdict",
    "evaluate",
    "percolates",
    "verify_witness",
    "write_witness",
]
