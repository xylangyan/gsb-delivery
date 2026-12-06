from dataclasses import dataclass, field
from json import load
from typing import Any, Dict, List, Optional

from spdx_tools.spdx.model import ChecksumAlgorithm, RelationshipType

SUPPORTED_FORMATS = ("json", "rdf")


class WorkOrderError(ValueError):
    """Raised when the work order is internally inconsistent or lacks required local evidence."""


@dataclass
class LocalChecksum:
    algorithm: str
    value: str

    def key(self) -> str:
        return f"{self.algorithm.lower()}:{self.value.lower()}"


@dataclass
class OriginalManifest:
    """One verified original SPDX 2.3 manifest, described only by the paper record and local evidence."""

    version: str
    source_format: str
    archive_id: str
    document_namespace: str
    document_tail_id: str
    checksum: LocalChecksum
    document_ref_alias: str
    element_id: str
    note: Optional[str] = None


@dataclass
class RelationshipClaim:
    """A paper-record relationship whose target lives in one of the external original manifests."""

    claim_id: str
    spdx_element_id: str
    relationship_type: str
    target_version: str
    target_element_id: str
    note: Optional[str] = None


@dataclass
class EvidenceCandidate:
    """A document URI the work order may assign to an external archive item, with local same-byte evidence."""

    label: str
    uri: str
    for_version: str
    archive_id: str
    checksum: LocalChecksum
    fee: int
    stage: int
    note: Optional[str] = None


@dataclass
class Reassignment:
    """Explicit work-order authorization to point a version at another version's sealed copy URI."""

    version: str
    candidate_label: str
    note: Optional[str] = None


@dataclass
class Stage:
    name: str
    withdraw: List[str] = field(default_factory=list)
    reassign: List[Reassignment] = field(default_factory=list)
    comment: Optional[str] = None


@dataclass
class PhysicalIdentity:
    versions: List[str]
    confirmed: bool
    note: Optional[str] = None


@dataclass
class WorkOrder:
    register: Dict[str, Any]
    originals: Dict[str, OriginalManifest]
    relationships: List[RelationshipClaim]
    candidates: List[EvidenceCandidate]
    stages: List[Stage]
    physical_identities: List[PhysicalIdentity]

    def candidates_for(self, version: str) -> List[EvidenceCandidate]:
        return [candidate for candidate in self.candidates if candidate.for_version == version]

    def candidate_by_label(self, label: str) -> EvidenceCandidate:
        for candidate in self.candidates:
            if candidate.label == label:
                return candidate
        raise WorkOrderError(f"unknown candidate label: {label}")

    def physical_identity_confirmed(self, versions: List[str]) -> bool:
        wanted = set(versions)
        for identity in self.physical_identities:
            if wanted.issubset(set(identity.versions)):
                return identity.confirmed
        return False


def _parse_checksum(raw: Dict[str, Any]) -> LocalChecksum:
    algorithm = str(raw["algorithm"]).upper()
    try:
        ChecksumAlgorithm[algorithm]
    except KeyError:
        raise WorkOrderError(f"unsupported checksum algorithm: {algorithm}")
    value = str(raw["value"]).lower()
    return LocalChecksum(algorithm=algorithm, value=value)


def _parse_original(version: str, raw: Dict[str, Any]) -> OriginalManifest:
    source_format = str(raw["source_format"]).lower()
    if source_format not in SUPPORTED_FORMATS:
        raise WorkOrderError(f"unsupported source format for {version}: {source_format}")
    return OriginalManifest(
        version=version,
        source_format=source_format,
        archive_id=str(raw["archive_id"]),
        document_namespace=str(raw["document_namespace"]),
        document_tail_id=str(raw["document_tail_id"]),
        checksum=_parse_checksum(raw["checksum"]),
        document_ref_alias=str(raw["document_ref_alias"]),
        element_id=str(raw["element_id"]),
        note=raw.get("note"),
    )


