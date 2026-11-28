"""Versioned integer census allocation on top of pycountry.

The public surface covers:

* :class:`Vintage` and friends -- immutable input definitions,
* :class:`Problem` -- integer allocation solving, cell ranges and
  contradiction analysis,
* :class:`CensusRegistry` -- versioned publications with validity-dated
  code resolution,
* :mod:`pycountry.census.diagnostics` -- independent-rounding drift,
* :mod:`pycountry.census.examples` -- the worked A/B example.
"""

from pycountry.census.diagnostics import (
    DriftEntry,
    naive_independent_rounding,
    rounding_drift,
)
from pycountry.census.model import (
    Allocation,
    Cell,
    GeographicDefinition,
    Region,
    Table,
    Total,
    Vintage,
)
from pycountry.census.registry import (
    CensusRegistry,
    Publication,
    PublishedCell,
)
from pycountry.census.solver import (
    ConflictingTotals,
    Constraint,
    Contradiction,
    InfeasibleError,
    Problem,
)

__all__ = [
    "Allocation",
    "Cell",
    "CensusRegistry",
    "ConflictingTotals",
    "Constraint",
    "Contradiction",
    "DriftEntry",
    "GeographicDefinition",
    "InfeasibleError",
    "Problem",
    "Publication",
    "PublishedCell",
    "Region",
    "Table",
    "Total",
    "Vintage",
    "naive_independent_rounding",
    "rounding_drift",
]
