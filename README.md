# rgeo-geojson

[![Gem Version](https://badge.fury.io/rb/rgeo-geojson.svg)](http://badge.fury.io/rb/rgeo-geojson)
[![CI](https://github.com/rgeo/rgeo-geojson/workflows/CI/badge.svg)](https://github.com/rgeo/rgeo-geojson/actions?query=workflow%3ACI+branch%3Amaster+event%3Apush)

`rgeo-geojson` is an extension to [RGeo](https://github.com/rgeo/rgeo)
that provides GeoJSON encoding and decoding.

## Summary

RGeo is a key component for writing location-aware applications in the Ruby
programming language. At its core is an implementation of the industry
standard OGC Simple Features Specification, which provides data
representations of geometric objects such as points, lines, and polygons,
along with a set of geometric analysis operations. See the README for the
"rgeo" gem for more information.

`RGeo::GeoJSON` is an optional RGeo module that provides GeoJSON encoding
and decoding. [GeoJSON](http://geojson.org) is a JSON format used for
geographic data structures.

Example:

```ruby
require 'rgeo/geo_json'

str1 = '{"type":"Point","coordinates":[1,2]}'
geom = RGeo::GeoJSON.decode(str1)
geom.as_text              # => "POINT (1.0 2.0)"

str2 = '{"type":"Feature","geometry":{"type":"Point","coordinates":[2.5,4.0]},"properties":{"color":"red"}}'
feature = RGeo::GeoJSON.decode(str2)
feature['color']          # => 'red'
feature.geometry.as_text  # => "POINT (2.5 4.0)"

hash = RGeo::GeoJSON.encode(feature)
hash.to_json == str2      # => true
```

## Install

`RGeo::GeoJSON` requires:

* Ruby 2.1.0 or later
* rgeo 1.0.0 or later

Include in your bundle:

```ruby
gem 'rgeo-geojson'
```

Install `rgeo-geojson` as a gem:

```sh
gem install rgeo-geojson
```

See the README for the `rgeo` gem, a required dependency, for further installation information.

## Survey directory presence states

A survey directory may contain several raw GeoJSON Features with the same
`id`. Three of them may describe an absent geometry in different ways:

| Source | `geometry_state` | Meaning |
| --- | --- | --- |
| no `geometry` member | `:absent` | Still waiting for a supplement |
| `"geometry": null` | `:null` | Confirmed to have no outline |
| `"geometry": {"type":"GeometryCollection","geometries":[]}` | `:empty` | Examined and found empty |

Enable the metadata explicitly. Legacy calls keep their single reading: a
nil geometry is reported as `:null`, and no state is borrowed from another
Feature with the same id.

```ruby
coder = RGeo::GeoJSON.coder(geo_factory: factory, geometry_state: true, occurrences: true)
feature = coder.decode(raw_json)
feature.geometry_state # => :absent, :null, :empty, or :present
feature.occurrence     # => 1-based position among Features with the same id
feature.geometry_absent?
```

Encoding a Feature whose state is `:absent` omits the `geometry` member, so
the pending state survives a round trip. A `:null` state is encoded as
`"geometry": null`; `:empty` keeps its empty GeometryCollection.

## Supplements and sign-off sheets

`RGeo::GeoJSON::Archive` attributes late supplements to the actual Feature
occurrences in the directory and checks every sign-off sheet against the
same attribution. Coordinates, ordinary properties, and occurrence numbers
are read only through the stored RGeo Features; a pending occurrence is
never filled from a sibling Feature with the same id.

```ruby
archive = RGeo::GeoJSON::Archive.new(directory_json, geo_factory: factory)

archive.add_supplement(RGeo::GeoJSON::Supplement.new(
  label: "P", id: "P-7", geometry: factory.point(0, 0), issued_at: t0
))
archive.add_supplement(RGeo::GeoJSON::Supplement.new(
  label: "Q", id: "P-7", geometry: factory.point(1, 0),
  candidates: [{ "crew" => "B" }], issued_at: t1
))
archive.add_sheet(RGeo::GeoJSON::SignOffSheet.new(
  name: "morning", issued_at: t2, area: "north", delivered_count: 2,
  confirmations: { ["P-7", 3] => [0.0, 0.0] }
))

report = archive.report_at(t3)
report.determined                  # entries whose geometry is settled
report.ambiguous                   # entries with several explanations
report.conflicts                   # sheets that cannot hold together
report.entries[2].interpretations  # alternatives, not simultaneous fills
```

Each occurrence may receive at most one supplement in a version. If a sheet
leaves several attributions open, the follow-up sheet or confirmation pins
them; a later sheet must keep those pins rather than move a supplement
between occurrences. A nil `report_at` argument means "as of now".

Withdrawals are explicit:

```ruby
archive.withdraw_supplement("P", at: t4)
archive.report_at(t3) # still shows P as it was observed at t3
archive.report_at(t5) # no longer uses P after t4
```

A sheet issued after a withdrawal that insisted on the withdrawn supplement
is marked `superseded?` rather than conflicting. `Archive.load_package`
opens a local sample package whose `package.json` names the directory file,
supplement geometry files, sign-off sheets, and provenance.

### Development and support

RDoc Documentation is available at http://rdoc.info/gems/rgeo-geojson

Source code is hosted on Github at https://github.com/rgeo/rgeo-geojson

Contributions are welcome. Fork the project on Github.

Report bugs on Github issues at http://github.com/rgeo/rgeo-geojson/issues

### Acknowledgments

RGeo was created by Daniel Azuma (http://www.daniel-azuma.com).

Development is/was supported by [Pirq](http://www.pirq.com) and
[Neighborland](https://neighborland.com).

### License

Copyright (c) Daniel Azuma, Tee Parham

https://github.com/rgeo/rgeo-geojson/blob/master/LICENSE.txt
