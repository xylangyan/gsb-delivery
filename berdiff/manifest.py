"""Structural manifest loading and package discovery.

The task's manifest is described only by its contract (tag paths with
INTEGER / REAL / OCTET STRING typing and nodes that permit unknown
extensions).  This module accepts the workbench's native manifest schema and
several common shape variants so the same engine can be pointed at a frozen
question package without a forced migration.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Optional

from .ber import TLV, Tag, UNIVERSAL_NAMES

TYPE_ALIASES = {
    "INTEGER": "INTEGER",
    "INT": "INTEGER",
    "BER INTEGER": "INTEGER",
    "REAL": "REAL",
    "FLOAT": "REAL",
    "DOUBLE": "REAL",
    "OCTET STRING": "OCTET_STRING",
    "OCTET_STRING": "OCTET_STRING",
    "OCTET": "OCTET_STRING",
    "BYTE STRING": "OCTET_STRING",
    "BYTESTRING": "OCTET_STRING",
    "OCTETS": "OCTET_STRING",
}

UNIVERSAL_BY_NAME = {name.upper().replace(" ", "_"): number for number, name in UNIVERSAL_NAMES.items()}
UNIVERSAL_BY_NAME.update({name.upper().replace(" ", ""): number for number, name in UNIVERSAL_NAMES.items()})


def normalize_type(value: Any) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip().upper()
    return TYPE_ALIASES.get(text, TYPE_ALIASES.get(text.replace("-", "_"), text or None))


@dataclass
class ManifestNode:
    path: str
    node_type: Optional[str] = None
    tag_spec: Optional[str] = None
    label: Optional[str] = None
    allow_unknown_extensions: bool = False
    match: str = "ordinal"  # "ordinal" | "key"
    key_path: Optional[str] = None
    node_id: Optional[str] = None
    raw: dict = field(default_factory=dict)

    @property
    def is_known_typed(self) -> bool:
        return self.node_type in ("INTEGER", "REAL", "OCTET_STRING")


@dataclass
class VolumeSpec:
    key: str
    path: str
    edition: str
    role: str = "working"
    sha256: Optional[str] = None
    size: Optional[int] = None


@dataclass
class StructureManifest:
    schema: str
    nodes: list[ManifestNode]
    volumes: dict[str, VolumeSpec]
    source_path: Optional[str] = None
    raw: dict = field(default_factory=dict)

    def known_nodes(self) -> list[ManifestNode]:
        return [n for n in self.nodes if n.node_type in ("INTEGER", "REAL", "OCTET_STRING")]

    def extension_containers(self) -> list[ManifestNode]:
        return [n for n in self.nodes if n.allow_unknown_extensions]


@dataclass
class PackageLayout:
    root: str
    manifest_path: Optional[str] = None
    manifest: Optional[StructureManifest] = None
    volume_files: list[str] = field(default_factory=list)
    query_files: list[str] = field(default_factory=list)
    approval_files: list[str] = field(default_factory=list)
    signature_files: list[str] = field(default_factory=list)
    late_signature_files: list[str] = field(default_factory=list)
    legacy_report_files: list[str] = field(default_factory=list)
    other_json: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _read_json(path: str) -> Any:
    if path.lower().endswith((".yaml", ".yml")):
        try:
            import yaml  # type: ignore
        except ImportError as exc:  # pragma: no cover
            raise ValueError(f"YAML manifest {path} needs PyYAML (`pip install pyyaml`)") from exc
        with open(path, "r", encoding="utf-8") as handle:
            return yaml.safe_load(handle)
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def _as_list_of_dicts(value: Any) -> list[dict]:
    if isinstance(value, list):
        return [v for v in value if isinstance(v, dict)]
    if isinstance(value, dict):
        for key in ("nodes", "tag_paths", "fields", "entries", "items", "paths", "declarations"):
            if key in value and isinstance(value[key], list):
                return [v for v in value[key] if isinstance(v, dict)]
    return []


def _first_present(node: dict, keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in node and node[key] is not None:
            return node[key]
    return None


def parse_manifest_document(doc: Any, source_path: Optional[str] = None, base_dir: Optional[str] = None) -> StructureManifest:
    if isinstance(doc, list):
        doc = {"nodes": doc}
    if not isinstance(doc, dict):
        raise ValueError("manifest document must be a JSON object or list")

    raw_nodes = _as_list_of_dicts(doc)
    nodes: list[ManifestNode] = []
    for index, item in enumerate(raw_nodes):
        path = _first_present(item, ("path", "tag_path", "location", "selector", "json_path", "x_path"))
        if path is None:
            continue
        node_type = normalize_type(_first_present(item, ("type", "value_type", "datatype", "data_type", "kind", "class", "asn1_type")))
        tag_spec = _first_present(item, ("tag", "tag_id", "tag_hex", "identifier"))
        allow = bool(_first_present(item, (
            "allow_unknown_extensions", "unknown_extensions_allowed", "allow_unknown",
            "unknown_extension", "extensible", "allows_unknown_extensions", "permit_unknown",
        )))
        match = str(_first_present(item, ("match", "matching", "pair_by")) or "ordinal").lower()
        key_path = _first_present(item, ("key_path", "key", "match_key"))
        nodes.append(ManifestNode(
            path=str(path),
            node_type=node_type,
            tag_spec=str(tag_spec) if tag_spec is not None else None,
            label=_first_present(item, ("label", "name", "description", "field")),
            allow_unknown_extensions=allow,
            match=match if match in ("ordinal", "key") else "ordinal",
            key_path=str(key_path) if key_path else None,
            node_id=str(_first_present(item, ("id", "node_id", "field_id")) or f"node-{index}"),
            raw=item,
        ))

    volumes: dict[str, VolumeSpec] = {}
    raw_volumes = doc.get("volumes")
    if isinstance(raw_volumes, dict):
        for key, spec in raw_volumes.items():
            if isinstance(spec, str):
                spec = {"path": spec}
            if not isinstance(spec, dict):
                continue
            rel = str(_first_present(spec, ("path", "file", "filename", "location")) or "")
            volumes[key] = VolumeSpec(
                key=key,
                path=_resolve_relative(base_dir, rel),
                edition=str(_first_present(spec, ("edition", "version", "revision", "edition_id")) or key),
                role=str(_first_present(spec, ("role", "kind")) or "working"),
            )
    elif isinstance(raw_volumes, list):
        for index, spec in enumerate(raw_volumes):
            if isinstance(spec, str):
                spec = {"path": spec}
            key = str(_first_present(spec, ("key", "id", "name")) or ("A" if index == 0 else "B"))
            rel = str(_first_present(spec, ("path", "file", "filename", "location")) or "")
            volumes[key] = VolumeSpec(
                key=key,
                path=_resolve_relative(base_dir, rel),
                edition=str(_first_present(spec, ("edition", "version", "revision")) or key),
                role=str(_first_present(spec, ("role", "kind")) or "working"),
            )

    schema = str(doc.get("schema") or doc.get("$schema") or "berdiff.structure-manifest/unknown")
    return StructureManifest(schema=schema, nodes=nodes, volumes=volumes, source_path=source_path, raw=doc)


def _resolve_relative(base_dir: Optional[str], rel: str) -> str:
    if not rel:
        return rel
    if os.path.isabs(rel) or base_dir is None:
        return rel
    return os.path.normpath(os.path.join(base_dir, rel))


MANIFEST_NAME_HINTS = ("manifest", "structure", "schema", "tag-path", "tagpath", "fields")
QUERY_NAME_HINTS = ("quer", "query", "request", "work-order", "workorder", "ticket")
APPROVAL_NAME_HINTS = ("approval", "approve", "sign-off", "signoff", "grant", "authorization", "consent")
SIGNATURE_NAME_HINTS = ("signature", "signed", "signer", "signing", "sign")
LATE_NAME_HINTS = ("late", "correction", "correct", "amend", "amendment", "re-sign", "resign", "supplement", "appendix", "addendum")
LEGACY_NAME_HINTS = ("old", "legacy", "previous", "prior", "original-comparison", "baseline-report", "former")
VOLUME_SUFFIXES = (".ber", ".der", ".ber.bin", ".bin", ".tlv")


def discover_package(root: str) -> PackageLayout:
    """Walk a question package root and classify its files by role."""
    layout = PackageLayout(root=os.path.abspath(root))
    if not os.path.isdir(layout.root):
        layout.errors.append(f"package root is not a directory: {root}")
        return layout

    all_files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(layout.root):
        dirnames[:] = [d for d in dirnames if d not in (".git", ".venv", "node_modules", "__pycache__")]
        for name in filenames:
            all_files.append(os.path.join(dirpath, name))

    manifest_candidates: list[str] = []
    for path in sorted(all_files):
        low = path.lower()
        base = os.path.basename(low)
        if low.endswith(VOLUME_SUFFIXES) or _has_ber_magic_name(base):
            layout.volume_files.append(path)
        if low.endswith((".json", ".jsonl", ".yaml", ".yml")):
            if any(hint in base for hint in MANIFEST_NAME_HINTS) and "review" not in base:
                manifest_candidates.append(path)
            elif any(hint in base for hint in LATE_NAME_HINTS):
                layout.late_signature_files.append(path)
            elif any(hint in base for hint in APPROVAL_NAME_HINTS):
                layout.approval_files.append(path)
            elif any(hint in base for hint in SIGNATURE_NAME_HINTS):
                layout.signature_files.append(path)
            elif any(hint in base for hint in QUERY_NAME_HINTS):
                layout.query_files.append(path)
            elif any(hint in base for hint in LEGACY_NAME_HINTS) and (low.endswith((".md", ".json", ".txt", ".jsonl"))):
                layout.legacy_report_files.append(path)
            else:
                layout.other_json.append(path)
        elif low.endswith((".md", ".txt")) and any(hint in base for hint in LEGACY_NAME_HINTS):
            layout.legacy_report_files.append(path)

    for candidate in manifest_candidates:
        try:
            doc = _read_json(candidate)
            manifest = parse_manifest_document(doc, candidate, os.path.dirname(candidate))
            if manifest.nodes or manifest.volumes:
                layout.manifest_path = candidate
                layout.manifest = manifest
                break
        except Exception as exc:  # noqa: BLE001 - record and try next candidate
            layout.errors.append(f"manifest candidate {candidate} unreadable: {exc}")

    if layout.manifest is None and manifest_candidates:
        candidate = manifest_candidates[0]
        try:
            layout.manifest = parse_manifest_document(_read_json(candidate), candidate, os.path.dirname(candidate))
            layout.manifest_path = candidate
        except Exception as exc:  # noqa: BLE001
            layout.errors.append(f"no usable manifest: {exc}")

    return layout


def _has_ber_magic_name(base: str) -> bool:
    return base.endswith(".ber") or "volume" in base and base.endswith(".txt") is False and ("ber" in base or "der" in base)


def load_manifest(path: str) -> StructureManifest:
    doc = _read_json(path)
    return parse_manifest_document(doc, path, os.path.dirname(os.path.abspath(path)))


# ---------------------------------------------------------------------------
# Structural path resolution
# ---------------------------------------------------------------------------


@dataclass
class SegmentMatcher:
    tag_number: Optional[int] = None
    tag_class: Optional[int] = None
    universal_name: Optional[str] = None
    occurrence: Any = 0  # int, or "*"

    def matches(self, tag: Tag) -> bool:
        if self.universal_name is not None:
            if tag.cls != 0 or tag.universal_name is None:
                return False
            return tag.universal_name.upper().replace(" ", "_") == self.universal_name or tag.universal_name.upper().replace(" ", "") == self.universal_name
        if self.tag_number is not None and tag.number != self.tag_number:
            return False
        if self.tag_class is not None and tag.cls != self.tag_class:
            return False
        return True


def parse_path_segment(segment: str) -> SegmentMatcher:
    seg = segment.strip()
    occurrence: Any = 0
    if "[*]" in seg:
        occurrence = "*"
        seg = seg.replace("[*]", "")
    elif "[" in seg and seg.endswith("]"):
        inside = seg[seg.index("[") + 1:-1]
        seg = seg[:seg.index("[")]
        occurrence = int(inside) if inside.isdigit() else "*"
    if "#" in seg:
        head, occ = seg.rsplit("#", 1)
        seg = head
        if occ == "*":
            occurrence = "*"
        elif occ.isdigit():
            occurrence = int(occ)

    if seg.startswith("U:"):
        parts = seg.split(":")
        number = int(parts[1])
        name = UNIVERSAL_NAMES.get(number)
        return SegmentMatcher(tag_number=number, tag_class=0, universal_name=name.upper().replace(" ", "_") if name else None, occurrence=occurrence)
    if seg.startswith(("C:", "A:", "P:")):
        class_letter, number_text = seg.split(":", 1)
        cls = {"U": 0, "A": 1, "C": 2, "P": 3}[class_letter]
        number = int(number_text.split(":")[0])
        return SegmentMatcher(tag_number=number, tag_class=cls, occurrence=occurrence)
    if seg.lower().startswith(("ctx[", "context[", "c[")):
        digits = "".join(ch for ch in seg if ch.isdigit())
        return SegmentMatcher(tag_number=int(digits), tag_class=2, occurrence=occurrence)
    if seg.startswith("0x") or seg.startswith("0X"):
        byte = int(seg, 16)
        return SegmentMatcher(tag_number=byte & 0x1F if (byte & 0x1F) != 0x1F else None,
                              tag_class=byte >> 6, occurrence=occurrence)
    normalized = seg.upper().replace(" ", "_").replace("-", "_")
    if normalized in UNIVERSAL_BY_NAME:
        number = UNIVERSAL_BY_NAME[normalized]
        name = UNIVERSAL_NAMES[number]
        return SegmentMatcher(tag_number=number, tag_class=0,
                              universal_name=name.upper().replace(" ", "_"), occurrence=occurrence)
    if seg.isdigit():
        return SegmentMatcher(tag_number=int(seg), occurrence=occurrence)
    raise ValueError(f"cannot parse manifest path segment: {segment!r}")


def parse_path(path: str) -> list[SegmentMatcher]:
    return [parse_path_segment(part) for part in path.strip("/").split("/") if part]


def resolve_path(roots: list[TLV], path: str) -> list[TLV]:
    """Resolve a manifest structural path against a parsed TLV forest."""
    matchers = parse_path(path)
    current: list[TLV] = roots
    for depth, matcher in enumerate(matchers):
        nxt: list[TLV] = []
        if depth == 0:
            candidates = list(roots)
        else:
            candidates = []
            for node in current:
                if node.children:
                    candidates.extend(node.children)
        matched = [c for c in candidates if matcher.matches(c.tag)]
        if matcher.occurrence == "*":
            nxt.extend(matched)
        else:
            idx = int(matcher.occurrence)
            if idx < len(matched):
                nxt.append(matched[idx])
        current = nxt
        if not current:
            break
    return current


def node_covers_path(node: TLV, path: str) -> bool:
    """True if ``path`` resolves to ``node`` or one of its descendants."""
    return bool(resolve_path([node], path))
