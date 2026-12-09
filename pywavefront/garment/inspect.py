"""Inspect an archived garment through an ordinary OBJ reader.

The report combines the archive manifest with a raw re-parse of ``garment.obj``
and a real :class:`pywavefront.Wavefront` load.  It answers the archival
questions from the task: which vertices are actually shared, face winding,
per-corner UVs, per-piece unit orientation, material sources and original
locations.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .builder import ARCHIVE_MANIFEST_NAME, load_archive
from .math3d import close_points, dot, subtract


@dataclass
class ArchiveReport:
    archive_dir: Path
    ok: bool = False
    problems: List[str] = field(default_factory=list)
    manifest: Dict[str, Any] = field(default_factory=dict)
    pywavefront: Dict[str, Any] = field(default_factory=dict)
    welds: List[Dict[str, Any]] = field(default_factory=list)
    coincident_unwelded: List[Dict[str, Any]] = field(default_factory=list)
    winding: List[Dict[str, Any]] = field(default_factory=list)
    inward_faces: List[Dict[str, Any]] = field(default_factory=list)
    materials: List[Dict[str, Any]] = field(default_factory=list)
    colliding_display_names: List[Dict[str, Any]] = field(default_factory=list)
    provenance_complete: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "archive_dir": str(self.archive_dir),
            "ok": self.ok,
            "problems": self.problems,
            "counts": self.manifest.get("counts", {}),
            "pywavefront": self.pywavefront,
            "welds": self.welds,
            "coincident_unwelded": self.coincident_unwelded,
            "winding": self.winding,
            "inward_faces": self.inward_faces,
            "materials": self.materials,
            "colliding_display_names": self.colliding_display_names,
            "provenance_complete": self.provenance_complete,
            "orientation": self.manifest.get("orientation", []),
        }


def _load_with_pywavefront(obj_path: Path) -> Dict[str, Any]:
    try:
        from pywavefront import Wavefront
        scene = Wavefront(str(obj_path), collect_faces=True)
        mesh_info = []
        triangulated_faces = 0
        for mesh in scene.mesh_list:
            mesh_info.append({
                "name": mesh.name,
                "materials": [material.name for material in mesh.materials],
                "collected_faces": len(mesh.faces),
            })
            triangulated_faces += len(mesh.faces)
        return {
            "loaded": True,
            "reader": "pywavefront.Wavefront",
            "vertex_count": len(scene.vertices),
            "material_names": sorted(scene.materials.keys()),
            "mtllibs": list(scene.mtllibs),
            "meshes": mesh_info,
            "triangulated_face_count": triangulated_faces,
        }
    except Exception as exc:  # pragma: no cover - reported to caller
        return {"loaded": False, "reader": "pywavefront.Wavefront",
                "error": "%s: %s" % (type(exc).__name__, exc)}


def inspect_archive(archive_dir: Any, use_pywavefront: bool = True) -> ArchiveReport:
    archive_dir = Path(archive_dir)
    assembly = load_archive(archive_dir)
    manifest = assembly.manifest
    report = ArchiveReport(archive_dir=archive_dir, manifest=manifest)
    problems = report.problems

    if not assembly.obj_path.exists():
        problems.append("missing %s" % assembly.obj_path.name)
    if not assembly.mtl_path.exists():
        problems.append("missing %s" % assembly.mtl_path.name)

    counts = manifest.get("counts", {})

    if use_pywavefront:
        report.pywavefront = _load_with_pywavefront(assembly.obj_path)
        if not report.pywavefront.get("loaded"):
            problems.append("ordinary OBJ reader failed: %s"
                            % report.pywavefront.get("error"))
        else:
            if report.pywavefront["vertex_count"] != counts.get("positions"):
                problems.append(
                    "reader vertex count %d != manifest positions %d"
                    % (report.pywavefront["vertex_count"], counts.get("positions", -1)))
            reader_materials = set(report.pywavefront["material_names"])
            for material in manifest.get("materials", []):
                if material["archive_name"] not in reader_materials:
                    problems.append("material %s not visible to OBJ reader"
                                    % material["archive_name"])

    # Actual shared vertices: every manifest shared group must be referenced by
    # faces of at least two source pieces in the emitted OBJ.
    raw_doc = None
    try:
        from .source import read_obj_document
        raw_doc = read_obj_document(assembly.obj_path)
    except Exception as exc:
        problems.append("cannot re-parse archive OBJ: %s" % exc)

    piece_sections: Dict[str, str] = {}
    if raw_doc is not None:
        for face in raw_doc.faces:
            section = face.object_name or "Garment"
            piece_sections.setdefault(section, face.object_name)
        # Map output v index -> set of emitted object sections using it.
        users: Dict[int, set] = {}
        for face in raw_doc.faces:
            section = face.object_name or "Garment"
            for corner in face.corners:
                users.setdefault(corner.vertex, set()).add(section)
        for group in manifest.get("shared_position_groups", []):
            index = group["position_index"]
            sections = sorted(users.get(index, set()))
            record = {
                "position_index": index,
                "coordinate": group["coordinate"],
                "pair_ids": group["pair_ids"],
                "members": group["members"],
                "referenced_by_object_sections": sections,
            }
            report.welds.append(record)
            member_pieces = {member["piece_id"] for member in group["members"]}
            if len(member_pieces) > 1 and len(sections) < 2:
                problems.append(
                    "shared position %d is not used by faces of two pieces in OBJ"
                    % index)

        # Coincident-but-unticketed positions must remain distinct indices.
        positions = manifest.get("positions", [])
        for i, left in enumerate(positions):
            if left.get("shared"):
                continue
            for right in positions[i + 1:]:
                if right.get("shared"):
                    continue
                if close_points(left["coordinate"], right["coordinate"], 1e-7):
                    report.coincident_unwelded.append({
                        "position_indices": [left["index"], right["index"]],
                        "coordinate": left["coordinate"],
                        "members": [left["members"], right["members"]],
                    })

    # Winding / orientation check: emitted geometric normal should agree with
    # the per-corner shading normals. A mirrored piece whose winding was not
    # corrected shows up here as an inward face.
    for face in manifest.get("faces", []):
        corners = face["output_corners"]
        world = [corner["world_position"] for corner in corners]
        if len(world) >= 3:
            from .math3d import polygon_geometric_normal
            geometric = polygon_geometric_normal(world)
            shading = [corner["normal"] for corner in corners if corner.get("normal")]
            alignment = 0.0
            if shading:
                average = [0.0, 0.0, 0.0]
                for normal in shading:
                    for axis in range(3):
                        average[axis] += normal[axis]
                average = [value / len(shading) for value in average]
                alignment = dot(geometric, average)
            entry = {
                "face_id": face["id"],
                "piece_id": face["piece_id"],
                "winding_reversed": face["winding_reversed"],
                "geometric_normal": [round(v, 6) for v in geometric],
                "normal_alignment": round(alignment, 6),
                "material_archive": face["material_archive"],
            }
            report.winding.append(entry)
            if shading and alignment < -0.5:
                report.inward_faces.append(entry)
    if report.inward_faces:
        problems.append("%d face(s) have winding opposite to shading normals"
                        % len(report.inward_faces))

    # Material source report.
    for material in manifest.get("materials", []):
        report.materials.append({
            "archive_name": material["archive_name"],
            "display_name": material["display_name"],
            "fingerprint": material["fingerprint"][:12],
            "diffuse": (material.get("config") or {}).get("diffuse", [])[:3],
            "shininess": (material.get("config") or {}).get("shininess"),
            "maps": (material.get("config") or {}).get("maps", {}),
            "sources": material["sources"],
        })
    colliding = {}
    for material in manifest.get("materials", []):
        colliding.setdefault(material["display_name"], []).append(material)
    for display, entries in colliding.items():
        fingerprints = {entry["fingerprint"] for entry in entries}
        archive_names = [entry["archive_name"] for entry in entries]
        if len(archive_names) > 1 and len(fingerprints) > 1:
            report.colliding_display_names.append({
                "display_name": display,
                "archive_materials": archive_names,
                "config_fingerprints": sorted(fingerprints),
            })

    # Provenance completeness.
    required = ("source_file", "face_ordinal", "output_corners")
    complete = True
    for face in manifest.get("faces", []):
        if not all(face.get(key) is not None for key in required):
            complete = False
            break
        for corner in face["output_corners"]:
            if "source_corner" not in corner or "world_position" not in corner:
                complete = False
                break
        if not complete:
            break
    report.provenance_complete = complete
    if not complete:
        problems.append("some faces lack original-location provenance")

    report.ok = not problems
    return report


def check_archive(archive_dir: Any) -> List[str]:
    """Return the list of consistency problems (empty list means verified)."""
    return inspect_archive(archive_dir).problems
