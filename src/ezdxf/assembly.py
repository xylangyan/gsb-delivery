# Copyright (c) 2024, Manfred Moitzi
# License: MIT License
"""Page-local DXF assembly handover with group fidelity and an archive.

This module implements the assembly handover workflow for DXF drawings. A
handover copies a small source selection (entities and source groups) into one
layout (a page) of a target drawing. The rules are:

- Each source member is copied at most once per target page. A member already
  delivered by a previous handover on the same page is reused by its recorded
  DXF handle.
- Every source group is rebuilt as an independent target group. Member order is
  preserved and the forward GROUP pointers and the member reactor back links
  point only to objects on the same page.
- Pre-existing groups with the same name and pre-existing entities with the
  same appearance are never merged into a handover. Identity comes from the
  archive handle map, not from names or geometry.
- The archive (the "archive room") stores one immutable manifest and one full
  DXF snapshot per delivered page version. A damaged page can be restored to
  its last error-free version, and a later re-delivery reports only the added
  handles.
- A session keeps the open target document and the page index in memory.
  Repeated assemblies on the same page do not re-read the target file.

The module uses only the public ezdxf API and the internal copy and importer
helpers that ship with the package.
"""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import logging
import re
import shutil
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Optional, Union, cast

import ezdxf
from ezdxf.addons.importer import Importer
from ezdxf.entities.dxfgroups import DXFGroup
from ezdxf.lldxf.const import DXFError

if TYPE_CHECKING:
    from ezdxf.document import Drawing
    from ezdxf.entities import DXFEntity, DXFGraphic
    from ezdxf.layouts import BaseLayout, Layout

__all__ = [
    "MANIFEST_FORMAT",
    "HandoverError",
    "HandoverIntegrityError",
    "PageNotFoundError",
    "MemberBinding",
    "GroupBinding",
    "HandoverManifest",
    "PageAuditReport",
    "HandoverArchive",
    "HandoverSelection",
    "AssemblySession",
    "AssembleResult",
    "select_source",
    "handover",
    "audit_handover_file",
    "page_key_of",
    "group_name_of",
    "entity_fingerprint",
]

logger = logging.getLogger("ezdxf.assembly")

MANIFEST_FORMAT = "gsb1109-handover-manifest/1"
LEDGER_FORMAT = "gsb1109-handover-ledger/1"
GROUP_NAME_SUFFIX = "__HO"
_SAFE_PAGE_RE = re.compile(r"[^0-9A-Za-z一-鿿._-]+")


class HandoverError(DXFError):
    """Base class for assembly handover errors."""


class HandoverIntegrityError(HandoverError):
    """A handover result fails the page-local link and membership checks."""


