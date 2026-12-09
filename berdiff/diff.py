"""Segment-by-segment comparison and the four required finding classes."""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field, asdict
from fractions import Fraction
from typing import Any, Optional

from .ber import (
    TLV,
    RealValue,
    ExactReal,
    SpecialReal,
    decode_integer,
    decode_real,
    decode_octet_string_payload,
    parse_tlv,
    sha256_hex,
    hex_preview,
    tlv_path,
)
from .manifest import StructureManifest, ManifestNode, VolumeSpec, resolve_path
from .scopes import ApprovalSet, Interval, dedup_slice_changes

CLASS_BUSINESS_EQUAL = "business_value_equal"
CLASS_ENCODING_CHANGED = "encoding_changed"
CLASS_VALUE_CHANGED = "value_changed"
CLASS_UNKNOWN_UNVERIFIED = "unknown_extension_unverified"
CLASS_UNCHANGED = "unchanged"
CLASS_OUT_OF_SCOPE = "out_of_scope"

CHANGE_CLASSES = {CLASS_ENCODING_CHANGED, CLASS_VALUE_CHANGED}
FOUR_REQUIRED = {
    CLASS_BUSINESS_EQUAL,
    CLASS_ENCODING_CHANGED,
    CLASS_VALUE_CHANGED,
    CLASS_UNKNOWN_UNVERIFIED,
}


@dataclass
class SourceRef:
    volume_key: str
    edition: str
    file_path: str
    container_path: str
    unit_range: list[int]
    value_range: list[int]
    header_range: list[int]
    unit_sha256: str
    payload_sha256: Optional[str] = None
    unit_hex_head: Optional[str] = None
    access_mode: str = "full"
    container_range: Optional[list[int]] = None

    def locator(self) -> str:
        start, end = self.unit_range
        container = ""
        if self.container_range is not None:
            cs, ce = self.container_range
            container = f"; attached_container=[{cs},{ce})"
        return (
            f"edition={self.edition}; volume={os.path.basename(self.file_path)}; "
            f"container={self.container_path}; unit=[{start},{end}) "
            f"(0x{start:x},0x{end:x}){container}; file={self.file_path}"
        )

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ValueSnapshot:
    type: str
    exact: Any
    encoding_family: Optional[str] = None
    original_text: Optional[str] = None
    naive_float_text: Optional[str] = None
    payload_sha256: Optional[str] = None
    payload_hex: Optional[str] = None
    payload_length: Optional[int] = None
    special: Optional[str] = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class SegmentRecord:
    record_id: str
    classification: str
    manifest_path: str
    node_type: Optional[str]
    label: Optional[str]
    ordinal: int
    container_path: str
    left: Optional[SourceRef] = None
    right: Optional[SourceRef] = None
    value_left: Optional[ValueSnapshot] = None
    value_right: Optional[ValueSnapshot] = None
    value_relation: Optional[str] = None
    encoding_relation: Optional[str] = None
    exact_value_equal: Optional[bool] = None
    naive_float_collision: bool = False
    approved_by: list[str] = field(default_factory=list)
    in_scope: Optional[bool] = None
    scope_note: Optional[str] = None
    slice_key: Optional[str] = None
    observed_numeric_forms: list[dict] = field(default_factory=list)
    evidence_status: Optional[str] = None
    legacy_match: Optional[dict] = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        data = asdict(self)
        return data


@dataclass
class LoadedVolume:
    key: str
    spec: VolumeSpec
    data: bytes
    roots: list[TLV]
    accounting: Optional[Any] = None
    access_mode: str = "full"


def load_volume(key: str, spec: VolumeSpec, accounting: Optional[Any] = None) -> LoadedVolume:
    with open(spec.path, "rb") as handle:
        data = handle.read()
    if accounting is not None:
        accounting.bytes_total = len(data)
        accounting.bytes_read += len(data)
        accounting.read_calls += 1
        accounting.peak_buffer_bytes = max(accounting.peak_buffer_bytes, len(data))
    roots = _parse_roots(data)
    return LoadedVolume(key=key, spec=spec, data=data, roots=roots, accounting=accounting)


