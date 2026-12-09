"""Faithful, dependency-free reader for the source OBJ/MTL cut pieces.

Unlike the rendering-oriented pywavefront parser this keeps the original face
statements (including polygon order and every ``v/vt/vn`` corner reference),
which is what the ticket validation and provenance reports need.  Every file
read goes through :func:`read_text_file` so a local-edit session can prove it
only touched the connected seam's pieces.
"""

from __future__ import annotations

import contextvars
import hashlib
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .model import canonical_json

_READ_TRACE: "contextvars.ContextVar[Optional[List[str]]]" = contextvars.ContextVar(
    "gsb_garment_read_trace", default=None)


@contextmanager
def trace_reads():
    """Collect absolute paths read by garment source readers in this block."""
    records: List[str] = []
    token = _READ_TRACE.set(records)
    try:
        yield records
    finally:
        _READ_TRACE.reset(token)


def read_text_file(path: Any, encoding: str = "utf-8") -> str:
    path = Path(path)
    trace = _READ_TRACE.get()
    if trace is not None:
        trace.append(str(path))
    return path.read_text(encoding=encoding)


def _strip_comment(line: str) -> str:
    hash_index = line.find("#")
    if hash_index >= 0:
        return line[:hash_index]
    return line


def _parse_float_list(values: Sequence[str], count: Optional[int] = None) -> List[float]:
    numbers = [float(value) for value in values]
    if count is not None and len(numbers) < count:
        numbers.extend([0.0] * (count - len(numbers)))
    return numbers


@dataclass
class MaterialConfig:
    """The full configuration of one ``newmtl`` definition.

    Material identity for composition is the configuration fingerprint, never
    the display name: two sources may both call a material ``fabric`` while
    defining different colors or maps and must stay distinct.
    """

    name: str
    source_file: str
    source_mtl: str
    diffuse: List[float] = field(default_factory=lambda: [0.8, 0.8, 0.8, 1.0])
    ambient: List[float] = field(default_factory=lambda: [0.2, 0.2, 0.2, 1.0])
    specular: List[float] = field(default_factory=lambda: [0.0, 0.0, 0.0, 1.0])
    emissive: List[float] = field(default_factory=lambda: [0.0, 0.0, 0.0, 1.0])
    transparency: float = 1.0
    shininess: float = 0.0
    optical_density: float = 1.0
    illumination: int = 0
    maps: Dict[str, str] = field(default_factory=dict)

    def config_payload(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "diffuse": [round(v, 8) for v in self.diffuse],
            "ambient": [round(v, 8) for v in self.ambient],
            "specular": [round(v, 8) for v in self.specular],
            "emissive": [round(v, 8) for v in self.emissive],
            "transparency": round(self.transparency, 8),
            "shininess": round(self.shininess, 8),
            "optical_density": round(self.optical_density, 8),
            "illumination": self.illumination,
            "maps": dict(sorted(self.maps.items())),
        }

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(
            canonical_json(self.config_payload()).encode("utf-8")).hexdigest()

    def to_dict(self) -> Dict[str, Any]:
        data = self.config_payload()
        data["fingerprint"] = self.fingerprint
        data["source_file"] = self.source_file
        data["source_mtl"] = self.source_mtl
        return data


@dataclass
class FaceCorner:
    """One corner of an original face statement (1-based OBJ indices)."""

    vertex: int
    texcoord: Optional[int] = None
    normal: Optional[int] = None

    def token(self) -> str:
        if self.texcoord is None and self.normal is None:
            return str(self.vertex)
        if self.texcoord is None:
            return "%d//%d" % (self.vertex, self.normal)
        if self.normal is None:
            return "%d/%d" % (self.vertex, self.texcoord)
        return "%d/%d/%d" % (self.vertex, self.texcoord, self.normal)

    def to_dict(self) -> Dict[str, Any]:
        return {"v": self.vertex, "vt": self.texcoord, "vn": self.normal}


@dataclass
class FaceRecord:
    """An original ``f`` statement with provenance."""

    ordinal: int
    line_number: int
    corners: List[FaceCorner]
    material_name: Optional[str]
    object_name: Optional[str]
    group_name: Optional[str]
    source_file: str

    def corner_keys(self) -> List[Tuple[str, int]]:
        # Piece id is attached by the SourceDocument owner; here only indices.
        return [corner.vertex for corner in self.corners]

    def to_provenance(self, piece_id: str,
                      vertices: Optional[Sequence[Sequence[float]]] = None,
                      texcoords: Optional[Sequence[Sequence[float]]] = None,
                      normals: Optional[Sequence[Sequence[float]]] = None) -> Dict[str, Any]:
        corners = []
        for corner in self.corners:
            entry: Dict[str, Any] = {
                "v": corner.vertex,
                "vt": corner.texcoord,
                "vn": corner.normal,
            }
            if vertices is not None and 1 <= corner.vertex <= len(vertices):
                entry["position"] = list(vertices[corner.vertex - 1])
            if texcoords is not None and corner.texcoord is not None and \
                    1 <= corner.texcoord <= len(texcoords):
                entry["uv"] = list(texcoords[corner.texcoord - 1])
            if normals is not None and corner.normal is not None and \
                    1 <= corner.normal <= len(normals):
                entry["normal"] = list(normals[corner.normal - 1])
            corners.append(entry)
        return {
            "piece_id": piece_id,
            "source_file": self.source_file,
            "face_ordinal": self.ordinal,
            "line_number": self.line_number,
            "object": self.object_name,
            "group": self.group_name,
            "material_display": self.material_name,
            "corners": corners,
            "tokens": [corner.token() for corner in self.corners],
        }


