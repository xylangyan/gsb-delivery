"""
Dissolve the polygons of a Topology into regions.

The polygons of an object are grouped by a feature key, e.g. their land use.
Polygons of the same group that share an arc are merged into one face; polygons
that only touch at a point stay separate faces. The work is done on the arc
references of the existing topology: no geometry is reconstructed or quantized,
the outer boundaries and the hole boundaries keep the original arcs and their
direction, and the arc indices never change.

An arc used by the rings of two different groups is the border between their
regions: it stays on the boundary of both regions and is reported as a patrol
border. An arc used by two rings of the same group is an internal seam and
disappears. An arc used by a single ring is an outer or hole boundary and stays.
"""

from collections import OrderedDict, defaultdict
from copy import deepcopy
from typing import Any

import numpy as np
from shapely import geometry

from ..ops import arc_coordinates

POLYGON_TYPES = ("Polygon", "MultiPolygon")


def _iter_polygons(obj: dict[str, Any]):
    """Yield the Polygon and MultiPolygon geometries of an object, descending into
    geometry and feature collections. Empty and point or line geometries are not
    supported."""
    geom_type = obj.get("type")
    if geom_type == "Feature":
        geom = obj.get("geometry")
        if geom is not None:
            geom = dict(geom)
            geom.setdefault("id", obj.get("id"))
            geom.setdefault("properties", obj.get("properties") or {})
            yield from _iter_polygons(geom)
    elif geom_type == "FeatureCollection":
        for feature in obj.get("features", []):
            yield from _iter_polygons(feature)
    elif geom_type == "GeometryCollection":
        for geom in obj.get("geometries", []):
            yield from _iter_polygons(geom)
    elif geom_type in POLYGON_TYPES:
        yield obj
    elif geom_type is None:
        return
    else:
        raise TypeError(
            "dissolve() merges polygons; the object also contains a "
            f"{geom_type!r} geometry"
        )


def _group_label(geom: dict[str, Any], key: str) -> Any:
    """The group of a geometry: its id for key 'id', else a property."""
    if key == "id":
        label = geom.get("id")
        if label is None:
            properties = geom.get("properties") or {}
            label = properties.get("id")
        if label is None:
            raise ValueError(
                "a polygon geometry has neither an id nor an 'id' property to group by"
            )
        return label
    properties = geom.get("properties") or {}
    if key not in properties:
        raise ValueError(f"a polygon geometry has no property {key!r} to group by")
    return properties[key]


def _rings(geom: dict[str, Any]):
    """The rings of a polygon geometry, each a list of signed arc references.

    A MultiPolygon is a list of polygons, each a list of rings, per the TopoJSON
    specification. Older files in this library store its rings flattened; a ring
    is itself a list of references, so the two shapes are told apart by their
    first entry.
    """
    if geom["type"] == "Polygon":
        yield from geom["arcs"]
    elif geom["arcs"] and isinstance(geom["arcs"][0][0], list):
        for polygon in geom["arcs"]:  # nested: polygons of rings
            yield from polygon
    else:
        yield from geom["arcs"]  # flattened: one ring per entry


def _resolve_object_name(
    output: dict[str, Any], object_name: str | int | None
) -> str:
    names = list(output["objects"])
    if object_name is None:
        if len(names) != 1:
            raise ValueError(f"specify object_name, one of {names}")
        return names[0]
    if isinstance(object_name, int):
        if not 0 <= object_name < len(names):
            raise IndexError(f"object_name {object_name!r} is out of range of {names}")
        return names[object_name]
    if object_name not in names:
        raise KeyError(f"object_name {object_name!r} not in {names}")
    return object_name


def _arc_id(ref: int) -> int:
    """The arc index of a signed arc reference."""
    return ref if ref >= 0 else ~ref


def _ring_coordinates(refs: list[int], arcs: list[np.ndarray]) -> np.ndarray:
    """The coordinates of a ring of signed references, without repeated junction
    points; shapely closes the ring itself."""
    points = []
    for ref in refs:
        coords = arcs[_arc_id(ref)]
        if ref < 0:
            coords = coords[::-1]
        points.append(coords[:-1])
    return np.vstack(points)


def _arc_length(arc: np.ndarray) -> float:
    deltas = np.diff(arc, axis=0)
    return float(np.hypot(deltas[:, 0], deltas[:, 1]).sum())


