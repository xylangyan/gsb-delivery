"""Value Change Dump (VCD) file support.

.. autosummary::

    ~writer.VCDPhaseError
    ~writer.VCDWriter
    ~reader.tokenize

The diagnostic-bench short-window engine lives in :mod:`vcd.diagnostic`
(see ``examples/bench-bundle/`` for a runnable two-VCD calibration scenario).

"""

from .reader import tokenize
from .writer import VCDPhaseError, VCDWriter

__all__ = ("VCDWriter", "VCDPhaseError", "tokenize")
