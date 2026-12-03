## Geobuf

Geobuf is a compact binary geospatial format for _lossless_ compression of GeoJSON.

**Note well**: this project has been transferred by Mapbox to the new pygeobuf organization.

Advantages over using GeoJSON directly (in this [revised version](https://github.com/mapbox/geobuf/issues/27)):

- **Very compact**: typically makes GeoJSON 6-8 times smaller.
- Smaller even when comparing gzipped sizes: 2-2.5x compression for GeoJSON.
- Easy **incremental parsing** &mdash; you can get features out as you read them,
without the need to build in-memory representation of the whole data.
- **Partial reads** &mdash; you can read only the parts you actually need, skipping the rest.
- Trivial **concatenation**: you can concatenate many Geobuf files together and they will form a valid combined Geobuf file.
- Potentially **faster encoding/decoding** compared to native JSON implementations (i.e. in Web browsers).
- Can still accommodate any GeoJSON, including extensions with arbitrary properties.

Think of this as an attempt to design a simple, modern Shapefile successor
that works seamlessly with GeoJSON.

Unlike [Mapbox Vector Tiles](https://github.com/mapbox/vector-tile-spec/), it aims for _lossless_ compression
of datasets &mdash; without tiling, projecting coordinates, flattening geometries or stripping properties.

#### pygeobuf

This repository is the first encoding/decoding implementation
of this new major version of [Geobuf](https://github.com/mapbox/geobuf) (in Python).
It serves as a prototyping playground, with faster implementations in JS and C++ coming in future.

#### Sample compression sizes

|                     | normal    | gzipped
| ------------------- | --------- | --------
| us-zips.json 	      | 101.85 MB | 26.67 MB
| us-zips.pbf         | 12.24 MB  | 10.48 MB
| us-zips.topo.json   | 15.02 MB  | 3.19 MB
| us-zips.topo.pbf    | 4.85 MB   | 2.72 MB
| idaho.json          | 10.92 MB  | 2.57 MB
| idaho.pbf           | 1.37 MB   | 1.17 MB
| idaho.topo.json     | 1.9 MB    | 612 KB
| idaho.topo.pbf      | 567 KB    | 479 KB

### Usage

Installation:

`pip install geobuf`

Command line:

```bash
geobuf encode < example.json > example.pbf
geobuf decode < example.pbf > example.pbf.json
```

As a module:

```python
import geobuf

pbf = geobuf.encode(my_json) # GeoJSON -> Geobuf string
my_json = geobuf.decode(pbf) # Geobuf string -> GeoJSON
```

The `encode` function accepts a dict-like object, for example the result of `json.loads(json_str)`.

Both `encode.py` and `geobuf.encode` accept two optional arguments:

- **precision** &mdash; max number of digits after the decimal point in coordinates, `6` by default.
- **dimensions** &mdash; number of dimensions in coordinates, `2` by default.

### Local integer-grid ring patches (`geobuf.patch`)

The package ships a local modification component for applying signed
integer-grid adjustments (巡测复核工单) to an already-produced Geobuf package
without re-encoding the source GeoJSON. Records are located by feature
occurrence number, geometry sub-path, ring and reopened-ring vertex ordinal:

```python
from geobuf import apply_orders

result = apply_orders(pbf_bytes, batches=[{
    "batch_id": "PB-01",
    "orders": [
        {"order_id": "WO-01", "feature": 1, "path": [0], "ring": 0,
         "vertex": 0, "delta": [1, 0]},   # integer units of the stored grid
        {"order_id": "WO-02", "feature": 1, "path": [0], "ring": 0,
         "vertex": 1, "delta": [1, 0]},
    ],
}])

patched_pbf = result.pbf          # reopenable by the ordinary Decoder
receipt = result.receipt          # locations, before/after quantized coords,
                                  # ring lengths, raw delta diffs, duplicate ids
```

Conventions and guarantees:

- `feature` is the 1-based occurrence in the `FeatureCollection` (`feature_index`
  is the 0-based alternative); `path` is the geometry sub-path (polygon index
  inside a `MultiPolygon`, with `GeometryCollection` indices first); `ring` is
  the ring index; `vertex` is the 0-based ordinal in the reopened ring.
- The final reopened ordinal (`vertex == stored_length`) is the regenerated
  seam closure and is the same actual point as the origin (`vertex == 0`).
  Identical signatures through either alias merge into one edit; incompatible
  targets raise `PatchConflictError` (or return a conflict receipt with
  `strict=False`) naming every signing position, across batches as well.
- Deltas are integer units of the package's existing quantisation grid;
  precision, dimensions, keys, property values and their encoding types are
  untouched. Only the targeted delta entries are rewritten (own delta plus the
  boundary compensation), so later untouched absolute vertices never drift;
  protobuf re-serialisation may change message length.
- Orders may declare `version` plus an archive manifest
  (`PatchSession.snapshot` / `insert_vertex` / `delete_vertex`): approved
  insertions/revocations keep stable point identities, so a late old-version
  order resolves to the original point instead of a newly inserted point at
  the same display ordinal; corrections for revoked points are reported as
  `point_revoked` conflicts and the previous approved volume is kept.
- Only confirmed closed ring components are edited; no topology repair is
  attempted and all other Geobuf packages keep working unchanged.

The CLI exposes the same workflow:

```bash
geobuf patch inspect  site.pbf
geobuf patch apply --package prev.pbf --orders orders.json \
    --output patched.pbf --receipt receipt.json
geobuf patch verify   patched.pbf receipt.json
```

A worked end-to-end scenario for GSB1109-PERSONAL-59965 (the precision-0
Multipolygon with the `(1,0),(9,0),(8,8),(0,8),(1,0)` acceptance sequence,
alias/conflict and version-skew cases) is reproducible with
`.venv/bin/python tools/gsb59965_demo.py`; its package and 回条 land in
`deliverables/gsb1109-59965/`.

### Tests

```bash
py.test -v
```

The tests run through all `.json` files in the `fixtures` directory,
comparing each original GeoJSON with an encoded/decoded one.

### Generating from geobuf.proto

To (re-)generate the `geobuf_pb2.py` file, you can run the following
commands:

```bash
protoc geobuf.proto --python_out=geobuf
```
