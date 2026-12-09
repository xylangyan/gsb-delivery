"""Domain errors for the Cangpan warehouse provenance system."""

from __future__ import annotations


class CangpanError(Exception):
    """Base class for all Cangpan domain errors."""


class UnknownObjectError(CangpanError):
    """Raised when an operation references an object identity that is not registered."""


class UnknownReferenceError(CangpanError):
    """Raised when a public reference id is unknown."""


class UnknownBatchError(CangpanError):
    """Raised when a move batch number is unknown."""


class UnknownReportError(CangpanError):
    """Raised when a report id cannot be reopened."""


class UnknownTableError(CangpanError):
    """Raised when a table id is unknown."""


class SignatureError(CangpanError):
    """Raised for invalid or conflicting move signatures."""


class InvalidMoveTransition(CangpanError):
    """Raised when a move cannot transition to the requested state."""


class ReferenceInvalidError(CangpanError):
    """Raised when an operation requires a live public reference."""


class ObjectDeletedError(CangpanError):
    """Raised when an operation targets an object whose deletion was approved."""


class DuplicateObjectError(CangpanError):
    """Raised when registering an object id that already exists."""
