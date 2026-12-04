"""Temperature batch submission solver and Pint re-read checker.

The package models station temperature columns that each publish ASCII
readings in exactly one fixed absolute-temperature format (or a real
``delta_*`` format for temperature-difference columns), selects the
shortest joint byte submission satisfying every per-cell tolerance and
every cross-column difference voucher, and re-reads the emitted text with
Pint exactly as the receiving side does.
"""

from tempbatch.model import Batch, FormatSpec, Voucher
from tempbatch.render import parse_manifest, render_manifest, verify
from tempbatch.rounding import format_fixed
from tempbatch.solve import Infeasible, Solution, solve

__all__ = [
    "Batch",
    "FormatSpec",
    "Infeasible",
    "Solution",
    "Voucher",
    "format_fixed",
    "parse_manifest",
    "render_manifest",
    "solve",
    "verify",
]
