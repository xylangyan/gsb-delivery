# -*- coding: utf-8 -*-
"""
Local integer-grid patch component for existing Geobuf packages.

The patrol hand-over workflow keeps the received Geobuf ("上一版成品") as the
archive and applies signed, integer-grid adjustments ("复核纸" 工单) to named
ring vertices without re-encoding the whole GeoJSON:

* records are located by feature occurrence number (要素出现号), geometry
  sub-path (几何子路径), ring (环) and reopened-ring vertex ordinal
  (实际顶点序号);
* the seam closing vertex is the same actual point as the ring origin --
  addressing the closing alias (the regenerated last point) resolves to the
  origin and a repeated identical signature is applied only once;
* all adjustments are integer units of the package's stored quantisation
  grid (precision is read from the package and never changed);
* untouched coordinates, properties, value/key encoding and precision are
  preserved; protobuf re-serialisation may change message length;
* incompatible targets signed against the same actual point -- including the
  origin/seam-end alias pair and several batch documents -- raise/collect a
  :class:`PatchConflictError` with every signing position named;
* work orders may declare the business archive version they were written
  against.  Approved vertex insertions/deletions are tracked in a manifest
  with stable point identities, so a late old-version order resolves to the
  original point even when a newly inserted point now occupies the same
  display ordinal; corrections for revoked points are reported as conflicts
  and the previous approved volume is kept.

Only confirmed closed ring components (Polygon / MultiPolygon rings encoded
with the closing seam) are edited.  No topology repair is performed; any other
Geobuf package passes through untouched.
"""

from __future__ import annotations

import copy
import json
import os
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from . import geobuf_pb2
from .decode import Decoder


# The library's own geometry type code table (see Decoder.geometry_types).
_TYPE_NAMES: Tuple[str, ...] = Decoder.geometry_types
_TYPE_CODES: Dict[str, int] = {name: code for code, name in enumerate(_TYPE_NAMES)}

ORIGIN_ROLE = "origin"
DISTINCT_ROLE = "distinct"
SEAM_ROLE = "seam_closure"

CONFLICT_INCOMPATIBLE = "incompatible_targets"
CONFLICT_REVOKED = "point_revoked"
CONFLICT_NOT_FOUND = "address_not_found"
CONFLICT_NOT_CLOSED = "ring_not_closed"
CONFLICT_BAD_ORDER = "invalid_order"


class PatchError(Exception):
    """Base class for the local patch component."""


class PatchConflictError(PatchError):
    """Raised when signed adjustments cannot be reconciled.

    ``conflicts`` is a list of plain JSON-serialisable conflict records, each
    naming the actual point and every signing position involved.
    """

    def __init__(self, conflicts: List[Dict[str, Any]]):
        self.conflicts = conflicts
        messages = [c.get("message", c.get("code", "conflict")) for c in conflicts]
        super().__init__("; ".join(messages))


