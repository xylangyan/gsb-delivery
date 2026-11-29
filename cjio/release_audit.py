"""Release inventory auditing across two LoD tiers of a CityJSON dataset.

The release question answered here: does the *simple* LoD tier cover the
world-coordinate extent of the approved *detailed* LoD tier within per-axis
tolerances, when some ``GeometryInstance`` objects do not yet have a
signed-off placement?

A placement table (see :func:`load_placement_table`) lists, per city object and
control point, the candidate placements.  Instances attached to the same
control point must use the same candidate id in both tiers; different control
points are chosen independently.

Design notes
------------
* Entity geometry uses the quantised CityJSON vertices, therefore the
  ``transform`` (scale/translate) is always applied.  Metadata
  ``geographicalExtent`` is never trusted, ranges are recomputed.
* Template instances reuse ``geometry-templates`` vertices and the candidate
  4x4 instance matrix, which may include rotation.
* A table may declare ``"coordinates": "world"`` (default, CityJSON convention)
  or ``"quantized"``; in the latter case candidate matrices and anchors are
  authored in the model's quantised coordinates and converted with its
  ``transform``.
* For one object/axis/side, an overall extent is a ``min`` (low side) or
  ``max`` (high side) over independent per-component contributions.  The
  shortest/worst shortfall over all complete placements is found in polynomial
  time by enumerating which single component supplies the extremum, instead of
  enumerating the cartesian product of all candidates.
"""

import json
import math
from datetime import datetime

import numpy as np

AXES = ("x", "y", "z")
SIDES = ("min", "max")

VERDICT_PASS = "PASS"
VERDICT_FAIL = "FAIL"
VERDICT_PENDING = "PENDING"
VERDICT_DATA_INCOMPLETE = "DATA-INCOMPLETE"

STATUS_OBJECT_MISSING = "object-missing"
STATUS_NO_VALID_GEOMETRY = "no-valid-geometry"
STATUS_PLACEMENT_INCOMPLETE = "placement-incomplete"

SEARCH_NODE_CAP = 200000
EPS = 1e-9


class PlacementTableError(Exception):
    """Raised when the placement table cannot be interpreted."""


class AuditError(Exception):
    """Raised when the audit itself cannot be completed."""


# ---------------------------------------------------------------------------
# Geometry extraction
# ---------------------------------------------------------------------------
def _world_vertices(cm):
    """Return the model vertices in world coordinates."""
    integers = np.asarray(cm.j.get("vertices", []), dtype=float)
    if integers.size == 0:
        return integers
    if "transform" in cm.j:
        scale = np.asarray(cm.j["transform"]["scale"], dtype=float)
        translate = np.asarray(cm.j["transform"]["translate"], dtype=float)
        return integers * scale + translate
    return integers


def _iter_boundary_indices(boundaries, path=None):
    """Yield ``(vertex_index, boundary_path)`` pairs from nested boundaries."""
    if path is None:
        path = []
    for i, item in enumerate(boundaries):
        if isinstance(item, list):
            yield from _iter_boundary_indices(item, path + [i])
        elif item is not None:
            yield item, tuple(path + [i])


def _template_point_indices(boundaries):
    indices = []
    seen = set()
    for vertex_index, _ in _iter_boundary_indices(boundaries):
        if vertex_index not in seen:
            seen.add(vertex_index)
            indices.append(vertex_index)
    return indices


def _matrix_from_values(values):
    if values is None or len(values) != 16:
        return None
    return np.asarray(values, dtype=float).reshape((4, 4), order="F")


def _quantized_matrix_to_world(matrix, cm):
    """Convert a matrix authored in quantised coordinates to world space.

    CityJSON template vertices are already world coordinates and rotations are
    dimensionless, so the linear (rotation/scale) part is preserved.  Only the
    translation column is expressed in quantised coordinates and converted
    with the model ``transform``.
    """
    scale = np.asarray(cm.j["transform"]["scale"], dtype=float)
    translate = np.asarray(cm.j["transform"]["translate"], dtype=float)
    world = np.array(matrix, dtype=float, copy=True)
    world[:3, 3] = scale * matrix[:3, 3] + translate
    return world


def _quantized_point_to_world(point, cm):
    scale = np.asarray(cm.j["transform"]["scale"], dtype=float)
    translate = np.asarray(cm.j["transform"]["translate"], dtype=float)
    return np.asarray(point, dtype=float) * scale + translate


def _transform_template_points(template_points, matrix):
    """Apply a 4x4 matrix to template vertices, returning world points."""
    points = np.asarray(template_points, dtype=float)
    homo = np.hstack([points, np.ones((points.shape[0], 1))])
    return (matrix @ homo.T).T[:, :3]


def _template_lod(cm, template_index):
    templates = cm.j.get("geometry-templates", {}).get("templates", [])
    if 0 <= template_index < len(templates):
        return str(templates[template_index].get("lod"))
    return None


class RegularGeom:
    """A non-instanced geometry with fixed world-coordinate vertices."""

    def __init__(self, object_id, geom_index, lod, geom_type, points):
        self.object_id = object_id
        self.geom_index = geom_index
        self.lod = lod
        self.geom_type = geom_type
        # points: list of (vertex_index, boundary_path, np.array world point)
        self.points = points

    def source(self, vertex_index, boundary_path, world_point):
        return {
            "object": self.object_id,
            "geometry": self.geom_index,
            "geometry-type": self.geom_type,
            "lod": self.lod,
            "kind": "vertex",
            "vertex-index": int(vertex_index),
            "boundary-path": list(boundary_path),
            "world-point": [float(v) for v in world_point],
        }


class InstanceGeom:
    """A GeometryInstance whose placement depends on a pending decision."""

    def __init__(
        self, object_id, geom_index, lod, template_index, template_points, file_matrix
    ):
        self.object_id = object_id
        self.geom_index = geom_index
        self.lod = lod
        self.template_index = template_index
        self.template_points = template_points
        self.file_matrix = file_matrix

    def source(
        self,
        template_vertex_index,
        local_point,
        world_point,
        matrix,
        anchor,
        candidate,
        control_point,
    ):
        return {
            "object": self.object_id,
            "geometry": self.geom_index,
            "geometry-type": "GeometryInstance",
            "lod": self.lod,
            "kind": "template-point",
            "template": self.template_index,
            "template-vertex-index": int(template_vertex_index),
            "template-point": [float(v) for v in local_point],
            "world-point": [float(v) for v in world_point],
            "instance-matrix": [
                float(v) for v in np.asarray(matrix).flatten(order="F")
            ],
            "anchor": [float(v) for v in anchor] if anchor is not None else None,
            "candidate": candidate,
            "control-point": control_point,
        }


