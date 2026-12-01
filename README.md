# RGeo::Shapefile

[![Gem Version](https://badge.fury.io/rb/rgeo-shapefile.svg)](http://badge.fury.io/rb/rgeo-shapefile)
[![CI](https://github.com/rgeo/rgeo-shapefile/workflows/CI/badge.svg)](https://github.com/rgeo/rgeo-shapefile/actions?query=workflow%3ACI+branch%3Amain+event%3Apush)

`RGeo::Shapefile` is an optional module for [RGeo](https://github.com/rgeo/rgeo)
for reading geospatial data from ESRI shapefiles.

## Summary

RGeo is a key component for writing location-aware applications in the
Ruby programming language. At its core is an implementation of the
industry standard OGC Simple Features Specification, which provides data
representations of geometric objects such as points, lines, and polygons,
along with a set of geometric analysis operations. See the README for the
`rgeo` gem for more information.

`RGeo::Shapefile` is an optional RGeo add-on module for reading geospatial
data from ESRI shapefiles. The shapefile format is a common file format
for geospatial data sets. It is specified in
[this ESRI whitepaper](http://www.esri.com/library/whitepapers/pdfs/shapefile.pdf).

Example:

```ruby
require 'rgeo/shapefile'

RGeo::Shapefile::Reader.open('myshpfil.shp') do |file|
  puts "File contains #{file.num_records} records."
  file.each do |record|
    puts "Record number #{record.index}:"
    puts "  Geometry: #{record.geometry.as_text}"
    puts "  Attributes: #{record.attributes.inspect}"
  end
  # If using version 3.0.0 or earlier, rewind is necessary to return to the beginning of the file.
  # file.rewind
  record = file.next
  puts "First record geometry was: #{record.geometry.as_text}"
end
```
### Skipping validity checks

If you have shapefiles that are failing [rgeo validity checks](https://github.com/rgeo/rgeo/blob/main/doc/Geometry-Validity.md) you can skip validity checks by passing `allow_unsafe: true` to the `RGeo::Shapefile::Reader#open` method:

```ruby
RGeo::Shapefile::Reader.open('myshpfil.shp', allow_unsafe: true) do |file|
  # ...
end
```

### Measure evidence and mileage queries

Trajectory shapefiles often store an M (measure/mileage) value per vertex.
A rework may fold the track back along the same road, so one planar
coordinate can correspond to two different source segments. The ordinary
geometry reader builds RGeo geometries and, for some shape types, rewrites
shapefile no-data M sentinels to zero. For archive work that must preserve
the actual measurement evidence, use `RGeo::Shapefile::MeasureReader`,
which parses the M arrays directly from the `.shp` bytes and never touches
the caller's geometry factory:

```ruby
RGeo::Shapefile::MeasureReader.open('tracks.shp') do |archive|
  archive.locate(5.0).each do |hit|
    # Provenance chain back to the original shape record and vertices:
    hit.record_index   # 0-based record number, matching Reader#get
    hit.part_index     # original part (LineString/ring) within the record
    hit.segment_index  # original segment between hit.before and hit.after
    hit.before.m       # raw measured M of the first vertex
    hit.after.m        # raw measured M of the second vertex
    hit.x              # interpolated planar position (plain numbers)
    hit.y
    hit.point          # optional 2D RGeo Point
    hit.segment_geometry # the full source segment as a 2D LineString
  end
end
```

`locate(measure)` returns every segment whose measure interval contains the
value, in record/part/segment order. For the fold-back record with vertices
`(0,0,M=0)`, `(10,0,M=10)`, `(0,0,M=20)`, `locate(5)` returns segment 0
(vertices M=0 and M=10) while `locate(15)` returns segment 1 (vertices
M=10 and M=20); both interpolate to the same planar point `(5, 0)` but
carry different provenance.

Evidence gaps are preserved as three separately queryable conditions:

- `archive.errors` / `record.issues` collect structural and parse errors
  (truncated records or arrays, malformed indexes).
- `archive.missing_m_array_records` and `record.m_section_present?` report
  records whose shape type carries M but whose bytes contain no M data
  area (for example a PolyLineZ truncated after the Z array). Such
  vertices have `m_present? == false` and are never treated as measured
  zero.
- `archive.invalid_m_vertices` and `vertex.invalid_m?` expose the original
  no-data marker (NaN or a value at/below `-1e38`, including the
  `-Float::MAX` sentinel); the raw value stays available as `vertex.m`.
  Edges touching an invalid or missing M endpoint are not interpolated,
  and segments are only enumerated inside their own part, so a gap can
  never be bridged across a neighbouring part.

A segment whose two endpoints share the same M value (for example a return
survey recording `M=5` at both ends) matches as a whole segment: the hit
answers with `whole_segment? == true`, `segment.coordinates` and
`segment_geometry`, while `x`/`y`/`point` are nil because no unique
interpolated point exists.

The same index is available from an ordinary `Reader` via
`file.measure_index` (or `file.measure_query(measure)`), and opening a
reader with `measure_evidence: true` attaches the per-record evidence as
`record.measure_evidence`. Workstations with a 2D-only geometry factory
can still read geometries exactly as before; measure queries locate from
the independently read evidence and do not require the factory to store
M.

## Install

`RGeo::Shapefile` has the following requirements:

* Ruby 2.4.0 or later
* rgeo 1.0.0 or later.
* dbf 4.0 or later.

If you need support for older Rubies, please use 2.x version

Include in your bundle:

```ruby
gem 'rgeo-shapefile'
```

Install `RGeo::Shapefile` as a gem:

```sh
gem install rgeo-shapefile
```

See the [`rgeo`](https://github.com/rgeo/rgeo) gem, a required dependency,
for further installation information.

If you are using Ruby 2.3, use version `2.0.x` of this gem.

If you are using Ruby 2.0-2.2, use version `1.0.x` of this gem.

If you are using Ruby 1.9, use version `0.3.x` of this gem.

If you are using Ruby 1.8, use version `0.2.x` of this gem.


## Development and support

Documentation is available at https://www.rubydoc.info/gems/rgeo-shapefile

Source code is hosted on Github at https://github.com/rgeo/rgeo-shapefile

Contributions are welcome. Fork the project on Github.

Report bugs on Github issues at https://github.com/rgeo/rgeo-shapefile/issues

## Acknowledgments

`rgeo-shapefile` was orginally written by Daniel Azuma (http://www.daniel-azuma.com).

Development is supported by:

* [Pirq](http://www.pirq.com)
* [Neighborland](https://neighborland.com)

Although we don't use shapelib (http://shapelib.maptools.org) to read
ESRI shapefiles, we did borrow a bunch of their test cases.

## License

Copyright Daniel Azuma, Tee Parham

https://github.com/rgeo/rgeo-shapefile/blob/main/LICENSE.txt
