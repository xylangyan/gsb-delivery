"""Issuance evidence construction and verification.

Evidence is a tamper-evident credential record: its seal is a SHA-256 over the
evidence identity, issuing source, attested number and date. Verification also
checks that the evidence source is the registration source and that the
attested number belongs to the same ISBN identity class as the registered raw
number.
"""

from __future__ import annotations

import hashlib
import hmac

from cabinet_isbn.models import IssuanceEvidence, Registration
from cabinet_isbn.numbers import inspect_number


def evidence_seal(
    evidence_id: str,
    source_id: str,
    attests_number: str,
    issued_at: str,
    kind: str = "issuance_record",
) -> str:
    payload = "\n".join(
        [evidence_id, source_id, attests_number.strip(), issued_at, kind]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def make_evidence(
    evidence_id: str,
    source_id: str,
    attests_number: str,
    issued_at: str,
    kind: str = "issuance_record",
) -> IssuanceEvidence:
    return IssuanceEvidence(
        evidence_id=evidence_id,
        source_id=source_id,
        attests_number=attests_number,
        issued_at=issued_at,
        kind=kind,
        seal=evidence_seal(
            evidence_id, source_id, attests_number, issued_at, kind
        ),
    )


def check_evidence(registration: Registration) -> tuple[bool, list[str], list[str]]:
    """Return ``(sufficient, matched_evidence_ids, reasons)``."""
    matched: list[str] = []
    reasons: list[str] = []
    registration_inspection = inspect_number(registration.raw_number)

    for evidence in registration.evidence:
        expected_seal = evidence_seal(
            evidence.evidence_id,
            evidence.source_id,
            evidence.attests_number,
            evidence.issued_at,
            evidence.kind,
        )
        if not hmac.compare_digest(evidence.seal or "", expected_seal):
            reasons.append(f"{evidence.evidence_id}: 凭据封印校验失败（内容被改动）")
            continue
        if evidence.source_id != registration.source_id:
            reasons.append(
                f"{evidence.evidence_id}: 签发源 {evidence.source_id} 与登记源 "
                f"{registration.source_id} 不一致"
            )
            continue
        if not evidence.issued_at:
            reasons.append(f"{evidence.evidence_id}: 缺少签发日期")
            continue
        attested = inspect_number(evidence.attests_number)
        if not attested.valid:
            reasons.append(
                f"{evidence.evidence_id}: 凭据 attest 的号码非法（{attested.error_code}）"
            )
            continue
        if (
            registration_inspection.valid
            and attested.canonical_key != registration_inspection.canonical_key
        ):
            reasons.append(
                f"{evidence.evidence_id}: 凭据号码类 {attested.canonical_key} 与登记号码类 "
                f"{registration_inspection.canonical_key} 不一致"
            )
            continue
        matched.append(evidence.evidence_id)

    return bool(matched), matched, reasons
