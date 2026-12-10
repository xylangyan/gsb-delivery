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

## Survey deliveries

Large FeatureCollections can be read one Feature at a time rather than
materialized whole:

```ruby
coder = RGeo::GeoJSON.coder(geo_factory: factory)
coder.each_feature(File.open("volume.json")) do |feature|
  feature.feature_id   # source record identity
  feature.properties   # preserved in source order
  feature.geometry
end
```

`RGeo::GeoJSON::Delivery` adds source-record identity, per-member/per-vertex
addressing, and companion mileage observations. Observations are matched only
by source, direction, source record id, member index, and vertex index, so
records and vertices that happen to share coordinates never merge.

```ruby
manifest = RGeo::GeoJSON::Delivery::Manifest.new(
  source: "S1",
  capacity: 500_000,
  permitted_fields: %w[source direction grade],
  shareable_sections: %w[A]
)

rows = RGeo::GeoJSON::Delivery::MileageTerminal
       .new(manifest)
       .each_row("observations.json") # [record_id, member_index, vertex_index, metres]

delivery = RGeo::GeoJSON::Delivery::Publisher.new(coder)
report = delivery.verify(File.open("volume.json"), table: "observations.json", manifest: manifest)
report.records       # => 100_000
report.observations  # => accepted companion observations
```

`Publisher#publish` audits first and renames the new volume into place only
after every check passes; an over-capacity, unpermitted, mismatched, or
unresolvable delivery raises with `record_ids` and leaves the previous volume
untouched. `Coder#decode` and `Coder#each_feature` stream FeatureCollections,
so a 100k-record volume stays well under 192 MiB resident memory.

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