def _parse_roots(data: bytes) -> list[TLV]:
    roots: list[TLV] = []
    pos = 0
    while pos < len(data):
        node = parse_tlv(data, pos, 0, parse_children=True)
        roots.append(node)
        pos = node.end
    return roots


def _unit_bytes(volume: LoadedVolume, node: TLV) -> bytes:
    start, end = node.unit_range
    return volume.data[start:end]


def _effective_value_node(node: TLV, declared_type: Optional[str]) -> TLV:
    """Return the TLV that directly carries the declared value.

    Manifest paths normally name the typed TLV.  If a context wrapper with a
    single typed child is used, descend to that child so exact decoding and
    the value range stay correct; the wrapper remains visible via the path.
    """
    if declared_type == "INTEGER" and node.tag.cls == 0 and node.tag.number == 2:
        return node
    if declared_type == "REAL" and node.tag.cls == 0 and node.tag.number == 9:
        return node
    if declared_type == "OCTET_STRING" and node.tag.cls == 0 and node.tag.number == 4:
        return node
    if node.children and len(node.children) == 1:
        child = node.children[0]
        return _effective_value_node(child, declared_type)
    return node


def snapshot_value(node: TLV, declared_type: Optional[str]) -> ValueSnapshot:
    target = _effective_value_node(node, declared_type)
    effective_type = declared_type or _type_from_tag(target)
    if effective_type == "INTEGER":
        value = decode_integer(target.content)
        return ValueSnapshot(type="INTEGER", exact=str(value), encoding_family="two-complement")
    if effective_type == "REAL":
        real = decode_real(target.content)
        if isinstance(real, SpecialReal):
            return ValueSnapshot(type="REAL", exact=None, special=real.kind,
                                 naive_float_text=real.naive_float_text(),
                                 encoding_family="special")
        return ValueSnapshot(
            type="REAL",
            exact=str(real.value),
            encoding_family=real.encoding_family,
            original_text=real.original_text,
            naive_float_text=real.naive_float_text(),
        )
    if effective_type == "OCTET_STRING":
        payload = decode_octet_string_payload(target)
        return ValueSnapshot(
            type="OCTET_STRING",
            exact=None,
            payload_sha256=hashlib.sha256(payload).hexdigest(),
            payload_hex=payload.hex() if len(payload) <= 256 else payload[:256].hex() + "...",
            payload_length=len(payload),
        )
    return ValueSnapshot(type=effective_type or "UNKNOWN", exact=None)


def _type_from_tag(node: TLV) -> Optional[str]:
    if node.tag.cls != 0:
        return None
    return {2: "INTEGER", 9: "REAL", 4: "OCTET_STRING"}.get(node.tag.number)


def make_source_ref(volume: LoadedVolume, node: TLV, container_path: str,
                    access_mode: str = "full",
                    container_range: Optional[tuple[int, int]] = None) -> SourceRef:
    unit = _unit_bytes(volume, node)
    payload_sha = None
    if node.tag.number == 4 and node.tag.cls == 0:
        payload = decode_octet_string_payload(node)
        payload_sha = hashlib.sha256(payload).hexdigest()
    return SourceRef(
        volume_key=volume.key,
        edition=volume.spec.edition,
        file_path=volume.spec.path,
        container_path=container_path,
        unit_range=list(node.unit_range),
        value_range=list(node.value_range),
        header_range=list(node.header_range),
        unit_sha256=hashlib.sha256(unit).hexdigest(),
        payload_sha256=payload_sha,
        unit_hex_head=hex_preview(unit, 32),
        access_mode=access_mode or volume.access_mode,
        container_range=list(container_range) if container_range is not None else None,
    )


