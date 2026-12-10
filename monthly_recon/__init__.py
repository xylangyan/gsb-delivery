"""GSB1109-PERSONAL-62480 monthly SDMX provenance reconciliation engine.

The package turns a locked case bundle (SDMX observations with occurrence ids,
dataset-scoped approved groups, site defaults, handover sheets and old receipts)
into a reopenable monthly report with:

* one effective approved source per cell and full occurrence/document lineage;
* explicit registered nulls distinct from missing values;
* exhaustive enumeration of region-attribution schemes under handover counts,
  receipt evidence and default-usage bounds;
* conflict detection for infeasible attribution and contradictory receipts;
* versioned publication replay so every issued edition can be reopened;
* per-solution diffs when several jointly-consistent results remain.

The core is standard-library only; :mod:`monthly_recon.sdmx_io` adds an optional
adapter to the installed ``sdmx`` package.
"""

from .bundle import CaseBundle, load_case
from .pipeline import build_deliverables

__all__ = ["CaseBundle", "load_case", "build_deliverables"]

__version__ = "1.0.0"