def extract_tier_geometry(cm, lod):
    """Extract every valid geometry of one LoD from a CityJSON model.

    Returns ``{object_id: {"fixed": [RegularGeom], "instances": [InstanceGeom],
    "invalid_geometry": [geom_index]}}``.
    """
    lod = str(lod)
    vertices = _world_vertices(cm)
    templates_block = cm.j.get("geometry-templates", {})
    template_vertices = np.asarray(
        templates_block.get("vertices-templates", []), dtype=float
    )
    templates = templates_block.get("templates", [])
    result = {}
    for object_id, obj in cm.j.get("CityObjects", {}).items():
        entry = {"fixed": [], "instances": [], "invalid_geometry": []}
        for geom_index, geom in enumerate(obj.get("geometry", [])):
            geom_type = geom.get("type")
            if geom_type == "GeometryInstance":
                template_index = geom.get("template")
                geom_lod = geom.get("lod")
                if geom_lod is None:
                    geom_lod = _template_lod(cm, template_index)
                geom_lod = str(geom_lod) if geom_lod is not None else None
                if geom_lod != lod:
                    continue
                if (
                    template_index is None
                    or not (0 <= template_index < len(templates))
                    or template_vertices.size == 0
                ):
                    entry["invalid_geometry"].append(geom_index)
                    continue
                point_indices = _template_point_indices(
                    templates[template_index]["boundaries"]
                )
                entry["instances"].append(
                    InstanceGeom(
                        object_id=object_id,
                        geom_index=geom_index,
                        lod=geom_lod,
                        template_index=template_index,
                        template_points=template_vertices[point_indices],
                        file_matrix=_matrix_from_values(
                            geom.get("transformationMatrix")
                        ),
                    )
                )
                continue
            if str(geom.get("lod")) != lod:
                continue
            points = []
            for vertex_index, boundary_path in _iter_boundary_indices(
                geom.get("boundaries", [])
            ):
                if not (0 <= vertex_index < len(vertices)):
                    continue
                points.append(
                    (
                        vertex_index,
                        boundary_path,
                        np.asarray(vertices[vertex_index], dtype=float),
                    )
                )
            if not points:
                entry["invalid_geometry"].append(geom_index)
                continue
            entry["fixed"].append(
                RegularGeom(
                    object_id=object_id,
                    geom_index=geom_index,
                    lod=lod,
                    geom_type=geom_type,
                    points=points,
                )
            )
        result[object_id] = entry
    return result


# ---------------------------------------------------------------------------
# Placement table
# ---------------------------------------------------------------------------
def load_placement_table(path):
    """Load and validate the alternative placement table.

    Table layout::

        {
          "type": "cjio.placement-table",
          "coordinates": "world",            // or "quantized"
          "control-points": [
            {
              "id": "CP-1",
              "object": "venue",
              "candidates": [
                {
                  "id": "W",
                  "anchor": [x, y, z],
                  "instances": [
                    {"object": "venue", "geometry": 0, "matrix": [16 floats]},
                    {"object": "venue", "geometry": 1}
                  ]
                }
              ]
            }
          ]
        }

    An instance entry without a matrix falls back to the in-file
    ``transformationMatrix``.  Every candidate of one control point must list
    the same instances.
    """
    with open(path, "r", encoding="utf-8-sig") as f:
        table = json.load(f)
    coordinates = table.get("coordinates", "world")
    if coordinates not in ("world", "quantized"):
        raise PlacementTableError(
            "Table 'coordinates' must be 'world' or 'quantized'."
        )
    control_points = table.get("control-points")
    if not isinstance(control_points, list) or not control_points:
        raise PlacementTableError(
            "Placement table must contain a non-empty 'control-points' list."
        )
    parsed = {}
    for cp in control_points:
        cp_id = cp.get("id")
        object_id = cp.get("object")
        if cp_id is None or object_id is None:
            raise PlacementTableError("Each control point needs 'id' and 'object'.")
        candidates = cp.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            raise PlacementTableError(
                "Control point %s has no candidates." % cp_id
            )
        candidate_map = {}
        instance_signature = None
        for cand in candidates:
            cand_id = cand.get("id")
            if cand_id is None:
                raise PlacementTableError(
                    "Candidates of %s need an 'id'." % cp_id
                )
            anchor = cand.get("anchor")
            if anchor is not None and len(anchor) != 3:
                raise PlacementTableError(
                    "Anchor of %s/%s must have 3 components." % (cp_id, cand_id)
                )
            entries = []
            signature = []
            for inst in cand.get("instances", []):
                geom_index = inst.get("geometry")
                inst_object = inst.get("object", object_id)
                if geom_index is None:
                    raise PlacementTableError(
                        "Placement instances need a 'geometry' index."
                    )
                tier = inst.get("tier", "any")
                if tier not in ("any", "approved", "simple"):
                    raise PlacementTableError(
                        "Instance 'tier' must be 'any', 'approved' or 'simple'."
                    )
                matrix = _matrix_from_values(inst.get("matrix"))
                entries.append(
                    {
                        "object": inst_object,
                        "geometry": geom_index,
                        "tier": tier,
                        "matrix": matrix,
                        "anchor": np.asarray(anchor, dtype=float)
                        if anchor is not None
                        else None,
                    }
                )
                signature.append((inst_object, geom_index))
            signature = tuple(sorted(signature))
            if instance_signature is None:
                instance_signature = signature
            elif signature != instance_signature:
                raise PlacementTableError(
                    "All candidates of control point %s must list the same "
                    "instances." % cp_id
                )
            candidate_map[cand_id] = entries
        key = (object_id, cp_id)
        if key in parsed:
            raise PlacementTableError(
                "Duplicate control point %s for object %s." % (cp_id, object_id)
            )
        parsed[key] = candidate_map
    return {"coordinates": coordinates, "control-points": parsed}


