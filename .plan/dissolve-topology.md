# Plan: group (dissolve) polygon features of an existing TopoJSON topology

## Context
Field-survey maps group parcels of the same land use that share a border segment
into patrol regions. The input is an already aligned TopoJSON topology whose
polygons do not overlap. The library must build a new topology from the existing
arcs without recomputing geometry: internal seams disappear, outer boundaries and
hole boundaries keep the original arcs and their direction, the output must stay
standard TopoJSON (openable by any reader), and the original layer must remain
readable. A patrol table must list, per pair of regions, the shared border arcs
with the arc reference used on each side. Parcels meeting only at a point stay in
different faces and produce no border.

## Approach
Add a topology-level dissolver that works purely on arc references of the existing
topology (no geometry reconstruction, no re-quantization), plus a public method on
`Topology`.

1. New module `topojson/core/dissolve.py`
   - Read arc geometries once (`ops.arc_coordinates`, honoring `transform`).
   - Flatten input Polygon/MultiPolygon geometries into rings, each a list of arc
     references with arc ids and directions; classify exterior vs hole rings.
   - Label every arc id with the groups that use it: an arc used by rings of more
     than one group label is a shared border; arcs used within one group are
     outer/hole boundary candidates. Point-only contact creates no shared arc, so
     nothing is emitted for it.
   - Group features by a key property (default `"id"` fallback) with union-find, so
     disconnected parts (MultiPolygon / separate polygons) of one group merge by
     shared edges into faces.
   - Walk directed boundary arcs (start/end points from decoded coordinates) to
     build faces: outer boundary cycles become exterior rings, cycles nested inside
     them become holes. Arc references keep their original sign (direction).
   - Emit a standard TopoJSON dict: same `arcs` and `transform`, new objects
     `regions` (one Polygon/MultiPolygon per group) and `patrols` (LineString
     geometries, one per unordered group pair, one line per shared arc with
     `properties` holding the pair and both side references).
2. Public API in `topojson/core/topology.py`
   - `Topology.dissolve(key="id", object_name=0, region_name="regions",
     patrol_name="patrols", inplace=False)` returning a new `Topology` (or
     `None` when in place). Original layer object stays untouched in the output.
   - Validate: input must be a topology with polygon geometries and arcs; raise
     `ValueError`/`TypeError` with clear messages otherwise.
3. Tests `tests/test_dissolve.py`
   - Hand-built 3x3 grid topology, center = 乙, other eight + detached NE square =
     甲; each of the center's four unit edges is one original arc (4 seam arcs);
     verify: two 甲 faces (big face has one unit hole, small face none), four
     length-1 shared borders, hole arcs == the four seam arc ids with reversed
     references vs 乙 exterior, 甲-甲 outer edges absent from patrols, corner-only
     contact yields no border.
   - Same grid with `transform` scale `[2, 1]`: shared-border world lengths 2
     (horizontal) and 1 (vertical), identical arc ids/references.
   - MultiPolygon input whose parts share an edge within one group: merged into one
     face; parts touching only at a point stay separate.
   - Output is standard TopoJSON: round-trips through `Topology.read_json`,
     `to_geojson`, and original object still present and readable.
4. Docs: short example page + API page + nav entry.

## Verification
- `.venv/bin/python -m pytest tests/test_dissolve.py -q`
- Full suite: `.venv/bin/python -m pytest -q`
- `.venv/bin/python -m ruff check topojson tests/test_dissolve.py`
- `.venv/bin/python -m mypy topojson/core/dissolve.py topojson/core/topology.py`
- Manual scratch run printing the 3x3 result (arc refs, patrol table, lengths).
