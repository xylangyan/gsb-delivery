from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from archive_desk.model import (
    LocalChecksum,
    OriginalManifest,
    Stage,
    WorkOrder,
    WorkOrderError,
)


@dataclass
class Registration:
    """One external document entry of the merged register for a given stage."""

    versions: List[str]
    document_ref_id: str
    uri: str
    archive_ids: Dict[str, str]
    checksums: Dict[str, LocalChecksum]
    tail_id: str
    candidate_label: Optional[str]
    fee: int
    evidence_backed: Dict[str, bool]
    aliases: Dict[str, str] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)

    def node(self) -> str:
        return f"{self.uri}#{self.tail_id}"


@dataclass
class CollisionRecord:
    node: str
    versions: List[str]
    claim_ids: List[str]


@dataclass
class StagePlan:
    stage_number: int
    name: str
    withdrawn_labels: List[str]
    registrations: List[Registration]
    total_fee: int
    collisions: List[CollisionRecord]
    unfulfillable_claim_ids: List[str]
    warnings: List[str]

    def registration_for(self, version: str) -> Optional[Registration]:
        for registration in self.registrations:
            if version in registration.versions:
                return registration
        return None


@dataclass
class ShadowProbe:
    label: str
    uri: str
    version: str
    document_namespace: str
    resolved_as_local: bool
    node: str
    note: str


@dataclass
class AssignmentOption:
    uri: str
    fee: int
    candidate_label: Optional[str]
    evidence: Dict[str, bool]
    source: str
    note: Optional[str] = None


def _node(uri: str, tail_id: str) -> str:
    return f"{uri}#{tail_id}"


def validate_reference_graph(work_order: WorkOrder) -> Dict[str, Any]:
    """Cheap, serialization-free validation: decompose URIs and build the reference graph and node map."""
    from urllib.parse import urldefrag

    findings: List[str] = []
    candidate_uris: Dict[str, str] = {}
    for candidate in work_order.candidates:
        base, fragment = urldefrag(candidate.uri)
        if fragment:
            findings.append(
                f"candidate {candidate.label} URI must carry no fragment, but found #{fragment}"
            )
        candidate_uris[candidate.label] = base

    node_owners: Dict[str, List[str]] = {}
    for claim in work_order.relationships:
        original = work_order.originals[claim.target_version]
        for candidate in work_order.candidates_for(claim.target_version):
            node_owners.setdefault(_node(candidate.uri, original.element_id), []).append(
                claim.target_version
            )

    shared_uri = work_order.register.get("shared_fallback_uri")
    shared_nodes: Dict[str, List[str]] = {}
    if shared_uri:
        for claim in work_order.relationships:
            original = work_order.originals[claim.target_version]
            shared_nodes.setdefault(_node(shared_uri, original.element_id), []).append(
                claim.target_version
            )
        for node, versions in shared_nodes.items():
            node_owners.setdefault(node, []).extend(versions)

    ambiguous_nodes = {
        node: sorted(set(versions))
        for node, versions in node_owners.items()
        if len(set(versions)) > 1
    }
    namespace = work_order.register["document_namespace"]
    shadowed = sorted(
        {
            candidate.label
            for candidate in work_order.candidates
            if candidate.uri == namespace
        }
    )
    return {
        "candidate_uris": candidate_uris,
        "node_owners": {node: sorted(set(versions)) for node, versions in node_owners.items()},
        "ambiguous_nodes": ambiguous_nodes,
        "namespace_shadow_candidate_labels": shadowed,
        "findings": findings,
    }


def _confirmed_identity_groups(work_order: WorkOrder) -> List[List[str]]:
    """Merge versions into one external registration only on explicit, same-byte physical-identity confirmation."""
    groups: List[Set[str]] = []
    for identity in work_order.physical_identities:
        if not identity.confirmed:
            continue
        versions = set(identity.versions)
        checksums = {work_order.originals[version].checksum.key() for version in versions}
        if len(checksums) != 1:
            raise WorkOrderError(
                f"physical identity confirmation for {sorted(versions)} contradicts distinct verified checksums"
            )
        merged = set(versions)
        changed = True
        while changed:
            changed = False
            for group in list(groups):
                if group & merged:
                    merged |= group
                    groups.remove(group)
                    changed = True
        groups.append(merged)
    return [sorted(group) for group in groups]


