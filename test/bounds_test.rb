# frozen_string_literal: true

require "minitest/autorun"
require "json"
require_relative "../lib/rgeo-geojson"

class BoundsTest < Minitest::Test # :nodoc:
  FIXTURES = File.expand_path("fixtures", __dir__)

  def fixture(name)
    File.read(File.join(FIXTURES, name))
  end

  def test_pair_of_dateline_points_gives_two_small_intervals
    bounds = RGeo::GeoJSON.bounds(fixture("antimeridian_pair.geojson"))

    assert_equal [[179.0, 180.0], [-180.0, -179.0]], bounds.intervals
    assert_equal 2.0, bounds.longitude_span
    refute bounds.ambiguous?
    refute bounds.empty?
    assert bounds.split?
  end

  def test_pair_windows_are_ready_for_a_non_wrapping_window_query
    bounds = RGeo::GeoJSON.bounds(fixture("antimeridian_pair.geojson"))

    assert_equal(
      [[179.0, -10.0, 180.0, 10.0], [-180.0, -10.0, -179.0, 10.0]],
      bounds.windows
    )
    assert_equal [179.0, -10.0, -179.0, 10.0], bounds.bbox
    assert_equal [[-180.0, -179.0], [179.0, 180.0]], bounds.ordered_intervals
  end

  def test_adding_prime_meridian_grows_the_coverage_and_creates_a_tie
    pair = RGeo::GeoJSON.bounds(fixture("antimeridian_pair.geojson"))
    wider = RGeo::GeoJSON.bounds(fixture("antimeridian_with_zero.geojson"))

    assert_equal 181.0, wider.longitude_span
    assert_operator wider.longitude_span, :>, pair.longitude_span
    assert wider.ambiguous?
    assert_equal 2, wider.candidates.size
    assert_equal [[0.0, 180.0], [-180.0, -179.0]], wider.intervals
    assert_equal :first, wider.tie_break
  end

  def test_anchor_selects_between_equally_short_arcs_and_marks_the_tie
    west = RGeo::GeoJSON.bounds(fixture("antimeridian_with_zero.geojson"), anchor_longitude: -90)
    east = RGeo::GeoJSON.bounds(fixture("antimeridian_with_zero.geojson"), anchor: 90)

    assert west.ambiguous?
    assert west.anchor_used?
    assert_equal :anchor, west.tie_break
    assert_equal [[179.0, 180.0], [-180.0, 0.0]], west.intervals

    assert east.ambiguous?
    assert east.anchor_used?
    assert_equal :anchor, east.tie_break
    assert_equal [[0.0, 180.0], [-180.0, -179.0]], east.intervals
  end

  def test_anchor_without_a_tie_does_not_mark_a_tie
    bounds = RGeo::GeoJSON.bounds(fixture("antimeridian_pair.geojson"), anchor: 90)

    refute bounds.ambiguous?
    refute bounds.anchor_used?
    assert_nil bounds.tie_break
    assert_equal [[179.0, 180.0], [-180.0, -179.0]], bounds.intervals
  end

  def test_declared_bbox_is_preserved_and_checked_separately
    input = fixture("antimeridian_declared_bbox.geojson")
    decoded = RGeo::GeoJSON.decode(input)
    bounds = RGeo::GeoJSON.bounds(decoded)

    assert_equal [-179.0, -10.0, 179.0, 10.0], decoded.bbox
    assert_equal [-179.0, -10.0, 179.0, 10.0], bounds.declared_bbox
    assert bounds.declared_bbox?
    assert_equal [[-179.0, 179.0]], bounds.declared_bbox_intervals
    refute bounds.bbox_matches?
    assert_equal(
      {
        declared: [-179.0, -10.0, 179.0, 10.0],
        computed: [179.0, -10.0, -179.0, 10.0],
        computed_intervals: [[179.0, 180.0], [-180.0, -179.0]],
        declared_intervals: [[-179.0, 179.0]],
        matches: false,
        covers: true,
        tolerance: RGeo::GeoJSON::Bounds::DEFAULT_TOLERANCE,
      },
      bounds.bbox_comparison
    )
  end

  def test_declared_bbox_round_trips_without_coordinate_changes
    input = fixture("antimeridian_declared_bbox.geojson")
    decoded = RGeo::GeoJSON.decode(input)
    encoded = RGeo::GeoJSON.encode(decoded)

    assert_equal [-179.0, -10.0, 179.0, 10.0], encoded["bbox"]
    assert_equal 179.0, encoded["features"][0]["geometry"]["coordinates"][0]
    assert_equal(-179.0, encoded["features"][1]["geometry"]["coordinates"][0])
    assert_equal [-179.0, -10.0, 179.0, 10.0], RGeo::GeoJSON.decode(decoded.to_geojson).bbox
  end

  def test_matching_declared_bbox_reports_true
    input = <<~JSON
      {"type":"FeatureCollection","bbox":[179,-10,-179,10],"features":[
        {"type":"Feature","geometry":{"type":"Point","coordinates":[179,10]}},
        {"type":"Feature","geometry":{"type":"Point","coordinates":[-179,-10]}}
      ]}
    JSON

    bounds = RGeo::GeoJSON.bounds(input)
    assert bounds.declared_bbox?
    assert bounds.bbox_matches?
    assert_equal [[179.0, 180.0], [-180.0, -179.0]], bounds.declared_bbox_intervals
  end

  def test_empty_geometry_records_keep_identity_but_do_not_add_coverage
    bounds = RGeo::GeoJSON.bounds(fixture("antimeridian_with_empty.geojson"))

    assert_equal [[179.0, 180.0], [-180.0, -179.0]], bounds.intervals
    assert_equal 2.0, bounds.longitude_span
    assert_equal ["no-geometry", "east-179", "west-179"], bounds.feature_ids
    assert_equal ["no-geometry"], bounds.empty_features.map(&:feature_id)
    assert_equal 1, bounds.empty_records.size
    assert_equal 2, bounds.point_count
  end

  def test_undecodable_geometry_keeps_the_feature_identity
    input = <<~JSON
      {"type":"FeatureCollection","features":[
        {"type":"Feature","id":"broken","geometry":{"type":"Point","coordinates":[]},"properties":{"kept":true}},
        {"type":"Feature","id":"valid","geometry":{"type":"Point","coordinates":[179,10]},"properties":{}}
      ]}
    JSON

    collection = RGeo::GeoJSON.decode(input)
    assert_equal ["broken", "valid"], collection.map(&:feature_id)
    assert_equal "POINT (179.0 10.0)", collection[1].geometry.as_text

    bounds = RGeo::GeoJSON.bounds(collection)
    assert_equal ["broken", "valid"], bounds.feature_ids
    assert_equal ["broken"], bounds.empty_features.map(&:feature_id)
    assert_equal [[179.0, 179.0]], bounds.intervals
  end

  def test_collection_with_only_empty_geometry_has_no_coverage
    input = <<~JSON
      {"type":"FeatureCollection","features":[
        {"type":"Feature","id":"empty","geometry":null,"properties":{"name":"missing"}}
      ]}
    JSON

    bounds = RGeo::GeoJSON.bounds(input)
    assert bounds.empty?
    refute bounds.covered?
    assert_equal [], bounds.intervals
    assert_equal [], bounds.windows
    assert_nil bounds.bbox
    assert_nil bounds.south
    assert_nil bounds.north
    assert_equal ["empty"], bounds.feature_ids
    assert_equal ["empty"], bounds.empty_features.map(&:feature_id)
    assert bounds.no_geometry?
  end

  def test_normal_geometry_encoding_and_decoding_still_use_original_coordinates
    input = fixture("antimeridian_pair.geojson")
    decoded = RGeo::GeoJSON.decode(input, geo_factory: RGeo::Cartesian.simple_factory(srid: 4326))

    assert_equal 179.0, decoded[0].geometry.x
    assert_equal(-179.0, decoded[1].geometry.x)
    assert_equal(
      [[179.0, 10.0], [-179.0, -10.0]],
      RGeo::GeoJSON.encode(decoded)["features"].map { |feature| feature["geometry"]["coordinates"] }
    )
  end

  def test_feature_and_collection_expose_bounds_helpers
    collection = RGeo::GeoJSON.decode(fixture("antimeridian_pair.geojson"))
    feature = collection[0]

    assert_equal [[179.0, 180.0], [-180.0, -179.0]], collection.bounds.intervals
    assert_equal [[179.0, 179.0]], feature.bounds.intervals
  end

  def test_plain_minimum_maximum_longitude_is_not_the_result
    bounds = RGeo::GeoJSON.bounds(fixture("antimeridian_pair.geojson"))

    refute_equal [[-179.0, 179.0]], bounds.intervals
    assert_equal 2.0, bounds.longitude_span
  end
end
