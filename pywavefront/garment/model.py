"""Domain objects for signed garment composition and seam tickets.

A ticket is the *only* authority for welding positions: each :class:`SeamPair`
names two original source corners (piece id + 1-based OBJ ``v`` index) that
must share one position index in the finished garment.  Coincident corners
that never appear in a ticket keep their own position indices.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import math3d

FORMAT_TICKET = "gsb-garment-seam-ticket/1"
FORMAT_PROJECT = "gsb-garment-project/1"
FORMAT_MANIFEST = "gsb-garment-manifest/1"


def canonical_json(payload: Any) -> str:
    """Deterministic JSON text used for fingerprints and signatures."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False)


def fingerprint(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def sign_payload(payload: Any, secret: str) -> str:
    """HMAC-SHA256 signature over the canonical JSON of ``payload``."""
    return hmac.new(secret.encode("utf-8"), canonical_json(payload).encode("utf-8"),
                    hashlib.sha256).hexdigest()


def verify_signature(payload: Any, signature: str, secret: str) -> bool:
    expected = sign_payload(payload, secret)
    return hmac.compare_digest(expected, signature or "")


@dataclass(frozen=True)
class CornerRef:
    """A stable reference to one original position corner of a source piece.

    ``vertex`` is the 1-based index of the ``v`` line in the source OBJ,
    matching ordinary OBJ index numbering.
    """

    piece_id: str
    vertex: int

    def __post_init__(self):
        if not isinstance(self.piece_id, str) or not self.piece_id:
            raise ValueError("CornerRef.piece_id must be a non-empty string")
        if not isinstance(self.vertex, int) or isinstance(self.vertex, bool) or self.vertex < 1:
            raise ValueError("CornerRef.vertex must be a positive 1-based index")

    @property
    def key(self) -> Tuple[str, int]:
        return (self.piece_id, self.vertex)

    def label(self) -> str:
        return "%s#v%d" % (self.piece_id, self.vertex)

    def to_dict(self) -> Dict[str, Any]:
        return {"piece": self.piece_id, "vertex": self.vertex}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CornerRef":
        if isinstance(data, CornerRef):
            return data
        if "piece" in data:
            return cls(str(data["piece"]), int(data["vertex"]))
        # Compact form: {"piece_id": ..., "vertex_index": ...}
        return cls(str(data["piece_id"]), int(data["vertex_index"]))

    @classmethod
    def parse(cls, text: str) -> "CornerRef":
        """Parse ``piece:vertex`` or ``piece#vN`` compact references."""
        value = str(text).strip()
        if "#v" in value:
            piece, index = value.split("#v", 1)
            return cls(piece.strip(), int(index))
        if ":" in value:
            piece, index = value.rsplit(":", 1)
            return cls(piece.strip(), int(index))
        raise ValueError("corner reference must look like 'piece:vertex', got %r" % text)


@dataclass
class SeamPair:
    """One ticketed pair of original corners that share a finished position."""

    id: str
    first: CornerRef
    second: CornerRef
    note: str = ""

    def endpoints(self) -> Tuple[CornerRef, CornerRef]:
        return self.first, self.second

    def other(self, corner: CornerRef) -> CornerRef:
        if corner.key == self.first.key:
            return self.second
        if corner.key == self.second.key:
            return self.first
        raise ValueError("corner %s is not part of pair %s" % (corner.label(), self.id))

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "id": self.id,
            "a": self.first.to_dict(),
            "b": self.second.to_dict(),
        }
        if self.note:
            data["note"] = self.note
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SeamPair":
        return cls(
            id=str(data["id"]),
            first=CornerRef.from_dict(data["a"]),
            second=CornerRef.from_dict(data["b"]),
            note=str(data.get("note", "")),
        )