def probe_namespace_shadow(work_order: WorkOrder) -> List[ShadowProbe]:
    """A candidate URI equal to the merged document namespace reads back as a local element, not an external ref."""
    namespace = work_order.register["document_namespace"]
    probes: List[ShadowProbe] = []
    for candidate in work_order.candidates:
        if candidate.uri != namespace:
            continue
        original = work_order.originals[candidate.for_version]
        node = _node(candidate.uri, original.element_id)
        probes.append(
            ShadowProbe(
                label=candidate.label,
                uri=candidate.uri,
                version=candidate.for_version,
                document_namespace=namespace,
                resolved_as_local=node.startswith(f"{namespace}#"),
                node=node,
                note="RDF re-read classifies this target as a fragment of the merged document's own namespace; "
                "the parser returns the bare local id and never produces a DocumentRef external reference",
            )
        )
    return probes


def _build_slots(work_order: WorkOrder) -> List[List[str]]:
    identity_groups = _confirmed_identity_groups(work_order)
    slots: List[List[str]] = []
    slotted: Set[str] = set()
    for group in identity_groups:
        slots.append(group)
        slotted.update(group)
    for version in work_order.originals:
        if version not in slotted:
            slots.append([version])
    return slots


def _evidence_options_for_slot(
    work_order: WorkOrder, slot: List[str], withdrawn: Set[str]
) -> List[AssignmentOption]:
    """Union of work-order-certified same-byte candidates across every version of a (possibly merged) slot."""
    merged_physical_item = len(slot) > 1
    options: List[AssignmentOption] = []
    seen_uris: Set[str] = set()
    for version in slot:
        for candidate in work_order.candidates_for(version):
            if candidate.label in withdrawn or candidate.uri in seen_uris:
                continue
            seen_uris.add(candidate.uri)
            if merged_physical_item:
                # the slot exists only because the work order confirmed one physical item and equal checksums
                evidence = {member: True for member in slot}
            else:
                evidence = {member: member == candidate.for_version for member in slot}
            options.append(
                AssignmentOption(
                    uri=candidate.uri,
                    fee=candidate.fee,
                    candidate_label=candidate.label,
                    evidence=evidence,
                    source="local-same-byte-evidence",
                    note=candidate.note,
                )
            )
    return options


def _reassign_option(
    work_order: WorkOrder, stage: Stage, slot: List[str], withdrawn: Set[str]
) -> Optional[AssignmentOption]:
    """Explicitly authorized cross-version URI reuse after a license withdrawal; never inferred by the planner."""
    for reassignment in stage.reassign:
        target_version = reassignment.version
        if target_version not in slot:
            continue
        candidate = work_order.candidate_by_label(reassignment.candidate_label)
        if candidate.label in withdrawn:
            raise WorkOrderError(
                f"stage {stage.name} reassigns {target_version} to withdrawn candidate {candidate.label}"
            )
        original = work_order.originals[target_version]
        evidence = {member: False for member in slot}
        evidence[candidate.for_version] = True
        note = (
            f"URI {candidate.uri} has no local same-byte evidence for {target_version} "
            f"(sealed checksum {original.checksum.algorithm}:{original.checksum.value} vs "
            f"candidate checksum {candidate.checksum.algorithm}:{candidate.checksum.value}); "
            "reuse explicitly authorized by work order"
        )
        return AssignmentOption(
            uri=candidate.uri,
            fee=candidate.fee,
            candidate_label=candidate.label,
            evidence=evidence,
            source="work-order-reassignment",
            note=note,
        )
    return None