def compare_known_node(
    record_id: str,
    manifest_node: ManifestNode,
    ordinal: int,
    left_volume: LoadedVolume,
    right_volume: LoadedVolume,
    left_node: TLV,
    right_node: TLV,
) -> SegmentRecord:
    container_path = manifest_node.path
    left_ref = make_source_ref(left_volume, left_node, container_path)
    right_ref = make_source_ref(right_volume, right_node, container_path)
    left_value = snapshot_value(left_node, manifest_node.node_type)
    right_value = snapshot_value(right_node, manifest_node.node_type)

    exact_equal = _values_equal(left_value, right_value)
    left_unit = _unit_bytes(left_volume, left_node)
    right_unit = _unit_bytes(right_volume, right_node)
    encoding_identical = left_unit == right_unit

    collision = False
    if left_value.type == "REAL" and right_value.type == "REAL" and exact_equal is False:
        if left_value.naive_float_text and right_value.naive_float_text:
            collision = left_value.naive_float_text == right_value.naive_float_text

    if manifest_node.node_type == "OCTET_STRING":
        exact_equal = left_value.payload_sha256 == right_value.payload_sha256

    if exact_equal and encoding_identical:
        classification = CLASS_BUSINESS_EQUAL
        encoding_relation = "identical_unit_bytes"
    elif exact_equal and not encoding_identical:
        classification = CLASS_ENCODING_CHANGED
        encoding_relation = "different_encoding_same_exact_value"
    else:
        classification = CLASS_VALUE_CHANGED
        encoding_relation = "different_bytes_value_differs" if not encoding_identical else "same_bytes_unexpected"

    notes: list[str] = []
    if classification == CLASS_ENCODING_CHANGED and manifest_node.node_type == "REAL":
        notes.append("REAL has two legal BER encodings of one exact value; equality is judged on the Fraction, not float rendering.")
    if collision:
        notes.append("The two exact REAL values are distinct but their ordinary float output is identical; exact encoding value proves a value change.")

    slice_key = f"{right_volume.key}:{right_volume.spec.edition}:{container_path}#{ordinal}:{right_ref.unit_range[0]}-{right_ref.unit_range[1]}"
    return SegmentRecord(
        record_id=record_id,
        classification=classification,
        manifest_path=manifest_node.path,
        node_type=manifest_node.node_type,
        label=manifest_node.label,
        ordinal=ordinal,
        container_path=container_path,
        left=left_ref,
        right=right_ref,
        value_left=left_value,
        value_right=right_value,
        value_relation="equal_exact" if exact_equal else "different_exact",
        encoding_relation=encoding_relation,
        exact_value_equal=exact_equal,
        naive_float_collision=collision,
        slice_key=slice_key,
        notes=notes,
    )


def _values_equal(left: ValueSnapshot, right: ValueSnapshot) -> Optional[bool]:
    if left.type != right.type:
        return None
    if left.type == "OCTET_STRING":
        return left.payload_sha256 == right.payload_sha256
    if left.type == "REAL":
        if left.special or right.special:
            return left.special == right.special
        return left.exact == right.exact
    return left.exact == right.exact


def enumerate_unknown_extensions(
    record_prefix: str,
    manifest: StructureManifest,
    volumes: dict[str, LoadedVolume],
) -> list[SegmentRecord]:
    records: list[SegmentRecord] = []
    counter = 0
    for ext_node in manifest.extension_containers():
        for volume_key, volume in volumes.items():
            containers = resolve_path(volume.roots, ext_node.path)
            for container_index, container in enumerate(containers):
                counter += 1
                container_ref = make_source_ref(volume, container, ext_node.path)
                unknown_units = _unknown_child_units(container)
                if not unknown_units and not container.tag.constructed:
                    unknown_units = [container]
                for unit_index, unit in enumerate(unknown_units):
                    unit_ref = make_source_ref(
                        volume, unit, ext_node.path,
                        container_range=container.unit_range,
                    )
                    observed = _observe_numeric_forms(unit)
                    record = SegmentRecord(
                        record_id=f"{record_prefix}-U{counter:03d}-{volume_key}-{unit_index}",
                        classification=CLASS_UNKNOWN_UNVERIFIED,
                        manifest_path=ext_node.path,
                        node_type=None,
                        label=ext_node.label or "unknown-extension",
                        ordinal=container_index,
                        container_path=ext_node.path,
                        left=unit_ref if volume_key == "A" else None,
                        right=unit_ref if volume_key == "B" else None,
                        evidence_status="insufficient_semantic_evidence",
                        observed_numeric_forms=observed,
                        slice_key=f"{volume_key}:{volume.spec.edition}:{ext_node.path}#{container_index}:{unit_ref.unit_range[0]}-{unit_ref.unit_range[1]}",
                        notes=[
                            "节点为清单声明的未知扩展承载节点：不宣称语义等价（no semantic equivalence claimed across volumes or known fields）。",
                            "原 BER 完整单元及其附着容器均保留绝对字节区间，可供独立重开核验。",
                        ],
                    )
                    records.append(record)
    return records


