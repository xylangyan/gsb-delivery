# frozen_string_literal: true

require_relative "test_helper"

class RangeAndIntervalTest < Minitest::Test
  include InspectionReportTestSupport

  def anchor_points
    InspectionReport::DemoScenario.anchor_points.map { |data| InspectionReport::RawPoint.new(data) }
  end

  def test_anchor_points_produce_actual_ranges_without_zero_defaults
    range_set = InspectionReport::RangeSet.from_points(anchor_points)

    assert_equal [1, 5], [range_set["x"].min, range_set["x"].max]
    assert_equal [2, 7], [range_set["y"].min, range_set["y"].max]
    assert_equal [90, 99], [range_set["height"].min, range_set["height"].max]
    assert_equal [100, 140], [range_set["mileage"].min, range_set["mileage"].max]

    assert_equal "P-A1", range_set["mileage"].min_point_id
    assert_equal "P-A2", range_set["mileage"].max_point_id
    assert_equal %w[P-A1 P-A2], range_set["mileage"].source_point_ids
  end

  def test_range_corner_mileages_come_from_actual_endpoints_not_zero
    corners = InspectionReport::RangeSet.from_points(anchor_points).plane_corners
    mileages = corners.map { |corner| corner["mileage"] }

    assert_includes mileages, 100
    assert_includes mileages, 140
    refute_includes mileages, 0
    assert_equal 4, corners.size
    southwest = corners.find { |corner| corner["corner"] == "西南角" }
    assert_equal 1, southwest["x"]
    assert_equal 2, southwest["y"]
    assert_equal 100, southwest["mileage"]
  end

  def test_interval_is_closed_and_boundary_values_pass
    interval = InspectionReport::Interval.new(100, 140)

    assert interval.include?(100)
    assert interval.include?(140)
    assert interval.include?(120)
    refute interval.include?(99)
    refute interval.include?(141)
    assert_equal :ok, interval.position_of(100)
    assert_equal :above, interval.position_of(141)
    assert_equal :below, interval.position_of(99)
  end

  def test_plane_only_points_have_no_mileage_range_instead_of_zero
    points = [
      InspectionReport::RawPoint.new("id" => "Q1", "station" => "S1", "segment" => "G1", "x" => 10, "y" => 20),
      InspectionReport::RawPoint.new("id" => "Q2", "station" => "S1", "segment" => "G1", "x" => 12, "y" => 22)
    ]
    range_set = InspectionReport::RangeSet.from_points(points)

    assert_kind_of InspectionReport::ValueRange, range_set["x"]
    assert_kind_of InspectionReport::ValueRange, range_set["y"]
    assert_nil range_set["mileage"]
    assert_nil range_set["height"]
  end

  def test_string_numbers_are_coerced
    interval = InspectionReport::Interval.from_h("min" => "1", "max" => "5")
    assert interval.include?("3")
    assert_equal [1, 5], [interval.min, interval.max]
  end

  def test_invalid_interval_rejected
    assert_raises(ArgumentError) { InspectionReport::Interval.new(5, 1) }
    assert_raises(ArgumentError) { InspectionReport::Interval.new(nil, 5) }
  end

  def test_range_hash_round_trip
    range_set = InspectionReport::RangeSet.from_points(anchor_points)
    restored = InspectionReport::RangeSet.from_h(range_set.to_h)
    assert_equal range_set["mileage"].min, restored["mileage"].min
    assert_equal range_set["mileage"].max, restored["mileage"].max
    assert_equal range_set["x"].source_point_ids, restored["x"].source_point_ids
  end
end