class PatchApplicationError(PatchError):
    """A non-conflict failure while applying a patch (bad address, ...)."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _as_int_pair(value: Any, what: str) -> List[int]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise PatchApplicationError("%s must be a [x, y] integer pair" % what)
    out = []
    for axis in value:
        if isinstance(axis, bool) or not isinstance(axis, int):
            raise PatchApplicationError(
                "%s must use stored integer-grid units, got %r" % (what, axis))
        out.append(int(axis))
    return out


def _feature_id(feature: "geobuf_pb2.Data.Feature") -> Any:
    kind = feature.WhichOneof("id_type")
    if kind == "id":
        return feature.id
    if kind == "int_id":
        return feature.int_id
    return None


# ---------------------------------------------------------------------------
# Ring model: a decoded ring with its raw delta span in the protobuf message
# ---------------------------------------------------------------------------

@dataclass
class Ring:
    """One closed ring as laid out inside a ``Data.Geometry.coords`` array."""

    ring_uid: str
    feature_index: int
    feature_occurrence: int
    feature_id: Any
    geometry: "geobuf_pb2.Data.Geometry"
    geometry_type: str
    path: List[int]
    ring_index: int
    length_index: Optional[int]   # index into geometry.lengths of the leaf len
    coord_start: int             # first coords entry of this ring
    stored_len: int              # L: number of delta-encoded distinct vertices
    dim: int
    deltas: List[int] = field(default_factory=list)
    quantized: List[List[int]] = field(default_factory=list)
    point_uids: List[str] = field(default_factory=list)
    revoked_uids: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    address: Dict[str, Any] = field(default_factory=dict)

    @property
    def reopened_len(self) -> int:
        """Number of vertices a normal Decoder reopen returns (L + seam)."""
        return self.stored_len + 1

    def q_at_slot(self, slot: int) -> List[int]:
        return list(self.quantized[slot])

    def uid_at_ordinal(self, vertex: int) -> Tuple[str, str, int]:
        """Map a reopened-ring display ordinal to (uid, role, distinct slot).

        Ordinal ``0`` is the origin; ordinals ``1..L-1`` are distinct stored
        vertices; ordinal ``L`` is the regenerated seam closure, which is the
        same actual point as the origin.
        """
        if vertex == 0:
            return self.point_uids[0], ORIGIN_ROLE, 0
        if vertex == self.stored_len:
            return self.point_uids[0], SEAM_ROLE, 0
        if 1 <= vertex < self.stored_len:
            return self.point_uids[vertex], DISTINCT_ROLE, vertex
        raise PatchApplicationError(
            "vertex %d out of range for ring %s (reopened ordinals 0..%d)"
            % (vertex, self.ring_uid, self.stored_len))

    def ordinal_of_uid(self, uid: str) -> int:
        return self.point_uids.index(uid)

    def to_inventory(self, quantized_override: Optional[List[List[int]]] = None) -> Dict[str, Any]:
        q = self.quantized if quantized_override is None else quantized_override
        sequence = [list(p) for p in q]
        # Normal Decoder reopen appends the first raw delta pair, which equals
        # the quantized origin; expose the full reopened integer sequence.
        reopened = [list(p) for p in sequence] + [list(sequence[0])]
        return {
            "ring_uid": self.ring_uid,
            "feature_occurrence": self.feature_occurrence,
            "feature_index": self.feature_index,
            "feature_id": self.feature_id,
            "geometry_type": self.geometry_type,
            "geometry_path": list(self.path),
            "ring": self.ring_index,
            "lengths_leaf_index": self.length_index,
            "stored_length": self.stored_len,
            "reopened_length": len(reopened),
            "closed": bool(sequence) and reopened[-1] == reopened[0],
            "quantized": sequence,
            "reopened_quantized": reopened,
            "raw_deltas": list(self.deltas),
            "point_uids": list(self.point_uids),
        }


class PackageModel:
    """Parsed Geobuf ``Data`` plus the addressable closed-ring inventory."""

    def __init__(self, pbf: bytes):
        self.pbf_original = bytes(pbf)
        self.data = geobuf_pb2.Data()
        self.data.ParseFromString(pbf)
        self.precision = int(self.data.precision)  # 0 is the default and valid
        self.e = 10 ** self.precision
        self.dim = int(self.data.dimensions) or 2
        self.rings: List[Ring] = []
        self.features: List[Dict[str, Any]] = []
        self._uid_seq = 0
        self._build_inventory()

    # -- construction -----------------------------------------------------

    def _new_point_uid(self, ring: Ring) -> str:
        self._uid_seq += 1
        return "%s#new%d" % (ring.ring_uid, self._uid_seq)

    def _build_inventory(self) -> None:
        data_type = self.data.WhichOneof("data_type")
        if data_type == "feature_collection":
            fc = self.data.feature_collection
            for fi, feature in enumerate(fc.features):
                fid = _feature_id(feature)
                self.features.append({
                    "feature_index": fi,
                    "feature_occurrence": fi + 1,
                    "id": fid,
                    "has_geometry": feature.HasField("geometry"),
                })
                self._collect_geometry(
                    feature.geometry, path_prefix=[],
                    feature_index=fi, feature_occurrence=fi + 1, feature_id=fid)
        elif data_type == "feature":
            feature = self.data.feature
            fid = _feature_id(feature)
            self.features.append({
                "feature_index": 0, "feature_occurrence": 1,
                "id": fid, "has_geometry": feature.HasField("geometry")})
            self._collect_geometry(
                feature.geometry, path_prefix=[],
                feature_index=0, feature_occurrence=1, feature_id=fid)
        elif data_type == "geometry":
            self.features.append({
                "feature_index": 0, "feature_occurrence": 0,
                "id": None, "has_geometry": True})
            self._collect_geometry(
                self.data.geometry, path_prefix=[],
                feature_index=0, feature_occurrence=0, feature_id=None)
        else:
            raise PatchApplicationError("Geobuf Data has no feature collection, "
                                        "feature or geometry payload")

    def _collect_geometry(self, geometry, path_prefix, feature_index,
                          feature_occurrence, feature_id) -> None:
        type_name = _TYPE_NAMES[geometry.type] if 0 <= geometry.type < len(_TYPE_NAMES) \
            else "UNKNOWN_%d" % geometry.type

        if type_name == "GeometryCollection":
            for gi, sub in enumerate(geometry.geometries):
                self._collect_geometry(
                    sub, path_prefix + [gi], feature_index,
                    feature_occurrence, feature_id)
            return

        if type_name == "Polygon":
            self._collect_polygon(
                geometry, path_prefix, feature_index,
                feature_occurrence, feature_id, multi_polygon_p=None)
        elif type_name == "MultiPolygon":
            self._collect_multi_polygon(
                geometry, path_prefix, feature_index,
                feature_occurrence, feature_id)
        # Point / MultiPoint / LineString / MultiLineString carry no closed
        # ring addressed by this component; they are left untouched.

    def _make_ring(self, geometry, path, ring_index, length_index,
                   coord_start, stored_len, feature_index,
                   feature_occurrence, feature_id, type_name) -> Ring:
        ring_uid = "f%d:%s:%s:r%d" % (
            feature_index,
            "" if feature_id is None else str(feature_id),
            ".".join(str(p) for p in path) or "-",
            ring_index)
        segment = [int(geometry.coords[coord_start + t])
                   for t in range(stored_len * self.dim)]
        quantized: List[List[int]] = []
        acc = [0] * self.dim
        for k in range(stored_len):
            p = [acc[j] + segment[k * self.dim + j] for j in range(self.dim)]
            quantized.append(p)
            acc = p
        uids = ["%s#pt%d" % (ring_uid, k) for k in range(stored_len)]
        location = {
            "feature_occurrence": feature_occurrence,
            "feature_index": feature_index,
            "feature_id": feature_id,
            "geometry_type": type_name,
            "path": list(path),
            "ring": ring_index,
        }
        return Ring(
            ring_uid=ring_uid, feature_index=feature_index,
            feature_occurrence=feature_occurrence, feature_id=feature_id,
            geometry=geometry, geometry_type=type_name, path=list(path),
            ring_index=ring_index, length_index=length_index,
            coord_start=coord_start, stored_len=stored_len, dim=self.dim,
            deltas=segment, quantized=quantized, point_uids=uids,
            address=location)

    def _collect_polygon(self, geometry, path, feature_index,
                         feature_occurrence, feature_id, multi_polygon_p) -> None:
        # Mirror Decoder.decode_multi_line(is_closed=True).
        if len(geometry.lengths) == 0:
            stored_len = len(geometry.coords) // self.dim
            if stored_len <= 0:
                return
            ring = self._make_ring(
                geometry, path, 0, None, 0, stored_len,
                feature_index, feature_occurrence, feature_id, "Polygon")
            self.rings.append(ring)
            return

        cursor = 0
        for r, leaf in enumerate(geometry.lengths):
            stored_len = int(leaf)
            if stored_len <= 0:
                continue
            ring = self._make_ring(
                geometry, path, r, r, cursor * self.dim, stored_len,
                feature_index, feature_occurrence, feature_id, "Polygon")
            self.rings.append(ring)
            cursor += stored_len

    def _collect_multi_polygon(self, geometry, path_prefix, feature_index,
                              feature_occurrence, feature_id) -> None:
        # Mirror Decoder.decode_multi_polygon.
        lengths = geometry.lengths
        if len(lengths) == 0:
            stored_len = len(geometry.coords) // self.dim
            if stored_len > 0:
                ring = self._make_ring(
                    geometry, path_prefix + [0], 0, None, 0, stored_len,
                    feature_index, feature_occurrence, feature_id,
                    "MultiPolygon")
                self.rings.append(ring)
            return

        num_polygons = int(lengths[0])
        j = 1
        coord_cursor = 0
        for p in range(num_polygons):
            if j >= len(lengths):
                break
            num_rings = int(lengths[j])
            j += 1
            for r in range(num_rings):
                if j >= len(lengths):
                    break
                leaf_index = j
                stored_len = int(lengths[j])
                j += 1
                if stored_len <= 0:
                    continue
                ring = self._make_ring(
                    geometry, path_prefix + [p], r, leaf_index,
                    coord_cursor * self.dim, stored_len,
                    feature_index, feature_occurrence, feature_id,
                    "MultiPolygon")
                self.rings.append(ring)
                coord_cursor += stored_len

    # -- lookup -------------------------------------------------------------

    def find_ring(self, feature_index: int, path: Sequence[int],
                  ring_index: int) -> Ring:
        key = (int(feature_index), tuple(int(x) for x in path), int(ring_index))
        for ring in self.rings:
            if (ring.feature_index, tuple(ring.path), ring.ring_index) == key:
                return ring
        raise PatchApplicationError(
            "no closed ring at feature occurrence %d, geometry path %s, ring %d"
            % (feature_index + 1 if feature_index >= 0 else feature_index,
               list(path), ring_index))

    def serialize(self) -> bytes:
        return self.data.SerializeToString()

    def decoded(self) -> Any:
        return Decoder().decode(self.serialize())

    # -- manifest / stable identity ----------------------------------------

    def snapshot_manifest(self, version: str,
                           parent: Optional[str] = None,
                           note: Optional[str] = None) -> Dict[str, Any]:
        rings = []
        for ring in self.rings:
            points = []
            for k, uid in enumerate(ring.point_uids):
                points.append({
                    "uid": uid,
                    "ordinal": k,
                    "role": DISTINCT_ROLE,
                    "quantized": list(ring.quantized[k]),
                    "state": "active",
                })
            if ring.point_uids:
                points.append({
                    "uid": ring.point_uids[0],
                    "ordinal": ring.stored_len,
                    "role": SEAM_ROLE,
                    "quantized": list(ring.quantized[0]),
                    "state": "active",
                })
            for uid, info in ring.revoked_uids.items():
                points.append(dict(info, uid=uid, state="revoked"))
            rings.append({
                "ring_uid": ring.ring_uid,
                "address": dict(ring.address),
                "stored_length": ring.stored_len,
                "points": points,
            })
        manifest = {
            "format": "geobuf-patch-manifest/1",
            "version": version,
            "parent_version": parent,
            "note": note,
            "precision": self.precision,
            "dimensions": self.dim,
            "features": copy.deepcopy(self.features),
            "duplicate_ids": duplicate_id_groups(self.features),
            "rings": rings,
        }
        return manifest

    # -- structural edits (approved insert / revoke) -----------------------

    def _rebuild_ring_segment(self, ring: Ring, new_q: List[List[int]]) -> None:
        """Rewrite the owning geometry coords for one ring from absolutes."""
        new_segment: List[int] = []
        acc = [0] * self.dim
        for q in new_q:
            for j in range(self.dim):
                new_segment.append(int(q[j]) - acc[j])
            acc = [int(q[j]) for j in range(self.dim)]

        geom_coords = ring.geometry.coords
        start = ring.coord_start
        old_end = start + ring.stored_len * self.dim
        whole = [int(v) for v in geom_coords]
        rebuilt = whole[:start] + new_segment + whole[old_end:]
        del geom_coords[:]
        geom_coords.extend(rebuilt)

        new_len = len(new_q)
        if ring.length_index is not None:
            ring.geometry.lengths[ring.length_index] = new_len
        ring.stored_len = new_len
        ring.deltas = list(new_segment)
        ring.quantized = [list(q) for q in new_q]
        ring.coord_start = start  # offsets of later rings shift; caller reloads

    def insert_vertex(self, location: Dict[str, Any], at: int,
                      quantized: Sequence[int]) -> Ring:
        """Approved insertion of one original vertex at reopened ordinal ``at``.

        ``at`` is a display ordinal in the reopened ring (0..L).  Inserting at
        ``L`` appends a new last distinct vertex before the seam; inserting at
        ``0`` would replace the origin identity and is rejected because the
        seam must keep closing to the archive origin.
        """
        ring = self.resolve_ring_address(location)
        q = _as_int_pair(quantized, "insert quantized coordinate")
        if at == 0:
            raise PatchApplicationError(
                "insert at ordinal 0 would change the closed origin; insert at "
                "1..%d instead" % ring.stored_len)
        if at > ring.stored_len:
            raise PatchApplicationError(
                "insert ordinal %d out of range (reopened ordinals 1..%d)"
                % (at, ring.stored_len))
        insert_slot = at if at < ring.stored_len else ring.stored_len
        new_q = [list(p) for p in ring.quantized]
        new_q.insert(insert_slot, q)
        new_uid = self._new_point_uid(ring)
        ring.point_uids.insert(insert_slot, new_uid)
        self._rebuild_ring_segment(ring, new_q)
        self._reindex_rings_after(ring)
        return ring

    def delete_vertex(self, location: Dict[str, Any], at: int) -> Ring:
        """Approved revocation (deletion) of one original vertex."""
        ring = self.resolve_ring_address(location)
        if at == ring.stored_len:
            # Seam alias: deleting the closure alias means deleting origin.
            at = 0
        if at == 0:
            raise PatchApplicationError(
                "revoking the origin is not supported by the ring patch "
                "component (it is the seam anchor); revoke a distinct vertex "
                "1..%d" % (ring.stored_len - 1))
        if not (1 <= at < ring.stored_len):
            raise PatchApplicationError(
                "delete ordinal %d out of range for ring %s" % (at, ring.ring_uid))
        uid = ring.point_uids[at]
        last_q = list(ring.quantized[at])
        new_q = [list(p) for p in ring.quantized]
        new_q.pop(at)
        ring.point_uids.pop(at)
        ring.revoked_uids[uid] = {
            "uid": uid,
            "last_ordinal": at,
            "quantized": last_q,
            "reason": "approved_revocation",
        }
        self._rebuild_ring_segment(ring, new_q)
        self._reindex_rings_after(ring)
        return ring

    def _reindex_rings_after(self, changed: Ring) -> None:
        """Recompute coord spans for every ring sharing the mutated coords."""
        for ring in self.rings:
            if ring.geometry is changed.geometry:
                self._recalc_geometry_spans(ring.geometry)
                break

    def _recalc_geometry_spans(self, geometry) -> None:
        """Recompute coord_start / stored_len for rings of one geometry."""
        owner_rings = [r for r in self.rings if r.geometry is geometry]
        if not owner_rings:
            return
        if len(geometry.lengths) == 0:
            owner_rings[0].coord_start = 0
            owner_rings[0].stored_len = len(geometry.coords) // self.dim
            owner_rings[0].deltas = [
                int(geometry.coords[t]) for t in range(owner_rings[0].stored_len * self.dim)]
            owner_rings[0].quantized = _accumulate(
                owner_rings[0].deltas, self.dim, owner_rings[0].stored_len)
            return
        cursor = 0
        for ring in owner_rings:
            leaf = int(geometry.lengths[ring.length_index])
            ring.stored_len = leaf
            ring.coord_start = cursor * self.dim
            ring.deltas = [int(geometry.coords[ring.coord_start + t])
                           for t in range(leaf * self.dim)]
            ring.quantized = _accumulate(ring.deltas, self.dim, leaf)
            cursor += leaf

    # -- address resolution ------------------------------------------------

    def resolve_ring_address(self, address: Dict[str, Any]) -> Ring:
        feature_index = address.get("feature_index")
        if feature_index is None:
            occ = address.get("feature", address.get("feature_occurrence"))
            if occ is None:
                raise PatchApplicationError("order is missing feature occurrence")
            feature_index = int(occ) - 1
        path = address.get("path", address.get("geometry_path", [])) or []
        ring_index = int(address.get("ring", 0))
        return self.find_ring(int(feature_index), path, ring_index)

    def resolve_order(self, order: Dict[str, Any],
                      manifests: Optional[Dict[str, Dict[str, Any]]] = None
                      ) -> Dict[str, Any]:
        """Resolve one work order to a concrete current-model point."""
        manifests = manifests or {}
        signed = normalize_order(order)
        declared_version = signed.get("version")
        address = {
            "feature_index": signed["feature_index"],
            "path": signed["path"],
            "ring": signed["ring"],
        }
        signed_vertex = signed["vertex"]

        if declared_version and declared_version in manifests:
            return self._resolve_versioned(signed, manifests[declared_version], address)

        ring = self.resolve_ring_address(address)
        uid, role, slot = ring.uid_at_ordinal(signed_vertex)
        base_q = list(ring.quantized[slot])
        delta = self._effective_delta(signed, base_q)
        return {
            "order": signed,
            "ring": ring,
            "slot": slot,
            "uid": uid,
            "role": role,
            "signed_vertex": signed_vertex,
            "base_quantized": base_q,
            "effective_delta": delta,
            "declared_version": declared_version,
            "current_ordinal": slot,
            "status": "ok",
        }

    def _resolve_versioned(self, signed: Dict[str, Any], manifest: Dict[str, Any],
                           address: Dict[str, Any]) -> Dict[str, Any]:
        # Locate the ring in the declared archive manifest.
        mring = None
        for candidate in manifest.get("rings", []):
            a = candidate["address"]
            if (int(a.get("feature_index", a.get("feature_occurrence", 1) - 1))
                    == signed["feature_index"]
                    and tuple(a.get("path") or []) == tuple(signed["path"])
                    and int(a.get("ring", 0)) == signed["ring"]):
                mring = candidate
                break
        if mring is None:
            raise PatchApplicationError(
                "declared archive version %s has no ring at %s"
                % (signed["version"], address))

        vertex = signed["vertex"]
        target_point = None
        if vertex == int(mring["stored_length"]):
            # Seam alias in the archived reopen: origin point.
            target_point = next(p for p in mring["points"]
                                if p["role"] == ORIGIN_ROLE or p["ordinal"] == 0)
            alias_role = SEAM_ROLE
        else:
            for p in mring["points"]:
                if p["ordinal"] == vertex and p["role"] == DISTINCT_ROLE:
                    target_point = p
                    alias_role = DISTINCT_ROLE
                    break
        if target_point is None:
            raise PatchApplicationError(
                "vertex %d not present in archive version %s ring %s"
                % (vertex, signed["version"], mring["ring_uid"]))

        uid = target_point["uid"]
        archived_q = [int(v) for v in target_point["quantized"]]

        # Map the stable identity into the current volume.
        current_ring = self.find_ring(
            signed["feature_index"], signed["path"], signed["ring"])
        if uid in current_ring.revoked_uids or uid not in current_ring.point_uids:
            return {
                "order": signed, "ring": current_ring, "slot": None,
                "uid": uid, "role": alias_role, "signed_vertex": vertex,
                "base_quantized": archived_q,
                "effective_delta": None, "declared_version": signed["version"],
                "current_ordinal": None, "status": CONFLICT_REVOKED,
            }
        slot = current_ring.point_uids.index(uid)
        current_q = list(current_ring.quantized[slot])
        delta = self._effective_delta(signed, archived_q)
        return {
            "order": signed, "ring": current_ring, "slot": slot,
            "uid": uid, "role": alias_role, "signed_vertex": vertex,
            "base_quantized": archived_q,
            "current_quantized": current_q,
            "effective_delta": delta, "declared_version": signed["version"],
            "current_ordinal": slot, "status": "ok",
        }

    @staticmethod
    def _effective_delta(signed: Dict[str, Any], base_q: Sequence[int]) -> List[int]:
        if signed.get("delta") is not None:
            return list(signed["delta"])
        target = _as_int_pair(signed["target"], "target")
        return [target[j] - int(base_q[j]) for j in range(2)]


# ---------------------------------------------------------------------------
# Order normalization / batch aggregation
# ---------------------------------------------------------------------------

def normalize_order(order: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(order, dict):
        raise PatchApplicationError("work order must be a JSON object, got %r" % type(order))
    if "vertex" not in order:
        raise PatchApplicationError("work order is missing 'vertex': %r" % order)
    if "feature" not in order and "feature_index" not in order:
        raise PatchApplicationError("work order is missing 'feature' occurrence: %r" % order)

    feature_index = order.get("feature_index")
    if feature_index is None:
        feature_index = int(order["feature"]) - 1
    else:
        feature_index = int(feature_index)

    path = order.get("path", order.get("geometry_path", [])) or []
    if isinstance(path, int):
        path = [path]
    path = [int(x) for x in path]
    ring_index = int(order.get("ring", 0))
    vertex = int(order["vertex"])

    normalized = {
        "order_id": order.get("order_id") or order.get("id"),
        "batch_id": order.get("batch_id"),
        "version": order.get("version"),
        "feature": feature_index + 1,
        "feature_index": feature_index,
        "path": path,
        "ring": ring_index,
        "vertex": vertex,
        "note": order.get("note"),
    }
    if order.get("delta") is not None:
        normalized["delta"] = _as_int_pair(order["delta"], "delta")
    if order.get("target") is not None:
        normalized["target"] = _as_int_pair(order["target"], "target")
    if "delta" not in normalized and "target" not in normalized:
        raise PatchApplicationError(
            "order %s must provide 'delta' or 'target'" % normalized["order_id"])
    return normalized


def load_batches(source: Any) -> List[Dict[str, Any]]:
    """Normalise a batch list / dict / JSON string / file path into batches."""
    if isinstance(source, str):
        if os.path.exists(source):
            with open(source, "r", encoding="utf-8") as fh:
                source = json.load(fh)
        else:
            source = json.loads(source)
    if isinstance(source, dict) and "orders" in source:
        return [source]
    if isinstance(source, list):
        if all(isinstance(item, dict) and "orders" in item for item in source):
            return source
        return [{"batch_id": None, "orders": source}]
    raise PatchApplicationError("unsupported batch source: %r" % type(source))


def duplicate_id_groups(features: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    groups: Dict[Any, List[int]] = {}
    for feat in features:
        fid = feat.get("id")
        if fid is None:
            continue
        groups.setdefault(fid, []).append(feat["feature_occurrence"])
    return [{"id": fid, "occurrences": occ}
            for fid, occ in groups.items() if len(occ) > 1]


# ---------------------------------------------------------------------------
# Planning / applying
# ---------------------------------------------------------------------------

@dataclass
class EditPlan:
    model: PackageModel
    signs: List[Dict[str, Any]]
    edits: List[Dict[str, Any]]
    conflicts: List[Dict[str, Any]]
    alignments: List[Dict[str, Any]]


def build_plan(model: PackageModel, batches: Sequence[Dict[str, Any]],
              manifests: Optional[Dict[str, Dict[str, Any]]] = None) -> EditPlan:
    signs: List[Dict[str, Any]] = []
    for batch in batches:
        batch_id = batch.get("batch_id") or batch.get("id")
        batch_version = batch.get("version")
        for raw_order in batch.get("orders", []):
            order = dict(raw_order)
            order.setdefault("batch_id", batch_id)
            if batch_version and "version" not in order:
                order["version"] = batch_version
            resolved = model.resolve_order(order, manifests)
            resolved["batch_id"] = batch_id
            signs.append(resolved)

    conflicts: List[Dict[str, Any]] = []
    revoked = [s for s in signs if s["status"] == CONFLICT_REVOKED]
    for sign in revoked:
        order = sign["order"]
        conflicts.append({
            "code": CONFLICT_REVOKED,
            "message": (
                "工单 %s 指向归档版本 %s 中已被核准撤销的点 uid=%s；"
                "保前一版卷，不应用该更正"
                % (order.get("order_id"), order.get("version"), sign["uid"])),
            "point": _point_descriptor(sign),
            "signatures": [_signature(sign)],
        })

    # Group successful signs by stable actual point identity.
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for sign in signs:
        if sign["status"] != "ok":
            continue
        groups.setdefault(sign["uid"], []).append(sign)

    edits: List[Dict[str, Any]] = []
    alignments: List[Dict[str, Any]] = []
    for uid, group in groups.items():
        deltas = {tuple(s["effective_delta"]) for s in group}
        ring = group[0]["ring"]
        if len(deltas) > 1:
            signatures = [_signature(s) for s in group]
            alias_pair = any(s["role"] == SEAM_ROLE for s in group) and \
                any(s["role"] in (ORIGIN_ROLE, DISTINCT_ROLE) for s in group)
            positions = " / ".join(
                _position_label(s) for s in group)
            conflicts.append({
                "code": CONFLICT_INCOMPATIBLE,
                "message": (
                    "同一实际点 %s 被多个原位置双签且目标互不相容: %s"
                    % (uid, positions)),
                "point": _point_descriptor(group[0]),
                "alias_origin_seam_pair": bool(alias_pair),
                "proposed_deltas": [list(d) for d in sorted(deltas)],
                "signatures": signatures,
            })
            continue

        delta = list(next(iter(deltas)))
        slots = {s["slot"] for s in group}
        if len(slots) > 1:
            # Should be impossible: one uid maps to one current slot.
            conflicts.append({
                "code": CONFLICT_INCOMPATIBLE,
                "message": "uid %s resolved to multiple slots %r" % (uid, slots),
                "point": _point_descriptor(group[0]),
                "signatures": [_signature(s) for s in group],
            })
            continue

        merged = len(group) > 1
        edits.append({
            "uid": uid,
            "ring": ring,
            "slot": group[0]["slot"],
            "delta": delta,
            "signatures": [_signature(s) for s in group],
            "merged": merged,
        })
        if merged:
            roles = sorted({s["role"] for s in group})
            alignments.append({
                "uid": uid,
                "point": _point_descriptor(group[0]),
                "effective_delta": delta,
                "signatures": [_signature(s) for s in group],
                "note": ("多个工单/别名对准同一实际点，合并为一次改动"
                         if len(roles) > 1 or len(group) > 1
                         else "重复签名合并"),
            })

    return EditPlan(model=model, signs=signs, edits=edits,
                    conflicts=conflicts, alignments=alignments)


def _position_label(sign: Dict[str, Any]) -> str:
    o = sign["order"]
    role_cn = {
        ORIGIN_ROLE: "原点(顶点0)",
        DISTINCT_ROLE: "顶点%d" % sign["signed_vertex"],
        SEAM_ROLE: "接缝末点/闭合别名(顶点%d)" % sign["signed_vertex"]}.get(
        sign.get("role"), "顶点%d" % sign["signed_vertex"])
    return ("批件%s/工单%s 要素出现号#%d(id=%s) 子路径%s 环%d 序号%d[%s]"
            % (o.get("batch_id"), o.get("order_id"), o["feature"],
               sign["ring"].feature_id, o["path"], o["ring"],
               o["vertex"], role_cn))


def _location_from_edit(edit: Dict[str, Any]) -> Dict[str, Any]:
    sig = edit["signatures"][0]
    ring: Ring = edit["ring"]
    return {
        "point_uid": edit["uid"],
        "feature_occurrence": sig["feature_occurrence"],
        "feature_index": sig["feature_index"],
        "feature_id": sig["feature_id"],
        "geometry_type": ring.geometry_type,
        "geometry_path": list(sig["geometry_path"]),
        "ring": sig["ring"],
        "current_slot": edit["slot"],
        "current_ordinal": edit["slot"],
        "signed_vertex": sig["vertex"],
        "signed_role": sig["signed_role"],
        "declared_version": sig.get("version"),
        "base_quantized": list(ring.quantized[edit["slot"]]),
    }


def _point_descriptor(sign: Dict[str, Any]) -> Dict[str, Any]:
    ring = sign["ring"]
    o = sign["order"]
    return {
        "point_uid": sign["uid"],
        "feature_occurrence": o["feature"] + 0,  # normalized feature is 1-based
        "feature_index": o["feature_index"],
        "feature_id": ring.feature_id,
        "geometry_type": ring.geometry_type,
        "geometry_path": list(o["path"]),
        "ring": o["ring"],
        "current_slot": sign.get("slot"),
        "current_ordinal": sign.get("current_ordinal"),
        "signed_vertex": sign["signed_vertex"],
        "signed_role": sign["role"],
        "declared_version": sign.get("declared_version"),
        "base_quantized": sign.get("base_quantized"),
    }


def _signature(sign: Dict[str, Any]) -> Dict[str, Any]:
    o = sign["order"]
    return {
        "batch_id": o.get("batch_id"),
        "order_id": o.get("order_id"),
        "version": o.get("version"),
        "feature_occurrence": o["feature"],
        "feature_index": o["feature_index"],
        "feature_id": sign["ring"].feature_id,
        "geometry_path": list(o["path"]),
        "ring": o["ring"],
        "vertex": o["vertex"],
        "signed_role": sign["role"],
        "alias_of_origin": sign["role"] == SEAM_ROLE,
        "delta": o.get("delta"),
        "target": o.get("target"),
        "effective_delta": sign.get("effective_delta"),
        "base_quantized": sign.get("base_quantized"),
        "note": o.get("note"),
    }


def apply_plan(plan: EditPlan) -> bytes:
    """Mutate the plan's model with merged edits and return serialized bytes."""
    if plan.conflicts:
        raise PatchConflictError(plan.conflicts)
    model = plan.model
    # Apply each merged point edit as additive delta-sequence perturbations.
    # The rules are linear and commute; composing them yields the delta
    # sequence of the shifted absolute coordinates while every later
    # untouched absolute vertex stays where it was.
    for edit in plan.edits:
        ring: Ring = edit["ring"]
        slot = int(edit["slot"])
        delta = edit["delta"]
        dim = ring.dim
        for j in range(dim):
            shift = int(delta[j]) if j < len(delta) else 0
            if shift == 0:
                continue
            own_index = ring.coord_start + slot * dim + j
            ring.geometry.coords[own_index] = int(ring.geometry.coords[own_index]) + shift
            if slot + 1 < ring.stored_len:
                next_index = ring.coord_start + (slot + 1) * dim + j
                ring.geometry.coords[next_index] = int(ring.geometry.coords[next_index]) - shift
    return model.serialize()