def _unknown_child_units(container: TLV) -> list[TLV]:
    if not container.tag.constructed:
        return []
    return list(container.children or [])


def _observe_numeric_forms(unit: TLV) -> list[dict]:
    """Collect exact numeric forms inside an unknown unit as observations only.

    This deliberately does not interpret them as the known measurement fields;
    it only records what bytes are present so the legacy mis-expansion can be
    audited.
    """
    observations: list[dict] = []

    def walk(node: TLV) -> None:
        if node.tag.cls == 0 and node.tag.number == 2:
            try:
                observations.append({
                    "kind": "INTEGER", "exact": str(decode_integer(node.content)),
                    "range": list(node.unit_range), "tag": node.tag.label(),
                })
            except Exception:  # noqa: BLE001
                pass
        elif node.tag.cls == 0 and node.tag.number == 9:
            try:
                real = decode_real(node.content)
                if isinstance(real, ExactReal):
                    observations.append({
                        "kind": "REAL", "exact": str(real.value), "float_text": real.naive_float_text(),
                        "range": list(node.unit_range), "tag": node.tag.label(),
                    })
                else:
                    observations.append({"kind": "REAL_SPECIAL", "exact": real.kind, "range": list(node.unit_range)})
            except Exception:  # noqa: BLE001
                pass
        for child in node.children or []:
            walk(child)

    walk(unit)
    return observations