# ---------------------------------------------------------------------------
# Per-object placement resolution
# ---------------------------------------------------------------------------
class ResolvedControlPoint:
    def __init__(self, cp_id, object_id, candidate_ids):
        self.cp_id = cp_id
        self.object_id = object_id
        self.candidate_ids = tuple(candidate_ids)
        # tier -> candidate -> list of (InstanceGeom, matrix, anchor or None)
        self.members = {"approved": {}, "simple": {}}

    @property
    def key(self):
        return (self.object_id, self.cp_id)


def resolve_object_placements(
    object_id, geoms, table, tier_name, coordinates, cm
):
    """Bind instances of one object to control points and candidate matrices.

    Returns ``(control_points, unresolved, signed_instances)``.  Instances not
    listed in the placement table but carrying a final in-file
    ``transformationMatrix`` are treated as signed-off fixed placements and
    returned separately; only those without any usable matrix are unresolved.
    """
    cps = {}
    unresolved = []
    signed_instances = []
    if geoms is None:
        return cps, unresolved, signed_instances
    instances_by_index = {inst.geom_index: inst for inst in geoms["instances"]}
    for (table_object, cp_id), candidates in table["control-points"].items():
        if table_object != object_id:
            continue
        first_entries = next(iter(candidates.values()))
        relevant = [
            e
            for e in first_entries
            if e["object"] == object_id
            and e["geometry"] in instances_by_index
            and e["tier"] in ("any", tier_name)
        ]
        if not relevant:
            continue
        key = (object_id, cp_id)
        if key not in cps:
            cps[key] = ResolvedControlPoint(
                cp_id, object_id, tuple(candidates.keys())
            )
        cp = cps[key]
        for cand_id, entries in candidates.items():
            bound = []
            for entry in entries:
                if entry["object"] != object_id or entry["tier"] not in (
                    "any",
                    tier_name,
                ):
                    continue
                inst = instances_by_index.get(entry["geometry"])
                if inst is None:
                    continue
                matrix = entry["matrix"]
                if matrix is None:
                    matrix = inst.file_matrix
                if matrix is None:
                    unresolved.append(
                        {
                            "object": object_id,
                            "geometry": entry["geometry"],
                            "candidate": cand_id,
                            "control-point": cp_id,
                            "reason": "no matrix in table or in file",
                        }
                    )
                    continue
                if coordinates == "quantized":
                    matrix = _quantized_matrix_to_world(matrix, cm)
                    anchor = (
                        _quantized_point_to_world(entry["anchor"], cm)
                        if entry["anchor"] is not None
                        else None
                    )
                else:
                    anchor = entry["anchor"]
                bound.append((inst, matrix, anchor))
            cp.members[tier_name].setdefault(cand_id, []).extend(bound)
    for inst in geoms["instances"]:
        found = any(
            table_object == object_id
            and any(
                e["object"] == object_id
                and e["geometry"] == inst.geom_index
                and e["tier"] in ("any", tier_name)
                for e in next(iter(candidates.values()))
            )
            for (table_object, _cp_id), candidates in table[
                "control-points"
            ].items()
        )
        if not found:
            if inst.file_matrix is not None:
                signed_instances.append(inst)
            else:
                unresolved.append(
                    {
                        "object": object_id,
                        "geometry": inst.geom_index,
                        "reason": "control point not found in placement table",
                    }
                )
    return cps, unresolved, signed_instances


def fixed_instance_extent(inst):
    """World extent of a signed-off instance using its in-file matrix."""
    store = _empty_side_map()
    if inst.file_matrix is None:
        return store
    world_points = _transform_template_points(
        inst.template_points, inst.file_matrix
    )
    for local_index, (local_point, world_point) in enumerate(
        zip(inst.template_points, world_points)
    ):
        for axis_index in range(3):
            source = inst.source(
                template_vertex_index=local_index,
                local_point=local_point,
                world_point=world_point,
                matrix=inst.file_matrix,
                anchor=None,
                candidate=None,
                control_point=None,
            )
            _update_extremum(
                store, axis_index, "min", world_point[axis_index], source
            )
            _update_extremum(
                store, axis_index, "max", world_point[axis_index], source
            )
    return store


# ---------------------------------------------------------------------------
# Extent computation
# ---------------------------------------------------------------------------
def _empty_side_map():
    return {axis: {side: None for side in SIDES} for axis in AXES}


def _update_extremum(store, axis_index, side, value, source):
    axis = AXES[axis_index]
    current = store[axis][side]
    if current is None:
        store[axis][side] = {"value": float(value), "sources": [source]}
    elif math.isclose(current["value"], float(value), abs_tol=EPS):
        current["sources"].append(source)
    elif (side == "min" and value < current["value"]) or (
        side == "max" and value > current["value"]
    ):
        store[axis][side] = {"value": float(value), "sources": [source]}


def fixed_extent(geoms):
    """Aggregate extent of the regular (non-instance) geometries of a tier."""
    store = _empty_side_map()
    if geoms is None:
        return store
    for regular in geoms["fixed"]:
        for vertex_index, boundary_path, point in regular.points:
            for axis_index in range(3):
                source = regular.source(vertex_index, boundary_path, point)
                _update_extremum(
                    store, axis_index, "min", point[axis_index], source
                )
                _update_extremum(
                    store, axis_index, "max", point[axis_index], source
                )
    return store


def cp_candidate_extent(cp, tier_name, candidate_id):
    """Aggregate extent of all instances of a CP under one candidate."""
    members = cp.members[tier_name].get(candidate_id, [])
    if not members:
        return None
    store = _empty_side_map()
    for inst, matrix, anchor in members:
        world_points = _transform_template_points(inst.template_points, matrix)
        for local_index, (local_point, world_point) in enumerate(
            zip(inst.template_points, world_points)
        ):
            for axis_index in range(3):
                source = inst.source(
                    template_vertex_index=local_index,
                    local_point=local_point,
                    world_point=world_point,
                    matrix=matrix,
                    anchor=anchor,
                    candidate=candidate_id,
                    control_point=cp.cp_id,
                )
                _update_extremum(
                    store, axis_index, "min", world_point[axis_index], source
                )
                _update_extremum(
                    store, axis_index, "max", world_point[axis_index], source
                )
    return store