@dataclass
class SeamTicket:
    """A signed ticket for one connected seam, listing every weld pair."""

    ticket_id: str
    seam_id: str
    pairs: List[SeamPair] = field(default_factory=list)
    version: int = 1
    name: str = ""
    signed_by: Optional[str] = None
    signature: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    format: str = FORMAT_TICKET

    def pair_by_id(self, pair_id: str) -> Optional[SeamPair]:
        for pair in self.pairs:
            if pair.id == pair_id:
                return pair
        return None

    def corner_keys(self) -> List[Tuple[str, int]]:
        keys: List[Tuple[str, int]] = []
        for pair in self.pairs:
            keys.append(pair.first.key)
            keys.append(pair.second.key)
        return keys

    def involved_pieces(self) -> List[str]:
        seen: List[str] = []
        for key in self.corner_keys():
            if key[0] not in seen:
                seen.append(key[0])
        return seen

    def signature_payload(self) -> Dict[str, Any]:
        return {
            "format": self.format,
            "ticket_id": self.ticket_id,
            "seam_id": self.seam_id,
            "version": self.version,
            "pairs": [pair.to_dict() for pair in self.pairs],
        }

    def sign(self, secret: str, signer: str = "garment-workshop") -> "SeamTicket":
        self.signed_by = signer
        self.signature = sign_payload(self.signature_payload(), secret)
        return self

    def verify(self, secret: str) -> bool:
        if not self.signature:
            return False
        return verify_signature(self.signature_payload(), self.signature, secret)

    def fingerprint(self) -> str:
        return fingerprint(self.signature_payload())

    def to_dict(self) -> Dict[str, Any]:
        data = {
            "format": self.format,
            "ticket_id": self.ticket_id,
            "seam_id": self.seam_id,
            "version": self.version,
            "name": self.name,
            "signed_by": self.signed_by,
            "signature": self.signature,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "metadata": copy.deepcopy(self.metadata),
            "pairs": [pair.to_dict() for pair in self.pairs],
        }
        return data

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SeamTicket":
        pairs = [SeamPair.from_dict(item) for item in data.get("pairs", [])]
        return cls(
            ticket_id=str(data["ticket_id"]),
            seam_id=str(data.get("seam_id", data["ticket_id"])),
            pairs=pairs,
            version=int(data.get("version", 1)),
            name=str(data.get("name", "")),
            signed_by=data.get("signed_by"),
            signature=data.get("signature"),
            created_at=data.get("created_at"),
            updated_at=data.get("updated_at"),
            metadata=dict(data.get("metadata", {})),
            format=str(data.get("format", FORMAT_TICKET)),
        )

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    @classmethod
    def from_json(cls, text: str) -> "SeamTicket":
        return cls.from_dict(json.loads(text))


@dataclass
class SignedTransform:
    """A geometric placement for one piece, optionally signed.

    The matrix is row-major 4x4.  Convenience constructors cover identity,
    translation and mirror placements used by the two-panel composition.
    """

    matrix: List[float] = field(default_factory=math3d.identity_matrix)
    units: str = "cm"
    signer: Optional[str] = None
    signature: Optional[str] = None
    note: str = ""

    def __post_init__(self):
        if len(self.matrix) != 16:
            raise ValueError("transform matrix must contain 16 floats")
        self.matrix = [float(value) for value in self.matrix]

    @classmethod
    def identity(cls, units: str = "cm") -> "SignedTransform":
        return cls(matrix=math3d.identity_matrix(), units=units)

    @classmethod
    def translation(cls, offset: Sequence[float], units: str = "cm") -> "SignedTransform":
        return cls(matrix=math3d.translation_matrix(offset), units=units)

    @classmethod
    def mirror(cls, axis: str = "x", translation: Sequence[float] = (0, 0, 0),
               units: str = "cm") -> "SignedTransform":
        return cls(matrix=math3d.mirror_matrix(axis, translation), units=units,
                   note="mirror across %s axis" % axis)

    @property
    def determinant(self) -> float:
        return math3d.matrix_determinant(self.matrix)

    @property
    def mirrored(self) -> bool:
        return math3d.is_mirror(self.matrix)

    def payload(self) -> Dict[str, Any]:
        return {"matrix": self.matrix, "units": self.units}

    def sign(self, secret: str, signer: str = "pattern-room") -> "SignedTransform":
        self.signer = signer
        self.signature = sign_payload(self.payload(), secret)
        return self

    def verify(self, secret: str) -> bool:
        if not self.signature:
            return False
        return verify_signature(self.payload(), self.signature, secret)

    def apply_point(self, point: Vec3Like) -> List[float]:
        return math3d.apply_point(self.matrix, point)

    def transform_normal(self, normal: Vec3Like) -> List[float]:
        return math3d.transform_normal(self.matrix, normal)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "matrix": self.matrix,
            "units": self.units,
            "signer": self.signer,
            "signature": self.signature,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "SignedTransform":
        if isinstance(data, SignedTransform):
            return data
        if isinstance(data, Sequence) and not isinstance(data, (str, bytes)):
            return cls(matrix=list(data))
        matrix_data = data.get("matrix")
        if matrix_data is None:
            axis = data.get("mirror_axis") or data.get("mirror")
            translation = data.get("translation", (0, 0, 0))
            if axis:
                transform = cls.mirror(str(axis), translation, units=str(data.get("units", "cm")))
            else:
                transform = cls.translation(translation, units=str(data.get("units", "cm")))
        else:
            matrix_data = math3d.mat4_from_rows(matrix_data) if matrix_data and isinstance(
                matrix_data[0], (list, tuple)) else list(matrix_data)
            transform = cls(matrix=matrix_data, units=str(data.get("units", "cm")),
                            note=str(data.get("note", "")))
        transform.signer = data.get("signer")
        transform.signature = data.get("signature")
        return transform


