"""
Robust harvest planning for GBIF occurrence downloads.

A "collection sheet" (采集单) describes stations, the download packages each
station may issue, the occurrence rows each package returns, the review
outcomes a station can be assigned, delivery deadlines, and the batch-wide
request/row quotas.  This module turns such a sheet into

* a set of :class:`~pygbif.planning.model.Package` / :class:`~pygbif.planning.model.Station`
  objects (see :mod:`pygbif.planning.model`),
* review-scenario enumeration that never needs the full Cartesian product of
  station replies (see :mod:`pygbif.planning.scenarios`),
* a robust scheduler that only ever commits requests justified by messages
  already received, while reserving enough quota for every reply that can
  still arrive (see :mod:`pygbif.planning.solver`),
* a hand-off ledger (see :mod:`pygbif.planning.ledger`).

The scheduler never contacts GBIF; it produces the ``queries`` and ``format``
arguments that can be handed to ``pygbif.occurrences.download`` and accounts
for every returned row offline.
"""

from .model import (
    CollectionSheet,
    Package,
    Station,
    Requirement,
    ReviewAnnouncement,
    Quotas,
    SheetError,
)
from .scenarios import ScenarioSpace
from .solver import HarvestPlanner, Plan, PlanStep, PlannedRequest, Infeasible
from .ledger import Ledger, IssuedRequest, Reply

__all__ = [
    "CollectionSheet",
    "Package",
    "Station",
    "Requirement",
    "ReviewAnnouncement",
    "Quotas",
    "SheetError",
    "ScenarioSpace",
    "HarvestPlanner",
    "Plan",
    "PlanStep",
    "PlannedRequest",
    "Infeasible",
    "Ledger",
    "IssuedRequest",
    "Reply",
]
