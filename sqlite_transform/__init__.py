"""sqlite-transform: run transformations on columns in a SQLite database."""

from .batch import (
    BatchError,
    BatchPlan,
    ConflictError,
    Mapping,
    Receipt,
    confirm_plan,
    plan_transform,
    run_batch,
)
from .identity import (
    IdentityUnavailable,
    RowIdentity,
    SqliteTransformError,
    TableNotFoundError,
    resolve_identity,
)

__all__ = [
    "BatchError",
    "BatchPlan",
    "ConflictError",
    "IdentityUnavailable",
    "Mapping",
    "Receipt",
    "RowIdentity",
    "SqliteTransformError",
    "TableNotFoundError",
    "confirm_plan",
    "plan_transform",
    "resolve_identity",
    "run_batch",
]