def plan_stages(work_order: WorkOrder) -> tuple[list[StagePlan], list[ShadowProbe]]:
    slots = _build_slots(work_order)
    shadows = probe_namespace_shadow(work_order)
    shadow_uris = {probe.uri for probe in shadows}

    plans: List[StagePlan] = []
    withdrawn: Set[str] = set()

    for stage_number, stage in enumerate(work_order.stages, start=1):
        withdrawn.update(stage.withdraw)
        stage_warnings: List[str] = list(stage.comment) if stage.comment else []

        choices: List[Tuple[Optional[AssignmentOption], bool]] = []
        for slot in slots:
            evidence_options = [
                option
                for option in _evidence_options_for_slot(work_order, slot, withdrawn)
                if option.uri not in shadow_uris
            ]
            if evidence_options:
                choices.append((_min_fee(evidence_options), False))
                continue
            reassigned = _reassign_option(work_order, stage, slot, withdrawn)
            if reassigned is not None and reassigned.uri not in shadow_uris:
                choices.append((reassigned, True))
                continue
            # the approved online address has no local same-byte evidence: never mint an ExternalDocumentRef
            # (and its checksum) from a paper URI, because that would guess provenance
            choices.append((None, True))

        registrations: List[Registration] = []
        unfulfillable: List[str] = []
        collisions: List[CollisionRecord] = []
        used_refs: Set[str] = set()

        for slot, (option, degraded) in zip(slots, choices):
            if option is None:
                unfulfillable.extend(_claims_for_slot(work_order, slot))
                stage_warnings.append(
                    f"versions {slot} have no eligible URI at stage {stage_number}; "
                    "their relationships are retained in the report but cannot be redeemed"
                )
                intended = _intended_shared_collision(work_order, slot)
                if intended is not None:
                    collisions.append(intended)
                continue
            registrations.append(
                _build_registration(work_order, slot, option, used_refs, degraded, stage_warnings)
            )

        collisions.extend(
            _detect_collisions(work_order, registrations, _confirmed_identity_groups(work_order))
        )
        collisions = _coalesce_collisions(collisions)
        total_fee = sum(registration.fee for registration in registrations)
        plans.append(
            StagePlan(
                stage_number=stage_number,
                name=stage.name,
                withdrawn_labels=list(stage.withdraw),
                registrations=registrations,
                total_fee=total_fee,
                collisions=collisions,
                unfulfillable_claim_ids=unfulfillable,
                warnings=stage_warnings,
            )
        )

    return plans, shadows


def _min_fee(options: List[AssignmentOption]) -> AssignmentOption:
    return min(options, key=lambda option: (option.fee, option.uri))


def _claims_for_slot(work_order: WorkOrder, slot: List[str]) -> List[str]:
    return [
        claim.claim_id
        for claim in work_order.relationships
        if claim.target_version in slot
    ]


def _intended_shared_collision(work_order: WorkOrder, slot: List[str]) -> Optional[CollisionRecord]:
    shared_uri = work_order.register.get("shared_fallback_uri")
    if not shared_uri:
        return None
    nodes = {_node(shared_uri, work_order.originals[version].element_id) for version in slot}
    if len(nodes) != 1:
        return None
    return CollisionRecord(
        node=nodes.pop(),
        versions=list(slot),
        claim_ids=_claims_for_slot(work_order, slot),
    )


def _build_registration(
    work_order: WorkOrder,
    slot: List[str],
    option: AssignmentOption,
    used_refs: Set[str],
    degraded: bool,
    stage_warnings: List[str],
) -> Registration:
    document_ref_id = _unique_document_ref_id(work_order, slot, used_refs)
    tail_ids = {work_order.originals[version].element_id for version in slot}
    if len(tail_ids) != 1:
        raise WorkOrderError(f"merged slot {slot} references distinct element tails; refusing to merge nodes")
    tail_id = tail_ids.pop()
    checksums = {version: work_order.originals[version].checksum for version in slot}
    archive_ids = {version: work_order.originals[version].archive_id for version in slot}
    aliases = {version: work_order.originals[version].document_ref_alias for version in slot}
    warnings: List[str] = []
    for version, backed in option.evidence.items():
        if not backed:
            warnings.append(
                f"version {version}: URI {option.uri} is not backed by local same-byte evidence "
                f"({option.source})"
            )
    if option.note:
        warnings.append(option.note)
    if degraded:
        stage_warnings.extend(warnings)
    return Registration(
        versions=list(slot),
        document_ref_id=document_ref_id,
        uri=option.uri,
        archive_ids=archive_ids,
        checksums=checksums,
        tail_id=tail_id,
        candidate_label=option.candidate_label,
        fee=option.fee,
        evidence_backed=dict(option.evidence),
        aliases=aliases,
        warnings=warnings,
    )