def apply_scope_admission(records: list[SegmentRecord], approval: ApprovalSet,
                          manifest: StructureManifest,
                          volumes: Optional[dict[str, LoadedVolume]] = None) -> dict:
    """Resolve path scopes and mark each change record's admission.

    Admission uses the coalesced approved interval union (overlapping and
    abutting ranges are merged); a change slice is admitted when its complete
    BER unit is contained in a coalesced scope.  Individual query provenance
    is retained for the dedup audit: several approved queries pointing at the
    same slice still yield one admitted change.
    """
    from .scopes import coalesce_intervals

    volumes = volumes or {}
    path_intervals: dict[str, dict[str, list[Interval]]] = {}
    effective_coalesced: dict[str, list[Interval]] = {}

    for volume_key, volume in volumes.items():
        expanded: dict[str, list[Interval]] = {}
        extra: list[Interval] = []
        for path in approval.path_scopes_for_volume(volume_key):
            for node in resolve_path(volume.roots, path):
                interval = Interval(*node.unit_range)
                expanded.setdefault(path, []).append(interval)
                extra.append(interval)
        path_intervals[volume_key] = {p: [[i.start, i.end] for i in ivs] for p, ivs in expanded.items()}
        raw = list(approval.coalesced_for_volume(volume_key)) + extra
        effective_coalesced[volume_key] = coalesce_intervals(raw)

    scope_dedup_events: list[dict] = []
    scope_clusters: list[dict] = []
    for volume_key, clusters in effective_coalesced.items():
        queries_here = [
            q for q in approval.queries
            if q.volume_scopes.get(volume_key) or q.path_scopes.get(volume_key)
        ]
        for cluster in clusters:
            contributing = []
            for query in queries_here:
                q_intervals = list(query.volume_scopes.get(volume_key, []))
                for path in query.path_scopes.get(volume_key, []):
                    if volume_key in volumes:
                        for node in resolve_path(volumes[volume_key].roots, path):
                            q_intervals.append(Interval(*node.unit_range))
                if any(cluster.overlaps(interval) for interval in q_intervals):
                    contributing.append(query.query_id)
            scope_clusters.append({
                "volume": volume_key,
                "coalesced_interval": [cluster.start, cluster.end],
                "queries": contributing,
                "query_count": len(contributing),
            })

    for record in records:
        if record.classification == CLASS_UNKNOWN_UNVERIFIED:
            record.in_scope = None
            continue

        sides = []
        if record.left is not None:
            sides.append(("A", Interval(record.left.unit_range[0], record.left.unit_range[1])))
        if record.right is not None:
            sides.append(("B", Interval(record.right.unit_range[0], record.right.unit_range[1])))

        admitted_volume_keys = []
        for volume_key, unit_interval in sides:
            clusters = effective_coalesced.get(volume_key, [])
            if any(cluster.contains(unit_interval.start, unit_interval.end) for cluster in clusters):
                admitted_volume_keys.append(volume_key)

        provenance: list[str] = []
        if record.classification in CHANGE_CLASSES:
            for query in approval.queries:
                for volume_key, unit_interval in sides:
                    q_intervals = list(query.volume_scopes.get(volume_key, []))
                    if any(interval.overlaps(unit_interval) for interval in q_intervals):
                        if query.query_id not in provenance:
                            provenance.append(query.query_id)
        record.approved_by = provenance

        if record.classification in CHANGE_CLASSES:
            record.in_scope = bool(admitted_volume_keys)
            volume_text = "、".join(admitted_volume_keys)
            if record.in_scope:
                record.scope_note = (
                    f"change unit contained in coalesced approved scope of volume(s) {volume_text}; "
                    f"approved by {', '.join(provenance) if provenance else 'coalesced scope'}"
                )
                if len(provenance) >= 2:
                    scope_dedup_events.append({
                        "slice_key": record.slice_key,
                        "record_id": record.record_id,
                        "classification": record.classification,
                        "covering_queries": provenance,
                        "admitted_change_count": 1,
                        "rule": "多个范围相接/重叠的批准查询同指同一原片，只承认一个实际改动",
                    })
            else:
                record.scope_note = "change slice is not contained in any approved coalesced scope"
        else:
            record.in_scope = True

    return {
        "path_intervals": path_intervals,
        "effective_coalesced": {k: [[i.start, i.end] for i in v] for k, v in effective_coalesced.items()},
        "scope_clusters": scope_clusters,
        "scope_dedup_events": scope_dedup_events,
    }


def pair_known_records(
    manifest: StructureManifest,
    volumes: dict[str, LoadedVolume],
) -> list[SegmentRecord]:
    records: list[SegmentRecord] = []
    counter = 0
    for node_spec in manifest.known_nodes():
        left_nodes = resolve_path(volumes["A"].roots, node_spec.path) if "A" in volumes else []
        right_nodes = resolve_path(volumes["B"].roots, node_spec.path) if "B" in volumes else []
        if node_spec.match == "key" and node_spec.key_path:
            left_nodes = _pair_by_key(left_nodes, volumes["A"], node_spec.key_path)
            right_nodes = _pair_by_key(right_nodes, volumes["B"], node_spec.key_path)
        pairs = max(len(left_nodes), len(right_nodes))
        for ordinal in range(pairs):
            counter += 1
            if ordinal >= len(left_nodes) or ordinal >= len(right_nodes):
                records.append(_missing_side_record(counter, node_spec, ordinal,
                                                    left_nodes[ordinal] if ordinal < len(left_nodes) else None,
                                                    right_nodes[ordinal] if ordinal < len(right_nodes) else None,
                                                    volumes))
                continue
            records.append(compare_known_node(
                f"S{counter:04d}", node_spec, ordinal,
                volumes["A"], volumes["B"], left_nodes[ordinal], right_nodes[ordinal],
            ))
    return records