def _collect_rings(geometries: list[dict[str, Any]], key: str):
    """The rings of all polygons, with the group of each ring, and every use of an
    arc id as (group, signed reference). Groups keep their first-seen order."""
    group_order: OrderedDict[Any, None] = OrderedDict()
    ring_groups: list[Any] = []
    ring_refs: list[list[int]] = []
    incidences: dict[int, list[tuple[Any, int]]] = defaultdict(list)
    for geom in geometries:
        group = _group_label(geom, key)
        group_order.setdefault(group, None)
        for refs in _rings(geom):
            ring_groups.append(group)
            ring_refs.append(refs)
            for ref in refs:
                incidences[_arc_id(ref)].append((group, ref))
    return group_order, ring_groups, ring_refs, incidences


def _classify_arcs(ring_refs, incidences):
    """Classify every used arc.

    Returns the directed successor of every signed reference, the arc ids that are
    internal seams of one group, the arc ids shared by two groups, and the
    counterpart reference of each side of a seam.
    """
    successor: dict[int, int] = {}
    for refs in ring_refs:
        for position, ref in enumerate(refs):
            nxt = refs[(position + 1) % len(refs)]
            if successor.setdefault(ref, nxt) != nxt:
                raise ValueError(
                    "two rings walk the same arc in the same direction; the "
                    "polygons must form a non-overlapping coverage without duplicates"
                )

    seam_arcs: set[int] = set()
    border_arcs: list[int] = []
    partner: dict[int, int] = {}
    for arc_id, uses in incidences.items():
        groups = list(OrderedDict((group, None) for group, _ in uses))
        if len(uses) > 2:
            raise ValueError(
                f"arc {arc_id} is used by {len(uses)} rings; the polygons overlap"
            )
        if len(uses) == 2:
            (_, ref_p), (_, ref_q) = uses
            if ref_q != ~ref_p:
                raise ValueError(
                    "two rings walk an arc in the same direction; the polygons must "
                    "form a non-overlapping coverage without duplicates"
                )
            partner[ref_p] = ref_q
            partner[ref_q] = ref_p
        if len(groups) == 2:
            border_arcs.append(arc_id)
        elif len(uses) == 2:
            seam_arcs.add(arc_id)
    return successor, seam_arcs, border_arcs, partner


def _next_edges(ring_groups, ring_refs, successor, seam_arcs, partner):
    """The kept half edge following each kept reference, crossing internal seams,
    and the kept references of each group."""
    def next_after(ref: int) -> int:
        nxt = successor[ref]
        seen = set()
        while _arc_id(nxt) in seam_arcs:
            if nxt in seen:
                raise ValueError("the polygons do not form a planar coverage")
            seen.add(nxt)
            nxt = successor[partner[nxt]]
        return nxt

    next_edge: dict[int, int] = {}
    edges_of_group: dict[Any, set[int]] = defaultdict(set)
    for group, refs in zip(ring_groups, ring_refs):
        for ref in refs:
            if _arc_id(ref) not in seam_arcs:
                edges_of_group[group].add(ref)
                next_edge[ref] = next_after(ref)
    return next_edge, edges_of_group


def _face_cycles(group, edges_of_group, next_edge):
    """The closed cycles of kept references of one group."""
    unvisited = set(edges_of_group[group])
    cycles = []
    while unvisited:
        start = min(unvisited)
        cycle = []
        ref = start
        while True:
            cycle.append(ref)
            unvisited.remove(ref)
            ref = next_edge[ref]
            if ref == start:
                break
            if ref not in unvisited:
                raise ValueError("the polygons do not form a planar coverage")
        cycles.append(cycle)
    return cycles


def _build_faces(cycles, arcs):
    """Group the cycles of a region into exterior rings and their holes. Cycles
    that only touch at a point stay separate faces."""
    shapes = [
        (cycle, geometry.Polygon(_ring_coordinates(cycle, arcs)))
        for cycle in cycles
    ]
    exteriors = [
        (cycle, shape)
        for cycle, shape in shapes
        if not any(
            shape.within(other) and not shape.touches(other)
            for _, other in shapes
            if other is not shape
        )
    ]
    faces = []
    for exterior_cycle, exterior in exteriors:
        holes = [
            cycle
            for cycle, shape in shapes
            if shape is not exterior
            and exterior.contains(shape)
            and not exterior.touches(shape)
        ]
        holes.sort(key=lambda cycle: min(map(_arc_id, cycle)))
        faces.append((exterior_cycle, holes))
    faces.sort(key=lambda face: min(map(_arc_id, face[0])))
    return [[exterior, *holes] for exterior, holes in faces]


