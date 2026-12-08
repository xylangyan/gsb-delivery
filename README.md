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

### Choosing a precision for a map set

A geobuf file carries a single `precision`, so one GeometryCollection can
only use one tier. Two failure modes fight each other: too coarse and
distinct surveyed points merge when the map is reopened (a thin fence
collapses into a line); too fine and quantized coordinates of legitimate
ring-starting points no longer fit the native `sint64` coordinate field.
The `geobuf.atlas` module picks the minimal (most byte-efficient) clean
tier and verifies it with a real protobuf round-trip through the stock
decoder:

```python
import geobuf

precision = geobuf.select_precision(my_json)   # minimal clean precision
pbf = geobuf.encode(my_json, precision, 2)     # re-openable artifact
```

When no single precision fits, `geobuf.PrecisionConflictError` carries a
report per candidate tier that distinguishes the locations that overflow
the coordinate field from the locations where points merge after
reopening. `geobuf.analyze(my_json, precision)` reports both kinds of
locations for any given tier, and `geobuf.AtlasVerifier` verifies a whole
atlas incrementally: after adding a survey map that touches a single
shared-boundary group, only that group is re-checked while every untouched
map is served from content-hash caches. Shared boundary markers are
required to decode to their registered points in every version and every
adjacent ring.

Encoding coordinates that do not fit the native coordinate field raises
`geobuf.CoordinateOverflowError` (a `ValueError`) naming the geometry,
point and dimension involved.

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
