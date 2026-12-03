"""Authorization-aware HDF5-to-Kerchunk issuance example.

See ``README.md`` in this directory for the full scenario.
"""

from .issuer import AuthorizedCatalogIssuer, IssuedCatalog
from .policy import (
    AuthorizationPolicy,
    DanglingLink,
    LinkLoop,
    LinkResolutionError,
    NameDecision,
    ObjectIdentity,
    normalize,
    resolve_soft_chain,
)

__all__ = [
    "AuthorizedCatalogIssuer",
    "IssuedCatalog",
    "AuthorizationPolicy",
    "DanglingLink",
    "LinkLoop",
    "LinkResolutionError",
    "NameDecision",
    "ObjectIdentity",
    "normalize",
    "resolve_soft_chain",
]