# ---------------------------------------------------------------------------
# Receipt / inspection / verification
# ---------------------------------------------------------------------------

def inspect_package(pbf: bytes) -> Dict[str, Any]:
    """Full local inventory of a Geobuf package for direct cross-checking."""
    model = PackageModel(pbf)
    decoded = Decoder().decode(pbf)
    return {
        "format": "geobuf-inspection/1",
        "precision": model.precision,
        "dimensions": model.dim,
        "data_type": model.data.WhichOneof("data_type"),
        "feature_count": len(model.features),
        "features": copy.deepcopy(model.features),
        "duplicate_ids": duplicate_id_groups(model.features),
        "rings": [ring.to_inventory() for ring in model.rings],
        "decoded": decoded,
    }


def _raw_diff(before: Ring, after: Ring) -> List[Dict[str, Any]]:
    changes = []
    n = min(len(before.deltas), len(after.deltas))
    for i in range(n):
        if before.deltas[i] != after.deltas[i]:
            changes.append({
                "segment_index": i,
                "vertex_slot": i // before.dim,
                "axis": ("x" if i % before.dim == 0 else "y") if before.dim == 2 else "dim%d" % (i % before.dim),
                "before": before.deltas[i],
                "after": after.deltas[i],
            })
    if len(after.deltas) != len(before.deltas):
        changes.append({"note": "delta segment length changed",
                        "before_length": len(before.deltas),
                        "after_length": len(after.deltas)})
    return changes


