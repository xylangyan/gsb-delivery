"""Streaming readers for the temporary XBRL inbox.

The XBRL reader uses ``xml.etree.ElementTree.iterparse`` so that a large archive
of unrelated submissions is never parsed into one giant object graph: contexts
and units are kept only for the duration of their document and fact elements are
converted to :class:`FactRecord` and cleared immediately.

Unlike the higher-level py-xbrl instance parser this reader preserves the raw
``xsi:nil`` marker and the ``precision`` attribute, both of which the
reconciliation rules depend on.
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable

from xbrl.reconcile.catalog import ApprovedCatalog
from xbrl.reconcile.model import (
    DimensionCoord,
    FactRecord,
    PeriodCoord,
    PeriodKind,
    SourceRef,
    ValueState,
    canonical_decimal,
)
from xbrl.reconcile.units import UnitSignature, divide_unit, simple_unit

XBRLI_NS = "http://www.xbrl.org/2003/instance"
XBRDI_NS = "http://xbrl.org/2006/xbrldi"
XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"

CONTEXT_TAG = f"{{{XBRLI_NS}}}context"
UNIT_TAG = f"{{{XBRLI_NS}}}unit"


@dataclass
class IngestError:
    file: str
    error: str

    def to_dict(self) -> dict[str, str]:
        return {"file": self.file, "error": self.error}


@dataclass
class IngestionResult:
    records: list[FactRecord] = field(default_factory=list)
    errors: list[IngestError] = field(default_factory=list)
    files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_count": len(self.records),
            "files": self.files,
            "errors": [item.to_dict() for item in self.errors],
        }


def _local_name(tag: str) -> str:
    return tag.split("}", 1)[1] if tag.startswith("{") else tag


def _namespace(tag: str) -> str:
    return tag[1:].split("}", 1)[0] if tag.startswith("{") else ""


def _canonical_qname(qname: str, ns_map: dict[str, str], catalog: ApprovedCatalog | None) -> str:
    """Resolve a prefixed QName to the catalog-approved prefix when possible."""
    qname = qname.strip()
    if ":" not in qname:
        return qname
    prefix, local = qname.split(":", 1)
    namespace = ns_map.get(prefix)
    if namespace and catalog is not None:
        approved = catalog.resolve(namespace, local)
        if approved is not None:
            return approved.qname
        preferred_prefix = next((p for p, uri in catalog.namespaces.items() if uri == namespace), None)
        if preferred_prefix:
            return f"{preferred_prefix}:{local}"
    return qname


def _parse_period(context_elem: ET.Element) -> PeriodCoord | None:
    period_elem = context_elem.find(f"{{{XBRLI_NS}}}period")
    if period_elem is None:
        return None
    instant = period_elem.find(f"{{{XBRLI_NS}}}instant")
    if instant is not None and instant.text and instant.text.strip():
        return PeriodCoord(kind=PeriodKind.INSTANT, date=instant.text.strip()[:10])
    start = period_elem.find(f"{{{XBRLI_NS}}}startDate")
    end = period_elem.find(f"{{{XBRLI_NS}}}endDate")
    if start is not None and end is not None and start.text and end.text:
        return PeriodCoord(kind=PeriodKind.DURATION, start=start.text.strip()[:10], end=end.text.strip()[:10])
    if period_elem.find(f"{{{XBRLI_NS}}}forever") is not None:
        return PeriodCoord(kind=PeriodKind.FOREVER)
    return None


def _parse_dimensions(
    context_elem: ET.Element, ns_map: dict[str, str], catalog: ApprovedCatalog | None
) -> list[DimensionCoord]:
    dimensions: list[DimensionCoord] = []
    containers = [
        context_elem.find(f"{{{XBRLI_NS}}}entity/{{{XBRLI_NS}}}segment"),
        context_elem.find(f"{{{XBRLI_NS}}}scenario"),
    ]
    for container in containers:
        if container is None:
            continue
        for member in container.findall(f"{{{XBRDI_NS}}}explicitMember"):
            dimension_qname = _canonical_qname(member.attrib.get("dimension", ""), ns_map, catalog)
            member_text = (member.text or "").strip()
            member_qname = _canonical_qname(member_text, ns_map, catalog) if member_text else None
            dimensions.append(DimensionCoord(dimension_qname=dimension_qname, member_qname=member_qname))
        for typed in container.findall(f"{{{XBRDI_NS}}}typedMember"):
            dimension_qname = _canonical_qname(typed.attrib.get("dimension", ""), ns_map, catalog)
            domain_values = [child.text.strip() for child in typed if child.text and child.text.strip()]
            dimensions.append(
                DimensionCoord(
                    dimension_qname=dimension_qname,
                    typed_value=";".join(domain_values) if domain_values else (typed.text or "").strip(),
                )
            )
    return dimensions


def _parse_unit(unit_elem: ET.Element, unit_id: str, ns_map: dict[str, str]) -> UnitSignature:
    measure = unit_elem.find(f"{{{XBRLI_NS}}}measure")
    if measure is not None and measure.text:
        return simple_unit(unit_id, measure.text.strip(), ns_map)
    divide = unit_elem.find(f"{{{XBRLI_NS}}}divide")
    if divide is not None:
        numerator_measures = [
            item.text.strip()
            for item in divide.findall(f"{{{XBRLI_NS}}}unitNumerator/{{{XBRLI_NS}}}measure")
            if item.text
        ]
        denominator_measures = [
            item.text.strip()
            for item in divide.findall(f"{{{XBRLI_NS}}}unitDenominator/{{{XBRLI_NS}}}measure")
            if item.text
        ]
        return divide_unit(unit_id, numerator_measures, denominator_measures, ns_map)
    return simple_unit(unit_id, "", ns_map)


def _parse_decimals(attributes: dict[str, str]) -> int | None:
    text = attributes.get("decimals")
    if text is None:
        return None
    text = text.strip()
    if not text or text.lower() == "inf":
        return None
    return int(text)


def enrich_record(record: FactRecord, catalog: ApprovedCatalog | None) -> FactRecord:
    """Attach approved-classification metadata to a normalized record."""
    if catalog is None:
        return record
    concept = catalog.resolve(record.namespace, record.local_name)
    record.canonical_entity = catalog.normalize_entity(record.entity, record.entity_scheme)
    if concept is None:
        record.approved = False
        return record
    record.approved = True
    record.catalog_qname = concept.qname
    record.period_type = concept.period_type
    record.label_zh = concept.label_zh
    record.semantic_group = concept.semantic_group
    return record


def read_xbrl_file(
    path: str | Path, catalog: ApprovedCatalog | None = None, source: SourceRef | None = None
) -> list[FactRecord]:
    """Stream-parse one XBRL instance file into normalized :class:`FactRecord`."""
    path = Path(path)
    if source is None:
        source = SourceRef(ticket_id=path.stem, file=str(path))
    ns_map: dict[str, str] = {}
    contexts: dict[str, dict[str, Any]] = {}
    units: dict[str, UnitSignature] = {}
    records: list[FactRecord] = []
    fact_index = 0

    for event, element in ET.iterparse(path, events=("start-ns", "end")):
        if event == "start-ns":
            prefix, namespace = element  # type: ignore[misc]
            ns_map[prefix or ""] = namespace
            continue

        tag = element.tag
        if not isinstance(tag, str):
            element.clear()
            continue

        if tag == CONTEXT_TAG:
            context_id = element.attrib.get("id", "")
            identifier = element.find(f"{{{XBRLI_NS}}}entity/{{{XBRLI_NS}}}identifier")
            entity = (identifier.text or "").strip() if identifier is not None and identifier.text else ""
            scheme = identifier.attrib.get("scheme") if identifier is not None else None
            contexts[context_id] = {
                "entity": entity,
                "scheme": scheme,
                "period": _parse_period(element),
                "dimensions": _parse_dimensions(element, ns_map, catalog),
            }
            element.clear()
            continue

        if tag == UNIT_TAG:
            unit_id = element.attrib.get("id", "")
            units[unit_id] = _parse_unit(element, unit_id, ns_map)
            element.clear()
            continue

        # Only top-level fact elements carry contextRef.  Nested end events
        # (identifier, startDate, measure, ...) must not be cleared here: they
        # belong to a context/unit that is consumed at its own end event.
        if "contextRef" not in element.attrib:
            continue

        namespace = _namespace(tag)
        local_name = _local_name(tag)
        context_id = element.attrib.get("contextRef", "").strip()
        context = contexts.get(context_id)
        unit_id = element.attrib.get("unitRef", "").strip() or None
        unit = units.get(unit_id) if unit_id else None
        if unit is None:
            unit = UnitSignature(unit_id=unit_id, kind="simple", measures=(), display="")

        nil_marker = element.attrib.get(f"{{{XSI_NS}}}nil", "").strip().lower()
        is_nil = nil_marker in {"true", "1"}
        raw_text = element.text if element.text is not None else None
        raw_stripped = raw_text.strip() if raw_text else ""
        decimals = _parse_decimals(element.attrib)
        precision_text = element.attrib.get("precision")
        precision = int(precision_text) if precision_text and precision_text.strip().isdigit() else None

        if is_nil:
            state = ValueState.NIL
            value = None
        elif raw_stripped == "":
            state = ValueState.EMPTY
            value = None
        else:
            state = ValueState.VALUE
            value = canonical_decimal(raw_stripped.replace(",", ""))

        document_qname = _canonical_qname(
            f"{_prefix_for(namespace, ns_map)}:{local_name}" if _prefix_for(namespace, ns_map) else local_name,
            ns_map,
            catalog,
        )
        fact_id = element.attrib.get("id")
        fact_index += 1
        fact_source = replace(source, fact_id=fact_id)
        record_id = f"{source.ticket_id}:{fact_id or f'fact-{fact_index:04d}'}"
        period = (
            context["period"] if context and context["period"] is not None else PeriodCoord(kind=PeriodKind.FOREVER)
        )
        record = FactRecord(
            record_id=record_id,
            source=fact_source,
            namespace=namespace,
            local_name=local_name,
            qname=document_qname,
            context_id=context_id,
            entity=context["entity"] if context else "",
            entity_scheme=context["scheme"] if context else None,
            period=period,
            dimensions=tuple(context["dimensions"] if context else []),
            unit_id=unit_id,
            unit_key=unit.key,
            unit_display=unit.display or unit.key,
            state=state,
            value=value,
            raw_value=raw_stripped or None,
            decimals=decimals,
            precision=precision,
        )
        enrich_record(record, catalog)
        if context is None:
            record.issues.append({"code": "missing_context", "reason": f"contextRef {context_id!r} does not resolve"})
        if state is ValueState.VALUE and value is None:
            record.issues.append({"code": "unreadable_value", "reason": f"cannot parse value {raw_stripped!r}"})
        records.append(record)
        element.clear()

    return records


def _prefix_for(namespace: str, ns_map: dict[str, str]) -> str | None:
    for prefix, uri in ns_map.items():
        if uri == namespace:
            return prefix
    return None


def read_jsonl_file(path: str | Path, catalog: ApprovedCatalog | None = None) -> list[FactRecord]:
    """Read a neutral JSONL export of :class:`FactRecord` dictionaries."""
    records: list[FactRecord] = []
    with Path(path).open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            line = line.strip()
            if not line:
                continue
            data = json.loads(line)
            record = FactRecord.from_dict(data)
            if catalog is not None and not record.approved:
                enrich_record(record, catalog)
            if not record.record_id:
                record.record_id = f"{Path(path).stem}:line-{line_number}"
            records.append(record)
    return records


@dataclass
class SubmissionEntry:
    path: Path
    ticket_id: str
    book: str | None = None
    kind: str | None = None
    duplicate_group: str | None = None
    signing_id: str | None = None
    received_at: str | None = None


def load_manifest(inbox_dir: Path) -> list[SubmissionEntry]:
    manifest_path = inbox_dir / "inbox_manifest.json"
    entries: list[SubmissionEntry] = []
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for item in manifest.get("submissions", []):
            entries.append(
                SubmissionEntry(
                    path=(inbox_dir / item["path"]).resolve(),
                    ticket_id=item.get("ticket_id") or Path(item["path"]).stem,
                    book=item.get("book"),
                    kind=item.get("kind"),
                    duplicate_group=item.get("duplicate_group"),
                    signing_id=item.get("signing_id"),
                    received_at=item.get("received_at"),
                )
            )
    else:
        for path in sorted(list(inbox_dir.rglob("*.xml")) + list(inbox_dir.rglob("*.xbrl"))):
            if path.name.endswith(".xsd"):
                continue
            entries.append(SubmissionEntry(path=path.resolve(), ticket_id=path.stem))
        for path in sorted(inbox_dir.rglob("*.jsonl")):
            entries.append(SubmissionEntry(path=path.resolve(), ticket_id=path.stem))
    return entries


def read_inbox(
    inbox_dir: str | Path, catalog: ApprovedCatalog | None = None, *, include: Iterable[str] | None = None
) -> IngestionResult:
    """Read every submission listed by the inbox manifest (or all instance files).

    ``include`` optionally restricts processing to ticket ids / path substrings;
    this is the entry point used by scoped re-runs after a new signing.
    """
    inbox_dir = Path(inbox_dir)
    result = IngestionResult()
    entries = load_manifest(inbox_dir)
    include_set = set(include) if include else None
    for entry in entries:
        if include_set is not None and entry.ticket_id not in include_set and entry.path.name not in include_set:
            continue
        result.files.append(str(entry.path))
        source = SourceRef(
            ticket_id=entry.ticket_id,
            file=str(entry.path),
            duplicate_group=entry.duplicate_group,
            submission_kind=entry.kind,
            signing_id=entry.signing_id,
            book=entry.book,
        )
        try:
            if entry.path.suffix.lower() == ".jsonl":
                records = read_jsonl_file(entry.path, catalog)
                for record in records:
                    record.source = SourceRef(
                        ticket_id=record.source.ticket_id or entry.ticket_id,
                        file=record.source.file or str(entry.path),
                        fact_id=record.source.fact_id,
                        duplicate_group=entry.duplicate_group or record.source.duplicate_group,
                        submission_kind=entry.kind or record.source.submission_kind,
                        signing_id=entry.signing_id or record.source.signing_id,
                        book=entry.book or record.source.book,
                    )
            else:
                records = read_xbrl_file(entry.path, catalog=catalog, source=source)
            result.records.extend(records)
        except (ET.ParseError, OSError, json.JSONDecodeError) as exc:
            result.errors.append(IngestError(file=str(entry.path), error=f"{type(exc).__name__}: {exc}"))
    return result
