"""Batch signature (批签) ledger and per-batch conformance evaluation.

A real batch signature must be complete, its scope must resolve to rows of
its declared batch, and its content digest must match the canonical
encoding of exactly those rows. Signatures are append-only: a late
signature adds a new record with its own (possibly partial) scope; old
records stay in the ledger and remain reviewable. A late signature only
attributes rows inside its scope; rows outside it stay covered by the
previous valid signature.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass, field
from typing import Any, Optional

from .model import BatchStatus, BatchVerdict, SignatureRecord, SignatureVerdictKind, SignatureVerdict, row_identity
from .sources import digest_rows


def signature_order_key(sig: SignatureRecord) -> tuple[int, str, str]:
    return (
        sig.signed_seq if sig.signed_seq is not None else 0,
        sig.signed_at or "",
        sig.signature_id,
    )


@dataclass
class SignatureLedger:
    signatures: list[SignatureRecord] = field(default_factory=list)

    @classmethod
    def from_dicts(cls, records: list[dict[str, Any]]) -> "SignatureLedger":
        return cls([SignatureRecord.from_dict(record) for record in records if record])

    def add(self, record: SignatureRecord) -> None:
        self.signatures.append(record)

    def for_batch(self, batch_id: str) -> list[SignatureRecord]:
        return [sig for sig in self.signatures if sig.batch_id == batch_id]

    def active_for_batch(self, batch_id: str) -> list[SignatureRecord]:
        return [
            sig for sig in self.for_batch(batch_id)
            if sig.state not in {"revoked", "superseded"}
        ]

    def latest_full_cover(self, batch_id: str, row_count: int) -> Optional[SignatureRecord]:
        candidates = [
            sig for sig in self.active_for_batch(batch_id)
            if _scope_is_full(sig.scope, row_count)
        ]
        if not candidates:
            return None
        return sorted(candidates, key=signature_order_key)[-1]


def _scope_is_full(scope: dict[str, Any], row_count: int) -> bool:
    if not scope:
        return True
    if scope.get("all") is True:
        return True
    if "row_range" in scope and scope["row_range"]:
        start, end = scope["row_range"]
        return int(start) <= 1 and int(end) >= row_count
    if scope.get("row_ids") is not None:
        return False
    if scope.get("measurement_ids") is not None:
        return False
    return True


def resolve_scope_rows(
    sig: SignatureRecord,
    batch_rows: list[dict[str, Any]],
) -> list[tuple[int, dict[str, Any]]]:
    """Return ``(1-based ordinal within batch, row)`` covered by ``sig``."""
    scope = sig.scope or {}
    if not scope or scope.get("all") is True:
        return list(enumerate(batch_rows, start=1))

    if scope.get("row_range"):
        start, end = scope["row_range"]
        start = max(1, int(start))
        end = min(len(batch_rows), int(end))
        return [(ordinal, row) for ordinal, row in enumerate(batch_rows, start=1) if start <= ordinal <= end]

    row_ids = scope.get("row_ids")
    if row_ids is not None:
        wanted = {str(value) for value in row_ids}
        result = []
        for ordinal, row in enumerate(batch_rows, start=1):
            row_id = row_identity(row, ordinal)
            if row_id in wanted or str(ordinal) in wanted:
                result.append((ordinal, row))
        return result

    measurement_ids = scope.get("measurement_ids")
    if measurement_ids is not None:
        wanted = {str(value) for value in measurement_ids}
        return [
            (ordinal, row)
            for ordinal, row in enumerate(batch_rows, start=1)
            if str(row.get("measurement_id") or "") in wanted
        ]

    return list(enumerate(batch_rows, start=1))


def verify_signature(
    sig: SignatureRecord,
    batch_rows: list[dict[str, Any]],
) -> SignatureVerdict:
    """Verify completeness, scope resolution and content digest."""
    base = SignatureVerdict(
        signature_id=sig.signature_id,
        batch_id=sig.batch_id,
        kind=SignatureVerdictKind.VALID.value,
        valid=False,
        scope=dict(sig.scope or {}),
        signed_at=sig.signed_at,
        state=sig.state,
        replaces=sig.replaces,
    )

    if not sig.signature_id or not sig.batch_id or not sig.signer:
        base.kind = SignatureVerdictKind.INCOMPLETE.value
        base.reason = "signature missing signature_id, batch_id or signer"
        return base
    if sig.state == "revoked":
        base.kind = SignatureVerdictKind.REVOKED.value
        base.reason = "signature revoked"
        return base

    covered = resolve_scope_rows(sig, batch_rows)
    base.covered_rows = len(covered)
    if not covered:
        base.kind = SignatureVerdictKind.INVALID_SCOPE.value
        base.reason = "signature scope resolves to no rows in the batch"
        return base

    covered_rows = [row for _ordinal, row in covered]
    actual_digest = digest_rows(covered_rows, sig.digest_alg or "sha256")
    base.actual_digest = actual_digest
    base.expected_digest = sig.digest
    if not sig.digest:
        base.kind = SignatureVerdictKind.INCOMPLETE.value
        base.reason = "signature has no content digest"
        return base
    if not hmac.compare_digest(actual_digest.lower(), sig.digest.lower()):
        base.kind = SignatureVerdictKind.INVALID_DIGEST.value
        base.reason = (
            f"digest mismatch: expected {sig.digest[:16]}..., "
            f"computed {actual_digest[:16]}... over {len(covered)} rows"
        )
        return base

    base.valid = True
    base.kind = SignatureVerdictKind.VALID.value
    return base


def evaluate_batch(
    batch_id: str,
    batch_rows: list[dict[str, Any]],
    ledger: SignatureLedger,
) -> BatchVerdict:
    """Evaluate all signatures of one batch and attribute every row."""
    verdict = BatchVerdict(batch_id=batch_id, row_count=len(batch_rows))
    sigs = ledger.for_batch(batch_id)
    verdicts = [verify_signature(sig, batch_rows) for sig in sigs]
    verdict.signatures = [item.to_dict() for item in verdicts]

    valid_sigs = [
        (sig, result) for sig, result in zip(sigs, verdicts) if result.valid
        and sig.state not in {"revoked", "superseded"}
    ]
    verdict.reviewable_signature_ids = [sig.signature_id for sig in sigs]

    row_coverage: dict[str, list[str]] = {}
    for sig, result in valid_sigs:
        for ordinal, row in resolve_scope_rows(sig, batch_rows):
            row_key = row_identity(row, ordinal)
            row_coverage.setdefault(row_key, []).append(sig.signature_id)

    row_signature_map: dict[str, str] = {}
    for ordinal, row in enumerate(batch_rows, start=1):
        row_key = row_identity(row, ordinal)
        covering = row_coverage.get(row_key, [])
        if covering:
            chosen = sorted(
                covering,
                key=lambda sid: signature_order_key(
                    next(sig for sig in sigs if sig.signature_id == sid)
                ),
            )[-1]
            row_signature_map[row_key] = chosen
    verdict.row_signature_map = row_signature_map

    full_cover = [
        (sig, result) for sig, result in valid_sigs
        if len(resolve_scope_rows(sig, batch_rows)) == len(batch_rows)
    ]
    if full_cover:
        effective = sorted(full_cover, key=lambda pair: signature_order_key(pair[0]))[-1][0]
        verdict.effective_signature_id = effective.signature_id
        verdict.covering_signature_ids = [sig.signature_id for sig, _ in full_cover]
        verdict.status = BatchStatus.CONFORMANT.value
    elif row_signature_map and len(row_signature_map) == len(batch_rows):
        latest_ids = sorted(set(row_signature_map.values()))
        verdict.covering_signature_ids = latest_ids
        verdict.status = BatchStatus.CONFORMANT_SCOPED.value
        verdict.reasons.append(
            "no single signature covers the whole batch; union of valid scoped signatures covers all rows"
        )
    else:
        verdict.status = BatchStatus.NON_CONFORMANT.value
        uncovered = [
            row_identity(row, ordinal)
            for ordinal, row in enumerate(batch_rows, start=1)
            if row_identity(row, ordinal) not in row_signature_map
        ]
        verdict.uncovered_row_ids = uncovered
        invalid = [result for result in verdicts if not result.valid]
        for result in invalid:
            verdict.reasons.append(f"signature {result.signature_id}: {result.reason}")
        if not invalid and not sigs:
            verdict.reasons.append("batch has no batch signature")
        if uncovered:
            verdict.reasons.append(f"{len(uncovered)} rows not covered by any valid signature")

    return verdict


def build_signature_record(
    signature_id: str,
    batch_id: str,
    signer: str,
    batch_rows: list[dict[str, Any]],
    *,
    signed_at: str = "2026-12-09T12:00:00+08:00",
    signed_seq: Optional[int] = None,
    scope: Optional[dict[str, Any]] = None,
    state: str = "active",
    replaces: str = "",
    note: str = "",
) -> SignatureRecord:
    """Convenience constructor that computes the content digest."""
    resolved_scope = scope if scope is not None else {"all": True}
    covered = resolve_scope_rows(
        SignatureRecord(
            signature_id=signature_id,
            batch_id=batch_id,
            signer=signer,
            scope=resolved_scope,
        ),
        batch_rows,
    )
    return SignatureRecord(
        signature_id=signature_id,
        batch_id=batch_id,
        signer=signer,
        signed_at=signed_at,
        signed_seq=signed_seq,
        scope=resolved_scope,
        digest=digest_rows([row for _ordinal, row in covered]),
        state=state,
        replaces=replaces,
        note=note,
    )
