"""Versioned, offline claim registry for shipment stations.

The package is deliberately separate from the bundled :mod:`pycountry`
library: it never mutates the library and keeps every catalogue version
isolated.  It reuses pycountry's field names, accent folding and exact-match
semantics so that answers are reproducible with plain pycountry queries.
"""

from .catalog import Catalog, MissingRelation
from .registry import (
    Candidate,
    Claim,
    RejectedCombination,
    Resolution,
    VersionedRegistry,
)

__all__ = [
    "Catalog",
    "MissingRelation",
    "Candidate",
    "Claim",
    "RejectedCombination",
    "Resolution",
    "VersionedRegistry",
]