def _merge_extent(base, extra):
    """Combine two per-axis/side extent stores into a new store."""
    merged = _empty_side_map()
    for extent in (base, extra):
        if extent is None:
            continue
        for axis in AXES:
            for side in SIDES:
                node = extent[axis][side]
                if node is None:
                    continue
                _update_extremum(
                    merged, AXES.index(axis), side, node["value"], node["sources"][0]
                )
                for source in node["sources"][1:]:
                    current = merged[axis][side]
                    if math.isclose(current["value"], node["value"], abs_tol=EPS):
                        current["sources"].append(source)
    return merged


def extent_to_bbox(extent):
    bbox = []
    for axis in AXES:
        node_min = extent[axis]["min"]
        node_max = extent[axis]["max"]
        bbox.append(None if node_min is None else node_min["value"])
        bbox.append(None if node_max is None else node_max["value"])
    return bbox


def _has_any_extent(extent):
    return any(
        extent[axis][side] is not None
        for axis in AXES
        for side in SIDES
    )


def _node(extent, axis, side):
    """Return an extent node as a ``(value, sources)`` tuple, or ``None``."""
    if extent is None:
        return None
    node = extent[axis][side]
    if node is None:
        return None
    return node["value"], node["sources"]


# ---------------------------------------------------------------------------
# Shortfall engine
# ---------------------------------------------------------------------------
class FixedComponent:
    """A component whose approved/simple extents are placement-independent."""

    def __init__(self, component_id, approved_node, simple_node):
        self.id = component_id
        self.kind = "fixed"
        self.approved = approved_node  # (value, sources) or None
        self.simple = simple_node


class CPComponent:
    """A control point; one candidate drives both tiers at once."""

    def __init__(self, cp_key, cp_id, candidate_nodes):
        self.id = cp_key
        self.kind = "cp"
        self.cp_id = cp_id
        # candidate -> {"a": (value, sources)|None, "s": ...}
        self.candidate_nodes = candidate_nodes

    def candidates(self):
        return tuple(self.candidate_nodes.keys())


def _restricted_pick(components_nodes, want):
    """Optimise one tier over a restricted candidate domain.

    ``components_nodes`` is a list of ``(cand_id, node_or_none)``.
    ``want`` is ``"min"`` or ``"max"`` for the tier's aggregate extremum.
    Candidates without a node in this tier are kept but only chosen when no
    candidate contributes.
    """
    usable = [(cand, node) for cand, node in components_nodes if node is not None]
    if not usable:
        return components_nodes[0][0], None
    chosen_cand, chosen_node = usable[0]
    for cand, node in usable[1:]:
        value = node[0]
        best = chosen_node[0]
        if want == "min":
            better = value < best - EPS
        else:
            better = value > best + EPS
        if better:
            chosen_cand, chosen_node = cand, node
    return chosen_cand, chosen_node


