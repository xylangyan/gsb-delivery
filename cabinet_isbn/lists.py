"""Reopening the two cabinet claimable lists with explicit statuses.

Each cabinet gets its own :class:`CabinetList` with a content-addressed version
and an HMAC credential (the two parallel real lists each have version and
credentials). Every registration is classified into exactly one explicit
status while retaining all underlying boolean predicates and reason codes.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone

from cabinet_isbn.evidence import check_evidence
from cabinet_isbn.ledger import InventoryLedger
from cabinet_isbn.models import (
    ENTRY_STATUS_LABELS_ZH,
    CabinetList,
    CabinetListEntry,
    EntryStatus,
    EntryStatus as Status,
    ListCredential,
)
from cabinet_isbn.numbers import (
    CABINET_LABELS_ZH,
    CABINET_NEW,
    CABINET_OLD,
    cabinet_accepts,
    inspect_number,
)

DEFAULT_LIST_AUTHORITY_SECRET = "gsb1109-cabinet-list-demo-secret"
LIST_ISSUER = "GSB1109-CabinetListAuthority"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_content_digest(entry_dicts: list[dict]) -> str:
    payload = json.dumps(
        entry_dicts, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class ListAuthority:
    """Issues and verifies HMAC credentials for reopened lists."""

    def __init__(self, secret: str = DEFAULT_LIST_AUTHORITY_SECRET) -> None:
        self.secret = secret

    def sign_digest(self, content_sha256: str) -> str:
        return hmac.new(
            self.secret.encode("utf-8"),
            content_sha256.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def issue_credential(
        self, cabinet_id: str, content_sha256: str, generated_at: str
    ) -> ListCredential:
        digest = self.sign_digest(content_sha256)
        return ListCredential(
            credential_id=f"CRED-{cabinet_id}-{content_sha256[:10]}",
            issuer=LIST_ISSUER,
            algorithm="HMAC-SHA256",
            content_sha256=content_sha256,
            digest=digest,
            issued_at=generated_at,
        )

    def verify_list(self, list_data: dict) -> bool:
        """Verify a serialized list's content digest and credential."""
        entries = list_data.get("entries", [])
        digest = canonical_content_digest(entries)
        if digest != list_data.get("content_sha256"):
            return False
        credential = list_data.get("credential") or {}
        expected = self.sign_digest(digest)
        return hmac.compare_digest(credential.get("digest", ""), expected)


def classify_registration(
    registration, ledger: InventoryLedger
) -> CabinetListEntry:
    """Classify one registration against format, evidence and edition conflicts."""
    inspection = ledger.inspection(registration.registration_id) or inspect_number(
        registration.raw_number
    )
    evidence_sufficient, matched_ids, evidence_reasons = check_evidence(registration)
    cabinet_accepted = cabinet_accepts(registration.cabinet_id, inspection)

    conflict_editions: list[str] = []
    if inspection.valid and inspection.canonical_key:
        conflict_editions = sorted(
            ledger.edition_ids_for_number_class(inspection.canonical_key)
        )
    edition_conflict = len(conflict_editions) > 1

    if not inspection.valid:
        status = Status.INVALID_ISBN
    elif not cabinet_accepted:
        status = Status.CABINET_FORMAT_REJECTED
    elif not evidence_sufficient:
        status = Status.MISSING_EVIDENCE
    elif edition_conflict:
        status = Status.EDITION_CONFLICT
    else:
        status = Status.READY

    return CabinetListEntry(
        registration_id=registration.registration_id,
        cabinet_id=registration.cabinet_id,
        raw_number=registration.raw_number,
        compact=inspection.compact,
        isbn_generation=inspection.generation.value if inspection.generation else None,
        format_valid=inspection.valid,
        format_error_code=inspection.error_code,
        cabinet_format_accepted=cabinet_accepted,
        evidence_sufficient=evidence_sufficient,
        evidence_matched_ids=matched_ids,
        evidence_reasons=evidence_reasons,
        canonical_key=inspection.canonical_key,
        edition_id=registration.edition_id,
        source_id=registration.source_id,
        publisher_literal=registration.publisher_literal,
        registered_at=registration.registered_at,
        conflict_edition_ids=conflict_editions,
        status=status,
        status_label_zh=ENTRY_STATUS_LABELS_ZH[status],
        claimable=status is Status.READY,
        ticket_id=registration.ticket_id,
    )


def reopen_cabinet_list(
    cabinet_id: str,
    ledger: InventoryLedger,
    authority: ListAuthority | None = None,
    generated_at: str | None = None,
) -> CabinetList:
    """Reopen the actual claimable list of one cabinet with explicit statuses."""
    if cabinet_id not in CABINET_LABELS_ZH:
        raise ValueError(f"unknown cabinet id: {cabinet_id}")
    authority = authority or ListAuthority()
    generated_at = generated_at or utc_now_iso()

    registration_ids = ledger.registration_ids_for_cabinet(cabinet_id)
    registrations = [ledger.get(rid) for rid in registration_ids]
    registrations.sort(key=lambda reg: (reg.registered_at, reg.registration_id))

    entries = [classify_registration(reg, ledger) for reg in registrations]
    entry_dicts = [entry.to_dict() for entry in entries]
    content_digest = canonical_content_digest(entry_dicts)

    status_counts = {status.value: 0 for status in EntryStatus}
    for entry in entries:
        status_counts[entry.status.value] += 1

    credential = authority.issue_credential(cabinet_id, content_digest, generated_at)
    short = content_digest[:12]
    return CabinetList(
        cabinet_id=cabinet_id,
        cabinet_label_zh=CABINET_LABELS_ZH[cabinet_id],
        list_id=f"LIST-{cabinet_id}",
        version=f"{cabinet_id}@{short}",
        revision=ledger.revision,
        generated_at=generated_at,
        content_sha256=content_digest,
        entries=entries,
        status_counts=status_counts,
        credential=credential,
    )


def reopen_all_lists(
    ledger: InventoryLedger,
    authority: ListAuthority | None = None,
    generated_at: str | None = None,
) -> dict[str, CabinetList]:
    """Reopen both cabinet lists (old first, then new)."""
    return {
        cabinet_id: reopen_cabinet_list(
            cabinet_id, ledger, authority=authority, generated_at=generated_at
        )
        for cabinet_id in (CABINET_OLD, CABINET_NEW)
    }


def ready_registration_ids(lists: dict[str, CabinetList]) -> set[str]:
    """The common legal roster: READY entries across both parallel lists."""
    ready: set[str] = set()
    for cabinet_list in lists.values():
        for entry in cabinet_list.entries:
            if entry.claimable:
                ready.add(entry.registration_id)
    return ready