def _region_geometry(group, polygons, key):
    geom: dict[str, Any] = {
        "type": "Polygon" if len(polygons) == 1 else "MultiPolygon",
        "arcs": polygons[0] if len(polygons) == 1 else polygons,
        "id": group,
    }
    if key != "id":
        geom["properties"] = {key: group}
    return geom


def _patrol_geometries(border_arcs, incidences, group_order, arcs):
    """One MultiLineString per region pair: one line per shared original arc and a
    borders property with the arc id, its world length and both side references."""
    order = list(group_order)
    patrols: OrderedDict[tuple[Any, Any], list[dict[str, Any]]] = OrderedDict()
    for arc_id in sorted(border_arcs):
        sides = OrderedDict((group, ref) for group, ref in incidences[arc_id])
        (g1, r1), (g2, r2) = sides.items()
        if order.index(g1) > order.index(g2):
            g1, g2, r1, r2 = g2, g1, r2, r1
        patrols.setdefault((g1, g2), []).append(
            {
                "arc": arc_id,
                "references": [r1, r2],
                "length": _arc_length(arcs[arc_id]),
            }
        )
    return [
        {
            "type": "MultiLineString",
            "arcs": [[border["references"][0]] for border in borders],
            "properties": {"groups": list(pair), "borders": borders},
        }
        for pair, borders in patrols.items()
    ]


def dissolve(
    output: dict[str, Any],
    *,
    key: str = "id",
    object_name: str | int | None = None,
    region_name: str = "regions",
    patrol_name: str = "patrols",
) -> dict[str, Any]:
    """
    Build a new topology whose polygons are dissolved into regions.

    The polygons of `object_name` are grouped by the feature `key` (a geometry id
    or a property). Polygons of the same group that share an arc become one face;
    polygons that meet only at a point stay separate faces. Internal seams are
    removed, while the outer boundaries and the hole boundaries keep the original
    arc references, including their direction.

    The returned topology keeps the original arcs, transform and bbox and the
    input object untouched. Two objects are added: one geometry per region, and a
    patrol object whose lines are the arcs shared by two regions, each with the
    arc reference used on both sides.

    Parameters
    ----------
    output : dict
        A TopoJSON topology with polygon geometries.
    key : str, optional
        Geometry id (`"id"`) or property that names the group. Defaults to `"id"`.
    object_name : str, int, optional
        Name or index of the object to dissolve. The only object if omitted.
    region_name : str, optional
        Name of the object with the dissolved regions. Defaults to `"regions"`.
    patrol_name : str, optional
        Name of the object with the shared borders. Defaults to `"patrols"`.

    Returns
    -------
    dict
        A new TopoJSON topology.
    """
    if output.get("type") != "Topology":
        raise ValueError("dissolve() expects a TopoJSON topology")
    if region_name in output["objects"] or patrol_name in output["objects"]:
        raise ValueError(
            f"the object names {region_name!r} and {patrol_name!r} must not exist yet"
        )

    name = _resolve_object_name(output, object_name)
    geometries = list(_iter_polygons(output["objects"][name]))
    arcs = arc_coordinates(output["arcs"], output.get("transform"))

    group_order, ring_groups, ring_refs, incidences = _collect_rings(geometries, key)
    successor, seam_arcs, border_arcs, partner = _classify_arcs(ring_refs, incidences)
    next_edge, edges_of_group = _next_edges(
        ring_groups, ring_refs, successor, seam_arcs, partner
    )

    region_geometries = []
    for group in group_order:
        cycles = _face_cycles(group, edges_of_group, next_edge)
        if not cycles:
            raise ValueError(f"group {group!r} has no boundary left to form a region")
        polygons = _build_faces(cycles, arcs)
        region_geometries.append(_region_geometry(group, polygons, key))

    patrol_geometries = _patrol_geometries(
        border_arcs, incidences, group_order, arcs
    )

    result: dict[str, Any] = {
        "type": "Topology",
        "arcs": deepcopy(output["arcs"]),
        "objects": {
            name: deepcopy(output["objects"][name]),
            region_name: {
                "type": "GeometryCollection",
                "geometries": region_geometries,
            },
            patrol_name: {
                "type": "GeometryCollection",
                "geometries": patrol_geometries,
            },
        },
    }
    if "transform" in output:
        result["transform"] = deepcopy(output["transform"])
    if "bbox" in output:
        # plain floats, so the result is standard JSON without a custom encoder
        result["bbox"] = [float(value) for value in output["bbox"]]
    return result
