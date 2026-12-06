"""Core value objects for the cold-archive scenario.

The domain language mirrors the task brief: a local *volume* carries signed
versions and a one-time read window; a review request names a byte interval;
each ZIP member is backed, before its body is read, by a tiling of real
contiguous *signed slices* with length and CRC32; object uploads happen as
parts of a temporary object under a write credential; commit mints a formal
object credential and the manifest switches the current release.
"""

from __future__ import annotations

import hashlib
import zlib
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple


def crc32_bytes(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Range:
    """A half-open byte interval ``[start, end)`` inside a volume."""

    start: int
    end: int

    def __post_init__(self) -> None:
        if not isinstance(self.start, int) or not isinstance(self.end, int):
            raise ValueError("range bounds must be ints")
        if self.start < 0 or self.end < self.start:
            raise ValueError(f"invalid range [{self.start}, {self.end})")

    @property
    def length(self) -> int:
        return self.end - self.start

    def contains_offset(self, offset: int) -> bool:
        return self.start <= offset < self.end

    def overlaps(self, other: "Range") -> bool:
        return self.start < other.end and other.start < self.end

    def __repr__(self) -> str:  # pragma: no cover - diagnostic only
        return f"[{self.start},{self.end})"


@dataclass(frozen=True)
class VolumeVersion:
    """An immutable signed version of the local source volume."""

    volume_id: str
    version: str
    data: bytes

    @property
    def length(self) -> int:
        return len(self.data)

    @property
    def crc32(self) -> int:
        return crc32_bytes(self.data)

    @property
    def sha256(self) -> str:
        return sha256_hex(self.data)

    def slice(self, start: int, end: int) -> bytes:
        if not (0 <= start <= end <= len(self.data)):
            raise IndexError(f"range [{start},{end}) outside volume of length {len(self.data)}")
        return self.data[start:end]


@dataclass(frozen=True)
class SignedSlice:
    """A real contiguous signed attestation for ``[start, end)`` of one version.

    The signature covers the identity of the volume version, the exact range,
    the declared length/CRC32 and the SHA-256 of the slice payload.  The
    payload is the actual contiguous bytes the slice attests.  ``fee`` is the
    signing cost of the offer that produced this proof; the planner picks the
    cheapest valid offer for every tile.
    """

    proof_id: str
    volume_id: str
    version: str
    start: int
    end: int
    length: int
    crc32: int
    payload_sha256: str
    payload: bytes
    signer: str
    fee: int
    signature: str

    @property
    def range(self) -> Range:
        return Range(self.start, self.end)

    def signed_message(self) -> bytes:
        # Canonical, unambiguous binding of every field the signature protects.
        return b"|".join(
            (
                b"cold-archive-slice-v1",
                self.proof_id.encode("utf-8"),
                self.volume_id.encode("utf-8"),
                self.version.encode("utf-8"),
                str(self.start).encode("ascii"),
                str(self.end).encode("ascii"),
                str(self.length).encode("ascii"),
                str(self.crc32).encode("ascii"),
                self.payload_sha256.encode("ascii"),
                self.signer.encode("utf-8"),
                str(self.fee).encode("ascii"),
            )
        )

    def self_consistent(self) -> bool:
        """Check length, CRC32 and SHA-256 of the carried payload."""
        return (
            self.length == len(self.payload) == (self.end - self.start)
            and self.crc32 == crc32_bytes(self.payload)
            and self.payload_sha256 == sha256_hex(self.payload)
        )


@dataclass
class MemberRequest:
    """A pre-review interval requested as one STORE ZIP member.

    ``claimed_proofs`` is an optional proof package submitted alongside the
    request (the sloppy/overlapping or stale-proof cases).  When present the
    package is validated as an exact tiling and the request is rejected if it
    is not; the archiver never silently re-plans around a bad attestation.
    When absent the planner assembles the cheapest exact tiling from the
    authoritative proof pool.

    ``reference`` names an earlier accepted member whose original range this
    member reuses (same tail segment).
    """

    name: str
    start: int
    end: int
    claimed_proofs: List[SignedSlice] = field(default_factory=list)
    claimed_crc32: Optional[int] = None
    reference: Optional[str] = None
    note: str = ""

    @property
    def range(self) -> Range:
        return Range(self.start, self.end)


@dataclass(frozen=True)
class WriteCredential:
    """Idempotency credential for one temporary-object write session."""

    credential_id: str
    batch_id: str
    object_key: str


@dataclass(frozen=True)
class PartReceipt:
    index: int
    size: int
    sha256: str
    etag: str
    arrived: bool = True
    reused: bool = False


@dataclass(frozen=True)
class PartReadback:
    index: int
    size: int
    sha256: str
    expected_size: int
    expected_sha256: str
    ok: bool

    def as_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "size": self.size,
            "sha256": self.sha256,
            "ok": self.ok,
        }


