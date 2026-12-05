"""Cross-collection CQL2 combination engine (test support package)."""

from .cql import IllegalFilter, evaluate
from .pipeline import (
    DATA_DIR,
    GROUPS,
    build_item_searches,
    build_pipeline,
    check_feasibility,
    load_model,
    load_work_order,
)
from .schema import QueryablesModel, build_model, record_is_legal

__all__ = [
    "DATA_DIR",
    "GROUPS",
    "IllegalFilter",
    "QueryablesModel",
    "build_item_searches",
    "build_model",
    "build_pipeline",
    "check_feasibility",
    "evaluate",
    "load_model",
    "load_work_order",
    "record_is_legal",
]
