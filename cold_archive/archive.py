"""The archive entry point: pre-review interval batch -> released version.

Pipeline for one batch under one write credential:

1. Plan exact contiguous signed tilings (cheapest offers, shared proofs,
   reference members, deterministic emission order).
2. Consume the source volume through its one-time read window (exactly once).
3. Stream a STORE ZIP with :func:`stream_zip.stream_zip` using
   ``NO_COMPRESSION_32(length, crc32)`` so every member's *local header* already
   carries the real length and CRC32 before the body is read; each tile's actual
   bytes are CRC/length checked while streaming.
4. Upload ZIP chunks as immutable indexed parts to the local object double.
   A part receipt only proves arrival.
5. Commit: read every part back from the double, verify hashes and the complete
   ZIP with the standard library / legacy local-header order, then mint the
   formal object credential.  A scripted network fault may lose/late the commit
   result after the server committed.
6. Switch the versioned manifest current pointer (idempotent).

``recover_writes`` re-queries the store under the same credential from a fresh
store handle (a new process), verifies received parts, adopts an already
committed credential or commits a complete verified session, and publishes the
manifest at most once.  Partial/unverifiable sessions are never published.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from stream_zip import NO_COMPRESSION_32, stream_zip
from stream_zip import ZipIntegrityError

from .model import (
    ArchiveOutcome,
    MemberRequest,
    ObjectCredential,
    RecoveryOutcome,
    VolumeVersion,
    WriteCredential,
)
from .signing import ProofPool, SigningAuthority
from .planner import Planner
from .source import BoundedOverlapCache, MemberRangeRegistry, OneTimeSource, member_body_chunks
from .store import LocalObjectStore, NetworkSim, CommitOutcomeUnknown
from .zipverify import verify_zip_object, verify_zip_object_generic
from .errors import ColdArchiveError, UnknownWriteCredential

FIXED_MTIME = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
FIXED_NOW_ISO = "2026-12-07T12:00:00Z"


def archive_from_review(
    *,
    batch_id: str,
    volume: VolumeVersion,
    requests: Sequence[MemberRequest],
    authority: SigningAuthority,
    pool: ProofPool,
    store: LocalObjectStore,
    credential_id: Optional[str] = None,
    object_key: Optional[str] = None,
    part_size: int = 64,
    overlap_cache_bytes: int = 4,
    network: Optional[NetworkSim] = None,
    now_iso: str = FIXED_NOW_ISO,
    publish_manifest: bool = True,
) -> ArchiveOutcome:
    cred_id = credential_id or f"wc-{batch_id}"
    key = object_key or f"cold-store/{batch_id}/STORE.zip"
    credential = WriteCredential(credential_id=cred_id, batch_id=batch_id, object_key=key)
    store.begin_write(credential)

    planner = Planner(authority, pool)
    accepted, rejected = planner.plan(volume, requests)

    # The single source read window for this attempt.
    source = OneTimeSource(volume)
    source.read_once()
    cache = BoundedOverlapCache(overlap_cache_bytes)
    registry = MemberRangeRegistry()
    network = network or NetworkSim(None)

    parts: List = []
    credential_obj: Optional[ObjectCredential] = None
    manifest_revision: Optional[int] = None
    status = "published"
    error: Optional[str] = None
    error_type: Optional[str] = None

    def member_files():
        for member in accepted:
            # Metadata is known from the verified signed tiling BEFORE the body is
            # iterated; stream-zip writes it into the local header up front.
            method = NO_COMPRESSION_32(member.member_length, member.member_crc32)
            chunks = member_body_chunks(member, source, cache, registry)
            yield member.name, FIXED_MTIME, 0o644, method, chunks

    try:
        zip_stream = stream_zip(member_files(), chunk_size=part_size, extended_timestamps=True)
        part_index = 0
        for chunk in zip_stream:
            receipt = store.put_part(cred_id, part_index, bytes(chunk))
            parts.append(receipt)
            part_index += 1

        def server_commit() -> ObjectCredential:
            return store.commit(
                cred_id,
                verifier=lambda obj: verify_zip_object(obj, accepted),
                now_iso=now_iso,
                member_count=len(accepted),
            )

        credential_obj = network.run_commit(server_commit)
        if publish_manifest:
            manifest_revision, _published = store.publish_manifest(credential_obj)
    except CommitOutcomeUnknown as exc:
        # The commit may have been processed server-side; the caller must recover
        # by querying the credential's real state instead of re-uploading.
        status = "commit_unknown"
        error = f"{type(exc).__name__}: {exc}"
        error_type = type(exc).__name__
    except (ColdArchiveError, ZipIntegrityError, OSError) as exc:
        # CRC/length/signature/object verification or IO failure: parts may have
        # arrived, but the object was never fully verified and must not publish.
        status = "failed_verification"
        error = f"{type(exc).__name__}: {exc}"
        error_type = type(exc).__name__

    try:
        readbacks = store.readback_all_parts(cred_id)
    except UnknownWriteCredential:  # pragma: no cover - session was just created
        readbacks = []

    proof_usage: Dict[str, List[str]] = {}
    seen_proofs: set[str] = set()
    signing_cost_distinct = 0
    signing_cost_per_member_naive = 0
    for member in accepted:
        signing_cost_per_member_naive += member.distinct_fee
        for proof_id, fee in zip(member.proof_ids, member.chosen_fees):
            proof_usage.setdefault(proof_id, []).append(member.name)
            if proof_id not in seen_proofs:
                seen_proofs.add(proof_id)
                signing_cost_distinct += fee

    return ArchiveOutcome(
        batch_id=batch_id,
        credential_id=cred_id,
        status=status,
        member_order=[member.name for member in accepted],
        accepted=accepted,
        rejected=rejected,
        parts=parts,
        readbacks=readbacks,
        cache_peak_occupancy=cache.peak_occupancy,
        cache_occupancy_after_member=list(cache.member_marks),
        cache_events=list(cache.events),
        source_read_passes=source.read_passes,
        signing_cost_distinct=signing_cost_distinct,
        signing_cost_per_member_naive=signing_cost_per_member_naive,
        proof_usage=proof_usage,
        credential=credential_obj,
        manifest_revision=manifest_revision,
        error=error,
        error_type=error_type,
    )


def recover_writes(
    store_root: Path | str,
    credential_id: str,
    *,
    expected_manifest_revision: Optional[int] = None,
) -> RecoveryOutcome:
    """Reconcile one write credential from the store's actual state.

    Opens a fresh store handle over ``store_root`` so it observes persisted state
    exactly like a new recovery process.  Never re-uploads received parts and
    never lets a stale manifest overwrite the current pointer.
    """
    store = LocalObjectStore(store_root)
    state = store.get_session_state(credential_id)
    readbacks = store.readback_all_parts(credential_id)
    parts_received = len(state.parts)

    if state.status == "committed" and state.committed is not None:
        credential_obj = state.committed
        revision, published = store.publish_manifest(
            credential_obj, expected_revision=expected_manifest_revision
        )
        return RecoveryOutcome(
            credential_id=credential_id,
            status="adopted_committed",
            credential=credential_obj,
            manifest_revision=revision,
            manifest_published=published,
            readbacks=readbacks,
            parts_reused=parts_received,
            message=(
                f"queried credential {credential_id}: server already committed "
                f"{credential_obj.version_id}; adopted credential and ensured manifest "
                f"revision {revision} (published={published}); no parts retransmitted"
            ),
        )

    # Still writing: only commit if every received part reads back and the
    # assembled object passes standard ZIP + header CRC verification.
    try:
        credential_obj = store.commit(
            credential_id, verifier=verify_zip_object_generic
        )
    except ColdArchiveError as exc:
        return RecoveryOutcome(
            credential_id=credential_id,
            status="blocked",
            credential=None,
            manifest_revision=store.current_revision(),
            manifest_published=False,
            readbacks=readbacks,
            parts_reused=parts_received,
            message=(
                f"queried credential {credential_id}: {parts_received} part(s) received "
                f"but the session is not committable ({type(exc).__name__}: {exc}); "
                "no object version or manifest switch was produced"
            ),
        )

    revision, published = store.publish_manifest(
        credential_obj, expected_revision=expected_manifest_revision
    )
    return RecoveryOutcome(
        credential_id=credential_id,
        status="recommitted",
        credential=credential_obj,
        manifest_revision=revision,
        manifest_published=published,
        readbacks=readbacks,
        parts_reused=parts_received,
        message=(
            f"queried credential {credential_id}: all parts verified on readback; "
            f"committed {credential_obj.version_id} and published manifest revision {revision}"
        ),
    )
