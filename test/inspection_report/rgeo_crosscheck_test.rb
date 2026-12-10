# frozen_string_literal: true

require_relative "test_helper"

class RGeoCrossCheckTest < Minitest::Test
  def setup
    begin
      require "rgeo"
    rescue LoadError
      skip "RGeo 不可用，跳过与仓库几何栈的交叉核对"
    end
  end

  def test_planar_ranges_agree_with_rgeo_bounding_box
    factory = RGeo::Cartesian.simple_factory
    first = factory.point(1, 2)
    last = factory.point(5, 7)
    bbox = RGeo::Cartesian::BoundingBox.create_from_points(first, last)

    anchor = InspectionReport::DemoScenario.anchor_points
    range_set = InspectionReport::RangeSet.from_points(
      anchor.map { |data| InspectionReport::RawPoint.new(data) }
    )

    assert_equal bbox.min_x, range_set["x"].min
    assert_equal bbox.max_x, range_set["x"].max
    assert_equal bbox.min_y, range_set["y"].min
    assert_equal bbox.max_y, range_set["y"].max

    # 签定平面范围与首末点构成的 RGeo 包络一致，边界点包含判定为真。
    assert bbox.contains?(first)
    assert bbox.contains?(last)
    outside = factory.point(6, 7)
    refute bbox.contains?(outside)

    criterion_box = RGeo::Cartesian::BoundingBox.create_from_points(
      factory.point(1, 2), factory.point(5, 7)
    )
    seg_a = InspectionReport.run_demo.first.segment_evaluation("SEG-A")
    assert criterion_box.contains?(factory.point(3, 4))
    assert seg_a.pass?
  end
end
