import json
import os
from dataclasses import dataclass, field
from typing import Any, Dict, List

from spdx_tools.spdx.model import Document
from spdx_tools.spdx.parser.json import json_parser
from spdx_tools.spdx.validation.document_validator import validate_full_spdx_document
from spdx_tools.spdx.writer.json import json_writer

from archive_desk.model import WorkOrder
from archive_desk.planner import StagePlan, rewrite_claims
from archive_desk.rdf_fallback import read_rdf_xml, write_rdf_xml_file


def native_rdf_available() -> bool:
    try:
        import rdflib  # noqa: F401

        return True
    except ImportError:
        return False


@dataclass
class FormatResult:
    format: str
    path: str
    native_read: bool
    reader: str
    read_relationships: List[Dict[str, str]]
    read_external_refs: List[Dict[str, str]]
    failures: List[str] = field(default_factory=list)


def _validate(document: Document) -> None:
    messages = validate_full_spdx_document(document)
    if messages:
        raise ValueError(f"refusing to serialize an invalid document: {messages}")


def write_json(document: Document, path: str) -> None:
    _validate(document)
    json_writer.write_document_to_file(document, path)


def write_rdf(document: Document, path: str) -> str:
    _validate(document)
    if native_rdf_available():
        from spdx_tools.spdx.writer.rdf import rdf_writer

        rdf_writer.write_document_to_file(document, path)
        return "native-spdx-tools-rdf"
    write_rdf_xml_file(document, path)
    return "stdlib-fallback-rdf"


def read_json(path: str) -> Document:
    return json_parser.parse_from_file(path)


def read_rdf(path: str) -> tuple[Document, List[Dict[str, str]], str]:
    if native_rdf_available():
        from spdx_tools.spdx.parser.rdf import rdf_parser

        document = rdf_parser.parse_from_file(path)
        return document, _rdf_targets_from_native(document), "native-spdx-tools-rdf"
    document, targets = read_rdf_xml(path)
    return document, targets, "stdlib-fallback-rdf"


def _rdf_targets_from_native(document: Document) -> List[Dict[str, str]]:
    namespaces = {
        ref.document_ref_id: ref.document_uri
        for ref in document.creation_info.external_document_refs
    }
    targets: List[Dict[str, str]] = []
    for relationship in document.relationships:
        target = relationship.related_spdx_element_id
        if isinstance(target, str) and ":" in target:
            ref_id, fragment = target.split(":", 1)
            node = f"{namespaces[ref_id]}#{fragment}"
            shadowed = False
        elif isinstance(target, str):
            node = f"{document.creation_info.document_namespace}#{target}"
            shadowed = True
        else:
            node = str(target)
            shadowed = False
        targets.append(
            {
                "origin": relationship.spdx_element_id,
                "relationship_type": relationship.relationship_type.name,
                "resolved_spdx_id": str(target),
                "rdf_node": node,
                "namespace_shadowed": str(shadowed).lower(),
            }
        )
    return targets


def _json_targets(document: Document) -> List[Dict[str, str]]:
    targets: List[Dict[str, str]] = []
    for relationship in document.relationships:
        targets.append(
            {
                "origin": relationship.spdx_element_id,
                "relationship_type": relationship.relationship_type.name,
                "resolved_spdx_id": str(relationship.related_spdx_element_id),
                "rdf_node": "",
                "namespace_shadowed": "false",
            }
        )
    return targets


def _external_ref_rows(document: Document) -> List[Dict[str, str]]:
    return [
        {
            "document_ref_id": ref.document_ref_id,
            "document_uri": ref.document_uri,
            "checksum_algorithm": ref.checksum.algorithm.name,
            "checksum_value": ref.checksum.value,
        }
        for ref in document.creation_info.external_document_refs
    ]