class PageNotFoundError(HandoverError):
    """The requested target layout does not exist and creation is disabled."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def page_key_of(page: str) -> str:
    """Convert a layout name to a safe file-system key."""
    key = _SAFE_PAGE_RE.sub("_", str(page)).strip("._")
    return key or "page"


def group_name_of(doc: "Drawing", group: "DXFGroup") -> Optional[str]:
    """Return the dictionary key (group name) of a GROUP in `doc`."""
    group_handle = group.dxf.handle
    for name, candidate in doc.groups:
        if candidate.dxf.handle == group_handle:
            return str(name)
    return None


def source_id_of(entity: "DXFEntity") -> str:
    """Stable identity of the source document that owns `entity`."""
    doc = getattr(entity, "doc", None)
    filename = getattr(doc, "filename", None) if doc is not None else None
    if filename:
        try:
            return str(Path(filename).resolve())
        except OSError:
            return str(filename)
    return f"memory:{id(doc)}"


def entity_fingerprint(entity: "DXFEntity") -> str:
    """Content fingerprint used as auxiliary evidence, never as identity."""
    parts: list[str] = [entity.dxftype()]
    try:
        attribs = entity.dxf.all_existing_dxf_attribs()
    except Exception:
        attribs = {}
    for key in sorted(attribs):
        if key in ("handle", "owner"):
            continue
        value = attribs[key]
        parts.append(f"{key}={value!r}")
    digest = hashlib.sha1("|".join(parts).encode("utf-8", errors="replace"))
    return digest.hexdigest()[:16]


@dataclasses.dataclass
class MemberBinding:
    """One source member to target entity binding, ordered inside a group."""

    source_id: str
    source_handle: str
    target_handle: str
    dxftype: str
    layer: str = "0"
    fingerprint: str = ""
    reused: bool = False

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MemberBinding":
        return cls(
            source_id=data["source_id"],
            source_handle=data["source_handle"],
            target_handle=data["target_handle"],
            dxftype=data["dxftype"],
            layer=data.get("layer", "0"),
            fingerprint=data.get("fingerprint", ""),
            reused=bool(data.get("reused", False)),
        )


@dataclasses.dataclass
class GroupBinding:
    """One rebuilt target group and its ordered member bindings."""

    page: str
    source_name: Optional[str]
    source_handle: str
    target_name: str
    target_handle: str
    members: list[MemberBinding] = dataclasses.field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "source_name": self.source_name,
            "source_handle": self.source_handle,
            "target_name": self.target_name,
            "target_handle": self.target_handle,
            "members": [m.to_dict() for m in self.members],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "GroupBinding":
        return cls(
            page=data["page"],
            source_name=data.get("source_name"),
            source_handle=data["source_handle"],
            target_name=data["target_name"],
            target_handle=data["target_handle"],
            members=[MemberBinding.from_dict(m) for m in data.get("members", [])],
        )


@dataclasses.dataclass
class HandoverManifest:
    """Immutable record of one page version and its cumulative bindings."""

    format: str
    page: str
    page_key: str
    version: int
    delivery_id: str
    created_at: str
    source_id: str
    source_path: Optional[str]
    parent_version: Optional[int]
    groups: list[GroupBinding] = dataclasses.field(default_factory=list)
    members: list[MemberBinding] = dataclasses.field(default_factory=list)
    snapshot: Optional[str] = None
    audit_ok: bool = True
    audit_errors: list[str] = dataclasses.field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "page": self.page,
            "page_key": self.page_key,
            "version": self.version,
            "delivery_id": self.delivery_id,
            "created_at": self.created_at,
            "source_id": self.source_id,
            "source_path": self.source_path,
            "parent_version": self.parent_version,
            "snapshot": self.snapshot,
            "audit_ok": self.audit_ok,
            "audit_errors": self.audit_errors,
            "groups": [g.to_dict() for g in self.groups],
            "members": [m.to_dict() for m in self.members],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "HandoverManifest":
        return cls(
            format=data.get("format", MANIFEST_FORMAT),
            page=data["page"],
            page_key=data["page_key"],
            version=data["version"],
            delivery_id=data["delivery_id"],
            created_at=data["created_at"],
            source_id=data.get("source_id", ""),
            source_path=data.get("source_path"),
            parent_version=data.get("parent_version"),
            snapshot=data.get("snapshot"),
            audit_ok=data.get("audit_ok", True),
            audit_errors=list(data.get("audit_errors", [])),
            groups=[GroupBinding.from_dict(g) for g in data.get("groups", [])],
            members=[MemberBinding.from_dict(m) for m in data.get("members", [])],
        )

    def member_index(self) -> dict[tuple[str, str], str]:
        """Map ``(source_id, source_handle)`` to the current target handle."""
        index: dict[tuple[str, str], str] = {}
        for member in self.members:
            index[(member.source_id, member.source_handle)] = member.target_handle
        return index


@dataclasses.dataclass
class PageAuditReport:
    """Result of the page-local link and membership checks."""

    page: str
    ok: bool
    errors: list[str] = dataclasses.field(default_factory=list)
    checked_groups: int = 0
    checked_members: int = 0

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class AssembleResult:
    """Outcome of one :meth:`AssemblySession.assemble` call."""

    delivery_id: str
    page: str
    version: int
    new_members: list[MemberBinding]
    reused_members: list[MemberBinding]
    group_bindings: list[GroupBinding]
    manifest: HandoverManifest
    audit: PageAuditReport
    target_path: Optional[Path]
    elapsed: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "delivery_id": self.delivery_id,
            "page": self.page,
            "version": self.version,
            "new_members": [m.to_dict() for m in self.new_members],
            "reused_members": [m.to_dict() for m in self.reused_members],
            "groups": [g.to_dict() for g in self.group_bindings],
            "manifest": self.manifest.to_dict(),
            "audit": self.audit.to_dict(),
            "target_path": str(self.target_path) if self.target_path else None,
            "elapsed": self.elapsed,
        }


class HandoverArchive:
    """Directory-backed archive room for page versions and DXF snapshots.

    The directory layout is::

        <root>/ledger.json
        <root>/events.jsonl
        <root>/pages/<page_key>/manifest_v001.json ...
        <root>/snapshots/<page_key>_v001.dxf ...
        <root>/restored/<page_key>_v001.dxf

    Manifests and snapshots are immutable. Restoring a page copies the
    snapshot of a recorded version into ``restored/`` and records an event.
    """

    def __init__(self, root: Union[str, Path]):
        self.root = Path(root)
        self.pages_dir = self.root / "pages"
        self.snapshots_dir = self.root / "snapshots"
        self.restored_dir = self.root / "restored"
        self.ledger_path = self.root / "ledger.json"
        self.events_path = self.root / "events.jsonl"

    @classmethod
    def create(cls, root: Union[str, Path]) -> "HandoverArchive":
        archive = cls(root)
        archive.ensure()
        return archive

    @classmethod
    def open(cls, root: Union[str, Path]) -> "HandoverArchive":
        archive = cls(root)
        if not archive.ledger_path.exists():
            archive.ensure()
        return archive

    def ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.pages_dir.mkdir(parents=True, exist_ok=True)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)
        self.restored_dir.mkdir(parents=True, exist_ok=True)
        if not self.ledger_path.exists():
            self._write_ledger(
                {
                    "format": LEDGER_FORMAT,
                    "created_at": now_iso(),
                    "target": None,
                    "pages": {},
                }
            )
        if not self.events_path.exists():
            self.events_path.touch()

    def _read_ledger(self) -> dict[str, Any]:
        try:
            return json.loads(self.ledger_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"format": LEDGER_FORMAT, "pages": {}}

    def _write_ledger(self, ledger: dict[str, Any]) -> None:
        tmp = self.ledger_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(ledger, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        tmp.replace(self.ledger_path)

    def append_event(self, kind: str, **data: Any) -> None:
        self.ensure()
        event = {"at": now_iso(), "kind": kind, **data}
        with self.events_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")

    def set_target(self, target_path: Union[str, Path, None]) -> None:
        ledger = self._read_ledger()
        ledger["target"] = str(Path(target_path).resolve()) if target_path else None
        self._write_ledger(ledger)

    def page_dir(self, page: str) -> Path:
        path = self.pages_dir / page_key_of(page)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def manifest_path(self, page: str, version: int) -> Path:
        return self.page_dir(page) / f"manifest_v{version:03d}.json"

    def versions(self, page: str) -> list[int]:
        directory = self.pages_dir / page_key_of(page)
        if not directory.exists():
            return []
        versions = []
        for path in directory.glob("manifest_v*.json"):
            match = re.match(r"manifest_v(\d+)\.json$", path.name)
            if match:
                versions.append(int(match.group(1)))
        return sorted(versions)

    def latest_manifest(self, page: str) -> Optional[HandoverManifest]:
        ledger = self._read_ledger()
        entry = ledger.get("pages", {}).get(page_key_of(page))
        version: Optional[int] = None
        if entry:
            version = entry.get("current_version")
        if version is None:
            versions = self.versions(page)
            version = versions[-1] if versions else None
        if version is None:
            return None
        path = self.manifest_path(page, version)
        if not path.exists():
            return None
        return HandoverManifest.from_dict(json.loads(path.read_text(encoding="utf-8")))

    def ledger_pages(self) -> list[str]:
        ledger = self._read_ledger()
        return list(ledger.get("pages", {}).keys())

    def commit(self, manifest: HandoverManifest) -> Path:
        """Persist a manifest and advance the page version pointer."""
        self.ensure()
        path = self.manifest_path(manifest.page, manifest.version)
        path.write_text(
            json.dumps(manifest.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        ledger = self._read_ledger()
        pages = ledger.setdefault("pages", {})
        pages[manifest.page_key] = {
            "page": manifest.page,
            "current_version": manifest.version,
            "current_manifest": str(path.relative_to(self.root)),
            "current_snapshot": manifest.snapshot,
            "updated_at": manifest.created_at,
            "delivery_id": manifest.delivery_id,
        }
        self._write_ledger(ledger)
        self.append_event(
            "commit",
            page=manifest.page,
            page_key=manifest.page_key,
            version=manifest.version,
            delivery_id=manifest.delivery_id,
            groups=len(manifest.groups),
            members=len(manifest.members),
            snapshot=manifest.snapshot,
            audit_ok=manifest.audit_ok,
        )
        return path

    def restore_page(
        self,
        page: str,
        version: Optional[int] = None,
        destination: Union[str, Path, None] = None,
    ) -> Path:
        """Copy the archived good snapshot of `page` to a restore path.

        The version defaults to the current ledger version. The restored DXF
        contains only link structures that were accepted by the reopen audit
        when that version was committed.
        """
        manifest = self.latest_manifest(page)
        if version is not None:
            path = self.manifest_path(page, version)
            if not path.exists():
                raise HandoverError(
                    f"No archived manifest for page {page!r} version {version}"
                )
            manifest = HandoverManifest.from_dict(
                json.loads(path.read_text(encoding="utf-8"))
            )
        if manifest is None or not manifest.snapshot:
            raise HandoverError(f"No archived snapshot for page {page!r}")
        snapshot = self.root / manifest.snapshot
        if not snapshot.exists():
            raise HandoverError(f"Archived snapshot is missing: {snapshot}")
        if destination is None:
            destination = (
                self.restored_dir / f"{page_key_of(page)}_v{manifest.version:03d}.dxf"
            )
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(snapshot, destination)
        self.append_event(
            "restore",
            page=page,
            version=manifest.version,
            snapshot=str(snapshot.relative_to(self.root)),
            destination=str(destination),
        )
        return destination


class HandoverSelection:
    """A source selection: explicit entities plus source groups."""

    def __init__(
        self,
        entities: Optional[Iterable["DXFEntity"]] = None,
        groups: Optional[Iterable["DXFGroup"]] = None,
    ):
        self.entities: list[DXFEntity] = list(entities or [])
        self.groups: list[DXFGroup] = list(groups or [])

    def group_members(self) -> list["DXFEntity"]:
        members: list[DXFEntity] = []
        seen: set[str] = set()
        for group in self.groups:
            for entity in group:
                handle = entity.dxf.handle
                if handle not in seen:
                    seen.add(handle)
                    members.append(entity)
        return members


def select_source(
    source: Union[str, Path, "Drawing"],
    *,
    group_names: Iterable[str] = (),
    entity_handles: Iterable[str] = (),
) -> HandoverSelection:
    """Build a :class:`HandoverSelection` from a source drawing.

    Args:
        source: source DXF path or ``ezdxf`` Drawing.
        group_names: names of source groups to include. Each group contributes
            its ordered members.
        entity_handles: handles of additional source entities to include.

    Raises:
        HandoverError: a named group or handle does not exist.
    """
    doc = _as_doc(source)
    groups: list[DXFGroup] = []
    for name in group_names:
        group = doc.groups.get(name)
        if group is None:
            raise HandoverError(f"Source group {name!r} does not exist")
        groups.append(group)
    entities: list[DXFEntity] = []
    for handle in entity_handles:
        entity = doc.entitydb.get(handle)
        if entity is None or not entity.is_alive:
            raise HandoverError(f"Source entity handle {handle!r} does not exist")
        entities.append(entity)
    return HandoverSelection(entities=entities, groups=groups)


def _as_doc(source: Union[str, Path, "Drawing"]) -> "Drawing":
    if hasattr(source, "modelspace") and hasattr(source, "entitydb"):
        return source  # type: ignore[return-value]
    return ezdxf.readfile(str(source))


def check_manifest_in_doc(
    doc: "Drawing", manifest: HandoverManifest
) -> PageAuditReport:
    """Check a committed manifest against a (usually reopened) document."""
    errors: list[str] = []
    checked_groups = 0
    checked_members = 0
    try:
        layout = doc.layouts.get(manifest.page)
    except Exception as exc:  # layout missing
        return PageAuditReport(
            page=manifest.page, ok=False, errors=[f"layout missing: {exc}"]
        )
    page_owner = layout.block_record.dxf.handle
    db = doc.entitydb

    for binding in manifest.groups:
        checked_groups += 1
        group = db.get(binding.target_handle)
        if not isinstance(group, DXFGroup) or not group.is_alive:
            errors.append(
                f"group {binding.target_name} handle {binding.target_handle} "
                "missing after reopen"
            )
            continue
        actual_order = [entity.dxf.handle for entity in group]
        expected_order = [m.target_handle for m in binding.members]
        if actual_order != expected_order:
            errors.append(
                f"group {binding.target_name} ({binding.target_handle}) order "
                f"mismatch: expected {expected_order}, got {actual_order}"
            )
        group_handle = binding.target_handle
        for member in binding.members:
            checked_members += 1
            entity = db.get(member.target_handle)
            if entity is None or not entity.is_alive:
                errors.append(
                    f"member {member.target_handle} of group "
                    f"{binding.target_name} missing after reopen"
                )
                continue
            if entity.dxf.owner != page_owner:
                errors.append(
                    f"member {member.target_handle} ({entity.dxftype()}) is "
                    f"owned by layout {entity.dxf.owner}, expected page "
                    f"{page_owner}"
                )
            reactors = getattr(entity, "reactors", None)
            if reactors is None or group_handle not in reactors:
                errors.append(
                    f"member {member.target_handle} lacks back reactor to "
                    f"group {group_handle}"
                )
            for reactor_handle in _reactor_handles(entity):
                target = db.get(reactor_handle)
                if target is None or not target.is_alive:
                    errors.append(
                        f"member {member.target_handle} has dangling reactor "
                        f"{reactor_handle}"
                    )
                elif isinstance(target, DXFGroup):
                    owners = {member_entity.dxf.owner for member_entity in target}
                    if len(owners) > 1:
                        errors.append(
                            f"reactor group {reactor_handle} of member "
                            f"{member.target_handle} spans multiple layouts"
                        )
                    elif owners and page_owner not in owners:
                        errors.append(
                            f"member {member.target_handle} links back to "
                            f"group {reactor_handle} on another page "
                            f"(owner {next(iter(owners))})"
                        )
        # Forward pointers exported as 340 tags must match the ordered data.
        exported = list(group.handles())
        if exported != expected_order:
            errors.append(
                f"group {binding.target_name} exported 340 order mismatch: "
                f"{exported} != {expected_order}"
            )
    return PageAuditReport(
        page=manifest.page,
        ok=not errors,
        errors=errors,
        checked_groups=checked_groups,
        checked_members=checked_members,
    )


def _reactor_handles(entity: "DXFEntity") -> list[str]:
    reactors = getattr(entity, "reactors", None)
    if reactors is None:
        return []
    handles = getattr(reactors, "handles", None)
    if callable(handles):
        try:
            return list(handles())
        except TypeError:
            pass
    try:
        return list(reactors)
    except TypeError:
        return []


def audit_handover_file(
    dxf_path: Union[str, Path],
    archive_dir: Union[str, Path, None] = None,
) -> dict[str, Any]:
    """Reopen a DXF file and run the ezdxf audit plus manifest checks.

    Returns a JSON-serializable report. When `archive_dir` is given, every
    current page manifest in the archive is checked against the reopened
    document.
    """
    path = Path(dxf_path)
    doc = ezdxf.readfile(str(path))
    auditor = doc.audit()
    report: dict[str, Any] = {
        "dxf": str(path),
        "audit_error_count": len(auditor.errors),
        "audit_fix_count": len(auditor.fixes),
        "audit_errors": [
            {"code": getattr(e, "code", None), "message": e.message}
            for e in auditor.errors
        ],
        "pages": {},
        "cross_layout_groups": [],
        "dangling_reactors": [],
        "cross_page_reactors": [],
    }
    for group in doc.groups.groups():
        owners = {entity.dxf.owner for entity in group}
        if len(owners) > 1:
            report["cross_layout_groups"].append(
                {"handle": group.dxf.handle, "name": group_name_of(doc, group)}
            )
    for entity in doc.entitydb.values():
        if not entity.is_alive or entity.dxftype() == "GROUP":
            continue
        for reactor_handle in _reactor_handles(entity):
            target = doc.entitydb.get(reactor_handle)
            if target is None or not target.is_alive:
                report["dangling_reactors"].append(
                    {"entity": entity.dxf.handle, "reactor": reactor_handle}
                )
            elif isinstance(target, DXFGroup):
                owners = {member.dxf.owner for member in target}
                entity_owner = entity.dxf.owner
                if len(owners) > 1 or (owners and entity_owner not in owners):
                    report["cross_page_reactors"].append(
                        {
                            "entity": entity.dxf.handle,
                            "group": reactor_handle,
                            "entity_owner": entity_owner,
                            "group_owners": sorted(o for o in owners if o),
                        }
                    )
    if archive_dir is not None:
        archive = HandoverArchive.open(archive_dir)
        for page_key in archive.ledger_pages():
            ledger = archive._read_ledger()
            page_name = ledger.get("pages", {}).get(page_key, {}).get("page", page_key)
            manifest = archive.latest_manifest(page_name)
            if manifest is None:
                continue
            page_report = check_manifest_in_doc(doc, manifest)
            report["pages"][page_name] = page_report.to_dict()
    report["ok"] = (
        not report["audit_errors"]
        and not report["cross_layout_groups"]
        and not report["dangling_reactors"]
        and not report["cross_page_reactors"]
        and all(page["ok"] for page in report["pages"].values())
    )
    return report


class AssemblySession:
    """A long-lived assembly session over one target drawing.

    The target document is read once when the session opens. Repeated
    :meth:`assemble` calls reuse the document, the resource importer and the
    page identity index, so no full graph re-read occurs.
    """

    def __init__(
        self,
        doc: "Drawing",
        archive: Optional[HandoverArchive],
        target_path: Optional[Path],
    ):
        self.doc = doc
        self.archive = archive
        self.target_path = target_path
        self._indexes: dict[str, dict[tuple[str, str], str]] = {}
        self._latest: dict[str, HandoverManifest] = {}
        if archive is not None:
            for page_key in archive.ledger_pages():
                ledger = archive._read_ledger()
                page_name = (
                    ledger.get("pages", {}).get(page_key, {}).get("page", page_key)
                )
                manifest = archive.latest_manifest(page_name)
                if manifest is not None:
                    self._latest[page_name] = manifest
                    self._indexes[page_key_of(page_name)] = manifest.member_index()

    @classmethod
    def open(
        cls,
        target: Union[str, Path, "Drawing"],
        archive_dir: Union[str, Path, None] = None,
    ) -> "AssemblySession":
        if hasattr(target, "modelspace") and hasattr(target, "entitydb"):
            doc: "Drawing" = cast("Drawing", target)
            target_path: Optional[Path] = None
        else:
            target_path = Path(target)
            doc = ezdxf.readfile(str(target_path))
        archive = HandoverArchive.create(archive_dir) if archive_dir else None
        if archive is not None and target_path is not None:
            archive.set_target(target_path)
        return cls(doc, archive, target_path)

    def _page_index(self, page_name: str) -> dict[tuple[str, str], str]:
        key = page_key_of(page_name)
        if key not in self._indexes:
            self._indexes[key] = {}
        return self._indexes[key]

    def resolve_page(
        self, page: Union[str, "BaseLayout"], create_page: bool = True
    ) -> "Layout":
        if not isinstance(page, str):
            if page.doc is not self.doc:
                raise HandoverError("Layout belongs to a different document")
            return cast("Layout", page)
        try:
            return self.doc.layouts.get(page)
        except Exception:
            if not create_page:
                raise PageNotFoundError(
                    f"Target layout {page!r} does not exist; known layouts: "
                    f"{self.doc.layouts.names()}"
                )
            return self.doc.layouts.new(page)

    def _unique_group_name(self, base: Optional[str]) -> Optional[str]:
        if not base or base.startswith("*"):
            return None
        if base not in self.doc.groups:
            return base
        counter = 1
        while True:
            candidate = f"{base}{GROUP_NAME_SUFFIX}{counter:02d}"
            if candidate not in self.doc.groups:
                return candidate
            counter += 1

    def _copy_member(
        self,
        source_entity: "DXFEntity",
        page_layout: "BaseLayout",
        importer: Importer,
    ) -> "DXFEntity":
        clone = source_entity.copy()
        # Remove every handle and reactor that points into the source graph.
        clone.remove_dependencies(self.doc)
        importer._add_used_resources(source_entity)
        if source_entity.dxftype() == "INSERT":
            block_name = source_entity.dxf.get("name", "")
            if block_name:
                try:
                    new_name = importer.import_block(block_name, rename=True)
                    clone.dxf.name = new_name
                except ValueError:
                    logger.warning("Source block %r not found; INSERT kept", block_name)
        page_layout.add_entity(cast("DXFGraphic", clone))
        dxftype = clone.dxftype()
        if dxftype == "HATCH":
            clone.dxf.discard("associative")
        elif dxftype == "VIEWPORT":
            for attr in (
                "sun_handle",
                "clipping_boundary_handle",
                "ucs_handle",
                "ucs_base_handle",
                "background_handle",
                "shade_plot_handle",
                "visual_style_handle",
                "ref_vp_object_1",
                "ref_vp_object_2",
                "ref_vp_object_3",
                "ref_vp_object_4",
            ):
                clone.dxf.discard(attr)
        return clone

    def assemble(
        self,
        selection: HandoverSelection,
        page: Union[str, "BaseLayout"],
        *,
        delivery_id: Optional[str] = None,
        create_page: bool = True,
        commit: bool = True,
        snapshot: bool = True,
    ) -> AssembleResult:
        started = time.perf_counter()
        delivery_id = delivery_id or f"HO-{uuid.uuid4().hex[:12]}"
        layout = self.resolve_page(page, create_page=create_page)
        page_name = layout.name
        page_key = page_key_of(page_name)
        index = self._page_index(page_name)

        # One resource importer per distinct source document in this selection.
        importers: dict[str, Importer] = {}

        def importer_for(entity: "DXFEntity") -> Importer:
            source_doc = entity.doc
            assert source_doc is not None
            key = str(id(source_doc))
            if key not in importers:
                importers[key] = Importer(source_doc, self.doc)
            return importers[key]

        # Register all unique source members in first-appearance order.
        copy_order: list[DXFEntity] = []
        seen_keys: set[tuple[str, str]] = set()
        plans: list[tuple[DXFGroup, list[DXFEntity]]] = []

        def register(entity: "DXFEntity") -> tuple[str, str]:
            sid = source_id_of(entity)
            key = (sid, entity.dxf.handle)
            if key not in seen_keys:
                seen_keys.add(key)
                copy_order.append(entity)
            return key

        for entity in selection.entities:
            register(entity)
        for source_group in selection.groups:
            ordered = [member for member in source_group if member.is_alive]
            for member in ordered:
                register(member)
            plans.append((source_group, ordered))

        target_by_key: dict[tuple[str, str], DXFEntity] = {}
        new_members: list[MemberBinding] = []
        reused_members: list[MemberBinding] = []

        for source_entity in copy_order:
            key = register(source_entity)
            existing_handle = index.get(key)
            reused_entity: Optional[DXFEntity] = None
            if existing_handle:
                candidate = self.doc.entitydb.get(existing_handle)
                if (
                    candidate is not None
                    and candidate.is_alive
                    and candidate.dxftype() == source_entity.dxftype()
                    and candidate.dxf.owner == layout.block_record.dxf.handle
                ):
                    reused_entity = candidate
            if reused_entity is not None:
                binding = MemberBinding(
                    source_id=key[0],
                    source_handle=key[1],
                    target_handle=reused_entity.dxf.handle,
                    dxftype=reused_entity.dxftype(),
                    layer=reused_entity.get_dxf_attrib("layer", "0"),
                    fingerprint=entity_fingerprint(reused_entity),
                    reused=True,
                )
                reused_members.append(binding)
                target_by_key[key] = reused_entity
                continue
            importer = importer_for(source_entity)
            clone = self._copy_member(source_entity, layout, importer)
            binding = MemberBinding(
                source_id=key[0],
                source_handle=key[1],
                target_handle=clone.dxf.handle,
                dxftype=clone.dxftype(),
                layer=clone.get_dxf_attrib("layer", "0"),
                fingerprint=entity_fingerprint(clone),
                reused=False,
            )
            new_members.append(binding)
            target_by_key[key] = clone
            index[key] = clone.dxf.handle

        # Import required table resources and block dependencies once.
        for importer in importers.values():
            importer.finalize()

        group_bindings: list[GroupBinding] = []
        for source_group, ordered_members in plans:
            assert source_group.doc is not None
            source_name = group_name_of(source_group.doc, source_group)
            target_members: list[DXFEntity] = []
            member_bindings: list[MemberBinding] = []
            for source_member in ordered_members:
                key = (source_id_of(source_member), source_member.dxf.handle)
                target_entity = target_by_key.get(key)
                if target_entity is None:
                    raise HandoverError(
                        f"Source group {source_name!r} member "
                        f"{source_member.dxf.handle} has no target counterpart"
                    )
                target_members.append(target_entity)
                member_bindings.append(
                    MemberBinding(
                        source_id=key[0],
                        source_handle=key[1],
                        target_handle=target_entity.dxf.handle,
                        dxftype=target_entity.dxftype(),
                        layer=target_entity.get_dxf_attrib("layer", "0"),
                        fingerprint=entity_fingerprint(target_entity),
                        reused=any(
                            m.target_handle == target_entity.dxf.handle and m.reused
                            for m in reused_members
                        ),
                    )
                )
            target_name = self._unique_group_name(source_name)
            target_group = self.doc.groups.new(
                target_name,
                description=source_group.dxf.get("description", ""),
                selectable=bool(source_group.dxf.get("selectable", 1)),
            )
            if target_name is None:
                target_name = group_name_of(self.doc, target_group)
            target_group.set_data(target_members)
            group_bindings.append(
                GroupBinding(
                    page=page_name,
                    source_name=source_name,
                    source_handle=source_group.dxf.handle,
                    target_name=str(target_name),
                    target_handle=target_group.dxf.handle,
                    members=member_bindings,
                )
            )

        # Page-local integrity check before the delivery is accepted.
        provisional = HandoverManifest(
            format=MANIFEST_FORMAT,
            page=page_name,
            page_key=page_key,
            version=0,
            delivery_id=delivery_id,
            created_at=now_iso(),
            source_id="",
            source_path=None,
            parent_version=None,
            groups=group_bindings,
            members=new_members + reused_members,
        )
        audit_report = check_manifest_in_doc(self.doc, provisional)
        if not audit_report.ok:
            raise HandoverIntegrityError(
                "Page handover verification failed: " + "; ".join(audit_report.errors)
            )

        previous = self._latest.get(page_name)
        version = (previous.version + 1) if previous else 1
        cumulative_members = list(previous.members) if previous else []
        known_member_handles = {m.target_handle for m in cumulative_members}
        for binding in new_members:
            if binding.target_handle not in known_member_handles:
                cumulative_members.append(binding)
                known_member_handles.add(binding.target_handle)
        cumulative_groups = list(previous.groups) if previous else []
        cumulative_groups.extend(group_bindings)
        primary_source = (
            copy_order[0].doc.filename
            if copy_order and copy_order[0].doc is not None
            else None
        )

        manifest = HandoverManifest(
            format=MANIFEST_FORMAT,
            page=page_name,
            page_key=page_key,
            version=version,
            delivery_id=delivery_id,
            created_at=now_iso(),
            source_id=source_id_of(copy_order[0]) if copy_order else "",
            source_path=str(Path(primary_source).resolve()) if primary_source else None,
            parent_version=previous.version if previous else None,
            groups=cumulative_groups,
            members=cumulative_members,
            audit_ok=True,
            audit_errors=[],
        )

        if self.archive is not None and commit:
            snapshot_rel: Optional[str] = None
            if snapshot and self.target_path is not None:
                snapshot_rel = f"snapshots/{page_key}_v{version:03d}.dxf"
                snapshot_path = self.archive.root / snapshot_rel
                snapshot_path.parent.mkdir(parents=True, exist_ok=True)
                self.doc.saveas(snapshot_path)
            manifest.snapshot = snapshot_rel
            self.archive.commit(manifest)
        self._latest[page_name] = manifest

        elapsed = time.perf_counter() - started
        return AssembleResult(
            delivery_id=delivery_id,
            page=page_name,
            version=version,
            new_members=new_members,
            reused_members=reused_members,
            group_bindings=group_bindings,
            manifest=manifest,
            audit=audit_report,
            target_path=self.target_path,
            elapsed=elapsed,
        )

    def save(self, path: Union[str, Path, None] = None) -> Path:
        """Save the target document and return the written path."""
        destination = Path(path) if path is not None else self.target_path
        if destination is None:
            raise HandoverError("No target path configured; pass path to save()")
        self.doc.saveas(str(destination))
        self.target_path = destination
        return destination

    def reopen_audit(self, path: Union[str, Path, None] = None) -> dict[str, Any]:
        """Save (if needed) and run a fresh reopen audit of the target."""
        destination = self.save(path)
        archive_dir = str(self.archive.root) if self.archive is not None else None
        return audit_handover_file(destination, archive_dir)


_SESSION_CACHE: dict[str, tuple[int, AssemblySession]] = {}


def handover(
    source: Union[str, Path, "Drawing"],
    target: Union[str, Path, "Drawing"],
    page: Union[str, "BaseLayout"],
    *,
    entities: Optional[Iterable["DXFEntity"]] = None,
    groups: Optional[Iterable["DXFGroup"]] = None,
    group_names: Iterable[str] = (),
    entity_handles: Iterable[str] = (),
    archive_dir: Union[str, Path, None] = None,
    delivery_id: Optional[str] = None,
    create_page: bool = True,
    save_target: bool = True,
    commit_archive: bool = True,
    use_cache: bool = True,
) -> AssembleResult:
    """Run one complete assembly handover.

    This is the convenience entry point. It builds the selection from
    `entities`/`groups` or from `group_names`/`entity_handles` when `source` is
    a path, opens the target session (cached for path targets), assembles the
    selection into `page`, commits the archive version and saves the target.

    Repeated calls with the same target path and archive directory reuse the
    open document and index when the file mtime is unchanged. This prevents
    unnecessary full-graph re-reads during consecutive same-page assemblies.
    """
    if (entities is not None or groups is not None) and (
        list(group_names) or list(entity_handles)
    ):
        raise HandoverError(
            "Pass either entity/group objects or group_names/entity_handles, not both"
        )

    source_doc = _as_doc(source)
    if entities is None and groups is None:
        selection = select_source(
            source_doc, group_names=group_names, entity_handles=entity_handles
        )
    else:
        selection = HandoverSelection(entities=entities, groups=groups)

    cache_key = ""
    cached_session: Optional[AssemblySession] = None
    if isinstance(target, (str, Path)):
        target_path = Path(target)
        cache_key = f"{target_path.resolve()}|{Path(archive_dir).resolve() if archive_dir else ''}"
        if use_cache:
            stat = target_path.stat()
            mtime_ns = stat.st_mtime_ns
            hit = _SESSION_CACHE.get(cache_key)
            if hit is not None and hit[0] == mtime_ns:
                cached_session = hit[1]
        if cached_session is None:
            session = AssemblySession.open(target_path, archive_dir)
            if use_cache:
                _SESSION_CACHE[cache_key] = (
                    target_path.stat().st_mtime_ns,
                    session,
                )
        else:
            session = cached_session
    else:
        session = AssemblySession.open(target, archive_dir)

    result = session.assemble(
        selection,
        page,
        delivery_id=delivery_id,
        create_page=create_page,
        commit=commit_archive,
        snapshot=commit_archive,
    )
    if save_target and session.target_path is not None:
        session.save()
        if use_cache and cache_key:
            _SESSION_CACHE[cache_key] = (
                session.target_path.stat().st_mtime_ns,
                session,
            )
    return result


def _main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m ezdxf.assembly",
        description="Reopen a DXF file and audit page-local handover links.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    audit_cmd = sub.add_parser("audit", help="run reopen audit")
    audit_cmd.add_argument("dxf", help="DXF file to reopen")
    audit_cmd.add_argument("--archive", default=None, help="handover archive root")
    audit_cmd.add_argument("--json", action="store_true", help="print JSON report")
    args = parser.parse_args(argv)
    if args.command == "audit":
        report = audit_handover_file(args.dxf, args.archive)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(
                f"ok={report['ok']} audit_errors={report['audit_error_count']} "
                f"audit_fixes={report['audit_fix_count']} "
                f"cross_layout_groups={len(report['cross_layout_groups'])}"
            )
            for page, page_report in report["pages"].items():
                print(
                    f"page {page}: ok={page_report['ok']} "
                    f"groups={page_report['checked_groups']} "
                    f"members={page_report['checked_members']}"
                )
                for error in page_report["errors"]:
                    print(f"  ERROR: {error}")
            for error in report["audit_errors"]:
                print(f"  AUDIT ERROR {error['code']}: {error['message']}")
        return 0 if report["ok"] else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(_main())