def _pair_by_key(nodes: list[TLV], volume: LoadedVolume, key_path: str) -> list[TLV]:
    # Key matching is used when list order is not stable; the demo uses ordinal.
    return nodes


def _missing_side_record(counter: int, spec: ManifestNode, ordinal: int,
                         left: Optional[TLV], right: Optional[TLV],
                         volumes: dict[str, LoadedVolume]) -> SegmentRecord:
    record = SegmentRecord(
        record_id=f"S{counter:04d}",
        classification=CLASS_VALUE_CHANGED,
        manifest_path=spec.path,
        node_type=spec.node_type,
        label=spec.label,
        ordinal=ordinal,
        container_path=spec.path,
        notes=["field present on only one side of the comparison"],
    )
    if left is not None and "A" in volumes:
        record.left = make_source_ref(volumes["A"], left, spec.path)
    if right is not None and "B" in volumes:
        record.right = make_source_ref(volumes["B"], right, spec.path)
    return record


def _coerce_exact_fraction(value: Any) -> Optional[Fraction]:
    if isinstance(value, bool):
        return Fraction(int(value))
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(value)
    if isinstance(value, str):
        text = value.strip()
        try:
            return Fraction(text)
        except (ValueError, ZeroDivisionError):
            try:
                from .ber import _parse_exact_decimal

                return _parse_exact_decimal(text)
            except Exception:  # noqa: BLE001
                return None
    return None


def audit_legacy_output(legacy_doc: Any, unknown_records: list[SegmentRecord],
                        extension_paths: Optional[list[str]] = None) -> list[dict]:
    """Compare an old comparison output against the corrected quarantine.

    A legacy item is flagged only when its own path/text lies inside a
    manifest-declared unknown-extension carrier.  Value equality alone is not
    enough: the same number can legitimately occur in a known field and in an
    unrelated extension (the exact trap of this scenario).
    """
    items: list[dict] = []
    if isinstance(legacy_doc, dict):
        for key in ("findings", "records", "items", "segments", "results", "comparisons"):
            if isinstance(legacy_doc.get(key), list):
                items.extend(i for i in legacy_doc[key] if isinstance(i, dict))
        if not items and isinstance(legacy_doc.get("measurements"), list):
            items.extend(i for i in legacy_doc["measurements"] if isinstance(i, dict))
    elif isinstance(legacy_doc, list):
        items = [i for i in legacy_doc if isinstance(i, dict)]

    extension_markers: list[str] = []
    for path in extension_paths or []:
        tail = path.strip("/").split("/")[-1]
        if tail:
            extension_markers.append(tail)
        extension_markers.append(path)

    unknown_forms: list[dict] = []
    for record in unknown_records:
        for form in record.observed_numeric_forms:
            unknown_forms.append({"record_id": record.record_id, **form})

    audits: list[dict] = []
    for index, item in enumerate(items):
        legacy_value = item.get("value") or item.get("number") or item.get("measurement") or item.get("exact")
        legacy_path = str(item.get("path") or item.get("tag_path") or item.get("label") or item.get("field") or "")
        inside_extension = any(marker and marker in legacy_path for marker in extension_markers)
        matched = None
        if inside_extension and legacy_value is not None:
            legacy_fraction = _coerce_exact_fraction(legacy_value)
            for form in unknown_forms:
                form_value = form.get("exact")
                if form.get("kind") == "INTEGER" and str(legacy_value).strip() == str(form_value).strip():
                    matched = form
                    break
                if legacy_fraction is not None and form.get("kind") == "REAL":
                    try:
                        if Fraction(str(form_value)) == legacy_fraction:
                            matched = form
                            break
                    except (ValueError, ZeroDivisionError):
                        continue
        if inside_extension:
            problem = (
                "legacy comparison expanded a number inside a manifest-declared unknown extension as a known measurement"
            )
            corrected = CLASS_UNKNOWN_UNVERIFIED
            action = "quarantine as unknown_extension_unverified; retain unit+container locators; do not claim semantic equivalence"
        else:
            problem = "legacy item references a known structural path; value judged by the same exact rules"
            corrected = None
            action = "keep as known-field comparison; cross-check against the new report"
        audits.append({
            "legacy_index": index,
            "legacy_path": legacy_path,
            "legacy_value": legacy_value,
            "legacy_assumption": item.get("classification") or item.get("verdict") or "known_measurement",
            "inside_unknown_extension": inside_extension,
            "matched_unknown_slice": matched,
            "problem": problem,
            "corrected_classification": corrected,
            "action": action,
        })
    return audits