class SideEngine:
    """Extremal shortfalls for one axis/side across one object's placements."""

    def __init__(self, axis, side, tolerance):
        self.axis = axis
        self.side = side
        self.tolerance = tolerance
        self.components = []

    def add_fixed(self, approved_extent, simple_extent):
        approved_node = _node(approved_extent, self.axis, self.side)
        simple_node = _node(simple_extent, self.axis, self.side)
        if approved_node is None and simple_node is None:
            return
        self.components.append(
            FixedComponent("fixed-entities", approved_node, simple_node)
        )

    def add_cp(self, cp_key, cp, approved_extents, simple_extents):
        candidate_nodes = {}
        has_anything = False
        for cand_id in cp.candidate_ids:
            node_a = _node(approved_extents[cand_id], self.axis, self.side)
            node_s = _node(simple_extents[cand_id], self.axis, self.side)
            if node_a is not None or node_s is not None:
                has_anything = True
            candidate_nodes[cand_id] = {"a": node_a, "s": node_s}
        if has_anything:
            self.components.append(
                CPComponent(cp_key, cp.cp_id, candidate_nodes)
            )

    # -- generic helpers ---------------------------------------------------
    def _tier_node(self, component, tier, cand_id=None):
        if component.kind == "fixed":
            return component.approved if tier == "a" else component.simple
        node = component.candidate_nodes[cand_id]
        return node["a"] if tier == "a" else node["s"]

    def _supplier_options(self, component, tier):
        if component.kind == "fixed":
            node = self._tier_node(component, tier)
            return [] if node is None else [(None, node)]
        options = []
        for cand_id in component.candidates():
            node = self._tier_node(component, tier, cand_id)
            if node is not None:
                options.append((cand_id, node))
        return options

    def _admissible(self, component, tier, bound_value, cand_fixed):
        """Candidates of a CP satisfying the extremum-supplier bound."""
        if component.kind == "fixed":
            node = self._tier_node(component, tier)
            if node is None:
                return [(None, None)]
            value = node[0]
            if self.side == "min":
                ok = value >= bound_value - EPS
            else:
                ok = value <= bound_value + EPS
            return [(None, node)] if ok else []
        result = []
        for cand_id in component.candidates():
            if cand_fixed is not None and cand_id != cand_fixed:
                continue
            node = self._tier_node(component, tier, cand_id)
            if node is None:
                result.append((cand_id, None))
                continue
            value = node[0]
            if self.side == "min":
                ok = value >= bound_value - EPS
            else:
                ok = value <= bound_value + EPS
            if ok:
                result.append((cand_id, node))
        return result

    def _record(
        self,
        shortfall,
        choices,
        all_cp_keys,
        default_candidates,
        supplier_component,
        supplier_cand,
        objective_tier,
    ):
        """Build a report record and collect aggregate extremum sources."""
        complete = {
            key: default_candidates[key][0] for key in all_cp_keys
        }
        complete.update(choices)
        aggregate_nodes = {"a": [], "s": []}
        for component in self.components:
            if component.kind == "fixed":
                cand_id = None
            else:
                cand_id = complete[component.id]
            for tier in ("a", "s"):
                node = self._tier_node(component, tier, cand_id)
                if node is not None:
                    aggregate_nodes[tier].append((node[0], node[1]))
        extremum = {}
        for tier, items in aggregate_nodes.items():
            if not items:
                extremum[tier] = None
                continue
            if self.side == "min":
                value = min(v for v, _ in items)
            else:
                value = max(v for v, _ in items)
            sources = []
            for node_value, node_sources in items:
                if math.isclose(node_value, value, abs_tol=EPS):
                    sources.extend(node_sources)
            extremum[tier] = {"value": round(float(value), 9), "sources": sources}
        return {
            "shortfall": round(float(max(0.0, shortfall)), 9),
            "placement": {
                _cp_label(key): cand_id for key, cand_id in complete.items()
            },
            "approved-extent": extremum["a"],
            "simple-extent": extremum["s"],
            "supplier": {
                "component": _component_label(supplier_component),
                "candidate": supplier_cand,
                "tier": objective_tier,
            },
        }

    def _solve(
        self,
        supplier_tier,
        objective_tier,
        all_cp_keys,
        default_candidates,
    ):
        """Enumerate the supplier-tier extremum, then optimise the other tier.

        Low side  shortfall = max(0, min(S) - min(A))
        High side shortfall = max(0, max(A) - max(S))

        The enumerated supplier fixes one component's extremum value ``v`` and
        feasibility bounds on the other components of that same tier; each
        remaining control point is then free on its restricted candidate
        domain to optimise the objective-tier aggregate independently.
        """
        record = None
        maximising = self._is_maximising(supplier_tier)
        # Gap on the low side grows when the simple minimum moves right;
        # gap on the high side grows when the simple maximum moves left.
        # The optimisation direction therefore follows the side only.
        want = "max" if self.side == "min" else "min"
        for supplier in self.components:
            for supplier_cand, supplier_node in self._supplier_options(
                supplier, supplier_tier
            ):
                bound_value = supplier_node[0]
                choices = {}
                if supplier_cand is not None:
                    choices[supplier.id] = supplier_cand
                feasible = True
                picks = {supplier.id: (supplier_cand, supplier_node)}
                for component in self.components:
                    if component.id == supplier.id:
                        continue
                    admissible = self._admissible(
                        component, supplier_tier, bound_value, None
                    )
                    if not admissible:
                        feasible = False
                        break
                    if component.kind == "fixed":
                        picks[component.id] = (
                            None,
                            self._tier_node(component, objective_tier),
                        )
                        continue
                    restricted = [
                        (
                            cand_id,
                            self._tier_node(
                                component, objective_tier, cand_id
                            ),
                        )
                        for cand_id, _ in admissible
                    ]
                    chosen_cand, chosen_node = _restricted_pick(
                        restricted, want
                    )
                    choices[component.id] = chosen_cand
                    picks[component.id] = (
                        chosen_cand,
                        self._tier_node(
                            component, objective_tier, chosen_cand
                        ),
                    )
                if not feasible:
                    continue
                # Objective extremum uses objective-tier nodes only; the
                # supplier's own node belongs to the supplier tier and must
                # be re-fetched for the objective tier.
                objective_values = []
                supplier_objective_node = self._tier_node(
                    supplier, objective_tier, supplier_cand
                )
                if supplier_objective_node is not None:
                    objective_values.append(supplier_objective_node[0])
                for component in self.components:
                    if component.id == supplier.id:
                        continue
                    node = picks[component.id][1]
                    if node is not None:
                        objective_values.append(node[0])
                if not objective_values:
                    continue
                if self.side == "min":
                    objective_extremum = min(objective_values)
                else:
                    objective_extremum = max(objective_values)
                if self.side == "min":
                    if supplier_tier == "a":
                        shortfall = objective_extremum - bound_value
                    else:
                        shortfall = bound_value - objective_extremum
                else:
                    if supplier_tier == "a":
                        shortfall = bound_value - objective_extremum
                    else:
                        shortfall = objective_extremum - bound_value
                candidate = self._record(
                    shortfall,
                    choices,
                    all_cp_keys,
                    default_candidates,
                    supplier,
                    supplier_cand,
                    objective_tier,
                )
                if record is None:
                    record = candidate
                elif maximising:
                    if candidate["shortfall"] > record["shortfall"] + EPS:
                        record = candidate
                elif candidate["shortfall"] < record["shortfall"] - EPS:
                    record = candidate
        return record

    def _is_maximising(self, supplier_tier):
        # Approved-supplier solves yield the worst (largest) shortfall;
        # simple-supplier solves yield the best (smallest) shortfall.
        return supplier_tier == "a"

    def extremal_shortfalls(self, all_cp_keys, default_candidates):
        """Return ``(min_shortfall_record, max_shortfall_record)``."""
        worst = self._solve(
            supplier_tier="a",
            objective_tier="s",
            all_cp_keys=all_cp_keys,
            default_candidates=default_candidates,
        )
        best = self._solve(
            supplier_tier="s",
            objective_tier="a",
            all_cp_keys=all_cp_keys,
            default_candidates=default_candidates,
        )
        return best, worst


def _cp_label(key):
    object_id, cp_id = key
    return "%s::%s" % (object_id, cp_id)


def _component_label(component):
    if component.kind == "fixed":
        return "fixed-entities"
    return "control-point:%s" % component.cp_id


