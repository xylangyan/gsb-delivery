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

## Cadastral handover queries

`RGeo::GeoJSON::Cadastral` replays old/new cadastral issues and handover
materials without changing ordinary `RGeo::GeoJSON.encode/decode` behavior.

```ruby
query = RGeo::GeoJSON::Cadastral.handover(
  publications: [
    { edition: "1", geojson: old_issue_geojson },
    { edition: "2", geojson: middle_issue_geojson },
    { edition: "3", geojson: latest_issue_geojson },
  ],
  materials: handover_sheet_entries
)

query.parcel("X", edition: "3", receipt: 21).area
query.parcel("X", edition: "3", receipt: 40)   # re-read by earlier receipt
query.area("Y", "A2", edition: "3").geometry
query.original_area("1", "X", "A").counted_records
query.original_geojson("1")                    # verbatim source document
query.missing_materials(edition: "3", receipt: 21)
query.broken_continuations(edition: "3", receipt: 40)
query.formal_revocations(edition: "3", receipt: 50)
```

Old issues may store each parcel as a `GeometryCollection`; new issues may
publish one `Feature` per area. Material kinds are `exchange` (with `half`
and `exchange_id`), `split`, `revocation`, `correction`, and
`correction_withdrawal`. Each material carries exact `source` and `target`
references (`edition`, `parcel_id`, `area_id`, and optional `member_position`).
Exchanges apply only when both halves are present and every half matches its
declared source. Queries are cut off by `receipt`, so re-running an earlier
receipt reproduces that historical result.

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
