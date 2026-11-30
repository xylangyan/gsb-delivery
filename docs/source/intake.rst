# Intake triangulation

`cjio` normally triangulates every face of a CityJSON model.  When the faces
come from an ingest order ("入库单") they have to be cleaned first: selected
faces are cut along straight seams and triangulated, the solid parts and the
holes of each face are respected, and the faces that topologically share a cut
edge must be divided at exactly the same point.

This is what the `intake` operator and the `cjio.intake` module do.

## Intake order

The order is a JSON object (or a file containing it).  A minimal example:

```json
{
  "lod": "2",
  "faces": [
    {"object": "building-1", "geometry": 0, "shell": 0, "face": 0},
    {"object": "building-1", "geometry": 0, "shell": 1, "face": 0}
  ],
  "seams": [
    {
      "face": {"object": "building-1", "geometry": 0, "shell": 0, "face": 0},
      "segment": [[2, 0, 0], [2, 4, 0]]
    }
  ],
  "locked": [
    {"object": "building-1", "geometry": 0, "shell": 0, "face": 1}
  ]
}
```

- `lod` is mandatory.
- A face is always addressed by its position in the **original** model:
  `object`, `geometry` (index), `shell` (index, `null` for
  `MultiSurface`/`CompositeSurface`) and `face` (index).
- `seams` are straight segments in model coordinates.  They may be listed on
  the face entry (`"seam": [...]`) or globally with a `"face"` reference.
- `locked` lists faces that an earlier delivery already ingested.  Use
  `--unlock object:geometry:shell:face` (CLI) or
  `CityJSON.unlock_intake_face()` (API) to release them.

## Behaviour

- A seam is only applied to the solid part of a face; the part that crosses a
  hole is dropped.  No triangle is generated inside a hole.
- A new point on an outer edge is propagated to the faces that topologically
  share that edge in the same LoD (same edge, reversed winding).  Faces that
  merely have vertices with the same coordinates, but do not share the edge,
  are not modified.
- Triangles inherit the semantics, materials and texture of their source face.
  Texture coordinates at a new point are interpolated along the source edge.
- The ledger is stored in the top-level `+intake` member; ordinary CityJSON
  readers ignore it.  It records for every triangle its source object,
  geometry, shell and face, plus the UV origin of every corner.

## CLI

```console
cjio model.city.json intake order.json save out.city.json
cjio model.city.json intake order.json --report save out.city.json
cjio out.city.json intake_status
cjio out.city.json intake order.json --unlock building-1:0:0:1 save fixed.city.json
cjio fixed.city.json intake_lookup 2 4 0
```

Options must come before the positional arguments of `intake`, because the
cjio CLI is a chained command parser.

## Python API

```python
from cjio import cityjson

cm = cityjson.reader(open("model.city.json"))
report = cm.intake("order.json")
cm.intake_status()          # ledger: completed faces, pending faces, edges
cm.intake_pending()         # pending faces and the edge to unlock
cm.unlock_intake_face("building-1:0:0:1")
report = cm.intake("order.json")
cm.intake_lookup((2, 4, 0))
```
