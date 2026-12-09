"""Errors raised by the receiving ledger."""
from __future__ import annotations


class ReceivingError(Exception):
    """Base class for receiving errors."""


class SpecError(ReceivingError):
    """Work order definition is wrong or missing."""


class DuplicateReceipt(ReceivingError):
    """A formal receipt identity already exists with different content."""


class InvalidFieldValue(ReceivingError):
    """A field value is not JSON-compatible."""


class PublishBlocked(ReceivingError):
    """Consolidation cannot publish because receipts or fields are missing.

    Attributes:
        readiness: pypyr.receiving.evaluation.Readiness. Full gate result,
            including missing receipts, missing fields, null values and
            conflicts.
    """

    def __init__(self, message, readiness=None):
        """Initialize with the consolidation result that blocked publish."""
        super().__init__(message)
        self.readiness = readiness


class StepPending(ReceivingError):
    """A step has no live completion receipt and must remain pending."""


class AttemptRecorded(ReceivingError):
    """An attempt was recorded but the step is not settled."""
