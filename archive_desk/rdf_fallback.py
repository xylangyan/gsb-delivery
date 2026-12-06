"""Stdlib-only RDF/XML writer and reader.

Used when rdflib (and therefore the native spdx-tools RDF backend) is not installed. The emitted graph mirrors
spdx_tools.spdx.writer.rdf term for term, so a native parser can read the same file once rdflib is available.
The reader only reconstructs the fields this archive desk needs (document, external refs, relationships) and
records the concrete RDF node every relationship target resolves to.
"""

from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from xml.etree import ElementTree as ET

from spdx_tools.spdx.casing_tools import camel_case_to_snake_case, snake_case_to_camel_case
from spdx_tools.spdx.datetime_conversions import datetime_to_iso_string
from spdx_tools.spdx.model import (
    Actor,
    ActorType,
    Checksum,
    ChecksumAlgorithm,
    CreationInfo,
    Document,
    ExternalDocumentRef,
    Relationship,
    RelationshipType,
    SpdxNoAssertion,
    SpdxNone,
)

RDF_NS = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
SPDX_NS = "http://spdx.org/rdf/terms#"
RDFS_NS = "http://www.w3.org/2000/01/rdf-schema#"
XSD_NS = "http://www.w3.org/2001/XMLSchema#"
LICENSE_NS = "http://spdx.org/licenses/"

for prefix, namespace in (
    ("rdf", RDF_NS),
    ("spdx", SPDX_NS),
    ("rdfs", RDFS_NS),
    ("xsd", XSD_NS),
):
    ET.register_namespace(prefix, namespace)


def _q(namespace: str, tag: str) -> str:
    return f"{{{namespace}}}{tag}"


def _algorithm_rdf(algorithm: ChecksumAlgorithm) -> str:
    if "BLAKE2B" in algorithm.name:
        suffix = algorithm.name.replace("_", "").lower()
    else:
        suffix = algorithm.name.lower()
    return f"{SPDX_NS}checksumAlgorithm_{suffix}"


def _algorithm_from_rdf(resource: str) -> ChecksumAlgorithm:
    name = resource.rsplit("checksumAlgorithm_", 1)[1].upper()
    if "BLAKE2B" in name:
        name = name.replace("BLAKE2B", "BLAKE2B_")
    return ChecksumAlgorithm[name]


def _relationship_rdf(relationship_type: RelationshipType) -> str:
    return f"{SPDX_NS}relationshipType_{snake_case_to_camel_case(relationship_type.name)}"


def _relationship_from_rdf(resource: str) -> RelationshipType:
    camel = resource.rsplit("relationshipType_", 1)[1]
    return RelationshipType[camel_case_to_snake_case(camel).upper()]


def _sub(parent: ET.Element, namespace: str, tag: str, text: Optional[str] = None) -> ET.Element:
    element = ET.SubElement(parent, _q(namespace, tag))
    if text is not None:
        element.text = text
    return element


