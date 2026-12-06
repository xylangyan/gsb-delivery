from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from spdx_tools.spdx.model import (
    Actor,
    ActorType,
    Checksum,
    ChecksumAlgorithm,
    CreationInfo,
    Document,
    ExternalDocumentRef,
    Package,
    Relationship,
    RelationshipType,
    SpdxNoAssertion,
)

from archive_desk.model import LocalChecksum, WorkOrder, WorkOrderError
from archive_desk.planner import Registration, StagePlan, rewrite_claims


def _to_spdx_checksum(checksum: LocalChecksum) -> Checksum:
    return Checksum(ChecksumAlgorithm[checksum.algorithm], checksum.value)


def _single_checksum(registration: Registration) -> LocalChecksum:
    distinct = {checksum.key() for checksum in registration.checksums.values()}
    if len(distinct) != 1:
        raise WorkOrderError(
            f"registration {registration.document_ref_id} merges versions with distinct checksums; "
            "a single ExternalDocumentRef checksum cannot represent them"
        )
    return next(iter(registration.checksums.values()))


def build_document(
    work_order: WorkOrder, plan: StagePlan, created: Optional[datetime] = None
) -> Tuple[Document, List[Dict[str, Any]]]:
    """Build one SPDX 2.3 Document model for the stage; unredeemable claims are reported, never guessed."""
    register = work_order.register
    external_refs: List[ExternalDocumentRef] = []
    for registration in plan.registrations:
        checksum = _single_checksum(registration)
        external_refs.append(
            ExternalDocumentRef(
                document_ref_id=registration.document_ref_id,
                document_uri=registration.uri,
                checksum=_to_spdx_checksum(checksum),
            )
        )

    creation_info = CreationInfo(
        spdx_version="SPDX-2.3",
        spdx_id=register["document_spdx_id"],
        name=register["name"],
        document_namespace=register["document_namespace"],
        creators=[Actor(ActorType.TOOL, register.get("creator_tool", "archive-desk"))],
        created=created or datetime.now(timezone.utc),
        creator_comment=(
            f"stage {plan.stage_number} ({plan.name}); fee {plan.total_fee}; "
            "external document refs restricted to work-order evidence"
        ),
        external_document_refs=external_refs,
    )

    package = Package(
        spdx_id=register["package_spdx_id"],
        name=register["package_name"],
        download_location=SpdxNoAssertion(),
        files_analyzed=False,
        license_concluded=SpdxNoAssertion(),
        license_declared=SpdxNoAssertion(),
        copyright_text=SpdxNoAssertion(),
    )

    rewritten = rewrite_claims(work_order, plan)
    relationships: List[Relationship] = [
        Relationship(
            register["document_spdx_id"],
            RelationshipType.DESCRIBES,
            register["package_spdx_id"],
        )
    ]
    unredeemable: List[Dict[str, Any]] = []
    for entry in rewritten:
        claim = entry["claim"]
        if not entry["fulfilled"]:
            unredeemable.append(
                {
                    "claim_id": claim.claim_id,
                    "origin": claim.spdx_element_id,
                    "relationship_type": claim.relationship_type,
                    "target_version": claim.target_version,
                    "target_element_id": claim.target_element_id,
                    "intended_rdf_node": entry["rdf_node"],
                    "reason": "no evidence-backed, collision-free external URI available; relationship withheld",
                    "note": claim.note,
                }
            )
            continue
        relationships.append(
            Relationship(
                spdx_element_id=claim.spdx_element_id,
                relationship_type=RelationshipType[claim.relationship_type],
                related_spdx_element_id=entry["target_spdx_id"],
                comment=claim.note,
            )
        )

    document = Document(
        creation_info=creation_info,
        packages=[package],
        relationships=relationships,
    )
    return document, unredeemable