def _perturbation_trace(ring: Ring, edit: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Raw delta-sequence positions touched by one merged point edit.

    Moving distinct vertex ``slot`` by ``delta`` adds ``delta`` to its own
    delta entry and subtracts it from the next vertex's delta entry (when
    there is one), so every later absolute vertex stays fixed.  Traces of
    adjacent edits compose at shared boundary indices.
    """
    slot = int(edit["slot"])
    delta = edit["delta"]
    dim = ring.dim
    trace = []

    def axis_name(j: int) -> str:
        return ("x" if j == 0 else "y") if dim == 2 else "dim%d" % j

    for j in range(dim):
        shift = int(delta[j]) if j < len(delta) else 0
        if shift == 0:
            continue
        trace.append({
            "segment_index": slot * dim + j,
            "vertex_slot": slot,
            "axis": axis_name(j),
            "delta_added": shift,
            "role": "own_delta",
        })
        if slot + 1 < ring.stored_len:
            trace.append({
                "segment_index": (slot + 1) * dim + j,
                "vertex_slot": slot + 1,
                "axis": axis_name(j),
                "delta_added": -shift,
                "role": "boundary_compensation",
            })
    return trace


def build_receipt(*, input_pbf: bytes, output_pbf: Optional[bytes],
                  plan: Optional[EditPlan], batches: Sequence[Dict[str, Any]],
                  manifests: Optional[Dict[str, Dict[str, Any]]] = None,
                  output_name: Optional[str] = None,
                  input_name: Optional[str] = None,
                  extra_conflicts: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    before_model = plan.model if plan is not None else PackageModel(input_pbf)
    after_model = PackageModel(output_pbf) if output_pbf is not None else None

    applied = []
    if plan is not None and output_pbf is not None and after_model is not None:
        after_by_uid: Dict[str, Ring] = {r.ring_uid: r for r in after_model.rings}
        for edit in plan.edits:
            ring: Ring = edit["ring"]
            after_ring = after_by_uid.get(ring.ring_uid)
            before_inv = ring.to_inventory()
            after_inv = after_ring.to_inventory() if after_ring else None
            slot = edit["slot"]
            q_before = list(ring.quantized[slot])
            q_after = list(after_ring.quantized[slot]) if after_ring else None
            applied.append({
                "point_uid": edit["uid"],
                "location": _location_from_edit(edit),
                "delta_applied": edit["delta"],
                "quantized_before": q_before,
                "quantized_after": q_after,
                "merged_signatures": edit["signatures"],
                "merged_once": len(edit["signatures"]) > 1,
                "raw_delta_perturbation": _perturbation_trace(ring, edit),
                "ring_raw_delta_diff": _raw_diff(ring, after_ring) if after_ring else [],
                "ring_length_before": before_inv["stored_length"],
                "ring_length_after": after_inv["stored_length"] if after_inv else None,
            })

    conflicts = list(plan.conflicts if plan is not None else [])
    if extra_conflicts:
        conflicts.extend(extra_conflicts)

    receipt = {
        "format": "geobuf-patch-receipt/1",
        "tool": "geobuf.patch",
        "task": "GSB1109-PERSONAL-59965",
        "input_package": input_name,
        "output_package": output_name,
        "precision": before_model.precision,
        "dimensions": before_model.dim,
        "batch_count": len(batches),
        "batches": [{"batch_id": b.get("batch_id") or b.get("id"),
                     "version": b.get("version"),
                     "order_count": len(b.get("orders", []))} for b in batches],
        "feature_count": len(before_model.features),
        "duplicate_ids": duplicate_id_groups(before_model.features),
        "applied_changes": applied,
        "alias_alignments": plan.alignments if plan is not None else [],
        "conflicts": conflicts,
        "ok": not conflicts and output_pbf is not None,
        "inventory_before": [r.to_inventory() for r in before_model.rings],
        "inventory_after": [r.to_inventory() for r in after_model.rings] if after_model else None,
        "manifests": manifests or {},
    }
    return receipt


def verify_receipt(pbf: bytes, receipt: Dict[str, Any]) -> Dict[str, Any]:
    """Independently re-open a package and cross-check a receipt."""
    inspection = inspect_package(pbf)
    checks: List[Dict[str, Any]] = []

    def add(name: str, ok: bool, detail: Any = None) -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail})

    add("precision_preserved", inspection["precision"] == receipt.get("precision"),
        {"package": inspection["precision"], "receipt": receipt.get("precision")})
    add("dimensions_preserved", inspection["dimensions"] == receipt.get("dimensions"),
        {"package": inspection["dimensions"], "receipt": receipt.get("dimensions")})
    add("duplicate_ids_match", inspection["duplicate_ids"] == receipt.get("duplicate_ids"),
        {"package": inspection["duplicate_ids"], "receipt": receipt.get("duplicate_ids")})
    add("ring_count_match", len(inspection["rings"]) == len(receipt.get("inventory_after") or []),
        {"package_rings": len(inspection["rings"]),
         "receipt_rings": len(receipt.get("inventory_after") or [])})

    after_by_uid = {r["ring_uid"]: r for r in inspection["rings"]}
    for change in receipt.get("applied_changes", []):
        uid = change["point_uid"]
        ring_uid = uid.split("#pt")[0].split("#new")[0]
        ring = after_by_uid.get(ring_uid)
        loc = change["location"]
        slot = loc.get("current_slot")
        if ring is None:
            add("changed_point_present:%s" % uid, False, "ring missing")
            continue
        if slot is None:
            # versioned resolution may not carry slot in receipt location;
            # fall back to matching quantized_after.
            expected = change.get("quantized_after")
            found = expected in ring["quantized"]
            add("changed_quantized:%s" % uid, found,
                {"expected": expected, "ring_quantized": ring["quantized"]})
            continue
        actual = ring["quantized"][slot]
        add("changed_quantized:%s" % uid, actual == change.get("quantized_after"),
            {"actual": actual, "expected": change.get("quantized_after")})
        add("ring_length:%s" % ring_uid,
            ring["stored_length"] == change.get("ring_length_after"),
            {"actual": ring["stored_length"], "receipt": change.get("ring_length_after")})

    # Untouched rings must keep their original quantized sequence and raw
    # delta segment exactly as recorded in inventory_before.
    before_by_uid = {r["ring_uid"]: r for r in receipt.get("inventory_before", [])}
    changed_ring_uids = {c["point_uid"].split("#pt")[0].split("#new")[0]
                         for c in receipt.get("applied_changes", [])}
    for ring in inspection["rings"]:
        if ring["ring_uid"] in changed_ring_uids:
            continue
        before = before_by_uid.get(ring["ring_uid"])
        if before is None:
            continue
        add("untouched_raw_sequence:%s" % ring["ring_uid"],
            ring["raw_deltas"] == before["raw_deltas"],
            {"before": before["raw_deltas"], "after": ring["raw_deltas"]})
        add("untouched_quantized:%s" % ring["ring_uid"],
            ring["quantized"] == before["quantized"],
            {"before": before["quantized"], "after": ring["quantized"]})
        add("closure:%s" % ring["ring_uid"], ring["closed"],
            ring["reopened_quantized"][-1])

    ok = all(c["ok"] for c in checks)
    return {"ok": ok, "checks": checks, "summary": {"total": len(checks),
            "failed": sum(1 for c in checks if not c["ok"])}}


# ---------------------------------------------------------------------------
# High-level entry points
# ---------------------------------------------------------------------------

def apply_orders(pbf: bytes,
                 orders: Optional[List[Dict[str, Any]]] = None,
                 batches: Optional[Iterable[Dict[str, Any]]] = None,
                 manifests: Optional[Dict[str, Dict[str, Any]]] = None,
                 strict: bool = True,
                 input_name: Optional[str] = None,
                 output_name: Optional[str] = None) -> "PatchResult":
    """Apply one order list or several batch documents to a Geobuf package.

    Returns a :class:`PatchResult`; when ``strict`` is true (default) any
    conflict raises :class:`PatchConflictError` and no output package is
    produced.  With ``strict=False`` the result carries the conflict receipt
    and ``pbf is None``.
    """
    model = PackageModel(pbf)
    if batches is None:
        batches = load_batches(orders if orders is not None else [])
    else:
        batches = list(batches)
    plan = build_plan(model, batches, manifests)

    if plan.conflicts and strict:
        raise PatchConflictError(plan.conflicts)

    output = None
    receipt = None
    if not plan.conflicts:
        output = apply_plan(plan)
        receipt = build_receipt(
            input_pbf=pbf, output_pbf=output, plan=plan, batches=batches,
            manifests=manifests, output_name=output_name, input_name=input_name)
    else:
        receipt = build_receipt(
            input_pbf=pbf, output_pbf=None, plan=plan, batches=batches,
            manifests=manifests, output_name=output_name, input_name=input_name)

    return PatchResult(pbf=output, receipt=receipt, plan=plan)


@dataclass
class PatchResult:
    pbf: Optional[bytes]
    receipt: Dict[str, Any]
    plan: Optional[EditPlan] = None

    @property
    def ok(self) -> bool:
        return self.pbf is not None and not self.receipt.get("conflicts")

    def write(self, package_path: str, receipt_path: Optional[str] = None,
              manifest_path: Optional[str] = None,
              manifest: Optional[Dict[str, Any]] = None) -> Dict[str, str]:
        if self.pbf is None:
            raise PatchError("cannot write package because the patch has conflicts")
        with open(package_path, "wb") as fh:
            fh.write(self.pbf)
        paths = {"package": package_path}
        if receipt_path is not None:
            with open(receipt_path, "w", encoding="utf-8") as fh:
                json.dump(self.receipt, fh, ensure_ascii=False, indent=2)
            paths["receipt"] = receipt_path
        if manifest_path is not None and manifest is not None:
            with open(manifest_path, "w", encoding="utf-8") as fh:
                json.dump(manifest, fh, ensure_ascii=False, indent=2)
            paths["manifest"] = manifest_path
        return paths


# ---------------------------------------------------------------------------
# Versioned volume session (approved insert / delete + late old orders)
# ---------------------------------------------------------------------------

class PatchSession:
    """Mutable volume with a registry of business archive manifests."""

    def __init__(self, pbf: bytes):
        self.model = PackageModel(pbf)
        self.versions: Dict[str, Dict[str, Any]] = {}
        self.current_version: Optional[str] = None

    def snapshot(self, version: str, parent: Optional[str] = None,
                 note: Optional[str] = None) -> Dict[str, Any]:
        manifest = self.model.snapshot_manifest(version, parent=parent, note=note)
        self.versions[version] = manifest
        self.current_version = version
        return manifest

    def register_manifest(self, manifest: Dict[str, Any]) -> None:
        self.versions[manifest["version"]] = manifest

    def insert_vertex(self, address: Dict[str, Any], at: int,
                      quantized: Sequence[int]) -> Ring:
        return self.model.insert_vertex(address, at, quantized)

    def delete_vertex(self, address: Dict[str, Any], at: int) -> Ring:
        return self.model.delete_vertex(address, at)

    def save(self) -> bytes:
        return self.model.serialize()

    def apply_orders(self, batches: Any, strict: bool = True,
                     input_name: Optional[str] = None,
                     output_name: Optional[str] = None) -> PatchResult:
        batches = load_batches(batches)
        plan = build_plan(self.model, batches, self.versions)
        if plan.conflicts and strict:
            raise PatchConflictError(plan.conflicts)
        output = None
        receipt = None
        if not plan.conflicts:
            output = apply_plan(plan)
            receipt = build_receipt(
                input_pbf=self.model.pbf_original, output_pbf=output,
                plan=plan, batches=batches, manifests=self.versions,
                output_name=output_name, input_name=input_name)
        else:
            receipt = build_receipt(
                input_pbf=self.model.pbf_original, output_pbf=None,
                plan=plan, batches=batches, manifests=self.versions,
                output_name=output_name, input_name=input_name)
        return PatchResult(pbf=output, receipt=receipt, plan=plan)


def _accumulate(deltas: Sequence[int], dim: int, length: int) -> List[List[int]]:
    out: List[List[int]] = []
    acc = [0] * dim
    for k in range(length):
        p = [acc[j] + int(deltas[k * dim + j]) for j in range(dim)]
        out.append(p)
        acc = p
    return out
