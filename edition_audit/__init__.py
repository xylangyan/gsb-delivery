# -*- coding: utf-8 -*-
"""edition_audit: library edition-relation verification from catalog receipts.

Public API for the local receipt 清册, per-pair source-path approval,
correction rechecks and atomic watch-list batch tasks.

The ordinary :func:`isbnlib.editions` entry is never modified; this package
builds the audit layer on top of isbnlib's ISBN validation.
"""

from .approve import PairAssessment, assess_pair, assess_pair_checkpoints
from .graph import EdgeEvidence, PathInfo, SourceGraph, build_graphs
from .isbn import MIN_INDEPENDENT_SOURCES, is_valid_isbn, normalize_isbn
from .ledger import Ledger, resolve_ledger_path
from .model import BatchItem, ExpectedSlot, Order, Receipt, WatchPair
from .task import TaskReport, run_order_task

__version__ = "1.0.0"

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
