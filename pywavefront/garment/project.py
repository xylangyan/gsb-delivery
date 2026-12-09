"""Project layout, session history/versions and scoped local ticket editing.

A garment project is a small on-disk workspace::

    project.json                 piece/ticket index
    pieces/<piece_id>.obj|.mtl   source cut pieces (never rewritten by edits)
    tickets/<seam_id>.json       one signed ticket per connected seam
    history/session.jsonl        append-only session history
    archive/                     the latest legal archived total assembly
    versions/vNNN/               immutable snapshots of legal assemblies

Editing one local ticket only reads its connected seam tickets and the source
documents/materials of the pieces those seams touch; unrelated pieces (even
many times duplicated with identical coordinates) are never opened.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set

from .builder import (ARCHIVE_MANIFEST_NAME, ARCHIVE_MTL_NAME,
                      ARCHIVE_OBJ_NAME, GarmentAssembly, LoadedPiece,
                      build_garment, load_archive, load_loaded_piece,
                      plan_assembly, atomic_write_text)
from .errors import GarmentError, ProjectError, SignatureError
from .model import ProjectManifest, SeamTicket
from .source import trace_reads, read_text_file

HISTORY_NAME = "session.jsonl"
ARCHIVE_DIRNAME = "archive"
VERSIONS_DIRNAME = "versions"
TICKETS_DIRNAME = "tickets"
PIECES_DIRNAME = "pieces"
HISTORY_DIRNAME = "history"


def _now() -> str:
    from .builder import utc_now_iso
    return utc_now_iso()


class GarmentProject:
    """Filesystem handle for one garment project directory."""

    def __init__(self, root: Any):
        self.root = Path(root)

    @property
    def manifest_path(self) -> Path:
        return self.root / "project.json"

    @property
    def tickets_dir(self) -> Path:
        return self.root / TICKETS_DIRNAME

    @property
    def pieces_dir(self) -> Path:
        return self.root / PIECES_DIRNAME

    @property
    def history_dir(self) -> Path:
        return self.root / HISTORY_DIRNAME

    @property
    def history_path(self) -> Path:
        return self.history_dir / HISTORY_NAME

    @property
    def archive_dir(self) -> Path:
        return self.root / ARCHIVE_DIRNAME

    @property
    def versions_dir(self) -> Path:
        return self.root / VERSIONS_DIRNAME

    def ensure_layout(self) -> None:
        for directory in (self.root, self.tickets_dir, self.pieces_dir,
                          self.history_dir, self.archive_dir, self.versions_dir):
            directory.mkdir(parents=True, exist_ok=True)
        if not self.history_path.exists():
            self.history_path.touch()

    def load_manifest(self) -> ProjectManifest:
        if not self.manifest_path.exists():
            raise ProjectError("missing project manifest: %s" % self.manifest_path)
        try:
            return ProjectManifest.from_json(read_text_file(self.manifest_path))
        except (KeyError, ValueError, json.JSONDecodeError) as exc:
            raise ProjectError("invalid project manifest %s: %s"
                                % (self.manifest_path, exc)) from exc

    def save_manifest(self, manifest: ProjectManifest) -> None:
        atomic_write_text(self.manifest_path, manifest.to_json())

    def ticket_path_for(self, seam_id: str, manifest: Optional[ProjectManifest] = None) -> Path:
        if manifest is not None:
            for seam in manifest.seams:
                if seam.seam_id == seam_id:
                    candidate = Path(seam.ticket_path)
                    return candidate if candidate.is_absolute() else self.root / candidate
        return self.tickets_dir / ("%s.json" % seam_id)

    def load_ticket(self, seam_id: str, manifest: Optional[ProjectManifest] = None) -> SeamTicket:
        path = self.ticket_path_for(seam_id, manifest)
        if not path.exists():
            raise ProjectError("missing ticket for seam %r: %s" % (seam_id, path))
        return SeamTicket.from_json(read_text_file(path))

    def save_ticket(self, ticket: SeamTicket, path: Optional[Path] = None) -> Path:
        target = Path(path) if path is not None else self.tickets_dir / ("%s.json" % ticket.seam_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(target, ticket.to_json())
        return target

    def load_all_tickets(self, manifest: Optional[ProjectManifest] = None) -> List[SeamTicket]:
        manifest = manifest or self.load_manifest()
        tickets: List[SeamTicket] = []
        registered: Set[str] = set()
        for seam in manifest.seams:
            path = Path(seam.ticket_path)
            if not path.is_absolute():
                path = self.root / path
            path = path.resolve()
            registered.add(str(path))
            tickets.append(SeamTicket.from_json(read_text_file(path)))
        # Also pick up ticket files not registered in the index (robustness).
        if self.tickets_dir.exists():
            for ticket_file in sorted(self.tickets_dir.glob("*.json")):
                if str(ticket_file.resolve()) not in registered:
                    tickets.append(SeamTicket.from_json(read_text_file(ticket_file)))
        return tickets

    def seam_components(self, manifest: Optional[ProjectManifest] = None) -> Dict[str, Set[str]]:
        """Connected components of the seam graph.

        Two seams are connected when their ticket pairs reference the same
        original source corner (same piece + vertex index).  Only ticket files
        are inspected here; source pieces are never scanned.
        """
        manifest = manifest or self.load_manifest()
        tickets = self.load_all_tickets(manifest)
        seam_of_corner: Dict[Any, str] = {}
        graph: Dict[str, Set[str]] = {seam.seam_id: {seam.seam_id} for seam in manifest.seams}
        for ticket in tickets:
            graph.setdefault(ticket.seam_id, {ticket.seam_id})
            for key in ticket.corner_keys():
                if key in seam_of_corner:
                    other = seam_of_corner[key]
                    graph[ticket.seam_id].add(other)
                    graph[other].add(ticket.seam_id)
                else:
                    seam_of_corner[key] = ticket.seam_id
        components: Dict[str, Set[str]] = {}
        seen: Set[str] = set()
        for seam_id in graph:
            if seam_id in seen:
                continue
            stack = [seam_id]
            component: Set[str] = set()
            while stack:
                current = stack.pop()
                if current in component:
                    continue
                component.add(current)
                seen.add(current)
                stack.extend(graph.get(current, ()))
            for member in component:
                components[member] = set(component)
        return components

    def append_history(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        self.ensure_layout()
        existing = self.read_history()
        entry = dict(entry)
        entry.setdefault("seq", len(existing) + 1)
        entry.setdefault("timestamp", _now())
        with open(self.history_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
        return entry

    def read_history(self) -> List[Dict[str, Any]]:
        if not self.history_path.exists():
            return []
        entries = []
        for line in read_text_file(self.history_path).splitlines():
            line = line.strip()
            if line:
                entries.append(json.loads(line))
        return entries

    def snapshot_version(self, version: int, assembly: GarmentAssembly) -> Path:
        destination = self.versions_dir / ("v%03d" % version)
        if destination.exists():
            shutil.rmtree(destination)
        destination.mkdir(parents=True)
        for name in (ARCHIVE_OBJ_NAME, ARCHIVE_MTL_NAME, ARCHIVE_MANIFEST_NAME):
            source = assembly.output_dir / name
            if source.exists():
                shutil.copyfile(source, destination / name)
        texture_dir = assembly.output_dir / "textures"
        if texture_dir.exists():
            shutil.copytree(texture_dir, destination / "textures")
        return destination


@dataclass
class EditResult:
    seam_id: str
    ticket: SeamTicket
    reads: List[str]
    writes: List[str]
    connected_seams: List[str]
    adjacent_faces: List[Dict[str, Any]] = field(default_factory=list)
    materials: List[Dict[str, Any]] = field(default_factory=list)
    history_entry: Optional[Dict[str, Any]] = None
    validated: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "seam_id": self.seam_id,
            "ticket_id": self.ticket.ticket_id,
            "version": self.ticket.version,
            "reads": self.reads,
            "writes": self.writes,
            "connected_seams": self.connected_seams,
            "adjacent_faces": self.adjacent_faces,
            "materials": self.materials,
            "history_entry": self.history_entry,
            "validated": self.validated,
        }


class GarmentSession:
    """High-level workflow: compose legal totals and edit local tickets."""

    def __init__(self, project_dir: Any, signing_secret: Optional[str] = None,
                 verify_signatures: bool = False):
        self.project = GarmentProject(project_dir)
        self.signing_secret = signing_secret
        self.verify_signatures = verify_signatures

    @classmethod
    def create(cls, project_dir: Any, manifest: ProjectManifest,
              signing_secret: Optional[str] = None) -> "GarmentSession":
        session = cls(project_dir, signing_secret=signing_secret)
        session.project.ensure_layout()
        session.project.save_manifest(manifest)
        return session

    def load_piece(self, piece_id: str, manifest: Optional[ProjectManifest] = None) -> LoadedPiece:
        manifest = manifest or self.project.load_manifest()
        spec = manifest.piece(piece_id)
        return load_loaded_piece(spec, self.project.root)

    def load_all_pieces(self, manifest: Optional[ProjectManifest] = None) -> List[LoadedPiece]:
        manifest = manifest or self.project.load_manifest()
        return [load_loaded_piece(spec, self.project.root) for spec in manifest.pieces]

    def _verify_signatures(self, manifest: ProjectManifest, tickets: Sequence[SeamTicket]) -> None:
        if not self.verify_signatures or not self.signing_secret:
            return
        for spec in manifest.pieces:
            if spec.transform.signature and not spec.transform.verify(self.signing_secret):
                raise SignatureError(
                    "invalid transform signature for piece %s" % spec.piece_id)
        for ticket in tickets:
            if ticket.signature and not ticket.verify(self.signing_secret):
                raise SignatureError(
                    "invalid ticket signature for %s" % ticket.ticket_id)

    def compose(self, copy_assets: bool = True) -> GarmentAssembly:
        """Validate the whole ticket book and publish the next legal total.

        A validation/degenerate failure raises before the archive is touched;
        the previous legal archive remains openable via :meth:`reopen_last_valid`.
        """
        manifest = self.project.load_manifest()
        tickets = self.project.load_all_tickets(manifest)
        self._verify_signatures(manifest, tickets)
        pieces = self.load_all_pieces(manifest)

        try:
            assembly = build_garment(
                pieces, tickets, self.project.archive_dir,
                project_id=manifest.project_id, units=manifest.units,
                copy_assets=copy_assets)
        except GarmentError as exc:
            self.project.append_history({
                "op": "compose_rejected",
                "error": getattr(exc, "to_dict", lambda: {"message": str(exc)})(),
                "ticket_fingerprints": [ticket.fingerprint() for ticket in tickets],
            })
            raise

        version = (manifest.current_version or 0) + 1
        snapshot = self.project.snapshot_version(version, assembly)
        manifest.current_version = version
        self.project.save_manifest(manifest)
        entry = self.project.append_history({
            "op": "compose_ok",
            "version": version,
            "snapshot": str(snapshot),
            "counts": assembly.manifest.get("counts", {}),
            "shared_position_groups": len(assembly.shared_groups),
            "ticket_fingerprints": [ticket.fingerprint() for ticket in tickets],
        })
        assembly.manifest["history_version"] = version
        return assembly

    def reopen_last_valid(self) -> GarmentAssembly:
        """Reopen the current archive, which is always the last legal total."""
        if not (self.project.archive_dir / ARCHIVE_MANIFEST_NAME).exists():
            raise ProjectError("no legal archived assembly yet in %s" % self.project.archive_dir)
        return load_archive(self.project.archive_dir)

    def reopen_version(self, version: int) -> GarmentAssembly:
        directory = self.project.versions_dir / ("v%03d" % version)
        return load_archive(directory)

    def history(self) -> List[Dict[str, Any]]:
        return self.project.read_history()

    def edit_seam(self, seam_id: str, *, ticket: Optional[SeamTicket] = None,
                  add_pairs: Optional[Sequence[Any]] = None,
                  remove_pair_ids: Optional[Sequence[str]] = None,
                  replace_pairs: Optional[Sequence[Any]] = None,
                  actor: str = "agent", note: str = "") -> EditResult:
        """Apply a local ticket edit with strictly scoped reads/writes.

        The operation reads the target seam, its connected seams, and only the
        source documents/materials of pieces referenced by that component; it
        writes only the edited ticket file and the session history.
        """
        writes: List[str] = []
        with trace_reads() as reads:
            manifest = self.project.load_manifest()
            components = self.project.seam_components(manifest)
            if seam_id not in components:
                raise ProjectError("unknown seam %r" % seam_id)
            connected_ids = sorted(components[seam_id])

            target = self.project.load_ticket(seam_id, manifest)
            connected_tickets = [
                self.project.load_ticket(sid, manifest)
                for sid in connected_ids if sid != seam_id
            ]

            updated = self._apply_mutation(
                target, ticket=ticket, add_pairs=add_pairs,
                remove_pair_ids=remove_pair_ids, replace_pairs=replace_pairs)
            changes = self._describe_changes(target, updated)

            validation_tickets = [updated] + connected_tickets
            involved_piece_ids: Set[str] = set()
            for component_ticket in validation_tickets:
                involved_piece_ids.update(component_ticket.involved_pieces())
            pieces = [self.load_piece(piece_id, manifest)
                      for piece_id in sorted(involved_piece_ids)]

            adjacent_faces, materials_report = self._adjacent_scope(
                pieces, updated)

            # Scoped legality check over the connected component only, using the
            # mutated ticket that is about to be written.
            plan_assembly(pieces, validation_tickets,
                          project_id=manifest.project_id, units=manifest.units)

            target_path = self.project.ticket_path_for(seam_id, manifest)
            self.project.save_ticket(updated, target_path)
            writes.append(str(target_path))

            entry = self.project.append_history({
                "op": "ticket_edit",
                "seam_id": seam_id,
                "ticket_id": updated.ticket_id,
                "version": updated.version,
                "actor": actor,
                "note": note,
                "changes": changes,
                "connected_seams": connected_ids,
                "reads": list(reads),
                "writes": list(writes),
                "adjacent_face_count": len(adjacent_faces),
                "material_count": len(materials_report),
                "status": "ok",
            })
            writes.append(str(self.project.history_path))

        return EditResult(
            seam_id=seam_id, ticket=updated, reads=list(reads), writes=writes,
            connected_seams=connected_ids, adjacent_faces=adjacent_faces,
            materials=materials_report, history_entry=entry, validated=True)

    def reject_edit(self, seam_id: str, error: Exception, *, actor: str = "agent",
                    note: str = "") -> Dict[str, Any]:
        """Record a rejected local edit in history without touching tickets."""
        entry = self.project.append_history({
            "op": "ticket_edit_rejected",
            "seam_id": seam_id,
            "actor": actor,
            "note": note,
            "error": getattr(error, "to_dict", lambda: {"message": str(error)})(),
            "status": "rejected",
        })
        return entry

    @staticmethod
    def _coerce_pair(pair: Any) -> "SeamPair":
        from .model import SeamPair
        if isinstance(pair, SeamPair):
            return pair
        return SeamPair.from_dict(pair)

    def _apply_mutation(self, target: SeamTicket, *, ticket: Optional[SeamTicket],
                        add_pairs: Optional[Sequence[Any]],
                        remove_pair_ids: Optional[Sequence[str]],
                        replace_pairs: Optional[Sequence[Any]]) -> SeamTicket:
        updated = SeamTicket.from_dict(target.to_dict())
        if ticket is not None:
            replacement = ticket if isinstance(ticket, SeamTicket) else SeamTicket.from_dict(ticket)
            if replacement.seam_id != target.seam_id:
                raise ProjectError("cannot replace seam %s with ticket for seam %s"
                                   % (target.seam_id, replacement.seam_id))
            updated = replacement
        if replace_pairs is not None:
            updated.pairs = [self._coerce_pair(item) for item in replace_pairs]
        if remove_pair_ids:
            removed = set(remove_pair_ids)
            updated.pairs = [pair for pair in updated.pairs if pair.id not in removed]
        if add_pairs:
            existing_ids = {pair.id for pair in updated.pairs}
            for index, item in enumerate(add_pairs, start=1):
                pair = self._coerce_pair(item)
                if pair.id in existing_ids:
                    pair.id = "%s-%d" % (pair.id, index)
                existing_ids.add(pair.id)
                updated.pairs.append(pair)
        if (add_pairs or remove_pair_ids or replace_pairs is not None or ticket is not None):
            updated.version = target.version + 1
            updated.updated_at = _now()
        return updated

    @staticmethod
    def _describe_changes(before: SeamTicket, after: SeamTicket) -> Dict[str, Any]:
        before_ids = {pair.id for pair in before.pairs}
        after_ids = {pair.id for pair in after.pairs}
        return {
            "before_version": before.version,
            "after_version": after.version,
            "added_pair_ids": sorted(after_ids - before_ids),
            "removed_pair_ids": sorted(before_ids - after_ids),
            "pair_count_before": len(before.pairs),
            "pair_count_after": len(after.pairs),
        }

    @staticmethod
    def _adjacent_scope(pieces: Sequence[LoadedPiece],
                         ticket: SeamTicket) -> tuple:
        touched: Set[tuple] = set()
        for pair in ticket.pairs:
            touched.add(pair.first.key)
            touched.add(pair.second.key)

        adjacent_faces: List[Dict[str, Any]] = []
        materials_report: Dict[str, Dict[str, Any]] = {}
        for piece in pieces:
            for face in piece.document.faces:
                face_keys = {(piece.piece_id, corner.vertex) for corner in face.corners}
                if not (face_keys & touched):
                    continue
                config = piece.document.material_for(face.material_name) if face.material_name else None
                adjacent_faces.append({
                    "piece_id": piece.piece_id,
                    "face_ordinal": face.ordinal,
                    "line_number": face.line_number,
                    "source_file": piece.document.source_name,
                    "material_display": face.material_name,
                    "corners": [corner.to_dict() for corner in face.corners],
                    "touches": sorted([
                        "%s#v%d" % key for key in face_keys & touched]),
                })
                if config is not None:
                    key = config.fingerprint
                    if key not in materials_report:
                        materials_report[key] = {
                            "display_name": config.name,
                            "fingerprint": config.fingerprint,
                            "source_mtl": config.source_mtl,
                            "source_file": config.source_file,
                            "diffuse": config.diffuse[:3],
                            "shininess": config.shininess,
                            "maps": dict(config.maps),
                            "used_by_faces": [],
                        }
                    materials_report[key]["used_by_faces"].append(
                        "%s#F%03d" % (piece.piece_id, face.ordinal))
                elif face.material_name:
                    key = "missing:%s:%s" % (piece.piece_id, face.material_name)
                    materials_report.setdefault(key, {
                        "display_name": face.material_name,
                        "fingerprint": None,
                        "source_mtl": "",
                        "source_file": piece.document.source_name,
                        "used_by_faces": [],
                    })
                    materials_report[key]["used_by_faces"].append(
                        "%s#F%03d" % (piece.piece_id, face.ordinal))
        return adjacent_faces, list(materials_report.values())
