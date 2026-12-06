"""trace_attribution: reviewable SEG-Y supplementary-survey trace attribution.

Public entry points:

* :func:`load_receipt` - parse a navigation station receipt JSON.
* :func:`scan_volume` - header-only sequential physical-trace scan via the
  frozen Segpy package.
* :func:`solve` - joint multi-voyage attribution with the stated objectives.
* :func:`run_attribution` - scan + solve + manifest in one call.
* :func:`reconcile_manifest` - re-read selected traces through Segpy to audit.
"""

from .api import attribute_from_files, resolve_segy_path, run_attribution
from .model import (MANIFEST_SCHEMA, RECEIPT_SCHEMA, RECONCILIATION_SCHEMA,
                    Receipt, SolveResult, VolumeIndex)
from .reconcile import reconcile_manifest, write_reconciliation_report
from .report import build_manifest, write_manifest_csv, write_manifest_json
from .segy_index import scan_volume
from .sheet import ReceiptError, load_receipt, parse_receipt_document
from .solver import solve, station_domain

__version__ = "1.0.0"

__all__ = [
    "load_receipt",
    "parse_receipt_document",
    "ReceiptError",
    "scan_volume",
    "solve",
    "station_domain",
    "run_attribution",
    "attribute_from_files",
    "resolve_segy_path",
    "build_manifest",
    "write_manifest_json",
    "write_manifest_csv",
    "reconcile_manifest",
    "write_reconciliation_report",
    "Receipt",
    "VolumeIndex",
    "SolveResult",
    "MANIFEST_SCHEMA",
    "RECEIPT_SCHEMA",
    "RECONCILIATION_SCHEMA",
    "__version__",
]