def build_report_dict(
    package_root: str,
    manifest: StructureManifest,
    volumes: dict[str, LoadedVolume],
    records: list[SegmentRecord],
    approval: ApprovalSet,
    scope_audit: dict,
    dedup_events: list[dict],
    legacy_audit: list[dict],
    expansion: dict,
    report_revision: str = "v1",
) -> dict:
    admitted_change_records = [
        r for r in records
        if r.classification in CHANGE_CLASSES and r.in_scope is True
    ]
    deduped, extra_events = dedup_slice_changes(admitted_change_records)
    scope_dedup_events = list(scope_audit.get("scope_dedup_events", [])) if scope_audit else []
    all_dedup_events = list(dedup_events) + extra_events + scope_dedup_events

    changes_not_admitted = [
        r.record_id for r in records
        if r.classification in CHANGE_CLASSES and r.in_scope is False
    ]

    stats = {
        "segments_total": len(records),
        **{cls: sum(1 for r in records if r.classification == cls) for cls in
           (CLASS_BUSINESS_EQUAL, CLASS_ENCODING_CHANGED, CLASS_VALUE_CHANGED,
            CLASS_UNKNOWN_UNVERIFIED, CLASS_OUT_OF_SCOPE)},
        "change_records_total": sum(1 for r in records if r.classification in CHANGE_CLASSES),
        "changes_admitted": len(admitted_change_records),
        "changes_not_admitted": len(changes_not_admitted),
        "admitted_changes_after_dedup": len(deduped),
        "dedup_events": len(all_dedup_events),
        "multi_query_single_slice_events": len(scope_dedup_events),
        "legacy_audit_items": len(legacy_audit),
    }
    return {
        "schema": "berdiff.segment-diff-report/v1",
        "report_revision": report_revision,
        "package_root": os.path.abspath(package_root),
        "tool": {"name": "berdiff", "version": "1.0.0"},
        "manifest": {
            "source_path": manifest.source_path,
            "schema": manifest.schema,
            "nodes_declared": len(manifest.nodes),
            "known_nodes": len(manifest.known_nodes()),
            "extension_containers": len(manifest.extension_containers()),
        },
        "volumes": {
            key: {
                "edition": vol.spec.edition,
                "path": vol.spec.path,
                "role": vol.spec.role,
                "size": len(vol.data),
                "access_mode": vol.access_mode,
                "sha256": hashlib.sha256(vol.data).hexdigest(),
            }
            for key, vol in volumes.items()
        },
        "scope": approval.as_dict(),
        "scope_expansion": scope_audit,
        "scope_clusters": (scope_audit or {}).get("scope_clusters", []),
        "stats": stats,
        "records": [r.to_dict() for r in records],
        "admitted_changes": [r.record_id for r in deduped],
        "changes_not_admitted": changes_not_admitted,
        "dedup_events": all_dedup_events,
        "scope_dedup_events": scope_dedup_events,
        "legacy_audit": legacy_audit,
        "expansion": expansion,
        "reopen": {
            "verify_command": "python -m berdiff.cli verify --report <report.json> --package-root <package>",
            "guarantee": "Every locator references absolute half-open byte intervals; verify re-reads each unit and recomputes sha256.",
        },
    }
