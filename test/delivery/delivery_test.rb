# frozen_string_literal: true

require "minitest/autorun"
require "json"
require "tmpdir"
require_relative "../../lib/rgeo-geojson"

class DeliveryTest < Minitest::Test # :nodoc:
  Delivery = RGeo::GeoJSON::Delivery

  def setup
    @factory = RGeo::Cartesian.simple_factory(
      srid: 4326,
      has_z_coordinate: true,
      has_m_coordinate: true
    )
    @coder = RGeo::GeoJSON::Coder.new(geo_factory: @factory)
  end

  def test_streams_100k_short_lines_without_merging
    count = 0
    last = nil
    @coder.each_feature(volume(100_000)) do |feature|
      count += 1
      last = feature
    end
    assert_equal 100_000, count
    refute_nil last
  end

  def test_collinear_records_are_not_merged
    raw = volume(3, coords: lambda do |i|
      [[[0, i], [0, i + 1]]]
    end)
    members = Delivery::ElevationTerminal.new.positions(
      raw, manifest: { "source" => "S1" }
    )
    assert_equal 6, members.size
    assert_equal %w[r0 r0 r1 r1 r2 r2], members.map(&:record_id)
    assert_equal [0, 1, 0, 1, 0, 1], members.map(&:vertex_index)
  end

  def test_same_coordinates_distinct_records_stay_distinct
    raw = %q(
      {"type":"FeatureCollection","features":[
        {"type":"Feature","id":"r1","geometry":{"type":"Point","coordinates":[1,1]},"properties":{"source":"S1","direction":"forward"}},
        {"type":"Feature","id":"r2","geometry":{"type":"Point","coordinates":[1,1]},"properties":{"source":"S1","direction":"forward"}}
      ]}
    )
    rows = Delivery::ElevationTerminal.new.members(raw)
    assert_equal %w[r1 r2], rows.map { |row| row["record_id"] }
    assert_equal [[1, 1]], rows.first["coordinates"]
  end

  def test_reverse_reading_keeps_its_own_vertex_numbers
    raw = %q(
      {"type":"FeatureCollection","features":[
        {"type":"Feature","id":"A","geometry":{"type":"LineString","coordinates":[[0,0,1,10],[1,0,2,20],[2,0,3,30]]},"properties":{"source":"S1","direction":"forward"}},
        {"type":"Feature","id":"A-rev","geometry":{"type":"LineString","coordinates":[[2,0,3,30],[1,0,2,20],[0,0,1,10]]},"properties":{"source":"S1","direction":"reverse"}}
      ]}
    )
    manifest = signed_manifest("shareable_sections" => %w[A A-rev])

    observations = [
      observation("A", "forward", 0, 0.0),
      observation("A", "forward", 1, 1.0),
      observation("A", "forward", 2, 2.0),
      observation("A-rev", "reverse", 0, 2.0),
      observation("A-rev", "reverse", 1, 1.0),
      observation("A-rev", "reverse", 2, 0.0),
    ]

    mileage = Delivery::MileageTerminal.new(manifest).rows(observations)
    assert_equal %w[A A], mileage.map(&:first).first(2)
    assert_equal ["A-rev", 0, 0, 2.0], mileage[3]

    report = Delivery::Publisher.new(@coder).verify(
      raw, observations: observations, manifest: manifest
    )
    assert_equal 6, report.observations
    assert_equal 2, report.records
  end

  def test_reverse_reading_of_forward_record_uses_reverse_vertex_order
    raw = volume(1, coords: ->(_i) { [[[0, 0], [1, 1], [2, 2]]] })
    observations = [observation("r0", "reverse", 0, 2.0)]
    manifest = signed_manifest("shareable_sections" => %w[r0])

    report = Delivery::Publisher.new(@coder).verify(
      raw, observations: observations, manifest: manifest
    )
    assert_equal [2, 2], report.rows.first["coordinates"]
    assert_equal 2.0, report.rows.first["meters"]
  end

  def test_reverse_reading_requires_shareable_permission
    raw = volume(1)
    observations = [observation("r0", "reverse", 0, 2.0)]
    manifest = signed_manifest

    error = assert_raises(Delivery::PermissionDenied) do
      Delivery::Publisher.new(@coder).verify(
        raw, observations: observations, manifest: manifest
      )
    end
    assert_equal ["r0"], error.record_ids
  end

  def test_capacity_exceeded_names_the_overflowing_records
    observations = (0...4).map { |i| observation("r0", "forward", i, i.to_f) }
    error = assert_raises(Delivery::CapacityExceeded) do
      Delivery::MileageTerminal.new(signed_manifest("capacity" => 2)).accepted(
        Delivery::ObservationTable.from(observations)
      )
    end
    assert_equal %w[r0 r0], error.record_ids.sort
  end

  def test_unpermitted_field_values_are_rejected_with_record_ids
    raw = volume(2, properties: lambda do |i|
      { "source" => "S1", "direction" => "forward", "grade" => "G#{i}", "private_note" => "x" }
    end)
    manifest = signed_manifest("permitted_fields" => %w[source direction grade])
    observations = [observation("r0", "forward", 0, 0.0), observation("r1", "forward", 0, 2.0)]

    error = assert_raises(Delivery::PermissionDenied) do
      Delivery::Publisher.new(@coder).verify(
        raw, observations: observations, manifest: manifest
      )
    end
    assert_equal %w[r0 r1], error.record_ids.uniq.sort
  end

  def test_source_mismatch_is_rejected
    raw = volume(1, source: "S2")
    error = assert_raises(Delivery::Mismatch) do
      Delivery::Publisher.new(@coder).verify(
        raw, observations: [observation("r0", "forward", 0, 0.0)],
        manifest: signed_manifest
      )
    end
    assert_equal ["r0"], error.record_ids
  end

  def test_observation_from_another_source_does_not_count
    observations = [
      observation("r0", "forward", 0, 0.0, source: "S1"),
      observation("r0", "forward", 1, 1.0, source: "S2"),
    ]
    mileage = Delivery::MileageTerminal.new(signed_manifest).accepted(
      Delivery::ObservationTable.from(observations)
    )
    assert_equal ["S1"], mileage.map(&:source)

    assert_empty(
      Delivery::MileageTerminal.new(signed_manifest).accepted(
        Delivery::ObservationTable.from([observation("r0", "forward", 0, 0.0, source: "S2")])
      )
    )
  end

  def test_publish_is_atomic_and_keeps_previous_volume
    Dir.mktmpdir do |dir|
      path = File.join(dir, "volume.json")
      File.write(path, '{"type":"FeatureCollection","features":[]}')

      raw = volume(1, properties: lambda do |_i|
        { "source" => "S1", "direction" => "forward", "secret" => "x" }
      end)
      manifest = signed_manifest("permitted_fields" => %w[source direction])

      assert_raises(Delivery::PermissionDenied) do
        Delivery::Publisher.new(@coder).publish(
          raw, observations: [observation("r0", "forward", 0, 0.0)],
          manifest: manifest, path: path
        )
      end
      assert_equal '{"type":"FeatureCollection","features":[]}', File.read(path)
    end
  end

  def test_publish_preserves_record_order_and_properties
    Dir.mktmpdir do |dir|
      path = File.join(dir, "volume.json")
      raw = volume(3, properties: lambda do |i|
        { "source" => "S1", "direction" => "forward", "order" => i }
      end)
      observations = (0...3).map { |i| observation("r#{i}", "forward", 0, i.to_f) }
      manifest = signed_manifest("permitted_fields" => %w[source direction order])

      report = Delivery::Publisher.new(@coder).publish(
        raw, observations: observations, manifest: manifest, path: path
      )
      published = Delivery::Publisher.new(@coder).verify_file(
        path, observations: observations, manifest: manifest
      )

      assert_equal path, report.destination
      assert_equal 3, published.records
      assert_equal 3, published.observations
      assert_equal %w[r0 r1 r2], published.rows.map { |row| row["record_id"] }
    end
  end

  def test_duplicate_observations_cannot_be_merged
    observations = [
      observation("r0", "forward", 0, 1.0),
      observation("r0", "forward", 0, 2.0),
    ]
    error = assert_raises(Delivery::Mismatch) do
      Delivery::MileageTerminal.new(signed_manifest).accepted(
        Delivery::ObservationTable.from(observations)
      )
    end
    assert_equal ["r0"], error.record_ids
  end

  def test_mileage_rows_are_record_member_vertex_meters
    observations = [observation("r0", "forward", 0, 0.0), observation("r0", "forward", 1, 1.0)]
    rows = Delivery::MileageTerminal.new(signed_manifest).rows(observations)
    assert_equal [["r0", 0, 0, 0.0], ["r0", 0, 1, 1.0]], rows
  end

  def test_signoff_lists_sections_fields_and_capacity
    signoff = Delivery::Publisher.new.signoff(
      signed_manifest(
        "shareable_sections" => %w[A],
        "permitted_fields" => %w[source direction],
        "capacity" => 5
      )
    )
    assert_equal %w[A], signoff["shareable_sections"]
    assert_equal %w[source direction], signoff["permitted_fields"]
    assert_equal 5, signoff["capacity"]
  end

  def test_multi_line_members_are_numbered_per_delivery
    raw = %q(
      {"type":"FeatureCollection","features":[
        {"type":"Feature","id":"M","geometry":{"type":"MultiLineString",
         "coordinates":[[[0,0],[1,1]],[[2,2],[3,3]]]},
         "properties":{"source":"S1","direction":"forward"}}
      ]}
    )
    rows = Delivery::ElevationTerminal.new.positions(raw)
    assert_equal [0, 0, 1, 1], rows.map(&:member_index)
    assert_equal [0, 1, 0, 1], rows.map(&:vertex_index)
  end

  def test_observation_table_accepts_csv
    table = Delivery::ObservationTable.from(
      "record_id,member_index,vertex_index,meters\nr0,0,0,0\nr0,0,1,1\n"
    )
    assert_equal 2, table.size
    assert_equal 1.0, table.rows.last.meters
  end

  def test_manifest_defaults_observations_to_signed_source_and_direction
    table = Delivery::ObservationTable.from(
      [{ "record_id" => "r0", "member_index" => 0, "vertex_index" => 0, "meters" => 0 }],
      default_source: "S1", default_direction: :forward
    )
    assert_equal ["S1", :forward, "r0", 0, 0], table.rows.first.identity
  end

  private

  def volume(count, coords: nil, properties: nil, source: "S1")
    coords ||= ->(i) { [[[i, 0], [i, 1]]] }
    properties ||= ->(i) { { "source" => source, "direction" => "forward", "grade" => "G#{i}" } }
    features = Array.new(count) do |i|
      {
        "type" => "Feature",
        "id" => "r#{i}",
        "geometry" => { "type" => "LineString", "coordinates" => coords.call(i).first },
        "properties" => properties.call(i),
      }
    end
    JSON.generate("type" => "FeatureCollection", "features" => features)
  end

  def signed_manifest(overrides = {})
    {
      "source" => "S1",
      "capacity" => 1_000,
      "permitted_fields" => %w[source direction grade],
    }.merge(overrides)
  end

  def observation(record_id, direction, vertex_index, meters, member_index: 0, source: "S1")
    {
      "record_id" => record_id,
      "source" => source,
      "direction" => direction,
      "member_index" => member_index,
      "vertex_index" => vertex_index,
      "meters" => meters,
    }
  end
end
