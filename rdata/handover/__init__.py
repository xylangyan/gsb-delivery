"""Offline handover of R environments and uncompiled closures.

This subpackage works without an R interpreter. It ingests the object
identity graph found in a serialized R file (or an equivalent plain
mapping), keeps environments and closures as shared references instead
of flattening them, replays review tickets against a chosen retention
set, and computes the cheapest set of original, droppable bindings that
must travel with the handover.
"""

from __future__ import annotations

from ._archive import HandoverArchive, load_archive
from ._model import (
    AblationRecord,
    BindingId,
    ClosureRef,
    EnvRef,
    HandoverResult,
    QueryReplay,
    Ticket,
    TicketReplay,
)
from ._optimize import plan_handover
from ._rdata import archive_from_rdata

__all__ = [
    "AblationRecord",
    "BindingId",
    "ClosureRef",
    "EnvRef",
    "HandoverArchive",
    "HandoverResult",
    "QueryReplay",
    "Ticket",
    "TicketReplay",
    "archive_from_rdata",
    "load_archive",
    "plan_handover",
]