def write_rdf_xml(document: Document) -> bytes:
    root = ET.Element(_q(RDF_NS, "RDF"))

    ci = document.creation_info
    doc_node = ET.SubElement(root, _q(SPDX_NS, "SpdxDocument"))
    doc_node.set(_q(RDF_NS, "about"), f"{ci.document_namespace}#{ci.spdx_id}")
    _sub(doc_node, SPDX_NS, "specVersion", ci.spdx_version)
    _sub(doc_node, SPDX_NS, "dataLicense").set(_q(RDF_NS, "resource"), f"{LICENSE_NS}{ci.data_license}")
    _sub(doc_node, SPDX_NS, "name", ci.name)
    if ci.document_comment:
        _sub(doc_node, RDFS_NS, "comment", ci.document_comment)

    creation_node = _sub(doc_node, SPDX_NS, "creationInfo")
    creation_typed = _sub(creation_node, SPDX_NS, "CreationInfo")
    _sub(creation_typed, SPDX_NS, "created", datetime_to_iso_string(ci.created))
    for creator in ci.creators:
        _sub(creation_typed, SPDX_NS, "creator", creator.to_serialized_string())
    if ci.creator_comment:
        _sub(creation_typed, RDFS_NS, "comment", ci.creator_comment)

    for external_ref in ci.external_document_refs:
        wrapper = _sub(doc_node, SPDX_NS, "externalDocumentRef")
        edr_node = _sub(wrapper, SPDX_NS, "ExternalDocumentRef")
        edr_node.set(
            _q(RDF_NS, "about"),
            f"{ci.document_namespace}#{external_ref.document_ref_id}",
        )
        _sub(edr_node, SPDX_NS, "spdxDocument").set(
            _q(RDF_NS, "resource"), external_ref.document_uri
        )
        checksum_wrapper = _sub(edr_node, SPDX_NS, "checksum")
        checksum_node = _sub(checksum_wrapper, SPDX_NS, "Checksum")
        _sub(checksum_node, SPDX_NS, "algorithm").set(
            _q(RDF_NS, "resource"), _algorithm_rdf(external_ref.checksum.algorithm)
        )
        _sub(checksum_node, SPDX_NS, "checksumValue", external_ref.checksum.value)
        _sub(edr_node, SPDX_NS, "externalDocumentId", external_ref.document_ref_id)

    for package in document.packages:
        package_node = ET.SubElement(root, _q(SPDX_NS, "Package"))
        package_node.set(
            _q(RDF_NS, "about"), f"{ci.document_namespace}#{package.spdx_id}"
        )
        _sub(package_node, SPDX_NS, "name", package.name)
        _license_or_marker(package_node, "downloadLocation", package.download_location)
        _sub(package_node, SPDX_NS, "filesAnalyzed", str(package.files_analyzed).lower()).set(
            _q(RDF_NS, "datatype"), f"{XSD_NS}boolean"
        )
        _license_or_marker(package_node, "licenseConcluded", package.license_concluded)
        _license_or_marker(package_node, "licenseDeclared", package.license_declared)
        _license_or_marker(package_node, "copyrightText", package.copyright_text)

    element_nodes = {ci.spdx_id: doc_node}
    for package in document.packages:
        element_nodes[package.spdx_id] = package_node

    external_namespaces = {
        external_ref.document_ref_id: external_ref.document_uri
        for external_ref in ci.external_document_refs
    }
    for relationship in document.relationships:
        parent = element_nodes.get(relationship.spdx_element_id)
        if parent is None:
            continue
        relationship_wrapper = _sub(parent, SPDX_NS, "relationship")
        relationship_node = _sub(relationship_wrapper, SPDX_NS, "Relationship")
        related = _sub(relationship_node, SPDX_NS, "relatedSpdxElement")
        target = relationship.related_spdx_element_id
        if isinstance(target, SpdxNone):
            related.set(_q(RDF_NS, "resource"), f"{SPDX_NS}none")
        elif isinstance(target, SpdxNoAssertion):
            related.set(_q(RDF_NS, "resource"), f"{SPDX_NS}noassertion")
        else:
            related.set(_q(RDF_NS, "resource"), _node_for_id(target, ci.document_namespace, external_namespaces))
        _sub(relationship_node, SPDX_NS, "relationshipType").set(
            _q(RDF_NS, "resource"), _relationship_rdf(relationship.relationship_type)
        )
        if relationship.comment:
            _sub(relationship_node, RDFS_NS, "comment", relationship.comment)

    ET.indent(root, space="  ")
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8")


def _license_or_marker(parent: ET.Element, tag: str, value: Any) -> None:
    element = _sub(parent, SPDX_NS, tag)
    if isinstance(value, SpdxNoAssertion):
        element.set(_q(RDF_NS, "resource"), f"{SPDX_NS}noassertion")
    elif isinstance(value, SpdxNone):
        element.set(_q(RDF_NS, "resource"), f"{SPDX_NS}none")
    elif value is not None:
        element.text = str(value)


def _node_for_id(spdx_id: str, doc_namespace: str, external_namespaces: Dict[str, str]) -> str:
    if ":" in spdx_id:
        ref_id, fragment = spdx_id.split(":", 1)
        return f"{external_namespaces[ref_id]}#{fragment}"
    return f"{doc_namespace}#{spdx_id}"


def write_rdf_xml_file(document: Document, file_name: str) -> None:
    with open(file_name, "wb") as handle:
        handle.write(write_rdf_xml(document))


