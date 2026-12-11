"""Declarative work-order model for the QName namespace repair bench.

A job describes one archive instance: XML documents (the 册 / 抄送外壳 /
earlier source deliveries), shared card fragments that must stay byte
identical across outputs, QName slots with their required expanded names and
provenance, ordinary labels/remarks whose meaning is locked, and one or more
authorized work orders.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

PUBLISHED = "published"
PARTIAL = "partial"
UNPUBLISHABLE = "unpublishable"


@dataclass
class DocumentSpec:
    id: str
    file: str
    role: str = "volume"  # volume | shell | source
    embeds: dict[str, str] = field(default_factory=dict)
    # artifact_id -> locator of the shared fragment inside this document
    output_name: str | None = None


@dataclass
class ArtifactSpec:
    id: str
    origin: str
    locator: str
    # The same fragment may appear at different locators in other documents;
    # DocumentSpec.embeds carries those.
    output_name: str | None = None


@dataclass
class SlotSpec:
    id: str
    artifact: str
    locator: str
    index: int
    expected_uri: str | None
    local: str = "Oak"
    source: str = ""
    source_site: str = ""
    source_position: str = ""
    mutable: bool = True
    rewrite_prefixes: list[str] = field(default_factory=list)

    @property
    def expected(self) -> tuple[str | None, str]:
        return (self.expected_uri or None, self.local)


@dataclass
class LabelSpec:
    id: str
    artifact: str
    locator: str
    expected_uri: str | None
    local: str
    text: str | None = None
    text_kind: str = "element"  # element | plain-string-remark


@dataclass
class DeclAuthority:
    artifact: str
    locator: str
    default_allowed: bool = False
    prefixes_allowed: list[str] = field(default_factory=list)
    default_values: list[str] = field(default_factory=list)


@dataclass
class OrderSpec:
    id: str
    title: str = ""
    kind: str = "shared_qname"  # shared_qname | prefix_table
    mutable_slots: list[str] = field(default_factory=list)
    declarations: list[DeclAuthority] = field(default_factory=list)
    expected_status: str | None = None
    expected_changes: int | None = None
    note: str = ""
    # prefix_table family
    cards: list[dict[str, Any]] = field(default_factory=list)
    root_site: dict[str, Any] | None = None
    cc_orders: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ReferenceCheck:
    id: str
    document: str
    locator: str
    index: int = 0
    expected_uri: str | None = None
    local: str = "Oak"
    source: str = ""


@dataclass
class Job:
    job_id: str
    title: str
    base_dir: Path
    documents: list[DocumentSpec]
    artifacts: list[ArtifactSpec]
    slots: list[SlotSpec]
    labels: list[LabelSpec]
    orders: list[OrderSpec]
    reference_documents: list[DocumentSpec] = field(default_factory=list)
    reference_checks: list[ReferenceCheck] = field(default_factory=list)

    def document(self, doc_id: str) -> DocumentSpec:
        for doc in self.documents + self.reference_documents:
            if doc.id == doc_id:
                return doc
        raise KeyError(doc_id)

    def artifact(self, artifact_id: str) -> ArtifactSpec:
        for artifact in self.artifacts:
            if artifact.id == artifact_id:
                return artifact
        raise KeyError(artifact_id)

    def slot(self, slot_id: str) -> SlotSpec:
        for slot in self.slots:
            if slot.id == slot_id:
                return slot
        raise KeyError(slot_id)


def _optional_uri(value: Any) -> str | None:
    if value is None or value == "":
        return None
    return str(value)


def load_job(path: str | Path) -> Job:
    job_path = Path(path).resolve()
    data = json.loads(job_path.read_text(encoding="utf-8"))
    base_dir = job_path.parent / data.get("base_dir", ".")

    documents = [
        DocumentSpec(
            id=item["id"],
            file=item["file"],
            role=item.get("role", "volume"),
            embeds=item.get("embeds", {}),
            output_name=item.get("output"),
        )
        for item in data.get("documents", [])
    ]
    reference_documents = [
        DocumentSpec(
            id=item["id"],
            file=item["file"],
            role=item.get("role", "source"),
            embeds=item.get("embeds", {}),
            output_name=item.get("output"),
        )
        for item in data.get("reference_documents", [])
    ]
    artifacts = [
        ArtifactSpec(
            id=item["id"],
            origin=item["origin"],
            locator=item["locator"],
            output_name=item.get("output"),
        )
        for item in data.get("artifacts", [])
    ]
    slots = [
        SlotSpec(
            id=item["id"],
            artifact=item["artifact"],
            locator=item["locator"],
            index=int(item.get("index", 0)),
            expected_uri=_optional_uri(item.get("expected_uri")),
            local=item.get("local", "Oak"),
            source=item.get("source", ""),
            source_site=item.get("source_site", ""),
            source_position=item.get("source_position", ""),
            mutable=bool(item.get("mutable", True)),
            rewrite_prefixes=list(item.get("rewrite_prefixes", [])),
        )
        for item in data.get("slots", [])
    ]
    labels = [
        LabelSpec(
            id=item["id"],
            artifact=item["artifact"],
            locator=item["locator"],
            expected_uri=_optional_uri(item.get("expected_uri")),
            local=item["local"],
            text=item.get("text"),
            text_kind=item.get("text_kind", "element"),
        )
        for item in data.get("labels", [])
    ]
    orders: list[OrderSpec] = []
    for item in data.get("orders", []):
        declarations = [
            DeclAuthority(
                artifact=decl["artifact"],
                locator=decl["locator"],
                default_allowed=bool(decl.get("default_allowed", False)),
                prefixes_allowed=list(decl.get("prefixes_allowed", [])),
                default_values=list(decl.get("default_values", [])),
            )
            for decl in item.get("declarations", [])
        ]
        orders.append(
            OrderSpec(
                id=item["id"],
                title=item.get("title", item["id"]),
                kind=item.get("kind", data.get("kind", "shared_qname")),
                mutable_slots=list(item.get("mutable_slots", [])),
                declarations=declarations,
                expected_status=item.get("expected_status"),
                expected_changes=item.get("expected_changes"),
                note=item.get("note", ""),
                cards=list(item.get("cards", [])),
                root_site=item.get("root_site"),
                cc_orders=list(item.get("cc_orders", [])),
            )
        )

    reference_checks = [
        ReferenceCheck(
            id=item["id"],
            document=item["document"],
            locator=item["locator"],
            index=int(item.get("index", 0)),
            expected_uri=_optional_uri(item.get("expected_uri")),
            local=item.get("local", "Oak"),
            source=item.get("source", ""),
        )
        for item in data.get("reference_checks", [])
    ]

    return Job(
        job_id=data.get("job_id", job_path.stem),
        title=data.get("title", job_path.stem),
        base_dir=base_dir,
        documents=documents,
        artifacts=artifacts,
        slots=slots,
        labels=labels,
        orders=orders,
        reference_documents=reference_documents,
        reference_checks=reference_checks,
    )


def job_to_dict(job: Job) -> dict[str, Any]:
    return {
        "job_id": job.job_id,
        "title": job.title,
        "base_dir": str(job.base_dir),
    }
