"""pyfixwidth-based recovery of lost fixed-width layout versions.

The package turns the task brief into an executable constraint recovery:

* :mod:`rollrecover.core` defines the two four-byte layouts ``A`` and ``B``
  exactly as specified (A: two-byte number then two-byte slot; B: one skip
  byte, one-byte slot, two-byte number) and reads every cell through the real
  :func:`fixwidth.parse_lines`.
* Raw byte slices are classified independently of the converted values so a
  true original blank (all spaces) can never be confused with a bad number
  that ``type_errors='ignore'`` turns into ``None``.
* :mod:`rollrecover.solver` enumerates every feasible version plan, enforces
  signed-position switching and the shared shift-``H`` pickup procedure across
  rolls of the same machine/shift, minimises common switches, and certifies
  each original cell across all minimum plans.
* :mod:`rollrecover.compressed` handles repeated-block deliveries without
  expanding the repetition.
"""

from .core import (
    LAYOUT_SPECS,
    LAYOUT_FILES,
    FieldReport,
    SignVerdict,
    classify_slice,
    evaluate_sign,
    field_spans,
    parse_cell,
    parse_cell_native,
)
from .model import Line, Roll, Block, Package, load_package
from .solver import solve_package, SolveResult
from .compressed import analyze_block, BlockView

__all__ = [
    "LAYOUT_SPECS",
    "LAYOUT_FILES",
    "FieldReport",
    "SignVerdict",
    "classify_slice",
    "evaluate_sign",
    "field_spans",
    "parse_cell",
    "parse_cell_native",
    "Line",
    "Roll",
    "Block",
    "Package",
    "load_package",
    "solve_package",
    "SolveResult",
    "analyze_block",
    "BlockView",
]

__version__ = "1.0.0"
