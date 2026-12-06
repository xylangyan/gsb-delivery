"""Cold-backup archive entry point: pre-review intervals -> signed slices ->
versioned object backup -> manifest release -> idempotent recovery.

The package is intentionally self-contained: it uses :mod:`stream_zip` for the
STORE (no-compression) ZIP stream whose *local header* carries the real length
and CRC32 before the member body is emitted, and a local filesystem object-store
double so that part arrival, part readback, commit and manifest switching can be
exercised without real cloud credentials.
"""

from .model import (
    Range,
    SignedSlice,
    VolumeVersion,
    MemberRequest,
    WriteCredential,
    PartReceipt,
    PartReadback,
    ObjectCredential,
    PlannedMember,
    Rejection,
    ArchiveOutcome,
    RecoveryOutcome,
    Check,
)
from .signing import SigningAuthority, ProofPool
from .source import OneTimeSource, BoundedOverlapCache
from .planner import Planner, validate_claimed_package, TilingError
from .store import LocalObjectStore, Manifest, NetworkSim, CommitResultLost, CommitReceiptLate, PartConflictError
from .archive import archive_from_review, recover_writes
from .zipverify import parse_local_headers, verify_zip_object, LegacyLocalHeader

__all__ = [
    "Range",
    "SignedSlice",
    "VolumeVersion",
    "MemberRequest",
    "WriteCredential",
    "PartReceipt",
    "PartReadback",
    "ObjectCredential",
    "PlannedMember",
    "Rejection",
    "ArchiveOutcome",
    "RecoveryOutcome",
    "Check",
    "SigningAuthority",
    "ProofPool",
    "OneTimeSource",
    "BoundedOverlapCache",
    "Planner",
    "validate_claimed_package",
    "TilingError",
    "LocalObjectStore",
    "Manifest",
    "NetworkSim",
    "CommitResultLost",
    "CommitReceiptLate",
    "PartConflictError",
    "archive_from_review",
    "recover_writes",
    "parse_local_headers",
    "verify_zip_object",
    "LegacyLocalHeader",
]