def _parse_relationship(raw: Dict[str, Any], index: int) -> RelationshipClaim:
    relationship_type = str(raw["relationship_type"]).upper()
    try:
        RelationshipType[relationship_type]
    except KeyError:
        raise WorkOrderError(f"unsupported relationship type: {relationship_type}")
    return RelationshipClaim(
        claim_id=str(raw.get("claim_id", f"rel-{index + 1}")),
        spdx_element_id=str(raw["spdx_element_id"]),
        relationship_type=relationship_type,
        target_version=str(raw["target_version"]),
        target_element_id=str(raw["target_element_id"]),
        note=raw.get("note"),
    )


def _parse_candidate(raw: Dict[str, Any]) -> EvidenceCandidate:
    return EvidenceCandidate(
        label=str(raw["label"]),
        uri=str(raw["uri"]),
        for_version=str(raw["for_version"]),
        archive_id=str(raw["archive_id"]),
        checksum=_parse_checksum(raw["checksum"]),
        fee=int(raw["fee"]),
        stage=int(raw["stage"]),
        note=raw.get("note"),
    )


def load_work_order(path: str) -> WorkOrder:
    with open(path, encoding="utf-8") as handle:
        raw = load(handle)

    originals = {
        version: _parse_original(version, original_raw)
        for version, original_raw in raw["originals"].items()
    }
    relationships = [
        _parse_relationship(relationship_raw, index)
        for index, relationship_raw in enumerate(raw.get("relationships", []))
    ]
    candidates = [_parse_candidate(candidate_raw) for candidate_raw in raw.get("candidates", [])]
    stages = [
        Stage(
            name=str(stage_raw["name"]),
            withdraw=[str(label) for label in stage_raw.get("withdraw", [])],
            reassign=[
                Reassignment(
                    version=str(reassignment_raw["version"]),
                    candidate_label=str(reassignment_raw["candidate_label"]),
                    note=reassignment_raw.get("note"),
                )
                for reassignment_raw in stage_raw.get("reassign", [])
            ],
            comment=stage_raw.get("comment"),
        )
        for stage_raw in raw.get("stages", [])
    ]
    physical_identities = [
        PhysicalIdentity(
            versions=[str(version) for version in identity_raw["versions"]],
            confirmed=bool(identity_raw["confirmed"]),
            note=identity_raw.get("note"),
        )
        for identity_raw in raw.get("physical_identities", [])
    ]

    work_order = WorkOrder(
        register=dict(raw["register"]),
        originals=originals,
        relationships=relationships,
        candidates=candidates,
        stages=stages,
        physical_identities=physical_identities,
    )
    _validate_cross_references(work_order)
    return work_order


def _validate_cross_references(work_order: WorkOrder) -> None:
    labels = [candidate.label for candidate in work_order.candidates]
    if len(labels) != len(set(labels)):
        raise WorkOrderError("candidate labels must be unique")

    for candidate in work_order.candidates:
        if candidate.for_version not in work_order.originals:
            raise WorkOrderError(
                f"candidate {candidate.label} targets unknown version {candidate.for_version}"
            )
        original = work_order.originals[candidate.for_version]
        if candidate.checksum.key() != original.checksum.key():
            raise WorkOrderError(
                f"candidate {candidate.label} checksum does not match the verified original "
                f"{candidate.for_version}; refusing to guess provenance"
            )
        if candidate.archive_id != original.archive_id:
            raise WorkOrderError(
                f"candidate {candidate.label} archive id {candidate.archive_id} does not match original "
                f"{candidate.for_version} archive id {original.archive_id}"
            )

    for stage in work_order.stages:
        for label in stage.withdraw:
            work_order.candidate_by_label(label)

    for claim in work_order.relationships:
        if claim.target_version not in work_order.originals:
            raise WorkOrderError(
                f"relationship {claim.claim_id} targets unknown version {claim.target_version}"
            )
        original = work_order.originals[claim.target_version]
        if claim.target_element_id != original.element_id:
            raise WorkOrderError(
                f"relationship {claim.claim_id} target element {claim.target_element_id} does not match "
                f"verified element {original.element_id} of version {claim.target_version}"
            )