def _unique_document_ref_id(work_order: WorkOrder, slot: List[str], used_refs: Set[str]) -> str:
    base = work_order.register.get("document_ref_prefix", "DocumentRef-archive")
    suffix = "-".join(slot)
    candidate_ref = f"{base}-{suffix}"
    counter = 2
    while candidate_ref in used_refs:
        candidate_ref = f"{base}-{suffix}-{counter}"
        counter += 1
    used_refs.add(candidate_ref)
    return candidate_ref


def _coalesce_collisions(collisions: List[CollisionRecord]) -> List[CollisionRecord]:
    by_node: Dict[str, CollisionRecord] = {}
    for collision in collisions:
        existing = by_node.get(collision.node)
        if existing is None:
            by_node[collision.node] = CollisionRecord(
                node=collision.node,
                versions=list(collision.versions),
                claim_ids=list(collision.claim_ids),
            )
            continue
        for version in collision.versions:
            if version not in existing.versions:
                existing.versions.append(version)
        for claim_id in collision.claim_ids:
            if claim_id not in existing.claim_ids:
                existing.claim_ids.append(claim_id)
    for record in by_node.values():
        record.versions.sort()
        record.claim_ids.sort()
    return list(by_node.values())


def _detect_collisions(
    work_order: WorkOrder,
    registrations: List[Registration],
    identity_groups: List[List[str]],
) -> List[CollisionRecord]:
    confirmed = {tuple(group) for group in identity_groups}
    node_map: Dict[str, List[str]] = {}
    for registration in registrations:
        node_map.setdefault(registration.node(), []).extend(registration.versions)
    records: List[CollisionRecord] = []
    for node, versions in node_map.items():
        distinct = sorted(set(versions))
        if len(distinct) <= 1:
            continue
        if tuple(distinct) in confirmed:
            # one physical item explicitly confirmed by the work order: sharing a node is intended, not a collision
            continue
        claim_ids = [
            claim.claim_id
            for claim in work_order.relationships
            if claim.target_version in distinct
        ]
        records.append(CollisionRecord(node=node, versions=distinct, claim_ids=claim_ids))
    return records


def rewrite_claims(work_order: WorkOrder, plan: StagePlan) -> List[Dict[str, Any]]:
    """Rewrite every paper claim to the stage's DocumentRef name, covering all references per external item."""
    rewritten: List[Dict[str, Any]] = []
    fallback_uri = work_order.register.get("shared_fallback_uri", "")
    for claim in work_order.relationships:
        original: OriginalManifest = work_order.originals[claim.target_version]
        registration = plan.registration_for(claim.target_version)
        if registration is None:
            rewritten.append(
                {
                    "claim": claim,
                    "document_ref_id": None,
                    "target_spdx_id": None,
                    "rdf_node": _node(fallback_uri, claim.target_element_id),
                    "fulfilled": False,
                    "original": original,
                }
            )
            continue
        target_spdx_id = f"{registration.document_ref_id}:{claim.target_element_id}"
        rewritten.append(
            {
                "claim": claim,
                "document_ref_id": registration.document_ref_id,
                "target_spdx_id": target_spdx_id,
                "rdf_node": registration.node(),
                "fulfilled": True,
                "original": original,
            }
        )
    return rewritten


def assert_work_order_integrity(work_order: WorkOrder) -> None:
    """Fail loudly on ambiguous inputs instead of guessing checksums or provenance."""
    for version, original in work_order.originals.items():
        if not original.checksum.value:
            raise WorkOrderError(f"original {version} has no verified checksum; refusing to guess")
    valid_origins = {
        work_order.register["package_spdx_id"],
        work_order.register["document_spdx_id"],
    }
    for claim in work_order.relationships:
        if claim.spdx_element_id not in valid_origins:
            raise WorkOrderError(
                f"claim {claim.claim_id} origin {claim.spdx_element_id} is not part of the register; "
                "refusing to invent an element"
            )
