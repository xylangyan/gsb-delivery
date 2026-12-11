"""Domain models for the quality control qualification service.

The quality control service manages two kinds of device qualifications
independently of each other:

* ``INSPECTED`` -- the regular inspection qualification (已验)
* ``SPOT_SAMPLE`` -- the temporary sampling qualification (临时抽样)

Every qualification is tied to an effective *scope* and a business
*run number*.  The run number is used for idempotent processing and for
looking up the real response and the confirmed version of a qualification.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

__all__ = [
    "DEFAULT_SCOPE",
    "ConfirmationReceipt",
    "QualificationChange",
    "QualificationKind",
    "QualificationRecord",
    "QualificationStatus",
    "RunResponse",
    "SamplingDelivery",
]

DEFAULT_SCOPE = "default"


class QualificationKind(str, Enum):
    """The two independently manageable device qualifications."""

    INSPECTED = "inspected"
    SPOT_SAMPLE = "spot_sample"


class QualificationStatus(str, Enum):
    """Lifecycle status of a single qualification."""

    GRANTED = "granted"
    PENDING_SUPPLEMENT = "pending_supplement"
    REVOKED = "revoked"


@dataclass(frozen=True)
class SamplingDelivery:
    """One position of a delivery receipt for the sampling qualification.

    A failed required detail is represented by ``details_complete=False``;
    ``device_id`` may then be ``None`` so that the corresponding position of
    the receipt is rendered as ``null``.
    """

    device_id: str | None
    details_complete: bool


@dataclass
class QualificationRecord:
    """Stored state of one qualification for one device in one scope."""

    device_id: str
    kind: QualificationKind
    scope: str
    status: QualificationStatus
    run_id: str
    response_version: int
    confirmed_version: int | None = None
    pending_supplement: bool = False


@dataclass(frozen=True)
class RunResponse:
    """Immutable snapshot of a real response for a business run."""

    run_id: str
    scope: str
    kind: QualificationKind
    device_id: str
    response_version: int
    status: QualificationStatus
    pending_supplement: bool


@dataclass(frozen=True)
class QualificationChange:
    """One changed qualification entry inside a confirmation receipt."""

    device_id: str
    kind: QualificationKind
    scope: str
    status: QualificationStatus
    run_id: str
    response_version: int
    confirmed_version: int | None


@dataclass(frozen=True)
class ConfirmationReceipt:
    """Receipt returned after a qualification confirmation.

    Only the qualifications that were actually requested in the confirmation
    condition appear in ``changes``.
    """

    run_id: str
    scope: str
    changed_kinds: tuple[QualificationKind, ...]
    changes: tuple[QualificationChange, ...] = field(default_factory=tuple)
