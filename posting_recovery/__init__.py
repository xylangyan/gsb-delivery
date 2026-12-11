"""Transactional posting recovery primitives.

The package models a posting as one batch header plus exactly two detail
lines.  The request/receipt key is the only identity used for idempotency.
The displayed batch number is a business label and may be reused by a
different request.
"""

from .errors import (
    CommitOutcomeUnknown,
    CommitTransportError,
    IncompletePostingError,
    MissingRecoveryRequestError,
    PostingRecoveryError,
    ReceiptKeyConflictError,
    RequestKeyAlreadyExists,
)
from .models import (
    BATCH_HEADER,
    DETAIL_LINE,
    ABSENT,
    COMPLETE,
    PENDING_VERIFICATION,
    PRIMARY_CONFIRMED_ABSENT,
    PRIMARY_CONFIRMED_COMMITTED,
    RECOVERY_RACE_EXISTING,
    RECOVERY_SUBMITTED,
    RECOVERY_EXISTING_COMMITTED,
    BatchPostingRequest,
    BatchHeaderRecord,
    DetailLine,
    PostingFact,
    PostingQueryResult,
    PostingSnapshot,
    RecoveryEvent,
    RecoveryOutcome,
    RecoveryStatistics,
    ReplicaObservation,
    SubmissionReceipt,
    canonical_payload_digest,
)
from .service import PostingRecoveryService
from .store import BasePostingStore, SqlitePostingStore

__all__ = [
    "ABSENT",
    "BATCH_HEADER",
    "COMPLETE",
    "DETAIL_LINE",
    "PENDING_VERIFICATION",
    "PRIMARY_CONFIRMED_ABSENT",
    "PRIMARY_CONFIRMED_COMMITTED",
    "RECOVERY_EXISTING_COMMITTED",
    "RECOVERY_RACE_EXISTING",
    "RECOVERY_SUBMITTED",
    "BatchHeaderRecord",
    "BatchPostingRequest",
    "BasePostingStore",
    "CommitOutcomeUnknown",
    "CommitTransportError",
    "DetailLine",
    "IncompletePostingError",
    "MissingRecoveryRequestError",
    "PostingFact",
    "PostingQueryResult",
    "PostingRecoveryError",
    "PostingRecoveryService",
    "PostingSnapshot",
    "ReceiptKeyConflictError",
    "RecoveryEvent",
    "RecoveryOutcome",
    "RecoveryStatistics",
    "ReplicaObservation",
    "RequestKeyAlreadyExists",
    "SqlitePostingStore",
    "SubmissionReceipt",
    "canonical_payload_digest",
]

__version__ = "1.0.0"
