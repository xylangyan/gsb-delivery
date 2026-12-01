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

### Antimeridian-aware bounds

GeoJSON coordinates stay exactly as supplied, but longitude extent can be
computed on the longitude circle. This keeps points near 179°E and 179°W
together instead of producing a nearly global minimum/maximum longitude span.

`RGeo::GeoJSON.bounds` accepts a decoded GeoJSON entity, a GeoJSON Hash,
String, or IO. It returns one or two ordinary `[west, east]` intervals that
do not cross the antimeridian, plus ready-to-use `[west, south, east, north]`
windows:

```ruby
collection = RGeo::GeoJSON.decode(geojson_string)
bounds = RGeo::GeoJSON.bounds(collection)

bounds.intervals # => [[179.0, 180.0], [-180.0, -179.0]]
bounds.windows   # => [[179.0, -10.0, 180.0, 10.0],
                 #     [-180.0, -10.0, -179.0, 10.0]]
bounds.bbox      # => [179.0, -10.0, -179.0, 10.0]
```

If the minimum covering arc has more than one equally short choice, the
result is marked `ambiguous?` and a caller-provided longitude anchor selects
the interval set:

```ruby
bounds = RGeo::GeoJSON.bounds(collection, anchor: 0)
bounds.ambiguous?    # => true
bounds.anchor_used?  # => true
bounds.candidates    # all equally short interval sets
```

An input `bbox` is preserved verbatim through decoding and re-encoding.
`bounds.declared_bbox` returns it unchanged, `bbox_matches?` checks for the
same coverage, and `bbox_covers?` accepts a valid but non-minimal declaration.
Features with nil or empty geometry remain available through `feature_ids`
and `empty_features`, but contribute no coordinate coverage.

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