# ---------------------------------------------------------------------------
# Assignment evaluation and passing-placement search
# ---------------------------------------------------------------------------
def evaluate_assignment(
    choices,
    cp_keys,
    cps,
    cp_extents,
    approved_fixed,
    simple_fixed,
    tolerances,
):
    """Measure every axis/side shortfall for one complete placement."""
    report = {}
    for axis in AXES:
        report[axis] = {}
        for side in SIDES:
            nodes = {"a": [], "s": []}
            fixed_a = _node(approved_fixed, axis, side)
            fixed_s = _node(simple_fixed, axis, side)
            if fixed_a is not None:
                nodes["a"].append(fixed_a)
            if fixed_s is not None:
                nodes["s"].append(fixed_s)
            for key in cp_keys:
                cand_id = choices[key]
                node_a = _node(cp_extents[key]["approved"][cand_id], axis, side)
                node_s = _node(cp_extents[key]["simple"][cand_id], axis, side)
                if node_a is not None:
                    nodes["a"].append(node_a)
                if node_s is not None:
                    nodes["s"].append(node_s)
            if not nodes["a"] or not nodes["s"]:
                report[axis][side] = None
                continue
            if side == "min":
                value_a = min(n[0] for n in nodes["a"])
                value_s = min(n[0] for n in nodes["s"])
                shortfall = max(0.0, value_s - value_a)
            else:
                value_a = max(n[0] for n in nodes["a"])
                value_s = max(n[0] for n in nodes["s"])
                shortfall = max(0.0, value_a - value_s)
            sources_a = [
                source
                for node in nodes["a"]
                if math.isclose(node[0], value_a, abs_tol=EPS)
                for source in node[1]
            ]
            sources_s = [
                source
                for node in nodes["s"]
                if math.isclose(node[0], value_s, abs_tol=EPS)
                for source in node[1]
            ]
            report[axis][side] = {
                "shortfall": round(float(shortfall), 9),
                "within-tolerance": shortfall <= tolerances[axis] + EPS,
                "tolerance": float(tolerances[axis]),
                "approved-extent": {
                    "value": round(float(value_a), 9),
                    "sources": sources_a,
                },
                "simple-extent": {
                    "value": round(float(value_s), 9),
                    "sources": sources_s,
                },
            }
    return report


def find_passing_assignment(
    cp_keys,
    default_candidates,
    cp_extents,
    approved_fixed,
    simple_fixed,
    tolerances,
    node_cap=SEARCH_NODE_CAP,
):
    """Backtracking search for a placement satisfying all six side limits.

    Branch-and-bound uses an optimistic (smallest achievable) shortfall per
    side: unassigned control points may pick their most favourable candidate
    per tier independently.
    """
    cp_keys = list(cp_keys)
    choices = {}
    nodes = [0]

    def component_values(tier, axis, side, key):
        extents = cp_extents[key][tier]
        values = []
        for cand_id, extent in extents.items():
            node = _node(extent, axis, side)
            if node is not None:
                values.append((cand_id, node[0]))
        return values

    def optimistic_bound(axis, side):
        if side == "min":
            a_values = []
            s_values = []
            fixed_a = _node(approved_fixed, axis, side)
            fixed_s = _node(simple_fixed, axis, side)
            if fixed_a is not None:
                a_values.append(fixed_a[0])
            if fixed_s is not None:
                s_values.append(fixed_s[0])
            for key in cp_keys:
                if key in choices:
                    cand_id = choices[key]
                    node_a = _node(
                        cp_extents[key]["approved"][cand_id], axis, side
                    )
                    node_s = _node(
                        cp_extents[key]["simple"][cand_id], axis, side
                    )
                    if node_a is not None:
                        a_values.append(node_a[0])
                    if node_s is not None:
                        s_values.append(node_s[0])
                else:
                    a_vals = [v for _, v in component_values("approved", axis, side, key)]
                    s_vals = [v for _, v in component_values("simple", axis, side, key)]
                    # Smallest achievable low-side gap: simple minimum pushed
                    # down, approved minimum pushed up.
                    if a_vals:
                        a_values.append(max(a_vals))
                    if s_vals:
                        s_values.append(min(s_vals))
            if not a_values or not s_values:
                return None
            return max(0.0, min(s_values) - min(a_values))
        a_values = []
        s_values = []
        fixed_a = _node(approved_fixed, axis, side)
        fixed_s = _node(simple_fixed, axis, side)
        if fixed_a is not None:
            a_values.append(fixed_a[0])
        if fixed_s is not None:
            s_values.append(fixed_s[0])
        for key in cp_keys:
            if key in choices:
                cand_id = choices[key]
                node_a = _node(cp_extents[key]["approved"][cand_id], axis, side)
                node_s = _node(cp_extents[key]["simple"][cand_id], axis, side)
                if node_a is not None:
                    a_values.append(node_a[0])
                if node_s is not None:
                    s_values.append(node_s[0])
            else:
                a_vals = [v for _, v in component_values("approved", axis, side, key)]
                s_vals = [v for _, v in component_values("simple", axis, side, key)]
                # Smallest achievable high-side gap: approved maximum pushed
                # down, simple maximum pushed up.
                if a_vals:
                    a_values.append(min(a_vals))
                if s_vals:
                    s_values.append(max(s_vals))
        if not a_values or not s_values:
            return None
        return max(0.0, max(a_values) - max(s_values))

    def recurse(index):
        nodes[0] += 1
        if nodes[0] > node_cap:
            raise AuditError(
                "Passing-placement search exceeded %d nodes; the placement "
                "problem is too large to solve directly." % node_cap
            )
        for axis in AXES:
            for side in SIDES:
                bound = optimistic_bound(axis, side)
                if bound is not None and bound > tolerances[axis] + EPS:
                    return None
        if index == len(cp_keys):
            return dict(choices)
        key = cp_keys[index]
        for cand_id in default_candidates[key]:
            choices[key] = cand_id
            found = recurse(index + 1)
            if found is not None:
                return found
        choices.pop(key, None)
        return None

    return recurse(0)


# ---------------------------------------------------------------------------
# Inventory builder
# ---------------------------------------------------------------------------
def _tier_data_status(geoms, unresolved):
    statuses = []
    if geoms is None:
        statuses.append(STATUS_OBJECT_MISSING)
        return statuses
    if not geoms["fixed"] and not geoms["instances"]:
        statuses.append(STATUS_NO_VALID_GEOMETRY)
    if unresolved:
        statuses.append(STATUS_PLACEMENT_INCOMPLETE)
    return statuses


