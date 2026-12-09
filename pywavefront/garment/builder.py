"""Ticket-driven assembly planning and archive writing.

The planner turns signed source pieces plus seam tickets into one legal garment
archive:

* position indices are unified **only** for corners named by ticket pairs;
* UV and normal indices stay per original corner boundary;
* mirrored pieces get their face winding reversed and their normals transformed
  with the inverse-transpose matrix so shading stays outward;
* materials are keyed by configuration fingerprint, so equal display names with
  different definitions become distinct archive materials with provenance;
* a ticket that collapses a real face raises :class:`DegenerateFaceError` with
  the original face and the conflicting geometry before anything is written.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import math3d
from .errors import (DegenerateFaceError, TicketGeometryMismatchError,
                     TicketReferenceError)
from .model import FORMAT_MANIFEST, PieceSpec, SeamTicket, SignedTransform
from .source import (FaceRecord, MaterialConfig, SourceDocument,
                     read_obj_document, read_text_file)

ARCHIVE_OBJ_NAME = "garment.obj"
ARCHIVE_MTL_NAME = "garment.mtl"
ARCHIVE_MANIFEST_NAME = "manifest.json"
AREA_EPSILON = 1e-12
COORD_TOLERANCE = 1e-6


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=".%s." % path.name, dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding=encoding) as handle:
            handle.write(text)
        os.replace(temporary_name, path)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except OSError:
            pass
        raise


def slugify(name: str, fallback: str = "material") -> str:
    cleaned = []
    for char in str(name):
        if char.isalnum() or char in ("_", "-", "."):
            cleaned.append(char)
        elif char.isspace():
            cleaned.append("_")
        else:
            cleaned.append("_")
    slug = "".join(cleaned).strip("_.")
    return slug or fallback


@dataclass
class LoadedPiece:
    """A piece spec together with its parsed source document."""

    spec: PieceSpec
    document: SourceDocument

    @property
    def piece_id(self) -> str:
        return self.spec.piece_id

    @property
    def transform(self) -> SignedTransform:
        return self.spec.transform


def load_loaded_piece(spec: PieceSpec, project_dir: Optional[Path] = None) -> LoadedPiece:
    """Load the OBJ document for a :class:`PieceSpec`."""
    obj_path = Path(spec.obj_path)
    if project_dir is not None and not obj_path.is_absolute():
        obj_path = Path(project_dir) / obj_path
    document = read_obj_document(obj_path)
    return LoadedPiece(spec=spec, document=document)


@dataclass
class PositionComponent:
    index: int  # 1-based output v index
    root: Tuple[str, int]
    coord: List[float]
    members: List[Dict[str, Any]] = field(default_factory=list)
    pair_ids: List[str] = field(default_factory=list)
    ticket_ids: List[str] = field(default_factory=list)


@dataclass
class PlannedCorner:
    output_v: int
    output_vt: int
    output_vn: int
    source_corner: Any
    local_position: List[float]
    world_position: List[float]


@dataclass
class PlannedFace:
    piece_id: str
    record: FaceRecord
    archive_material: str
    corners: List[PlannedCorner]
    emitted_order_reversed: bool
    geometric_normal: List[float]
    area: float

    def output_positions(self) -> List[List[float]]:
        return [corner.world_position for corner in self.corners]


@dataclass
class ArchiveMaterial:
    archive_name: str
    display_name: str
    config: Optional[MaterialConfig]
    fingerprint: str
    sources: List[Dict[str, str]] = field(default_factory=list)
    emitted_map_rewrites: Dict[str, str] = field(default_factory=dict)


@dataclass
class AssemblyPlan:
    project_id: str
    units: str
    tickets: List[SeamTicket]
    pieces: List[LoadedPiece]
    positions: List[PositionComponent]
    uv_table: List[List[float]]
    uv_source_map: Dict[Tuple[str, int], int]
    normal_table: List[List[float]]
    normal_source_map: Dict[Tuple[str, int], int]
    materials: List[ArchiveMaterial]
    material_lookup: Dict[str, str]
    faces: List[PlannedFace]
    generated_at: str
    uv_blocks: List[Dict[str, Any]] = field(default_factory=list)

    def manifest_dict(self) -> Dict[str, Any]:
        return build_manifest(self)


class _UnionFind:
    def __init__(self, keys: Sequence[Tuple[str, int]]):
        self.parent = {key: key for key in keys}
        self.rank = {key: 0 for key in keys}

    def find(self, key: Tuple[str, int]) -> Tuple[str, int]:
        parent = self.parent[key]
        if parent != key:
            self.parent[key] = self.find(parent)
        return self.parent[key]

    def union(self, left: Tuple[str, int], right: Tuple[str, int]) -> None:
        root_left = self.find(left)
        root_right = self.find(right)
        if root_left == root_right:
            return
        if self.rank[root_left] < self.rank[root_right]:
            root_left, root_right = root_right, root_left
        self.parent[root_right] = root_left
        if self.rank[root_left] == self.rank[root_right]:
            self.rank[root_left] += 1


def _world_position(piece: LoadedPiece, vertex_index: int) -> List[float]:
    local = piece.document.vertex(vertex_index)
    return piece.transform.apply_point(local)


def _validate_and_group(pieces: Sequence[LoadedPiece],
                        tickets: Sequence[SeamTicket]):
    piece_by_id = {piece.piece_id: piece for piece in pieces}
    all_keys: List[Tuple[str, int]] = []
    for piece in pieces:
        for vertex_index in range(1, len(piece.document.vertices) + 1):
            all_keys.append((piece.piece_id, vertex_index))

    union = _UnionFind(all_keys)
    pair_records: List[Dict[str, Any]] = []
    key_to_pairs: Dict[Tuple[str, int], List[str]] = {key: [] for key in all_keys}
    coordinate_conflicts: List[Dict[str, Any]] = []
    pair_id_seen = set()

    for ticket in tickets:
        for pair in ticket.pairs:
            if pair.id in pair_id_seen:
                # Pair ids are only required unique within a ticket; keep the
                # first registration but still union both endpoints.
                pass
            pair_id_seen.add((ticket.ticket_id, pair.id))
            for endpoint in (pair.first, pair.second):
                if endpoint.piece_id not in piece_by_id:
                    raise TicketReferenceError(
                        "pair %s of ticket %s references unknown piece %r"
                        % (pair.id, ticket.ticket_id, endpoint.piece_id),
                        ticket_id=ticket.ticket_id,
                        details={"pair": pair.to_dict(), "missing": endpoint.to_dict()})
                piece = piece_by_id[endpoint.piece_id]
                if not (1 <= endpoint.vertex <= len(piece.document.vertices)):
                    raise TicketReferenceError(
                        "pair %s of ticket %s references %s but piece has %d vertices"
                        % (pair.id, ticket.ticket_id, endpoint.label(),
                           len(piece.document.vertices)),
                        ticket_id=ticket.ticket_id,
                        details={"pair": pair.to_dict(), "missing": endpoint.to_dict(),
                                 "vertex_count": len(piece.document.vertices)})

            key_a = pair.first.key
            key_b = pair.second.key
            coord_a = _world_position(piece_by_id[pair.first.piece_id], pair.first.vertex)
            coord_b = _world_position(piece_by_id[pair.second.piece_id], pair.second.vertex)
            if not math3d.close_points(coord_a, coord_b, COORD_TOLERANCE):
                # Recorded as a geometric conflict.  Degeneracy analysis runs
                # first so a ticket that collapses a real face reports the
                # original face together with the conflicting sources.
                coordinate_conflicts.append({
                    "ticket_id": ticket.ticket_id,
                    "pair": pair.to_dict(),
                    "coords": {
                        pair.first.label(): coord_a,
                        pair.second.label(): coord_b,
                    },
                })

            union.union(key_a, key_b)
            key_to_pairs.setdefault(key_a, []).append(pair.id)
            key_to_pairs.setdefault(key_b, []).append(pair.id)
            pair_records.append({
                "ticket_id": ticket.ticket_id,
                "seam_id": ticket.seam_id,
                "pair": pair,
                "coords": {
                    pair.first.label(): coord_a,
                    pair.second.label(): coord_b,
                },
            })

    # Build components in deterministic piece/vertex scan order.
    components: Dict[Tuple[str, int], PositionComponent] = {}
    ordered_components: List[PositionComponent] = []
    for piece in pieces:
        for vertex_index in range(1, len(piece.document.vertices) + 1):
            key = (piece.piece_id, vertex_index)
            root = union.find(key)
            if root not in components:
                coord = _world_position(piece, vertex_index)
                component = PositionComponent(
                    index=len(ordered_components) + 1, root=root, coord=coord)
                components[root] = component
                ordered_components.append(component)
            component = components[root]
            world = _world_position(piece, vertex_index)
            component.members.append({
                "piece_id": piece.piece_id,
                "vertex": vertex_index,
                "label": "%s#v%d" % (piece.piece_id, vertex_index),
                "coordinate": [round(value, 9) for value in world],
            })
            for record in pair_records:
                pair = record["pair"]
                if key in (pair.first.key, pair.second.key):
                    if pair.id not in component.pair_ids:
                        component.pair_ids.append(pair.id)
                    if record["ticket_id"] not in component.ticket_ids:
                        component.ticket_ids.append(record["ticket_id"])

    return ordered_components, components, pair_records, coordinate_conflicts


def _build_uv_table(pieces: Sequence[LoadedPiece]):
    # Output UV index 1 is the shared fallback for source corners without vt.
    table: List[List[float]] = [[0.0, 0.0]]
    mapping: Dict[Tuple[str, int], int] = {}
    blocks = []
    for piece in pieces:
        start = len(table) + 1
        for texcoord_index, uv in enumerate(piece.document.texcoords, start=1):
            mapping[(piece.piece_id, texcoord_index)] = len(table) + 1
            table.append([float(uv[0]), float(uv[1])])
        end = len(table)
        blocks.append({"piece_id": piece.piece_id, "start_index": start,
                       "end_index": end, "count": len(piece.document.texcoords)})
    return table, mapping, blocks


def _build_normal_table(pieces: Sequence[LoadedPiece]):
    # Output normal index 1 is the fallback; source normals follow transformed.
    table: List[List[float]] = [[0.0, 0.0, 1.0]]
    mapping: Dict[Tuple[str, int], int] = {}
    for piece in pieces:
        for normal_index, normal in enumerate(piece.document.normals, start=1):
            transformed = piece.transform.transform_normal(normal)
            mapping[(piece.piece_id, normal_index)] = len(table) + 1
            table.append(transformed)
    return table, mapping


def _register_materials(pieces: Sequence[LoadedPiece],
                        faces_by_piece: Dict[str, List[FaceRecord]]) -> List[ArchiveMaterial]:
    registry: Dict[str, ArchiveMaterial] = {}
    order: List[str] = []
    display_counts: Dict[str, int] = {}

    for piece in pieces:
        for face in faces_by_piece.get(piece.piece_id, []):
            display = face.material_name or "default"
            display_counts[display] = display_counts.get(display, 0) + 1
            config = piece.document.material_for(face.material_name) if face.material_name else None
            if config is not None:
                reg_key = "fp:" + config.fingerprint
                fingerprint = config.fingerprint
            else:
                reg_key = "missing:%s:%s" % (piece.piece_id, display)
                fingerprint = "missing-" + slugify(display)
            if reg_key not in registry:
                registry[reg_key] = ArchiveMaterial(
                    archive_name="", display_name=display, config=config,
                    fingerprint=fingerprint)
                order.append(reg_key)
            source = {
                "piece_id": piece.piece_id,
                "source_file": piece.document.source_name,
                "source_mtl": config.source_mtl if config is not None else "",
                "display_name": display,
            }
            entry = registry[reg_key]
            if source not in entry.sources:
                entry.sources.append(source)

    # Assign unique archive names, disambiguating equal display names with
    # different configurations by source piece and fingerprint.
    display_entry_counts: Dict[str, int] = {}
    for reg_key in order:
        entry = registry[reg_key]
        display_entry_counts[entry.display_name] = display_entry_counts.get(entry.display_name, 0) + 1
    used_names = set()
    for reg_key in order:
        entry = registry[reg_key]
        base = slugify(entry.display_name)
        candidate = base
        if display_entry_counts[entry.display_name] > 1:
            piece_hint = slugify(entry.sources[0]["piece_id"]) if entry.sources else "piece"
            candidate = "%s__%s" % (base, piece_hint)
        if candidate in used_names:
            candidate = "%s_%s" % (candidate, entry.fingerprint[:8])
        suffix = 2
        unique_candidate = candidate
        while unique_candidate in used_names:
            unique_candidate = "%s_%d" % (candidate, suffix)
            suffix += 1
        entry.archive_name = unique_candidate
        used_names.add(unique_candidate)
    return [registry[key] for key in order]


def _material_lookup(materials: Sequence[ArchiveMaterial]) -> Dict[str, str]:
    lookup: Dict[str, str] = {}
    for material in materials:
        if material.config is not None:
            lookup["fp:" + material.fingerprint] = material.archive_name
        lookup["missing:%s:%s" % (
            material.sources[0]["piece_id"] if material.sources else "",
            material.display_name)] = material.archive_name
    return lookup


def _degenerate_error(piece: LoadedPiece, face: FaceRecord,
                     components: Sequence[PositionComponent],
                     component_by_root: Dict[Tuple[str, int], PositionComponent],
                     pair_records: Sequence[Dict[str, Any]],
                     output_coord_by_key: Dict[Tuple[str, int], List[float]],
                     coordinate_conflicts: Optional[Sequence[Dict[str, Any]]] = None,
                     own_coords: Optional[Sequence[List[float]]] = None,
                     face_area: Optional[float] = None
                     ) -> DegenerateFaceError:
    keys = [(piece.piece_id, corner.vertex) for corner in face.corners]
    key_to_component: Dict[Tuple[str, int], PositionComponent] = {}
    for component in components:
        for member in component.members:
            key_to_component[(member["piece_id"], member["vertex"])] = component

    face_components = [key_to_component[key] for key in keys]
    distinct = []
    for component in face_components:
        if component.index not in distinct:
            distinct.append(component.index)

    if own_coords is None:
        own_coords = [
            piece.transform.apply_point(piece.document.vertex(corner.vertex))
            for corner in face.corners
        ]
    if face_area is None:
        face_area = math3d.polygon_area(own_coords)
    merged_area = math3d.polygon_area(
        [output_coord_by_key[key] for key in keys])

    involved_pair_ids = []
    involved_tickets = []
    conflict_members = []
    for component in face_components:
        for pair_id in component.pair_ids:
            if pair_id not in involved_pair_ids:
                involved_pair_ids.append(pair_id)
        for ticket_id in component.ticket_ids:
            if ticket_id not in involved_tickets:
                involved_tickets.append(ticket_id)
        conflict_members.append({
            "position_index": component.index,
            "coordinate": component.coord,
            "members": component.members,
            "ticket_pairs": component.pair_ids,
            "ticket_ids": component.ticket_ids,
        })

    involved_pairs = []
    for record in pair_records:
        pair = record["pair"]
        if any(key in (pair.first.key, pair.second.key) for key in keys):
            involved_pairs.append(record["pair"].to_dict())

    original_face = face.to_provenance(
        piece.piece_id, piece.document.vertices,
        piece.document.texcoords, piece.document.normals)
    transformed_corners = []
    for corner, key in zip(face.corners, keys):
        own_world = piece.transform.apply_point(piece.document.vertex(corner.vertex))
        transformed_corners.append({
            "source": {"piece": key[0], "vertex": key[1]},
            "local_position": piece.document.vertex(corner.vertex),
            "own_transformed_position": [round(v, 9) for v in own_world],
            "shared_position": [round(v, 9) for v in output_coord_by_key[key]],
        })
    conflicting = {
        "reason": "ticket merge maps the %d original corners of the real face "
                  "onto %d distinct shared position group(s); original face area=%.3g"
                  % (len(face.corners), len(distinct), face_area),
        "face_piece": piece.piece_id,
        "face_ordinal": face.ordinal,
        "face_line": face.line_number,
        "distinct_position_indices": distinct,
        "original_face_area": face_area,
        "merged_representative_area": merged_area,
        "collapsed_position_groups": conflict_members,
        "involved_tickets": involved_tickets,
        "involved_pairs": involved_pairs,
        "corner_geometry": transformed_corners,
        "coordinate_conflicts": list(coordinate_conflicts or []),
    }
    primary_pair = involved_pairs[0] if involved_pairs else None
    message = (
        "ticket would degenerate %s face #%d (line %d) in %s: only %d distinct "
        "shared position(s) for %d corners"
        % (piece.piece_id, face.ordinal, face.line_number,
           piece.document.source_name, len(distinct), len(face.corners)))
    return DegenerateFaceError(
        message, original_face=original_face, conflicting_geometry=conflicting,
        pair=primary_pair, ticket_id=involved_tickets[0] if involved_tickets else None)


def plan_assembly(pieces: Sequence[LoadedPiece],
                  tickets: Sequence[SeamTicket],
                  project_id: str = "garment-project",
                  units: Optional[str] = None) -> AssemblyPlan:
    """Validate tickets and produce the complete output plan (no files written)."""
    if not pieces:
        raise ValueError("at least one source piece is required")
    if not tickets:
        raise ValueError("at least one seam ticket is required")

    resolved_units = units or pieces[0].transform.units
    components, components_by_root, pair_records, coordinate_conflicts = \
        _validate_and_group(pieces, tickets)

    key_to_component: Dict[Tuple[str, int], PositionComponent] = {}
    output_coord_by_key: Dict[Tuple[str, int], List[float]] = {}
    for component in components:
        for member in component.members:
            key = (member["piece_id"], member["vertex"])
            key_to_component[key] = component
            output_coord_by_key[key] = list(component.coord)

    uv_table, uv_map, uv_blocks = _build_uv_table(pieces)
    normal_table, normal_map = _build_normal_table(pieces)

    faces_by_piece: Dict[str, List[FaceRecord]] = {piece.piece_id: [] for piece in pieces}
    for piece in pieces:
        faces_by_piece[piece.piece_id] = list(piece.document.faces)

    materials = _register_materials(pieces, faces_by_piece)
    material_lookup = _material_lookup(materials)
    material_archive_by_config_key: Dict[str, str] = {}
    for material in materials:
        if material.config is not None:
            material_archive_by_config_key[material.config.fingerprint] = material.archive_name
        for source in material.sources:
            material_archive_by_config_key["missing:%s:%s" % (
                source["piece_id"], source["display_name"])] = material.archive_name

    planned_faces: List[PlannedFace] = []
    for piece in pieces:
        reverse_winding = piece.transform.mirrored
        for face in piece.document.faces:
            # Degeneracy check.  Topology collapse is detected through the
            # ticket union groups; geometric area uses each corner's own
            # transformed coordinate (the verifiable source face), never an
            # ambiguous welded representative from a conflicting ticket.
            face_keys = [(piece.piece_id, corner.vertex) for corner in face.corners]
            face_components = [key_to_component[key] for key in face_keys]
            distinct_indices = []
            for component in face_components:
                if component.index not in distinct_indices:
                    distinct_indices.append(component.index)
            own_coords = [
                piece.transform.apply_point(piece.document.vertex(corner.vertex))
                for corner in face.corners
            ]
            face_area = math3d.polygon_area(own_coords)
            if len(distinct_indices) < 3 or face_area <= AREA_EPSILON:
                raise _degenerate_error(
                    piece, face, components, components_by_root,
                    pair_records, output_coord_by_key, coordinate_conflicts,
                    own_coords=own_coords, face_area=face_area)

            ordered_corners = list(face.corners)
            if reverse_winding:
                ordered_corners = list(reversed(ordered_corners))

            planned_corners: List[PlannedCorner] = []
            synthetic_normal_index: Optional[int] = None
            for corner in ordered_corners:
                key = (piece.piece_id, corner.vertex)
                component = key_to_component[key]
                out_v = component.index

                if corner.texcoord is not None and \
                        (piece.piece_id, corner.texcoord) in uv_map:
                    out_vt = uv_map[(piece.piece_id, corner.texcoord)]
                else:
                    out_vt = 1  # fallback (0, 0)

                if corner.normal is not None and \
                        (piece.piece_id, corner.normal) in normal_map:
                    out_vn = normal_map[(piece.piece_id, corner.normal)]
                else:
                    if synthetic_normal_index is None:
                        emitted_geom_coords = [
                            key_to_component[(piece.piece_id, ordered.vertex)].coord
                            for ordered in ordered_corners
                        ]
                        geom_normal = math3d.polygon_geometric_normal(emitted_geom_coords)
                        normal_table.append(geom_normal)
                        synthetic_normal_index = len(normal_table)
                    out_vn = synthetic_normal_index

                planned_corners.append(PlannedCorner(
                    output_v=out_v, output_vt=out_vt, output_vn=out_vn,
                    source_corner=corner,
                    local_position=piece.document.vertex(corner.vertex),
                    world_position=output_coord_by_key[key]))

            emitted_positions = [corner.world_position for corner in planned_corners]
            geom_normal = math3d.polygon_geometric_normal(emitted_positions)
            emitted_area = math3d.polygon_area(emitted_positions)

            display = face.material_name or "default"
            config = piece.document.material_for(face.material_name) if face.material_name else None
            if config is not None:
                archive_material = material_archive_by_config_key[config.fingerprint]
            else:
                archive_material = material_archive_by_config_key[
                    "missing:%s:%s" % (piece.piece_id, display)]

            planned_faces.append(PlannedFace(
                piece_id=piece.piece_id, record=face,
                archive_material=archive_material, corners=planned_corners,
                emitted_order_reversed=reverse_winding,
                geometric_normal=geom_normal, area=emitted_area))

    if coordinate_conflicts:
        conflict = coordinate_conflicts[0]
        pair_data = conflict["pair"]
        raise TicketGeometryMismatchError(
            "ticket pair %s of ticket %s names corners that do not coincide after "
            "the signed transforms; refusing to weld them"
            % (pair_data.get("id"), conflict.get("ticket_id")),
            ticket_id=conflict.get("ticket_id"),
            details={"coordinate_conflicts": coordinate_conflicts})

    plan = AssemblyPlan(
        project_id=project_id, units=resolved_units, tickets=list(tickets),
        pieces=list(pieces), positions=components, uv_table=uv_table,
        uv_source_map=uv_map, normal_table=normal_table,
        normal_source_map=normal_map, materials=materials,
        material_lookup=material_lookup, faces=planned_faces,
        generated_at=utc_now_iso(), uv_blocks=uv_blocks)
    return plan


def _format_float(value: float) -> str:
    return math3d.canonical_number(value, digits=6)


def _emit_mtl(plan: AssemblyPlan, output_dir: Path, copy_assets: bool) -> str:
    lines = [
        "# GSB garment material archive",
        "# generated-by: pywavefront.garment",
        "# project: %s" % plan.project_id,
        "# Materials keep their original configuration; equal display names with",
        "# different fingerprints are emitted as distinct materials.",
    ]
    texture_dir = output_dir / "textures"
    for index, material in enumerate(plan.materials, start=1):
        lines.append("# ---- material %d ----" % index)
        lines.append("# display-name: %s" % material.display_name)
        lines.append("# config-fingerprint: %s" % material.fingerprint)
        for source in material.sources:
            lines.append("# source: piece=%s mtl=%s name=%s file=%s" % (
                source["piece_id"], source["source_mtl"],
                source["display_name"], source["source_file"]))
        lines.append("newmtl %s" % material.archive_name)
        config = material.config
        if config is not None:
            lines.append("Ka %s" % " ".join(_format_float(v) for v in config.ambient[:3]))
            lines.append("Kd %s" % " ".join(_format_float(v) for v in config.diffuse[:3]))
            lines.append("Ks %s" % " ".join(_format_float(v) for v in config.specular[:3]))
            lines.append("Ke %s" % " ".join(_format_float(v) for v in config.emissive[:3]))
            lines.append("Ns %s" % _format_float(config.shininess))
            lines.append("d %s" % _format_float(config.transparency))
            lines.append("Ni %s" % _format_float(config.optical_density))
            lines.append("illum %d" % config.illumination)
            for map_statement, map_name in sorted(config.maps.items()):
                emitted_map = map_name
                source_mtl_path = Path(config.source_file)
                candidate = source_mtl_path.parent / map_name
                if copy_assets and candidate.exists():
                    texture_dir.mkdir(parents=True, exist_ok=True)
                    safe_name = slugify(Path(map_name).stem, "texture") + Path(map_name).suffix
                    destination_name = "%02d_%s" % (index, safe_name)
                    destination = texture_dir / destination_name
                    if not destination.exists() or destination.read_bytes() != candidate.read_bytes():
                        shutil.copyfile(candidate, destination)
                    emitted_map = "textures/%s" % destination_name
                    material.emitted_map_rewrites[map_statement] = emitted_map
                lines.append("%s %s" % (map_statement, emitted_map))
        else:
            lines.append("Kd 0.800000 0.800000 0.800000")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _emit_obj(plan: AssemblyPlan) -> str:
    lines = [
        "# GSB garment archived assembly",
        "# format: gsb-garment-archive/1",
        "# project: %s" % plan.project_id,
        "# generated-at: %s" % plan.generated_at,
        "# units: %s" % plan.units,
        "# ticket-count: %d" % len(plan.tickets),
    ]
    for ticket in plan.tickets:
        lines.append("# ticket: %s seam=%s version=%d pairs=%d signature=%s" % (
            ticket.ticket_id, ticket.seam_id, ticket.version, len(ticket.pairs),
            "yes" if ticket.signature else "no"))
    for piece in plan.pieces:
        transform = piece.transform
        lines.append("# orientation: piece=%s source=%s units=%s determinant=%.6f "
                     "mirrored=%s winding-reversed=%s signer=%s" % (
                         piece.piece_id, piece.document.source_name, transform.units,
                         transform.determinant, str(transform.mirrored).lower(),
                         str(transform.mirrored).lower(),
                         transform.signer or "unsigned"))
    lines.append("# Shared position groups are marked below; full provenance is in manifest.json")
    lines.append("mtllib %s" % ARCHIVE_MTL_NAME)

    lines.append("")
    lines.append("# ---- positions (%d) ----" % len(plan.positions))
    for component in plan.positions:
        if len(component.members) > 1:
            lines.append("# shared-position index=%d pairs=%s ticket-groups=%s members=%s" % (
                component.index, ",".join(component.pair_ids) or "-",
                ",".join(component.ticket_ids) or "-",
                ",".join(member["label"] for member in component.members)))
        lines.append("v %s" % " ".join(_format_float(v) for v in component.coord))

    lines.append("")
    lines.append("# ---- texture coordinates (%d; output index 1 is fallback) ----"
                 % len(plan.uv_table))
    uv_blocks = getattr(plan, "uv_blocks", [])
    for block in uv_blocks:
        lines.append("# uv-block piece=%s output-indices=%d..%d source-vt-count=%d" % (
            block["piece_id"], block["start_index"], block["end_index"], block["count"]))
    for uv in plan.uv_table:
        lines.append("vt %s %s" % (_format_float(uv[0]), _format_float(uv[1])))

    lines.append("")
    lines.append("# ---- shading normals (%d; transformed per signed placement) ----"
                 % len(plan.normal_table))
    for normal in plan.normal_table:
        lines.append("vn %s" % " ".join(_format_float(v) for v in normal))

    lines.append("")
    lines.append("# ---- faces (original boundary attributes preserved per corner) ----")
    previous_material: Optional[str] = None
    current_piece: Optional[str] = None
    for planned_face in plan.faces:
        if planned_face.piece_id != current_piece:
            current_piece = planned_face.piece_id
            piece = next(p for p in plan.pieces if p.piece_id == current_piece)
            lines.append("# ===== piece %s source=%s =====" % (
                current_piece, piece.document.source_name))
            lines.append("o Garment_%s" % slugify(current_piece, "piece"))
            previous_material = None
        record = planned_face.record
        lines.append("# face piece=%s ordinal=%d source-line=%d object=%s group=%s "
                     "material-display=%s archive-material=%s winding=%s" % (
                         planned_face.piece_id, record.ordinal, record.line_number,
                         record.object_name or "-", record.group_name or "-",
                         record.material_name or "default", planned_face.archive_material,
                         "reversed-for-mirror" if planned_face.emitted_order_reversed else "original"))
        if planned_face.archive_material != previous_material:
            lines.append("usemtl %s" % planned_face.archive_material)
            previous_material = planned_face.archive_material
        tokens = [
            "%d/%d/%d" % (corner.output_v, corner.output_vt, corner.output_vn)
            for corner in planned_face.corners
        ]
        lines.append("f " + " ".join(tokens))

    return "\n".join(lines) + "\n"


def build_manifest(plan: AssemblyPlan) -> Dict[str, Any]:
    positions = []
    for component in plan.positions:
        positions.append({
            "index": component.index,
            "coordinate": [round(v, 9) for v in component.coord],
            "shared": len(component.members) > 1,
            "pair_ids": component.pair_ids,
            "ticket_ids": component.ticket_ids,
            "members": component.members,
        })

    uvs = []
    for index, uv in enumerate(plan.uv_table, start=1):
        source = None
        for (piece_id, vt_index), out_index in plan.uv_source_map.items():
            if out_index == index:
                source = {"piece_id": piece_id, "vt_index": vt_index}
                break
        uvs.append({"index": index, "value": [uv[0], uv[1]], "source": source})

    normals = []
    for index, normal in enumerate(plan.normal_table, start=1):
        source = None
        for (piece_id, vn_index), out_index in plan.normal_source_map.items():
            if out_index == index:
                source = {"piece_id": piece_id, "vn_index": vn_index}
                break
        normals.append({"index": index, "value": [round(v, 9) for v in normal],
                        "source": source})

    materials = []
    for material in plan.materials:
        materials.append({
            "archive_name": material.archive_name,
            "display_name": material.display_name,
            "fingerprint": material.fingerprint,
            "config": material.config.config_payload() if material.config is not None else None,
            "sources": material.sources,
            "map_rewrites": material.emitted_map_rewrites,
        })

    faces = []
    orientation = []
    for piece in plan.pieces:
        transform = piece.transform
        orientation.append({
            "piece_id": piece.piece_id,
            "source_obj": piece.document.source_name,
            "units": transform.units,
            "matrix": list(transform.matrix),
            "determinant": transform.determinant,
            "mirrored": transform.mirrored,
            "winding_reversed": transform.mirrored,
            "signer": transform.signer,
            "signature": transform.signature,
        })

    for planned in plan.faces:
        record = planned.record
        output_corners = []
        for corner in planned.corners:
            output_corners.append({
                "v": corner.output_v, "vt": corner.output_vt, "vn": corner.output_vn,
                "source_corner": corner.source_corner.to_dict(),
                "local_position": [round(v, 9) for v in corner.local_position],
                "world_position": [round(v, 9) for v in corner.world_position],
                "uv": plan.uv_table[corner.output_vt - 1],
                "normal": [round(v, 9) for v in plan.normal_table[corner.output_vn - 1]],
            })
        faces.append({
            "id": "%s-F%03d" % (planned.piece_id, record.ordinal),
            "piece_id": planned.piece_id,
            "source_file": record.source_file,
            "face_ordinal": record.ordinal,
            "line_number": record.line_number,
            "object": record.object_name,
            "group": record.group_name,
            "material_display": record.material_name,
            "material_archive": planned.archive_material,
            "winding_reversed": planned.emitted_order_reversed,
            "geometric_normal": [round(v, 9) for v in planned.geometric_normal],
            "area": planned.area,
            "output_corners": output_corners,
            "source_tokens": [corner.token() for corner in record.corners],
        })

    shared_groups = [
        {"position_index": component.index,
         "coordinate": [round(v, 9) for v in component.coord],
         "pair_ids": component.pair_ids,
         "ticket_ids": component.ticket_ids,
         "members": component.members}
        for component in plan.positions if len(component.members) > 1
    ]

    return {
        "format": FORMAT_MANIFEST,
        "project_id": plan.project_id,
        "generated_at": plan.generated_at,
        "units": plan.units,
        "archive": {"obj": ARCHIVE_OBJ_NAME, "mtl": ARCHIVE_MTL_NAME,
                     "manifest": ARCHIVE_MANIFEST_NAME},
        "tickets": [ticket.to_dict() for ticket in plan.tickets],
        "orientation": orientation,
        "positions": positions,
        "shared_position_groups": shared_groups,
        "uvs": uvs,
        "normals": normals,
        "materials": materials,
        "faces": faces,
        "counts": {
            "positions": len(plan.positions),
            "shared_positions": len(shared_groups),
            "uvs": len(plan.uv_table),
            "normals": len(plan.normal_table),
            "materials": len(plan.materials),
            "faces": len(plan.faces),
        },
    }


@dataclass
class GarmentAssembly:
    output_dir: Path
    obj_path: Path
    mtl_path: Path
    manifest_path: Path
    manifest: Dict[str, Any]

    @property
    def shared_groups(self) -> List[Dict[str, Any]]:
        return self.manifest.get("shared_position_groups", [])

    def to_summary(self) -> Dict[str, Any]:
        return {
            "output_dir": str(self.output_dir),
            "obj": str(self.obj_path),
            "mtl": str(self.mtl_path),
            "manifest": str(self.manifest_path),
            "counts": self.manifest.get("counts", {}),
            "shared_position_groups": len(self.shared_groups),
        }


def write_assembly(plan: AssemblyPlan, output_dir: Any, copy_assets: bool = True) -> GarmentAssembly:
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    obj_text = _emit_obj(plan)
    mtl_text = _emit_mtl(plan, output_dir, copy_assets)
    manifest = build_manifest(plan)
    manifest_text = json.dumps(manifest, ensure_ascii=False, indent=2)

    obj_path = output_dir / ARCHIVE_OBJ_NAME
    mtl_path = output_dir / ARCHIVE_MTL_NAME
    manifest_path = output_dir / ARCHIVE_MANIFEST_NAME
    atomic_write_text(obj_path, obj_text)
    atomic_write_text(mtl_path, mtl_text)
    atomic_write_text(manifest_path, manifest_text)
    return GarmentAssembly(output_dir=output_dir, obj_path=obj_path,
                           mtl_path=mtl_path, manifest_path=manifest_path,
                           manifest=manifest)


def build_garment(pieces: Sequence[LoadedPiece],
                  tickets: Sequence[SeamTicket],
                  output_dir: Any,
                  project_id: str = "garment-project",
                  units: Optional[str] = None,
                  copy_assets: bool = True) -> GarmentAssembly:
    """Plan and write a complete archived garment in one call."""
    plan = plan_assembly(pieces, tickets, project_id=project_id, units=units)
    return write_assembly(plan, output_dir, copy_assets=copy_assets)


def load_archive(archive_dir: Any) -> GarmentAssembly:
    """Reopen an archived garment from its manifest and OBJ files."""
    archive_dir = Path(archive_dir)
    manifest_path = archive_dir / ARCHIVE_MANIFEST_NAME
    if not manifest_path.exists():
        raise FileNotFoundError("no %s in %s" % (ARCHIVE_MANIFEST_NAME, archive_dir))
    manifest = json.loads(read_text_file(manifest_path))
    return GarmentAssembly(
        output_dir=archive_dir,
        obj_path=archive_dir / ARCHIVE_OBJ_NAME,
        mtl_path=archive_dir / ARCHIVE_MTL_NAME,
        manifest_path=manifest_path,
        manifest=manifest)
