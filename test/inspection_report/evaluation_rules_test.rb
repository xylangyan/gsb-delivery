# frozen_string_literal: true

require_relative "test_helper"

class EvaluationRulesTest < Minitest::Test
  include InspectionReportTestSupport

  def criterion(segment, work_order, intervals)
    InspectionReport::SegmentCriterion.new(
      "segment" => segment, "name" => segment, "work_order" => work_order,
      "intervals" => intervals, "sheet_id" => "S1", "approval_id" => "A1"
    )
  end

  def evaluate(segment, points, work_order: "full", intervals: nil)
    intervals ||= {
      "x" => { "min" => 0, "max" => 10 },
      "y" => { "min" => 0, "max" => 10 },
      "height" => { "min" => 80, "max" => 110 },
      "mileage" => { "min" => 0, "max" => 200 }
    }
    InspectionReport::Evaluator.new.evaluate(
      segment, points, criterion(segment, work_order, intervals)
    )
  end

  def test_plane_work_order_accepts_legacy_plane_only_records
    points = [
      InspectionReport::RawPoint.new("id" => "L1", "station" => "ST-9", "segment" => "LEG", "x" => 10, "y" => 20),
      InspectionReport::RawPoint.new("id" => "L2", "station" => "ST-9", "segment" => "LEG", "x" => 12, "y" => 22)
    ]
    result = evaluate("LEG", points, work_order: "plane",
                      intervals: { "x" => { "min" => 9, "max" => 13 }, "y" => { "min" => 19, "max" => 23 } })

    assert_equal "pass", result.status
    assert_equal 2, result.checks.size
    assert result.checks.all?(&:ok?)
  end

  def test_plane_work_order_missing_x_is_pending
    points = [InspectionReport::RawPoint.new("id" => "M1", "station" => "ST-1", "segment" => "MISS", "y" => 2)]
    result = evaluate("MISS", points, work_order: "plane",
                      intervals: { "x" => { "min" => 0, "max" => 10 }, "y" => { "min" => 0, "max" => 10 } })
    assert_equal "pending", result.status
    assert_equal ["x"], result.missing_checks.map(&:dimension)
  end

  def test_track_work_order_requires_mileage_but_not_height
    plane_points = [
      InspectionReport::RawPoint.new("id" => "T1", "station" => "ST-1", "segment" => "TRK", "x" => 1, "y" => 2, "mileage" => 100),
      InspectionReport::RawPoint.new("id" => "T2", "station" => "ST-1", "segment" => "TRK", "x" => 5, "y" => 7, "mileage" => 140)
    ]
    result = evaluate("TRK", plane_points, work_order: "track",
                      intervals: {
                        "x" => { "min" => 1, "max" => 5 }, "y" => { "min" => 2, "max" => 7 },
                        "mileage" => { "min" => 100, "max" => 140 }
                      })
    assert_equal "pass", result.status
    assert_equal %w[x y mileage], result.checks.map(&:dimension)
    assert_nil result.criterion.legal_interval("height")
  end

  def test_full_work_order_missing_height_is_pending
    points = [
      InspectionReport::RawPoint.new("id" => "H1", "station" => "ST-1", "segment" => "NOH", "x" => 1, "y" => 2, "mileage" => 100)
    ]
    result = evaluate("NOH", points)
    assert_equal "pending", result.status
    assert_equal ["height"], result.missing_checks.map(&:dimension)
    assert_includes result.missing_checks.first.message, "离地高度"
  end

  def test_missing_measurement_takes_precedence_over_violation
    points = [
      InspectionReport::RawPoint.new("id" => "P1", "station" => "ST-1", "segment" => "BOTH",
                                     "x" => 99, "y" => 2, "mileage" => 100)
    ]
    result = evaluate("BOTH", points)
    assert_equal "pending", result.status
    assert result.missing_checks.any?
    assert result.violated_checks.any?
  end

  def test_complete_and_in_range_is_pass_at_boundaries
    points = [
      InspectionReport::RawPoint.new("id" => "B1", "station" => "ST-1", "segment" => "BND",
                                     "x" => 1, "y" => 2, "height" => 90, "mileage" => 100),
      InspectionReport::RawPoint.new("id" => "B2", "station" => "ST-1", "segment" => "BND",
                                     "x" => 5, "y" => 7, "height" => 99, "mileage" => 140)
    ]
    result = evaluate("BND", points, intervals: {
      "x" => { "min" => 1, "max" => 5 }, "y" => { "min" => 2, "max" => 7 },
      "height" => { "min" => 90, "max" => 99 }, "mileage" => { "min" => 100, "max" => 140 }
    })
    assert_equal "pass", result.status
  end

  def test_complete_but_over_range_is_returned_with_actual_value_and_source
    points = [
      InspectionReport::RawPoint.new("id" => "P-O1", "station" => "ST-1", "segment" => "OVER",
                                     "x" => 3, "y" => 4, "height" => 90, "mileage" => 170),
      InspectionReport::RawPoint.new("id" => "P-O2", "station" => "ST-1", "segment" => "OVER",
                                     "x" => 4, "y" => 5, "height" => 95, "mileage" => 205)
    ]
    result = evaluate("OVER", points, intervals: {
      "x" => { "min" => 0, "max" => 10 }, "y" => { "min" => 0, "max" => 10 },
      "height" => { "min" => 80, "max" => 110 }, "mileage" => { "min" => 160, "max" => 180 }
    })
    assert_equal "returned", result.status
    violation = result.violated_checks.first
    assert_equal "COND-OVER-mileage", violation.condition_id
    assert_equal "violation", violation.verdict
    assert_equal 205, violation.actual
    assert_equal ["P-O2"], violation.offending_points.map(&:id)
    assert_includes violation.message, "P-O2=205"
    assert_equal [170, 205], [violation.actual_range.min, violation.actual_range.max]
  end

  def test_multiple_triggered_conditions_count_one_segment
    points = [
      InspectionReport::RawPoint.new("id" => "X1", "station" => "ST-1", "segment" => "MULTI",
                                     "x" => 99, "y" => 99, "height" => 5, "mileage" => 999)
    ]
    result = evaluate("MULTI", points)
    assert_equal "returned", result.status
    assert_equal 4, result.violated_checks.size
    assert_equal 4, result.triggered_condition_ids.size

    counts = InspectionReport::ReportVersion.count_evaluations([result, result])
    assert_equal 1, counts["total"]
    assert_equal 1, counts["returned"]
    assert_equal ["MULTI"], counts["returned_segments"]
  end

  def test_narrative_mileage_160_on_first_segment_is_rejected_by_its_own_sheet
    # 题面事故：人工只看合签范围 [100,180]，把第一段的里程 160 签成合格。
    point_data = InspectionReport::DemoScenario.anchor_points + [
      { "id" => "P-A3", "station" => "ST-101", "segment" => "SEG-A",
        "name" => "一号轨段", "x" => 3, "y" => 4, "height" => 95, "mileage" => 160 }
    ]
    points = point_data.map { |data| InspectionReport::RawPoint.new(data) }
    own_criterion = InspectionReport::SegmentCriterion.new(
      "segment" => "SEG-A", "name" => "一号轨段", "work_order" => "full",
      "intervals" => {
        "x" => { "min" => 1, "max" => 5 }, "y" => { "min" => 2, "max" => 7 },
        "height" => { "min" => 90, "max" => 99 }, "mileage" => { "min" => 100, "max" => 140 }
      }
    )
    result = InspectionReport::Evaluator.new.evaluate("SEG-A", points, own_criterion)

    assert_equal "returned", result.status
    mileage_check = result.checks.find { |check| check.dimension == "mileage" }
    assert_equal "violation", mileage_check.verdict
    assert_equal 160, mileage_check.actual
    assert_equal ["P-A3"], mileage_check.offending_points.map(&:id)

    # 即便存在覆盖 [100,180] 的合签范围，评估器也只使用该段自己的口径。
    joint = InspectionReport::JointRange.new(
      "id" => "J1", "segments" => %w[SEG-A SEG-B],
      "intervals" => { "mileage" => { "min" => 100, "max" => 180 } }
    )
    packet = InspectionReport::Packet.new("points" => points, "sheets" => [], "joint_ranges" => [joint])
    version = InspectionReport::Builder.new.build_initial(packet, id: "manual-check")
    seg = version.segment_evaluation("SEG-A")
    assert_equal "pending", seg.status # 无获准签单口径时不得用合签范围裁判
    assert version.joint_ranges.any? { |range| range.id == "J1" }
  end

  def test_segment_without_authorized_signoff_is_pending_not_copied
    points = [
      InspectionReport::RawPoint.new("id" => "C1", "station" => "ST-1", "segment" => "COPY-ONLY",
                                     "x" => 1, "y" => 2, "mileage" => 100, "height" => 90)
    ]
    copy_sheet = InspectionReport::SignOffSheet.new(
      "id" => "COPY-1", "provenance" => "copy", "approved" => false,
      "entries" => [{ "segment" => "COPY-ONLY", "work_order" => "full",
                      "intervals" => { "x" => { "min" => 0, "max" => 10 }, "y" => { "min" => 0, "max" => 10 },
                                       "mileage" => { "min" => 0, "max" => 200 }, "height" => { "min" => 0, "max" => 200 } } }]
    )
    packet = InspectionReport::Packet.new("points" => points, "sheets" => [copy_sheet])
    version = InspectionReport::Builder.new.build_initial(packet, id: "copy")

    seg = version.segment_evaluation("COPY-ONLY")
    assert_equal "pending", seg.status
    assert_equal "awaiting_authorized_signoff", seg.hold_reason
    assert_equal 1, version.ignored_copies.size
    assert_nil version.ignored_copies.first["matched_segment"]
  end
end