def reconcile(
    work_order: WorkOrder, plan: StagePlan, format_results: List[FormatResult]
) -> List[Dict[str, Any]]:
    """Map every actually re-read target back to the paper claim and the sealed original it stands for."""
    expected = rewrite_claims(work_order, plan)
    document_id = work_order.register["document_spdx_id"]
    rows: List[Dict[str, Any]] = []
    for result in format_results:
        reads = [
            read
            for read in result.read_relationships
            if not (read["origin"] == document_id and read["relationship_type"] == "DESCRIBES")
        ]
        for entry in expected:
            claim = entry["claim"]
            original = entry["original"]
            match_index = None
            if entry["fulfilled"]:
                for index, read in enumerate(reads):
                    if read["origin"] != claim.spdx_element_id:
                        continue
                    if read["relationship_type"] != claim.relationship_type:
                        continue
                    if result.format == "rdf":
                        matched = read["rdf_node"] == entry["rdf_node"]
                    else:
                        matched = read["resolved_spdx_id"] == entry["target_spdx_id"]
                    if matched:
                        match_index = index
                        break
            read = reads.pop(match_index) if match_index is not None else None
            prefix_collapsed = False
            if entry["fulfilled"] and read is None:
                result.failures.append(
                    f"{result.format}: claim {claim.claim_id} "
                    f"({claim.spdx_element_id} {claim.relationship_type} "
                    f"{entry['target_spdx_id']}) was not redeemed on re-read; intended target node "
                    f"{entry['rdf_node']}"
                )
            elif read is not None and read["resolved_spdx_id"] != entry["target_spdx_id"]:
                prefix_collapsed = True
                result.failures.append(
                    f"rdf: claim {claim.claim_id} intended {entry['target_spdx_id']} but the shared node "
                    f"{entry['rdf_node']} re-reads as {read['resolved_spdx_id']}; the second DocumentRef "
                    "name is not recoverable"
                )
            rows.append(
                {
                    "format": result.format,
                    "native_read": result.native_read,
                    "claim_id": claim.claim_id,
                    "origin": claim.spdx_element_id,
                    "relationship_type": claim.relationship_type,
                    "source_version": claim.target_version,
                    "original_archive_id": original.archive_id,
                    "original_checksum": f"{original.checksum.algorithm}:{original.checksum.value}",
                    "original_tail_id": original.document_tail_id,
                    "original_element_id": original.element_id,
                    "original_document_ref_alias": original.document_ref_alias,
                    "expected_target_spdx_id": entry["target_spdx_id"],
                    "re_read_target_spdx_id": read["resolved_spdx_id"] if read else None,
                    "re_read_rdf_node": read["rdf_node"] if read else None,
                    "namespace_shadowed": read["namespace_shadowed"] if read else None,
                    "document_ref_prefix_collapsed": prefix_collapsed,
                    "fulfilled": entry["fulfilled"],
                    "note": claim.note,
                }
            )
        for extra in reads:
            result.failures.append(
                f"{result.format}: re-read relationship {extra['origin']} {extra['relationship_type']} "
                f"{extra['resolved_spdx_id']} has no paper claim; not reconcilable"
            )
    return rows


def emit_stage(
    work_order: WorkOrder, plan: StagePlan, document: Document, out_dir: str
) -> tuple[List[FormatResult], Dict[str, str]]:
    stage_dir = os.path.join(out_dir, f"stage-{plan.stage_number}-{_slug(plan.name)}")
    os.makedirs(stage_dir, exist_ok=True)
    json_path = os.path.join(stage_dir, "register.spdx.json")
    rdf_path = os.path.join(stage_dir, "register.spdx.rdf.xml")

    write_json(document, json_path)
    rdf_writer_used = write_rdf(document, rdf_path)

    json_doc = read_json(json_path)
    rdf_doc, rdf_targets, rdf_reader = read_rdf(rdf_path)

    results = [
        FormatResult(
            format="json",
            path=json_path,
            native_read=True,
            reader="native-spdx-tools-json",
            read_relationships=_json_targets(json_doc),
            read_external_refs=_external_ref_rows(json_doc),
        ),
        FormatResult(
            format="rdf",
            path=rdf_path,
            native_read=native_rdf_available(),
            reader=rdf_reader,
            read_relationships=rdf_targets,
            read_external_refs=_external_ref_rows(rdf_doc),
        ),
    ]
    writers = {"json": "native-spdx-tools-json", "rdf": rdf_writer_used}
    return results, writers


def _slug(value: str) -> str:
    return "".join(char if char.isalnum() else "-" for char in value).strip("-").lower()


def write_report_payload(path: str, payload: Dict[str, Any]) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, indent=2, ensure_ascii=False)
        handle.write("\n")
