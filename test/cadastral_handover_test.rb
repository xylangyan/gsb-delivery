# frozen_string_literal: true

require "minitest/autorun"
require_relative "../lib/rgeo-geojson"

class CadastralHandoverTest < Minitest::Test
  def setup
    @factory = RGeo::Cartesian.simple_factory(srid: 4326)
  end

  def polygon(x, y, width, height)
    @factory.polygon(@factory.linear_ring([
      @factory.point(x, y),
      @factory.point(x + width, y),
      @factory.point(x + width, y + height),
      @factory.point(x, y + height),
      @factory.point(x, y),
    ]))
  end

  def feature(geometry, properties)
    {
      "type" => "Feature",
      "geometry" => geometry&.as_geojson,
      "properties" => properties,
    }
  end

  def issue_one
    {
      "type" => "FeatureCollection",
      "features" => [
        {
          "type" => "Feature",
          "geometry" => {
            "type" => "GeometryCollection",
            "geometries" => [
              polygon(0, 0, 8, 5).as_geojson.merge("properties" => { "area_id" => "A", "area" => 40 }),
              polygon(50, 0, 4, 2.5).as_geojson.merge("properties" => { "area_id" => "D", "area" => 10 }),
            ],
          },
          "properties" => { "edition" => "1", "parcel_id" => "X" },
        },
        feature(polygon(20, 0, 10, 6), "edition" => "1", "parcel_id" => "Y", "area_id" => "B", "area" => 60),
      ],
    }
  end

  def issue_two
    {
      "type" => "FeatureCollection",
      "features" => [
        feature(polygon(20, 0, 10, 6), "edition" => "2", "parcel_id" => "X", "area_id" => "B"),
        feature(polygon(0, 0, 8, 5), "edition" => "2", "parcel_id" => "Y", "area_id" => "A", "area" => 40),
        feature(polygon(50, 0, 4, 2.5), "edition" => "2", "parcel_id" => "X", "area_id" => "D"),
      ],
    }
  end

  def issue_three
    {
      "type" => "FeatureCollection",
      "features" => [
        feature(polygon(0, 0, 3, 5), "edition" => "3", "parcel_id" => "Y", "area_id" => "A1", "area" => 15),
        feature(polygon(3, 0, 5, 5), "edition" => "3", "parcel_id" => "Y", "area_id" => "A2", "area" => 25),
        feature(nil, "edition" => "3", "parcel_id" => "X", "area_id" => "D", "status" => "revoked"),
      ],
    }
  end

  def exchange_half_one
    {
      "kind" => "exchange",
      "exchange_id" => "E2",
      "half" => "1",
      "receipt" => 10,
      "source" => { "edition" => "1", "parcel_id" => "X", "area_id" => "A" },
      "target" => { "edition" => "2", "parcel_id" => "Y", "area_id" => "A" },
    }
  end

  def exchange_half_two
    {
      "kind" => "exchange",
      "exchange_id" => "E2",
      "half" => "2",
      "receipt" => 30,
      "source" => { "edition" => "1", "parcel_id" => "Y", "area_id" => "B" },
      "target" => { "edition" => "2", "parcel_id" => "X", "area_id" => "B" },
    }
  end

  def split_material
    {
      "kind" => "split",
      "receipt" => 20,
      "source" => { "edition" => "2", "parcel_id" => "Y", "area_id" => "A" },
      "target" => { "edition" => "3", "parcel_id" => "Y" },
      "children" => [
        { "area_id" => "A1", "area" => 15, "geometry" => polygon(0, 0, 3, 5).as_geojson },
        { "area_id" => "A2", "area" => 25, "geometry" => polygon(3, 0, 5, 5).as_geojson },
      ],
    }
  end

  def revocation_material
    {
      "kind" => "revocation",
      "receipt" => 21,
      "source" => { "edition" => "1", "parcel_id" => "X", "area_id" => "D" },
      "target" => { "edition" => "3", "parcel_id" => "X" },
    }
  end

  def correction_material
    {
      "kind" => "correction",
      "id" => "correction-40",
      "receipt" => 40,
      "source" => { "edition" => "1", "parcel_id" => "X", "area_id" => "A" },
      "target" => { "edition" => "3", "parcel_id" => "X", "area_id" => "A" },
      "area" => 45,
      "geometry" => polygon(0, 0, 9, 5).as_geojson,
    }
  end

  def withdrawal_material
    {
      "kind" => "correction_withdrawal",
      "receipt" => 50,
      "correction_id" => "correction-40",
    }
  end

  def handover(materials = nil)
    RGeo::GeoJSON::Cadastral.handover(
      publications: [
        { edition: "1", geojson: issue_one },
        { edition: "2", geojson: issue_two },
        { edition: "3", geojson: issue_three },
      ],
      materials: materials || ([
        exchange_half_one,
        split_material,
        revocation_material,
        exchange_half_two,
        correction_material,
        withdrawal_material,
      ]),
      geo_factory: @factory
    )
  end

  def test_partial_receipts_keep_exchange_and_split_pending
    query = handover
    x = query.parcel("X", edition: "3", receipt: 21)
    y = query.parcel("Y", edition: "3", receipt: 21)

    assert_in_delta 40.0, x.area, 1e-6
    assert_in_delta 60.0, y.area, 1e-6
    assert_equal %w[A], x.counted_records.map(&:area_id)
    assert_equal %w[B], y.counted_records.map(&:area_id)
    assert x.revoked_records.any? { |record| record.area_id == "D" && record.geometry.nil? }
    reasons = query.pending_materials(edition: "3", receipt: 21).map(&:reason)
    assert_includes reasons, :missing_counterpart
    assert_includes reasons, :continuation_broken
  end

  def test_complete_exchange_and_split_change_counted_areas
    query = handover
    x = query.parcel("X", edition: "3", receipt: 30)
    y = query.parcel("Y", edition: "3", receipt: 30)

    assert_in_delta 60.0, x.area, 1e-6
    assert_in_delta 40.0, y.area, 1e-6
    assert_equal %w[B], x.counted_records.map(&:area_id)
    assert_equal %w[A1 A2], y.counted_records.map(&:area_id).sort
    refute query.pending_materials(edition: "3", receipt: 30).any? { |status| status.material.exchange? }
  end

  def test_retroactive_correction_breaks_exchange_and_split
    query = handover
    x = query.parcel("X", edition: "3", receipt: 40)
    y = query.parcel("Y", edition: "3", receipt: 40)

    assert_in_delta 45.0, x.area, 1e-6
    assert_in_delta 60.0, y.area, 1e-6
    assert_equal %w[A], x.counted_records.map(&:area_id)
    assert_equal %w[B], y.counted_records.map(&:area_id)
    assert query.broken_continuations(edition: "3", receipt: 40).any? { |status| status.material.exchange? }
    assert query.broken_continuations(edition: "3", receipt: 40).any? { |status| status.material.split? }
    assert x.revoked_records.any? { |record| record.area_id == "D" }
  end

  def test_withdrawal_restores_previous_state_without_resending
    query = handover
    x = query.parcel("X", edition: "3", receipt: 50)
    y = query.parcel("Y", edition: "3", receipt: 50)

    assert_in_delta 60.0, x.area, 1e-6
    assert_in_delta 40.0, y.area, 1e-6
    assert_equal %w[B], x.counted_records.map(&:area_id)
    assert_equal %w[A1 A2], y.counted_records.map(&:area_id).sort
    assert query.formal_revocations(edition: "3", receipt: 50).any? { |status| status.material.revocation? }
  end

  def test_historical_receipt_lookback_is_stable
    query = handover
    assert_in_delta 50.0, query.parcel("X", edition: "3", receipt: 10).area, 1e-6
    assert_in_delta 60.0, query.parcel("Y", edition: "3", receipt: 10).area, 1e-6
    assert_in_delta 40.0, query.parcel("X", edition: "3", receipt: 21).area, 1e-6
    assert_in_delta 60.0, query.parcel("X", edition: "3", receipt: 30).area, 1e-6
  end

  def test_area_query_exposes_actual_geometry_and_original_position
    query = handover
    area = query.area("Y", "A2", edition: "3")
    assert area.counted?
    assert_in_delta 25.0, area.area, 1e-6
    assert_equal "A", area.original.area_id
    assert_equal "1", area.original.edition
    assert_equal 1, area.original.member_position
    refute_nil area.geometry
  end

  def test_original_geojson_is_returned_verbatim
    query = handover
    assert_equal issue_one, query.original_geojson("1")
    assert_equal issue_two, query.original_geojson("2")
  end

  def test_plain_rgeo_codec_behaviour_is_unchanged
    json = %({"type":"Point","coordinates":[1,2]})
    point = RGeo::GeoJSON.decode(json, geo_factory: @factory)
    assert_equal "POINT (1.0 2.0)", point.as_text
  end

  def test_both_halves_in_one_sheet_are_accepted
    materials = [
      {
        "kind" => "exchange",
        "exchange_id" => "E2",
        "receipt" => 10,
        "halves" => [
          {
            "half" => "1",
            "source" => { "edition" => "1", "parcel_id" => "X", "area_id" => "A" },
            "target" => { "edition" => "2", "parcel_id" => "Y", "area_id" => "A" },
          },
          {
            "half" => "2",
            "source" => { "edition" => "1", "parcel_id" => "Y", "area_id" => "B" },
            "target" => { "edition" => "2", "parcel_id" => "X", "area_id" => "B" },
          },
        ],
      },
      split_material,
      revocation_material,
    ]
    query = handover(materials)
    assert_in_delta 60.0, query.parcel("X", edition: "3").area, 1e-6
    assert_in_delta 40.0, query.parcel("Y", edition: "3").area, 1e-6
  end

  def test_query_by_original_publication_area
    query = handover
    original = query.original_area("1", "X", "A")
    assert_in_delta 40.0, original.area, 1e-6
    assert_equal %w[A1 A2], original.counted_records.map(&:area_id).sort
    assert_equal "A", original.current.original.area_id
    assert_equal "1", original.current.original.edition
    assert_equal "X", original.current.original.parcel_id

    drawn = query.area("X", "B", edition: "3")
    assert_in_delta 60.0, drawn.area, 1e-6
    assert_equal "B", drawn.original.area_id
    assert_equal "1", drawn.original.edition
  end

  def test_json_string_input_and_null_geometry_revocation
    query = RGeo::GeoJSON::Cadastral.handover(
      publications: [{ edition: "1", geojson: MultiJson.dump(issue_one) }],
      materials: [],
      geo_factory: @factory
    )
    assert_in_delta 50.0, query.parcel("X", edition: "1").area, 1e-6
    revoked = handover.parcel("X", edition: "3", receipt: 21).revoked_records
    assert_equal 1, revoked.size
    assert_nil revoked.first.geometry
  end

  def test_receipt_pinned_view_replays_historical_state
    query = handover
    view = query.as_of(21, edition: "3")
    assert_in_delta 40.0, view.parcel("X").area, 1e-6
    assert_in_delta 60.0, view.parcel("Y").area, 1e-6
    assert view.missing_materials.any?
    assert_equal 21, view.receipt
  end

  def test_records_expose_original_member_position
    query = handover
    record = query.parcel("Y", edition: "3").counted_records.find { |entry| entry.area_id == "A2" }
    assert_equal 1, record.original_position
    assert_equal "1", record.original_edition
    assert_equal "A", record.original_area_id
  end

  def test_sheet_declared_incomplete_forces_pending
    materials = [
      exchange_half_one.merge("status" => "missing", "receipt" => 10),
      exchange_half_two.merge("receipt" => 10),
      split_material.merge(
        "status" => "missing_children",
        "receipt" => 20,
        "source" => { "edition" => "1", "parcel_id" => "X", "area_id" => "A" },
        "target" => { "edition" => "3", "parcel_id" => "Y" }
      ),
      revocation_material,
    ]
    query = handover(materials)
    reasons = query.statuses(edition: "3", receipt: 21).select(&:pending?).map { |status| [status.material.kind, status.reason] }
    assert_includes reasons, [:exchange_half, :missing_counterpart]
    assert_includes reasons, [:split, :missing_children]
    assert_in_delta 40.0, query.parcel("X", edition: "3", receipt: 21).area, 1e-6
  end

  def test_missing_half_and_broken_continuation_are_distinguishable
    materials = [
      exchange_half_one,
      split_material.merge("source" => { "edition" => "2", "parcel_id" => "Y", "area_id" => "A" }),
      revocation_material,
    ]
    query = handover(materials)
    statuses = query.statuses(edition: "3", receipt: 21)
    assert statuses.any? { |status| status.material.exchange? && status.reason == :missing_counterpart }
    assert statuses.any? { |status| status.material.split? && status.reason == :continuation_broken }
  end
end