@dataclass(frozen=True)
class ObjectCredential:
    """Formal, versioned object credential minted only after full verification."""

    credential_id: str
    object_key: str
    version_id: str
    sha256: str
    size: int
    member_count: int
    created_at: str
    manifest_revision: int

    def as_dict(self) -> Dict[str, Any]:
        return {
            "credential_id": self.credential_id,
            "object_key": self.object_key,
            "version_id": self.version_id,
            "sha256": self.sha256,
            "size": self.size,
            "member_count": self.member_count,
            "created_at": self.created_at,
            "manifest_revision": self.manifest_revision,
        }


@dataclass
class PlannedMember:
    """A member after proof planning, in its actual emission order."""

    order: int
    request: MemberRequest
    tiles: List[SignedSlice]
    member_length: int
    member_crc32: int
    via_reference: Optional[str] = None
    proof_ids: List[str] = field(default_factory=list)
    chosen_fees: List[int] = field(default_factory=list)
    cache_hits: int = 0
    cache_misses: int = 0
    reference_hits: int = 0

    @property
    def name(self) -> str:
        return self.request.name

    @property
    def interval(self) -> Tuple[int, int]:
        return (self.request.start, self.request.end)

    @property
    def distinct_fee(self) -> int:
        """Fee of the distinct proof tiles selected for this member."""
        return sum(self.chosen_fees)

    def expected_body(self) -> bytes:
        return b"".join(tile.payload for tile in self.tiles)


@dataclass(frozen=True)
class Rejection:
    name: str
    interval: Tuple[int, int]
    code: str
    reason: str
    attached_proof_ids: Tuple[str, ...] = ()


@dataclass
class ArchiveOutcome:
    batch_id: str
    credential_id: str
    status: str  # 'published' | 'commit_unknown' | 'failed_verification'
    member_order: List[str]
    accepted: List[PlannedMember]
    rejected: List[Rejection]
    parts: List[PartReceipt]
    readbacks: List[PartReadback]
    cache_peak_occupancy: int
    cache_occupancy_after_member: List[Tuple[str, int]]
    cache_events: List[str]
    source_read_passes: int
    signing_cost_distinct: int
    signing_cost_per_member_naive: int
    proof_usage: Dict[str, List[str]]
    credential: Optional[ObjectCredential] = None
    manifest_revision: Optional[int] = None
    error: Optional[str] = None
    error_type: Optional[str] = None

    def summary(self) -> Dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "credential_id": self.credential_id,
            "status": self.status,
            "member_order": self.member_order,
            "accepted": [
                {
                    "order": m.order,
                    "name": m.name,
                    "interval": list(m.interval),
                    "proof_ids": m.proof_ids,
                    "fees": m.chosen_fees,
                    "length": m.member_length,
                    "crc32": m.member_crc32,
                    "via_reference": m.via_reference,
                    "cache_hits": m.cache_hits,
                    "cache_misses": m.cache_misses,
                    "reference_hits": m.reference_hits,
                }
                for m in self.accepted
            ],
            "rejected": [
                {
                    "name": r.name,
                    "interval": list(r.interval),
                    "code": r.code,
                    "reason": r.reason,
                    "attached_proof_ids": list(r.attached_proof_ids),
                }
                for r in self.rejected
            ],
            "parts": [
                {"index": p.index, "size": p.size, "sha256": p.sha256[:12], "reused": p.reused}
                for p in self.parts
            ],
            "part_readback_ok": all(r.ok for r in self.readbacks) if self.readbacks else None,
            "cache_peak_occupancy": self.cache_peak_occupancy,
            "cache_occupancy_after_member": self.cache_occupancy_after_member,
            "source_read_passes": self.source_read_passes,
            "signing_cost_distinct": self.signing_cost_distinct,
            "signing_cost_per_member_naive": self.signing_cost_per_member_naive,
            "proof_usage": self.proof_usage,
            "credential": self.credential.as_dict() if self.credential else None,
            "manifest_revision": self.manifest_revision,
            "error": self.error,
            "error_type": self.error_type,
        }


@dataclass
class RecoveryOutcome:
    credential_id: str
    status: str  # 'adopted_committed' | 'recommitted' | 'blocked'
    credential: Optional[ObjectCredential]
    manifest_revision: Optional[int]
    manifest_published: bool
    readbacks: List[PartReadback]
    parts_reused: int
    message: str


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}
