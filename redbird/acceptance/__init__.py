"""Acceptance batch machinery: versioned ledgers, isolated tickets and
auditable whole-batch receipts.

Public API
----------
Ledgers and journals:

* :class:`VersionedLedger`, :class:`VersionedRow`, :class:`JournalEntry`

Ticket specifications:

* :class:`TicketSpec`, :class:`Condition`, :class:`Change`

Batch orchestration:

* :class:`AcceptanceBatch`, :class:`PageDraft`, :class:`BatchReceipt`

Reopening verification:

* :class:`BatchVerification`, :class:`TicketVerification`,
  :func:`verify_receipt`

Errors:

* :class:`AcceptanceError`, :class:`BatchClosedError`,
  :class:`StaleChangeError`
"""

from redbird.acceptance.exceptions import (
    AcceptanceError,
    BatchClosedError,
    StaleChangeError,
)
from redbird.acceptance.ledger import (
    JournalEntry,
    VersionedLedger,
    VersionedRow,
)
from redbird.acceptance.models import (
    Change,
    Condition,
    MemberEffect,
    TicketReceipt,
    TicketSpec,
)
from redbird.acceptance.service import (
    AcceptanceBatch,
    BatchReceipt,
    BatchVerification,
    PageDraft,
    TicketVerification,
    verify_receipt,
)

__all__ = [
    "AcceptanceBatch",
    "AcceptanceError",
    "BatchClosedError",
    "BatchReceipt",
    "BatchVerification",
    "Change",
    "Condition",
    "JournalEntry",
    "MemberEffect",
    "PageDraft",
    "StaleChangeError",
    "TicketReceipt",
    "TicketSpec",
    "TicketVerification",
    "VersionedLedger",
    "VersionedRow",
    "verify_receipt",
]