Vec3Like = Sequence[float]


@dataclass
class PieceSpec:
    """One source OBJ cut piece participating in a project."""

    piece_id: str
    obj_path: str
    transform: SignedTransform = field(default_factory=SignedTransform.identity)
    mtl_path: Optional[str] = None
    role: str = "panel"
    display_name: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.piece_id,
            "obj": self.obj_path,
            "mtl": self.mtl_path,
            "role": self.role,
            "display_name": self.display_name or self.piece_id,
            "transform": self.transform.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "PieceSpec":
        return cls(
            piece_id=str(data["id"]),
            obj_path=str(data["obj"]),
            mtl_path=data.get("mtl"),
            transform=SignedTransform.from_dict(data.get("transform", {})),
            role=str(data.get("role", "panel")),
            display_name=str(data.get("display_name", "")),
        )


@dataclass
class SeamRef:
    """Project-level pointer to a ticket file and its graph neighbours."""

    seam_id: str
    ticket_path: str
    connected_to: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {"id": self.seam_id, "ticket": self.ticket_path,
                "connected_to": list(self.connected_to)}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SeamRef":
        return cls(str(data["id"]), str(data["ticket"]),
                   list(data.get("connected_to", [])))


@dataclass
class ProjectManifest:
    """The ``project.json`` index for a garment working directory."""

    project_id: str
    name: str = "garment-project"
    units: str = "cm"
    pieces: List[PieceSpec] = field(default_factory=list)
    seams: List[SeamRef] = field(default_factory=list)
    current_version: Optional[int] = None
    format: str = FORMAT_PROJECT
    metadata: Dict[str, Any] = field(default_factory=dict)

    def piece(self, piece_id: str) -> PieceSpec:
        for piece in self.pieces:
            if piece.piece_id == piece_id:
                return piece
        raise KeyError("unknown piece %r" % piece_id)

    def seam(self, seam_id: str) -> SeamRef:
        for seam in self.seams:
            if seam.seam_id == seam_id:
                return seam
        raise KeyError("unknown seam %r" % seam_id)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "format": self.format,
            "project_id": self.project_id,
            "name": self.name,
            "units": self.units,
            "current_version": self.current_version,
            "pieces": [piece.to_dict() for piece in self.pieces],
            "seams": [seam.to_dict() for seam in self.seams],
            "metadata": copy.deepcopy(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ProjectManifest":
        return cls(
            project_id=str(data["project_id"]),
            name=str(data.get("name", "garment-project")),
            units=str(data.get("units", "cm")),
            pieces=[PieceSpec.from_dict(item) for item in data.get("pieces", [])],
            seams=[SeamRef.from_dict(item) for item in data.get("seams", [])],
            current_version=data.get("current_version"),
            format=str(data.get("format", FORMAT_PROJECT)),
            metadata=dict(data.get("metadata", {})),
        )

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    @classmethod
    def from_json(cls, text: str) -> "ProjectManifest":
        return cls.from_dict(json.loads(text))