def read_rdf_xml(file_name: str) -> Tuple[Document, List[Dict[str, str]]]:
    tree = ET.parse(file_name)
    root = tree.getroot()
    doc_node = root.find(_q(SPDX_NS, "SpdxDocument"))
    if doc_node is None:
        raise ValueError("no spdx:SpdxDocument found")
    about = doc_node.get(_q(RDF_NS, "about"))
    document_namespace, doc_spdx_id = about.rsplit("#", 1)

    external_refs: List[ExternalDocumentRef] = []
    uri_to_ref: Dict[str, str] = {}
    for wrapper in doc_node.findall(_q(SPDX_NS, "externalDocumentRef")):
        edr_node = wrapper.find(_q(SPDX_NS, "ExternalDocumentRef"))
        ref_id = edr_node.get(_q(RDF_NS, "about")).rsplit("#", 1)[1]
        uri = edr_node.find(_q(SPDX_NS, "spdxDocument")).get(_q(RDF_NS, "resource"))
        checksum_node = edr_node.find(f"{_q(SPDX_NS, 'checksum')}/{_q(SPDX_NS, 'Checksum')}")
        algorithm_resource = checksum_node.find(_q(SPDX_NS, "algorithm")).get(_q(RDF_NS, "resource"))
        value = checksum_node.find(_q(SPDX_NS, "checksumValue")).text
        external_refs.append(
            ExternalDocumentRef(
                document_ref_id=ref_id,
                document_uri=uri,
                checksum=Checksum(_algorithm_from_rdf(algorithm_resource), value),
            )
        )
        uri_to_ref[uri] = ref_id

    creation_node = doc_node.find(
        f"{_q(SPDX_NS, 'creationInfo')}/{_q(SPDX_NS, 'CreationInfo')}"
    )
    created_text = creation_node.find(_q(SPDX_NS, "created")).text
    creators = [
        Actor(ActorType.TOOL, creator.text.split(": ", 1)[1])
        for creator in creation_node.findall(_q(SPDX_NS, "creator"))
    ]
    creation_info = CreationInfo(
        spdx_version=doc_node.find(_q(SPDX_NS, "specVersion")).text,
        spdx_id=doc_spdx_id,
        name=doc_node.find(_q(SPDX_NS, "name")).text,
        document_namespace=document_namespace,
        creators=creators,
        created=datetime.strptime(created_text, "%Y-%m-%dT%H:%M:%SZ"),
        external_document_refs=external_refs,
    )

    relationships: List[Relationship] = []
    target_nodes: List[Dict[str, str]] = []
    for parent in root.iter():
        for relationship_wrapper in parent.findall(_q(SPDX_NS, "relationship")):
            relationship_node = relationship_wrapper.find(_q(SPDX_NS, "Relationship"))
            origin_about = parent.get(_q(RDF_NS, "about"))
            origin_id = _id_from_node(origin_about, document_namespace, uri_to_ref)
            target_resource = relationship_node.find(
                _q(SPDX_NS, "relatedSpdxElement")
            ).get(_q(RDF_NS, "resource"))
            type_resource = relationship_node.find(
                _q(SPDX_NS, "relationshipType")
            ).get(_q(RDF_NS, "resource"))
            target_id = _id_from_node(target_resource, document_namespace, uri_to_ref)
            comment_node = relationship_node.find(_q(RDFS_NS, "comment"))
            relationships.append(
                Relationship(
                    spdx_element_id=origin_id,
                    relationship_type=_relationship_from_rdf(type_resource),
                    related_spdx_element_id=target_id,
                    comment=comment_node.text if comment_node is not None else None,
                )
            )
            target_nodes.append(
                {
                    "origin": origin_id,
                    "relationship_type": _relationship_from_rdf(type_resource).name,
                    "resolved_spdx_id": target_id,
                    "rdf_node": target_resource,
                    "namespace_shadowed": str(
                        target_resource.startswith(f"{document_namespace}#") and ":" not in target_id
                    ).lower(),
                }
            )

    return Document(creation_info=creation_info, relationships=relationships), target_nodes


def _id_from_node(node: str, doc_namespace: str, uri_to_ref: Dict[str, str]) -> str:
    if node in (f"{SPDX_NS}none", f"{SPDX_NS}noassertion"):
        return node
    if "#" not in node:
        return node
    base, fragment = node.rsplit("#", 1)
    if base == doc_namespace:
        return fragment
    ref_id = uri_to_ref.get(base)
    if ref_id is None:
        return node
    return f"{ref_id}:{fragment}"
