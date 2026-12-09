"""Approved classification (批准分类) lookup.

The approved catalog is the single authority that maps a fact's QName /
namespace-local pair to its approved concept, its XBRL ``periodType``
(``duration`` flow vs ``instant`` balance), its display label and its semantic
group.  Two facts may share the same Chinese label while referencing different
approved QNames; the engine never merges them on the label alone.

A catalog is normally loaded from a small JSON manifest shipped with the
inbox.  :meth:`ApprovedCatalog.from_xsd` can derive the concept/periodType
portion directly from an XBRL taxonomy schema when no JSON catalog exists.
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from xbrl.reconcile.model import PeriodKind

XSD_NS = "http://www.w3.org/2001/XMLSchema"
XBRLI_NS = "http://www.xbrl.org/2003/instance"


@dataclass(frozen=True)
class ApprovedConcept:
    qname: str
    namespace: str
    local_name: str
    period_type: PeriodKind
    label_zh: str | None = None
    label_en: str | None = None
    balance: str | None = None
    semantic_group: str | None = None
    nillable: bool = True

    @property
    def name_key(self) -> tuple[str, str]:
        return self.namespace, self.local_name


@dataclass(frozen=True)
class SemanticGroup:
    group_id: str
    label_zh: str
    period_type: PeriodKind | None = None


@dataclass(frozen=True)
class EntityLink:
    source: str
    relation: str
    target: str


class ApprovedCatalog:
    def __init__(
        self,
        catalog_id: str,
        concepts: list[ApprovedConcept],
        semantic_groups: dict[str, SemanticGroup] | None = None,
        entity_aliases: dict[str, str] | None = None,
        entity_links: list[EntityLink] | None = None,
        namespaces: dict[str, str] | None = None,
        version: str | None = None,
    ) -> None:
        self.catalog_id = catalog_id
        self.version = version
        self.concepts = concepts
        self.semantic_groups = semantic_groups or {}
        self.entity_aliases = entity_aliases or {}
        self.entity_links = entity_links or []
        self.namespaces = namespaces or {}
        self._by_name: dict[tuple[str, str], ApprovedConcept] = {concept.name_key: concept for concept in concepts}
        self._by_qname: dict[str, ApprovedConcept] = {concept.qname: concept for concept in concepts}

    @classmethod
    def load(cls, path: str | Path) -> ApprovedCatalog:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls.from_dict(data)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ApprovedCatalog:
        namespaces = data.get("namespaces", {})
        concepts: list[ApprovedConcept] = []
        for item in data.get("concepts", []):
            qname = item["qname"]
            namespace = item.get("namespace") or namespaces.get(qname.split(":", 1)[0], "")
            local_name = item.get("local_name") or qname.split(":", 1)[1]
            period_type = PeriodKind(item.get("period_type", "duration"))
            concepts.append(
                ApprovedConcept(
                    qname=qname,
                    namespace=namespace,
                    local_name=local_name,
                    period_type=period_type,
                    label_zh=item.get("label_zh"),
                    label_en=item.get("label_en"),
                    balance=item.get("balance"),
                    semantic_group=item.get("semantic_group"),
                    nillable=bool(item.get("nillable", True)),
                )
            )
        groups = {
            group_id: SemanticGroup(
                group_id=group_id,
                label_zh=group_info.get("label_zh", group_id),
                period_type=PeriodKind(group_info["period_type"]) if group_info.get("period_type") else None,
            )
            for group_id, group_info in data.get("semantic_groups", {}).items()
        }
        entity_links = [
            EntityLink(source=link["from"], relation=link.get("relation", "connected"), target=link["to"])
            for link in data.get("entity_links", [])
        ]
        return cls(
            catalog_id=data.get("catalog_id", "approved-catalog"),
            version=data.get("version"),
            concepts=concepts,
            semantic_groups=groups,
            entity_aliases=data.get("entity_aliases", {}),
            entity_links=entity_links,
            namespaces=namespaces,
        )

    @classmethod
    def from_xsd(cls, path: str | Path, catalog_id: str | None = None) -> ApprovedCatalog:
        """Build a catalog from ``xs:element`` declarations in a taxonomy schema."""
        root = ET.parse(path).getroot()
        target_namespace = root.attrib.get("targetNamespace", "")
        concepts: list[ApprovedConcept] = []
        for element in root.findall(f"{{{XSD_NS}}}element"):
            name = element.attrib.get("name")
            if not name:
                continue
            period_text = element.attrib.get(f"{{{XBRLI_NS}}}periodType")
            period_type = (
                PeriodKind(period_text) if period_text in {kind.value for kind in PeriodKind} else PeriodKind.DURATION
            )
            concepts.append(
                ApprovedConcept(
                    qname=f"tax:{name}",
                    namespace=target_namespace,
                    local_name=name,
                    period_type=period_type,
                    balance=element.attrib.get(f"{{{XBRLI_NS}}}balance"),
                    nillable=element.attrib.get("nillable", "true").lower() == "true",
                )
            )
        return cls(catalog_id=catalog_id or f"xsd:{Path(path).stem}", concepts=concepts)

    def resolve(self, namespace: str, local_name: str) -> ApprovedConcept | None:
        return self._by_name.get((namespace, local_name))

    def resolve_qname(self, qname: str) -> ApprovedConcept | None:
        return self._by_qname.get(qname)

    def canonical_qname(self, namespace: str, local_name: str, document_prefix: str | None = None) -> str:
        concept = self.resolve(namespace, local_name)
        if concept is not None:
            return concept.qname
        prefix = document_prefix or next((p for p, uri in self.namespaces.items() if uri == namespace), "ns")
        return f"{prefix}:{local_name}"

    def normalize_entity(self, entity: str, scheme: str | None) -> str:
        """Map a context identifier to its canonical real-entity id.

        Aliases may be keyed by the raw identifier, by ``scheme|identifier`` or
        by the scheme URI itself; the first match wins.
        """
        candidates = [entity]
        if scheme:
            candidates.extend([f"{scheme}|{entity}", f"{scheme.rstrip('/')}/{entity}"])
        for candidate in candidates:
            if candidate in self.entity_aliases:
                return self.entity_aliases[candidate]
        if scheme:
            return f"{scheme}|{entity}"
        return entity

    def group_label(self, group_id: str | None) -> str | None:
        if group_id and group_id in self.semantic_groups:
            return self.semantic_groups[group_id].label_zh
        return group_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "catalog_id": self.catalog_id,
            "version": self.version,
            "namespaces": self.namespaces,
            "concepts": [
                {
                    "qname": concept.qname,
                    "namespace": concept.namespace,
                    "local_name": concept.local_name,
                    "period_type": concept.period_type.value,
                    "label_zh": concept.label_zh,
                    "label_en": concept.label_en,
                    "balance": concept.balance,
                    "semantic_group": concept.semantic_group,
                    "nillable": concept.nillable,
                }
                for concept in self.concepts
            ],
            "semantic_groups": {
                group_id: {
                    "label_zh": group.label_zh,
                    "period_type": group.period_type.value if group.period_type else None,
                }
                for group_id, group in self.semantic_groups.items()
            },
            "entity_aliases": self.entity_aliases,
            "entity_links": [
                {"from": link.source, "relation": link.relation, "to": link.target} for link in self.entity_links
            ],
        }
