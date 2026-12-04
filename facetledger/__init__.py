"""Facet packet ledger for locally saved pygbif occurrence-search replies.

Public entry points:

* :func:`facetledger.pipeline.run_scenario` -- run the full frozen recheck,
  relocation reconciliation, batch incremental checks, pre-send plan and the
  local search-double wire verification for a scenario directory.
* :func:`facetledger.engine.recheck_frozen` / :func:`facetledger.engine.reconcile`
  -- library-level building blocks.
"""

from .engine import (
    build_full_table_plan,
    load_grant_tables,
    load_signoffs,
    recheck_frozen,
    reconcile,
    verify_batch,
)
from .pipeline import run_scenario
from .store import Packet, load_packets, load_json_file
from .wire import compress_intervals, gap_intervals

__all__ = [
    "run_scenario",
    "recheck_frozen",
    "reconcile",
    "verify_batch",
    "build_full_table_plan",
    "load_grant_tables",
    "load_signoffs",
    "load_packets",
    "load_json_file",
    "Packet",
    "compress_intervals",
    "gap_intervals",
]

__version__ = "0.1.0"