def build_inventory(
    approved_cm,
    simple_cm,
    table,
    tolerances,
    approved_lod,
    simple_lod,
    object_ids=None,
):
    """Build the release inventory dict comparing the two tiers."""
    approved_tier = extract_tier_geometry(approved_cm, approved_lod)
    simple_tier = extract_tier_geometry(simple_cm, simple_lod)

    all_objects = set(approved_tier) | set(simple_tier)
    if object_ids is not None:
        all_objects &= set(object_ids)
    all_objects = sorted(all_objects)

    rows = [
        _build_row(
            object_id,
            approved_tier.get(object_id),
            simple_tier.get(object_id),
            table,
            tolerances,
            approved_lod,
            simple_lod,
            approved_cm,
            simple_cm,
        )
        for object_id in all_objects
    ]
    summary = {
        VERDICT_PASS: sum(1 for row in rows if row["verdict"] == VERDICT_PASS),
        VERDICT_FAIL: sum(1 for row in rows if row["verdict"] == VERDICT_FAIL),
        VERDICT_PENDING: sum(
            1 for row in rows if row["verdict"] == VERDICT_PENDING
        ),
        VERDICT_DATA_INCOMPLETE: sum(
            1 for row in rows if row["verdict"] == VERDICT_DATA_INCOMPLETE
        ),
        "objects-total": len(rows),
    }
    return {
        "type": "cjio.release-inventory",
        "generated": datetime.now().isoformat(timespec="seconds"),
        "tolerances": {axis: float(tolerances[axis]) for axis in AXES},
        "lod": {"approved": str(approved_lod), "simple": str(simple_lod)},
        "rows": rows,
        "summary": summary,
    }


def _build_row(
    object_id,
    approved_geoms,
    simple_geoms,
    table,
    tolerances,
    approved_lod,
    simple_lod,
    approved_cm,
    simple_cm,
):
    cps = {}
    unresolved = {"approved": [], "simple": []}
    signed = {"approved": [], "simple": []}
    for tier_name, geoms, cm in (
        ("approved", approved_geoms, approved_cm),
        ("simple", simple_geoms, simple_cm),
    ):
        tier_cps, tier_unresolved, tier_signed = resolve_object_placements(
            object_id,
            geoms,
            table,
            tier_name,
            table["coordinates"],
            cm,
        )
        unresolved[tier_name] = tier_unresolved
        signed[tier_name] = tier_signed
        for key, cp in tier_cps.items():
            if key in cps:
                existing = cps[key]
                for cand_id, members in cp.members[tier_name].items():
                    existing.members[tier_name].setdefault(cand_id, []).extend(
                        members
                    )
            else:
                cps[key] = cp

    cp_warnings = []
    for key, cp in cps.items():
        ids_per_tier = []
        for tier_name in ("approved", "simple"):
            if cp.members[tier_name]:
                ids_per_tier.append(tuple(sorted(cp.members[tier_name].keys())))
        if len(set(ids_per_tier)) > 1:
            cp_warnings.append(
                {
                    "control-point": cp.cp_id,
                    "reason": "candidate ids differ between tiers",
                    "candidates": [list(ids) for ids in ids_per_tier],
                }
            )

    approved_fixed = fixed_extent(approved_geoms)
    simple_fixed = fixed_extent(simple_geoms)
    # Signed-off instances (final matrix in file, not in the table) join the
    # placement-independent extent of each tier.
    for inst in signed["approved"]:
        approved_fixed = _merge_extent(
            approved_fixed, fixed_instance_extent(inst)
        )
    for inst in signed["simple"]:
        simple_fixed = _merge_extent(
            simple_fixed, fixed_instance_extent(inst)
        )

    cp_keys = sorted(cps.keys())
    default_candidates = {key: cps[key].candidate_ids for key in cp_keys}

    cp_extents = {}
    for key in cp_keys:
        cp = cps[key]
        cp_extents[key] = {
            "approved": {
                cand_id: cp_candidate_extent(cp, "approved", cand_id)
                for cand_id in cp.candidate_ids
            },
            "simple": {
                cand_id: cp_candidate_extent(cp, "simple", cand_id)
                for cand_id in cp.candidate_ids
            },
        }

    known_ranges = {
        "approved": {
            "fixed-entities": extent_to_bbox(approved_fixed),
            "per-control-point": _cp_ranges(cp_extents, "approved"),
        },
        "simple": {
            "fixed-entities": extent_to_bbox(simple_fixed),
            "per-control-point": _cp_ranges(cp_extents, "simple"),
        },
    }

    data_status = {
        "approved": _tier_data_status(approved_geoms, unresolved["approved"]),
        "simple": _tier_data_status(simple_geoms, unresolved["simple"]),
        "warnings": cp_warnings,
        "unresolved": unresolved,
    }

    tier_has_geometry = {
        "approved": _has_any_extent(approved_fixed)
        or _tier_has_cp(cp_extents, "approved"),
        "simple": _has_any_extent(simple_fixed)
        or _tier_has_cp(cp_extents, "simple"),
    }
    blocked = (
        bool(unresolved["approved"])
        or bool(unresolved["simple"])
        or bool(cp_warnings)
        or approved_geoms is None
        or simple_geoms is None
        or not tier_has_geometry["approved"]
        or not tier_has_geometry["simple"]
    )
    if blocked:
        verdict = VERDICT_DATA_INCOMPLETE
        sides_report = None
        witnesses = None
    else:
        sides_report = _evaluate_sides(
            cp_keys,
            default_candidates,
            cps,
            cp_extents,
            approved_fixed,
            simple_fixed,
            tolerances,
        )
        passing_choices = find_passing_assignment(
            cp_keys,
            default_candidates,
            cp_extents,
            approved_fixed,
            simple_fixed,
            tolerances,
        )
        verdict, witnesses = _classify(
            sides_report,
            tolerances,
            passing_choices,
            default_candidates,
            cp_keys,
            cps,
            cp_extents,
            approved_fixed,
            simple_fixed,
        )

    return {
        "object": object_id,
        "lod": {"approved": str(approved_lod), "simple": str(simple_lod)},
        "verdict": verdict,
        "data-status": data_status,
        "control-points": [
            {
                "id": cps[key].cp_id,
                "object": object_id,
                "candidates": list(default_candidates[key]),
            }
            for key in cp_keys
        ],
        "known-ranges": known_ranges,
        "sides": sides_report,
        "witnesses": witnesses,
    }


def _tier_has_cp(cp_extents, tier_name):
    for key in cp_extents:
        for extent in cp_extents[key][tier_name].values():
            if extent is not None and _has_any_extent(extent):
                return True
    return False


