# -*- coding: utf-8 -*-
"""Compatibility alias for :mod:`edition_audit`.

The audit subsystem is implemented in :mod:`edition_audit`; this package
lets callers use the domain vocabulary ``edition_relation`` (版次关系)
with identical submodules and API, e.g.::

    from edition_relation import Ledger, assess_pair
    from edition_relation.task import run_order_task
    from edition_relation.cli import main
"""

import importlib
import sys

from edition_audit import (  # noqa: F401
    MIN_INDEPENDENT_SOURCES,
    BatchItem,
    EdgeEvidence,
    ExpectedSlot,
    Ledger,
    Order,
    PairAssessment,
    PathInfo,
    Receipt,
    SourceGraph,
    TaskReport,
    WatchPair,
    assess_pair,
    assess_pair_checkpoints,
    build_graphs,
    is_valid_isbn,
    normalize_isbn,
    resolve_ledger_path,
    run_order_task,
)
from edition_audit import __version__  # noqa: F401

__all__ = [
    "__version__",
    "MIN_INDEPENDENT_SOURCES",
    "normalize_isbn",
    "is_valid_isbn",
    "Ledger",
    "resolve_ledger_path",
    "Receipt",
    "Order",
    "BatchItem",
    "ExpectedSlot",
    "WatchPair",
    "SourceGraph",
    "PathInfo",
    "EdgeEvidence",
    "build_graphs",
    "PairAssessment",
    "assess_pair",
    "assess_pair_checkpoints",
    "TaskReport",
    "run_order_task",
]

for _submodule in (
    "isbn",
    "model",
    "ledger",
    "graph",
    "approve",
    "task",
    "roster",
    "cli",
    "selftest",
):
    sys.modules[f"{__name__}.{_submodule}"] = importlib.import_module(
        f"edition_audit.{_submodule}"
    )
