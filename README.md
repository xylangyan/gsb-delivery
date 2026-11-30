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

### Filtering features

`geobuf.filter` selects features inside an encoded Geobuf `FeatureCollection`
without decoding or re-encoding the GeoJSON. The roster is a list of
**occurrence** indexes in the collection, so it refers to the actual order in
the encoded file even when feature ids repeat.

```python
import geobuf

smaller = geobuf.filter(pbf, [0, 4, 7])          # keep occurrences 0, 4, 7
smaller = geobuf.filter(pbf, keep=[0, 4, 7])     # same selection
smaller = geobuf.filter(pbf, drop=[1, 2, 3])     # keep the rest
smaller = geobuf.remove_features(pbf, [1, 2, 3]) # same as drop
```

The result has the same type as the input: bytes in, bytes out; a
`geobuf_pb2.Data` message in, a new message out. Behavior:

- Duplicate ids among the selection keep the **last** occurrence; surviving
  features retain their original order.
- The global key table keeps only keys referenced by the remaining collection,
  features and geometries (including `GeometryCollection` children), in their
  original key-table order, and every property/custom-property key index is
  renumbered to match. Unreferenced keys are removed.
- Geometries, coordinates, `values` messages, precision, dimensions, real
  protobuf value types (`bool_value` stays `false`, `pos_int_value` stays `0`)
  and unknown wire fields are preserved untouched.
- Every key and value reference is validated before anything is modified. An
  out-of-range index raises `geobuf.FilterError` naming the reference source
  (for example `features[2].properties`) and the original key index; no partial
  result is produced and the input value is not modified.

Command line:

```bash
geobuf filter 0,4,7 < example.pbf > smaller.pbf
geobuf filter --drop 1,2,3 < example.pbf > smaller.pbf
geobuf inspect < example.pbf   # list feature ids and key indexes
```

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