def _cp_ranges(cp_extents, tier_name):
    ranges = {}
    for key in cp_extents:
        cp_id = key[1]
        per_candidate = {}
        for cand_id, extent in cp_extents[key][tier_name].items():
            if extent is not None and _has_any_extent(extent):
                per_candidate[cand_id] = extent_to_bbox(extent)
        if per_candidate:
            ranges[cp_id] = per_candidate
    return ranges


def _evaluate_sides(
    cp_keys,
    default_candidates,
    cps,
    cp_extents,
    approved_fixed,
    simple_fixed,
    tolerances,
):
    sides_report = {}
    for axis in AXES:
        sides_report[axis] = {}
        for side in SIDES:
            engine = SideEngine(axis, side, tolerances[axis])
            engine.add_fixed(approved_fixed, simple_fixed)
            for key in cp_keys:
                engine.add_cp(
                    key,
                    cps[key],
                    cp_extents[key]["approved"],
                    cp_extents[key]["simple"],
                )
            best, worst = engine.extremal_shortfalls(
                cp_keys, default_candidates
            )
            sides_report[axis][side] = {
                "tolerance": float(tolerances[axis]),
                "min-shortfall": best,
                "max-shortfall": worst,
            }
    return sides_report


def _classify(
    sides_report,
    tolerances,
    passing_choices,
    default_candidates,
    cp_keys,
    cps,
    cp_extents,
    approved_fixed,
    simple_fixed,
):
    best_fails = False
    worst_fails = False
    failing_from_record = None
    for axis in AXES:
        for side in SIDES:
            report = sides_report[axis][side]
            worst = report["max-shortfall"]
            best = report["min-shortfall"]
            if worst is not None and worst["shortfall"] > tolerances[axis] + EPS:
                worst_fails = True
            if best is not None and best["shortfall"] > tolerances[axis] + EPS:
                best_fails = True
                if failing_from_record is None:
                    failing_from_record = best["placement"]

    def witness(choices):
        if choices is None:
            return None
        full_choices = {
            key: choices.get(_cp_label(key), default_candidates[key][0])
            for key in cp_keys
        }
        measured = evaluate_assignment(
            full_choices,
            cp_keys,
            cps,
            cp_extents,
            approved_fixed,
            simple_fixed,
            tolerances,
        )
        return {
            "placement": {
                _cp_label(key): cand_id for key, cand_id in full_choices.items()
            },
            "sides": measured,
        }

    if passing_choices is None or best_fails:
        verdict = VERDICT_FAIL
        if failing_from_record is not None:
            failing_choices = failing_from_record
        else:
            # Each side passes for some placement individually, yet no joint
            # assignment exists; the default assignment must therefore fail.
            failing_choices = {
                _cp_label(key): default_candidates[key][0] for key in cp_keys
            }
        witnesses = {
            "passing": None,
            "failing": witness(failing_choices),
        }
    elif not worst_fails:
        verdict = VERDICT_PASS
        witnesses = {
            "passing": witness(
                {_cp_label(key): cand for key, cand in passing_choices.items()}
            ),
            "failing": None,
        }
    else:
        verdict = VERDICT_PENDING
        if failing_from_record is None:
            for axis in AXES:
                for side in SIDES:
                    report = sides_report[axis][side]
                    worst = report["max-shortfall"]
                    if (
                        worst is not None
                        and worst["shortfall"] > tolerances[axis] + EPS
                    ):
                        failing_from_record = worst["placement"]
                        break
                if failing_from_record is not None:
                    break
        witnesses = {
            "passing": witness(
                {_cp_label(key): cand for key, cand in passing_choices.items()}
            ),
            "failing": witness(failing_from_record),
        }
    return verdict, witnesses


# ---------------------------------------------------------------------------
# Console rendering
# ---------------------------------------------------------------------------
def render_inventory_text(inventory):
    lines = []
    lines.append("=== Release inventory (LoD extent coverage) ===")
    lines.append(
        "LoD approved=%s  simple=%s  tolerances=%s"
        % (
            inventory["lod"]["approved"],
            inventory["lod"]["simple"],
            ", ".join(
                "%s=%.3f" % (axis, inventory["tolerances"][axis]) for axis in AXES
            ),
        )
    )
    for row in inventory["rows"]:
        lines.append("")
        lines.append("Object %s  [%s]" % (row["object"], row["verdict"]))
        for tier_name in ("approved", "simple"):
            statuses = row["data-status"][tier_name]
            status_text = ",".join(statuses) if statuses else "ok"
            lines.append(
                "  %-8s data=%s  fixed-bbox=%s"
                % (
                    tier_name,
                    status_text,
                    _fmt_bbox(row["known-ranges"][tier_name]["fixed-entities"]),
                )
            )
        if row["witnesses"] is not None:
            if row["witnesses"]["passing"] is not None:
                lines.append(
                    "  passing placement: %s"
                    % _fmt_placement(row["witnesses"]["passing"]["placement"])
                )
            if row["witnesses"]["failing"] is not None:
                lines.append(
                    "  failing placement: %s"
                    % _fmt_placement(row["witnesses"]["failing"]["placement"])
                )
        if row["sides"] is not None:
            for axis in AXES:
                for side in SIDES:
                    report = row["sides"][axis][side]
                    best = report["min-shortfall"]
                    worst = report["max-shortfall"]
                    if best is None or worst is None:
                        continue
                    lines.append(
                        "  %s-%-3s min=%-6.3f [%s]  max=%-6.3f [%s]  tol=%.3f"
                        % (
                            axis,
                            side,
                            best["shortfall"],
                            _fmt_placement(best["placement"]),
                            worst["shortfall"],
                            _fmt_placement(worst["placement"]),
                            report["tolerance"],
                        )
                    )
    lines.append("")
    lines.append("Summary: %s" % json.dumps(inventory["summary"]))
    lines.append("=== Release inventory ===")
    return "\n".join(lines)


def _fmt_bbox(bbox):
    if bbox is None or any(v is None for v in bbox):
        return str(bbox)
    return "[" + ", ".join("%.3f" % v for v in bbox) + "]"


def _fmt_placement(placement):
    if not placement:
        return "(no control points)"
    return ", ".join(
        "%s=%s" % (label, cand_id)
        for label, cand_id in sorted(placement.items())
    )