@dataclass
class SourceDocument:
    """Parsed contents of one source OBJ plus its MTL configurations."""

    path: Path
    vertices: List[List[float]] = field(default_factory=list)
    texcoords: List[List[float]] = field(default_factory=list)
    normals: List[List[float]] = field(default_factory=list)
    faces: List[FaceRecord] = field(default_factory=list)
    materials: Dict[str, MaterialConfig] = field(default_factory=dict)
    material_order: List[str] = field(default_factory=list)
    mtl_files: List[str] = field(default_factory=list)

    @property
    def source_name(self) -> str:
        return self.path.name

    def vertex(self, index: int) -> List[float]:
        return list(self.vertices[index - 1])

    def texcoord(self, index: int) -> List[float]:
        return list(self.texcoords[index - 1])

    def normal(self, index: int) -> List[float]:
        return list(self.normals[index - 1])

    def material_for(self, display_name: Optional[str]) -> Optional[MaterialConfig]:
        if display_name is None:
            return None
        return self.materials.get(display_name)


def read_mtl(path: Any) -> Dict[str, MaterialConfig]:
    """Parse an MTL file into display-name -> MaterialConfig mappings."""
    path = Path(path)
    text = read_text_file(path)
    materials: Dict[str, MaterialConfig] = {}
    order: List[str] = []
    current: Optional[MaterialConfig] = None

    def ensure_current(name: str) -> MaterialConfig:
        nonlocal current
        if current is None or current.name != name:
            current = MaterialConfig(name=name, source_file=str(path),
                                     source_mtl=path.name)
            materials[name] = current
            order.append(name)
        return current

    for raw_line in text.splitlines():
        line = _strip_comment(raw_line).strip()
        if not line:
            continue
        parts = line.split()
        statement = parts[0]
        values = parts[1:]
        if statement == "newmtl":
            ensure_current(" ".join(values))
        elif current is None:
            # Material properties before any newmtl are ignored by strict MTL.
            continue
        elif statement == "Kd":
            current.diffuse = _parse_float_list(values, 4)
        elif statement == "Ka":
            current.ambient = _parse_float_list(values, 4)
        elif statement == "Ks":
            current.specular = _parse_float_list(values, 4)
        elif statement == "Ke":
            current.emissive = _parse_float_list(values, 4)
        elif statement in ("d", "Tr"):
            alpha = float(values[0])
            current.transparency = alpha if statement == "d" else 1.0 - alpha
            current.diffuse[3] = current.transparency
        elif statement == "Ns":
            current.shininess = float(values[0])
        elif statement == "Ni":
            current.optical_density = float(values[0])
        elif statement == "illum":
            current.illumination = int(float(values[0]))
        elif statement in ("map_Kd", "map_Ka", "map_Ks", "map_Ns", "map_d",
                           "map_Bump", "map_bump", "bump"):
            # Map lines may carry options; the file name is the final token
            # unless an option consumes following tokens (handled simply here by
            # taking the last token, which is the common authored form).
            current.maps[statement] = values[-1] if values else ""
    return materials


def _resolve_index(token_index: int, table_length: int) -> int:
    if token_index < 0:
        return table_length + token_index + 1
    return token_index


def read_obj_document(path: Any, encoding: str = "utf-8",
                      load_materials: bool = True) -> SourceDocument:
    """Parse an OBJ file preserving original face statements and indices."""
    path = Path(path)
    text = read_text_file(path, encoding=encoding)
    document = SourceDocument(path=path)
    current_material: Optional[str] = None
    current_object: Optional[str] = None
    current_group: Optional[str] = None
    face_ordinal = 0

    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = _strip_comment(raw_line).strip()
        if not line:
            continue
        parts = line.split()
        statement = parts[0]
        values = parts[1:]

        if statement == "v":
            numbers = _parse_float_list(values[:3], 3)
            document.vertices.append(numbers[:3])
        elif statement == "vt":
            document.texcoords.append(_parse_float_list(values[:2], 2)[:2])
        elif statement == "vn":
            document.normals.append(_parse_float_list(values[:3], 3)[:3])
        elif statement == "mtllib":
            mtl_name = " ".join(values)
            document.mtl_files.append(mtl_name)
            if load_materials:
                mtl_path = path.parent / mtl_name
                if mtl_path.exists():
                    parsed = read_mtl(mtl_path)
                    for name, config in parsed.items():
                        document.materials[name] = config
                        if name not in document.material_order:
                            document.material_order.append(name)
        elif statement in ("usemtl", "usemat"):
            current_material = " ".join(values)
        elif statement == "o":
            current_object = " ".join(values) or None
        elif statement == "g":
            current_group = " ".join(values) or None
        elif statement == "f":
            face_ordinal += 1
            corners: List[FaceCorner] = []
            for token in values:
                fields = token.split("/")
                vertex_index = _resolve_index(int(fields[0]), len(document.vertices))
                texcoord_index = None
                normal_index = None
                if len(fields) >= 2 and fields[1] != "":
                    texcoord_index = _resolve_index(int(fields[1]),
                                                     len(document.texcoords))
                if len(fields) >= 3 and fields[2] != "":
                    normal_index = _resolve_index(int(fields[2]),
                                                  len(document.normals))
                corners.append(FaceCorner(vertex=vertex_index,
                                          texcoord=texcoord_index,
                                          normal=normal_index))
            document.faces.append(FaceRecord(
                ordinal=face_ordinal,
                line_number=line_number,
                corners=corners,
                material_name=current_material,
                object_name=current_object,
                group_name=current_group,
                source_file=str(path),
            ))
    return document
