"""ISBN cabinet fulfillment for the GSB1109-PERSONAL-62414 library scenario.

The package implements the two-cabinet (ISBN-10 legacy cabinet / ISBN-13 new
cabinet) registration, evidence, edition-conflict, cross-library batch grant
(``批签``), ticket atomic fulfillment (``按票一起兑现``), conflict registration
and ticket withdrawal semantics described by the task prompt.

The ISBN checksum / conversion primitives come from the repository's
:mod:`stdnum.isbn` module; this package adds the library-domain identity and
allocation rules on top.
"""

from __future__ import annotations

from cabinet_isbn.models import (
    BatchGrant,
    CabinetList,
    CabinetListEntry,
    ConflictRecord,
    IssuanceEvidence,
    LibraryPolicy,
    PlanResult,
    Registration,
    Reservation,
    Ticket,
    TicketOutcome,
    WithdrawalResult,
)
from cabinet_isbn.planner import Planner, PlanningError
from cabinet_isbn.ledger import InventoryLedger, UnrelatedBibliographicRecord
from cabinet_isbn.lists import ListAuthority, reopen_all_lists, reopen_cabinet_list
from cabinet_isbn.numbers import (
    CABINET_NEW,
    CABINET_OLD,
    NumberGeneration,
    inspect_number,
)
from cabinet_isbn.scenario import build_flagship_world, run_demo

__all__ = [
    "BatchGrant",
    "CabinetList",
    "CabinetListEntry",
    "ConflictRecord",
    "InventoryLedger",
    "IssuanceEvidence",
    "LibraryPolicy",
    "ListAuthority",
    "NumberGeneration",
    "PlanResult",
    "Planner",
    "PlanningError",
    "Registration",
    "Reservation",
    "Ticket",
    "TicketOutcome",
    "UnrelatedBibliographicRecord",
    "WithdrawalResult",
    "build_flagship_world",
    "inspect_number",
    "reopen_all_lists",
    "reopen_cabinet_list",
    "run_demo",
    "CABINET_OLD",
    "CABINET_NEW",
]

__version__ = "1.0.0"
