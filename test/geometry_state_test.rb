# frozen_string_literal: true

require "minitest/autorun"
require_relative "../lib/rgeo-geojson"

class GeometryStateTest < Minitest::Test # :nodoc:
  def setup
    @geo_factory = RGeo::Cartesian.simple_factory(srid: 4326)
    @features = [
      { "type" => "Feature", "id" => "P-7", "geometry" => nil,
        "properties" => { "crew" => "A", "role" => "null" } },
      { "type" => "Feature", "id" => "P-7",
        "geometry" => { "type" => "GeometryCollection", "geometries" => [] },
        "properties" => { "crew" => "A", "role" => "empty" } },
      { "type" => "Feature", "id" => "P-7",
        "properties" => { "crew" => "A", "role" => "missing", "name" => "P-7 outline" } },
      { "type" => "Feature", "id" => "P-7",
        "properties" => { "crew" => "B", "role" => "missing" } }
    ]
  end

  def decode(options = {})
    RGeo::GeoJSON.decode(
      { "type" => "FeatureCollection", "features" => @features },
      { geo_factory: @geo_factory }.merge(options)
    )
  end

  def test_null_empty_and_missing_are_distinct
    collection = decode(geometry_state: true, occurrences: true)

    assert_equal %i[null empty absent absent], collection.map(&:geometry_state)
    assert_nil collection[0].geometry
    assert_equal "GEOMETRYCOLLECTION EMPTY", collection[1].geometry.as_text
    assert_equal [1, 2, 3, 4], collection.map(&:occurrence)
  end

  def test_only_missing_geometry_is_fillable
    collection = decode(geometry_state: true)

    assert collection[2].geometry_absent?
    assert collection[3].geometry_absent?
    refute collection[0].geometry_absent?
    refute collection[1].geometry_absent?
    assert collection[0].geometry_confirmed_without_geometry?
    assert collection[1].geometry_confirmed_without_geometry?
    assert collection[2].properties.key?("name")
    assert_equal "B", collection[3]["crew"]
  end

  def test_legacy_decode_keeps_single_nil_reading
    collection = decode

    collection.each do |feature|
      expected = if feature.geometry.nil?
                   :null
                 elsif RGeo::GeoJSON::GeometryState.empty_collection?(feature.geometry)
                   :empty
                 else
                   :present
                 end
      assert_equal expected, feature.geometry_state
      assert_nil feature.occurrence
    end
    assert_nil collection[2].geometry
    assert_equal "B", collection[3]["crew"]
  end

  def test_legacy_and_metadata_decoding_agree_on_observable_geometry
    legacy = decode
    current = decode(geometry_state: true)

    legacy.zip(current).each do |left, right|
      assert_geometry_equal left.geometry, right.geometry
      assert_equal left.properties, right.properties
      assert_equal left.feature_id, right.feature_id
    end
  end

  def test_absent_geometry_round_trips_without_a_member
    feature = decode(geometry_state: true)[2]

    json = RGeo::GeoJSON.encode(feature)

    refute json.key?("geometry")
    reopened = RGeo::GeoJSON.decode(json, geo_factory: @geo_factory, geometry_state: true)
    assert_equal :absent, reopened.geometry_state
    assert_equal "P-7 outline", reopened["name"]
    assert_equal "POINT (0.0 0.0)", @geo_factory.point(0, 0).as_text
  end

  def test_null_geometry_round_trips_as_explicit_null
    feature = decode(geometry_state: true)[0]

    json = RGeo::GeoJSON.encode(feature)

    assert json.key?("geometry")
    assert_nil json["geometry"]
    reopened = RGeo::GeoJSON.decode(json, geo_factory: @geo_factory, geometry_state: true)
    assert_equal :null, reopened.geometry_state
  end

  def test_empty_collection_round_trips_as_empty
    json = RGeo::GeoJSON.encode(decode(geometry_state: true)[1])

    assert_equal({ "type" => "GeometryCollection", "geometries" => [] }, json["geometry"])
    reopened = RGeo::GeoJSON.decode(json, geo_factory: @geo_factory, geometry_state: true)
    assert_equal :empty, reopened.geometry_state
  end

  def test_occurrence_numbering_is_per_id
    features = @features + [
      { "type" => "Feature", "id" => "Q-9", "geometry" => { "type" => "Point", "coordinates" => [1, 0] },
        "properties" => {} }
    ]
    collection = RGeo::GeoJSON.decode(
      { "type" => "FeatureCollection", "features" => features },
      geo_factory: @geo_factory, occurrences: true
    )

    assert_equal [1, 2, 3, 4, 1], collection.map(&:occurrence)
  end

  def test_programmatic_feature_keeps_historical_encoding
    feature = RGeo::GeoJSON::Feature.new(nil)

    assert_equal :null, feature.geometry_state
    assert_nil feature.occurrence
    assert(RGeo::GeoJSON.encode(feature).key?("geometry"))
  end

  # An entity factory written before this metadata existed accepts only the
  # three positional arguments. It must keep decoding, without receiving a
  # synthesized state from elsewhere.
  class LegacyEntityFactory
    def feature(geometry, id = nil, properties = nil)
      RGeo::GeoJSON::Feature.new(geometry, id, properties || {})
    end

    def feature_collection(features = [])
      RGeo::GeoJSON::FeatureCollection.new(features)
    end

    def is_feature?(object)
      object.is_a?(RGeo::GeoJSON::Feature)
    end

    def is_feature_collection?(object)
      object.is_a?(RGeo::GeoJSON::FeatureCollection)
    end

    def map_feature_collection(object, &block)
      object.map(&block)
    end

    def get_feature_geometry(object)
      object.geometry
    end

    def get_feature_id(object)
      object.feature_id
    end

    def get_feature_properties(object)
      object.properties
    end
  end

  def test_legacy_entity_factory_ignores_metadata_instead_of_failing
    collection = decode(entity_factory: LegacyEntityFactory.new,
                        geometry_state: true, occurrences: true)

    assert_equal %i[null empty null null], collection.map(&:geometry_state)
    assert_equal [nil, nil, nil, nil], collection.map(&:occurrence)
    assert_equal "B", collection[3]["crew"]
  end

  private

  def assert_geometry_equal(left, right)
    if left.nil? || right.nil?
      assert_nil left
      assert_nil right
    else
      assert_equal left.as_text, right.as_text
    end
  end
end
