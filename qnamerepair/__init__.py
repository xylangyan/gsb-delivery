"""qnamerepair — minimal authorized namespace repair for merged QName archives.

Public entry points:

* :func:`load_job` / :class:`~qnamerepair.model.Job` — declarative work order.
* :func:`plan_order` — run the minimum-edit planner.
* :func:`run_order` / :func:`run_job_file` — materialize products and receipts.
"""

from .engine import run_job_file, run_order, summarize
from .model import (
    PARTIAL,
    PUBLISHED,
    UNPUBLISHABLE,
    DeclAuthority,
    DocumentSpec,
    Job,
    LabelSpec,
    OrderSpec,
    SlotSpec,
    load_job,
)
from .planner import PlanOutcome, plan_order

__all__ = [
    "PARTIAL",
    "PUBLISHED",
    "UNPUBLISHABLE",
    "DeclAuthority",
    "DocumentSpec",
    "Job",
    "LabelSpec",
    "OrderSpec",
    "PlanOutcome",
    "SlotSpec",
    "load_job",
    "plan_order",
    "run_job_file",
    "run_order",
    "summarize",
]

__version__ = "1.0.0"
