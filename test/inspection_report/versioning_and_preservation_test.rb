# frozen_string_literal: true

require_relative "test_helper"

class VersioningAndPreservationTest < Minitest::Test
  include InspectionReportTestSupport

  def setup
    @temp_dirs = []
  end

  def teardown
    @temp_dirs.each { |dir| FileUtils.remove_entry(dir) }
  end

  def temp_store
    dir = Dir.mktmpdir("gsb-version-")
    @temp_dirs << dir
    InspectionReport::VersionStore::FileStore.new(File.join(dir, "store"))
  end

  def test_canonical_demo_counts_match_the_narrative
    v1, v2, diff = InspectionReport.run_demo[0..2]

    assert_equal InspectionReport::DemoScenario::EXPECTED_V1_COUNTS,
                 v1.counts.slice("total", "pass", "pending", "returned")
    assert_equal InspectionReport::DemoScenario::EXPECTED_V2_COUNTS,
                 v2.counts.slice("total", "pass", "pending", "returned")

    special_pass = v1.counts["pass_segments"].select { |segment| %w[SEG-A SEG-B SEG-PLANE].include?(segment) }
    assert_equal %w[SEG-A SEG-B SEG-PLANE], special_pass
    assert_equal ["SEG-NOH"], v1.counts["pending_segments"]
    assert_equal %w[SEG-OVER SEG-RANGE], v1.counts["returned_segments"].sort
  end

  def test_anchor_segment_ranges_and_second_segment_mileage
    v1 = InspectionReport.run_demo.first

    seg_a = v1.segment_evaluation("SEG-A")
    assert_equal "pass", seg_a.status
    assert_equal [1, 5], [seg_a.actual_ranges["x"].min, seg_a.actual_ranges["x"].max]
    assert_equal [2, 7], [seg_a.actual_ranges["y"].min, seg_a.actual_ranges["y"].max]
    assert_equal [90, 99], [seg_a.actual_ranges["height"].min, seg_a.actual_ranges["height"].max]
    assert_equal [100, 140], [seg_a.actual_ranges["mileage"].min, seg_a.actual_ranges["mileage"].max]

    seg_b = v1.segment_evaluation("SEG-B")
    assert_equal [160, 180], [seg_b.actual_ranges["mileage"].min, seg_b.actual_ranges["mileage"].max]
  end

  def test_only_the_three_affected_segments_change_judgment
    _v1, v2, diff = InspectionReport.run_demo[0..2]

    assert_equal InspectionReport::DemoScenario::CHANGED_SEGMENTS, diff.changed_segment_ids
    transitions = diff.status_transitions
    by_segment = transitions.to_h { |transition| [transition["segment"], transition] }

    assert_equal "pending", by_segment["SEG-NOH"]["from_status"]
    assert_equal "pass", by_segment["SEG-NOH"]["to_status"]
    assert_equal "returned", by_segment["SEG-OVER"]["from_status"]
    assert_equal "pass", by_segment["SEG-OVER"]["to_status"]
    assert_equal "returned", by_segment["SEG-RANGE"]["from_status"]
    assert_equal "pass", by_segment["SEG-RANGE"]["to_status"]

    assert_equal({ "total" => 0, "pass" => 3, "pending" => -1, "returned" => -2 }, diff.count_deltas)
    assert_equal 1003, diff.unchanged_segments.size
  end

  def test_same_name_same_plane_copy_is_ignored_and_does_not_change_counts
    v1, v2, _diff = InspectionReport.run_demo[0..2]

    assert_equal 1, v2.ignored_copies.size
    notice = v2.ignored_copies.first
    assert_equal "COPY-SIGN-20261211-01", notice["copy_sheet_id"]
    assert_equal "SEG-A", notice["matched_segment"]
    assert_equal "same_name_and_plane_range", notice["match_basis"]
    assert_equal "ignored_copy", notice["disposition"]
    assert_equal [100, 160], [notice["proposed_intervals"]["mileage"]["min"],
                              notice["proposed_intervals"]["mileage"]["max"]]
    assert_equal [1, 5], [notice["plane_range"]["x"]["min"], notice["plane_range"]["x"]["max"]]

    # 抄件没有产生新测段，也没有把 SEG-A 的合法里程改成 160。
    assert_equal 1006, v2.segment_count
    seg_a_v2 = v2.segment_evaluation("SEG-A")
    assert_equal [100, 140], [seg_a_v2.criterion.legal_interval("mileage").min,
                              seg_a_v2.criterion.legal_interval("mileage").max]
    assert_equal "pass", seg_a_v2.status
    assert_equal 0, v2.counts["pending"]
    assert_equal 0, v2.counts["returned"]
    # 首版统计不被后续补签改写（旧版快照保持）。
    assert_equal 1, v1.counts["pending"]
    assert_equal 2, v1.counts["returned"]
  end

  def test_thousand_uninvolved_stations_keep_signed_details_status_and_stats
    v1, v2, _diff = InspectionReport.run_demo[0..2]

    bulk_ids = v1.stations.keys.grep(/\AW-\d{6}\z/)
    assert_equal InspectionReport::DemoScenario::BULK_STATION_COUNT, bulk_ids.size

    bulk_pass_v1 = 0
    bulk_pass_v2 = 0
    bulk_ids.each do |station_id|
      station_v1 = v1.station_report(station_id)
      station_v2 = v2.station_report(station_id)

      # 增量构建复用同一既签工位明细对象。
      assert_same station_v1, station_v2
      assert_equal station_v1.to_h, station_v2.to_h
      assert_equal 1, station_v1.evaluations.size
      assert_equal "pass", station_v1.evaluations.first.status
      bulk_pass_v1 += station_v1.counts["pass"]
      bulk_pass_v2 += station_v2.counts["pass"]

      trace_v1 = InspectionReport::Render.segment_trace(station_v1.evaluations.first)
      trace_v2 = InspectionReport::Render.segment_trace(station_v2.evaluations.first)
      assert_equal trace_v1, trace_v2
    end

    assert_equal 1000, bulk_pass_v1
    assert_equal 1000, bulk_pass_v2

    # 同为未涉及的叙事工位 SEG-B / SEG-PLANE 也原样保留。
    %w[ST-102 ST-201].each do |station_id|
      assert_same v1.station_report(station_id), v2.station_report(station_id)
      assert_equal v1.station_report(station_id).to_h, v2.station_report(station_id).to_h
    end
  end

  def test_affected_station_blocks_are_recomputed_with_traceable_actual_values
    _v1, v2, diff = InspectionReport.run_demo[0..2]

    noh = v2.segment_evaluation("SEG-NOH")
    height_check = noh.checks.find { |check| check.dimension == "height" }
    assert_equal "ok", height_check.verdict
    assert_equal 92, height_check.actual_range.min
    assert_equal ["P-N3"], height_check.source_point_ids

    over = v2.segment_evaluation("SEG-OVER")
    mileage = over.checks.find { |check| check.dimension == "mileage" }
    assert_equal "ok", mileage.verdict
    assert_equal [170, 175], [mileage.actual_range.min, mileage.actual_range.max]
    assert_equal ["P-O1", "P-O2-FIX"], mileage.actual_range.source_point_ids
    assert_empty mileage.offending_points

    range_seg = v2.segment_evaluation("SEG-RANGE")
    interval = range_seg.criterion.legal_interval("mileage")
    assert_equal [160, 190], [interval.min, interval.max]
    assert_equal "pass", range_seg.status

    over_change = diff.segment_changes.find { |change| change[:segment] == "SEG-OVER" }
    mileage_change = over_change[:check_changes].find { |change| change["condition_id"] == "COND-SEG-OVER-mileage" }
    assert_equal "violation", mileage_change["old_verdict"]
    assert_equal "ok", mileage_change["new_verdict"]
    assert_equal ["P-O2"], mileage_change["old_offending_point_ids"]
    assert_empty mileage_change["new_offending_point_ids"]
  end

  def test_every_count_is_drillable_to_segments_and_conditions
    v1 = InspectionReport.run_demo.first
    counts = v1.counts

    counts["pass_segments"].each do |segment_id|
      evaluation = v1.segment_evaluation(segment_id)
      assert_equal "pass", evaluation.status
      refute_empty evaluation.triggered_condition_ids
      evaluation.checks.each do |check|
        assert_match(/\ACOND-#{Regexp.escape(segment_id)}-/, check.condition_id)
      end
    end

    counts["pending_segments"].each do |segment_id|
      evaluation = v1.segment_evaluation(segment_id)
      assert_equal "pending", evaluation.status
      assert evaluation.missing_checks.any?
    end

    counts["returned_segments"].each do |segment_id|
      evaluation = v1.segment_evaluation(segment_id)
      assert_equal "returned", evaluation.status
      assert evaluation.violated_checks.any?
      evaluation.violated_checks.each do |check|
        refute_empty check.offending_points
      end
    end
  end

  def test_file_driven_example_batch_builds_and_diffs
    v1, v2, diff = build_example_versions

    assert_equal({ "total" => 6, "pass" => 3, "pending" => 1, "returned" => 2 },
                 v1.counts.slice("total", "pass", "pending", "returned"))
    assert_equal({ "total" => 6, "pass" => 6, "pending" => 0, "returned" => 0 },
                 v2.counts.slice("total", "pass", "pending", "returned"))
    assert_equal %w[SEG-NOH SEG-OVER SEG-RANGE], diff.changed_segment_ids
    assert_equal 1, v2.ignored_copies.size
    assert_equal "SEG-A", v2.ignored_copies.first["matched_segment"]

    intake = example_packet("intake-v1")
    assert_equal 12, intake.points.size
    assert_equal 1, intake.sheets.size
    assert_equal 1, intake.joint_ranges.size
    supplement = example_packet("supplement-v2")
    assert_equal 1, supplement.copy_sheets.size
    assert_equal 1, supplement.authoritative_sheets.size
  end

  def test_copy_with_different_segment_id_matches_by_name_and_plane_range
    points = [
      InspectionReport::RawPoint.new("id" => "A1", "station" => "ST-101", "segment" => "SEG-A",
                                     "name" => "一号轨段", "x" => 1, "y" => 2, "height" => 90, "mileage" => 100),
      InspectionReport::RawPoint.new("id" => "A2", "station" => "ST-101", "segment" => "SEG-A",
                                     "name" => "一号轨段", "x" => 5, "y" => 7, "height" => 99, "mileage" => 140)
    ]
    authoritative = InspectionReport::SignOffSheet.new(
      "id" => "SIGN-ORIG-A", "approved" => true,
      "entries" => [{ "segment" => "SEG-A", "name" => "一号轨段", "work_order" => "full",
                     "intervals" => {
                       "x" => { "min" => 1, "max" => 5 }, "y" => { "min" => 2, "max" => 7 },
                       "height" => { "min" => 90, "max" => 99 }, "mileage" => { "min" => 100, "max" => 140 }
                     } }]
    )
    copy = InspectionReport::SignOffSheet.new(
      "id" => "COPY-ALIAS-1", "provenance" => "copy", "approved" => false,
      "entries" => [{ "segment" => "COPY-SEG-A-DUPLICATE", "name" => "一号轨段", "work_order" => "full",
                      "intervals" => {
                        "x" => { "min" => 1, "max" => 5 }, "y" => { "min" => 2, "max" => 7 },
                        "height" => { "min" => 90, "max" => 99 }, "mileage" => { "min" => 100, "max" => 160 }
                      } }]
    )
    packet = InspectionReport::Packet.new("points" => points, "sheets" => [authoritative, copy])
    version = InspectionReport::Builder.new.build_initial(packet, id: "alias-copy")

    assert_equal "pass", version.segment_evaluation("SEG-A").status
    assert_equal 1, version.ignored_copies.size
    notice = version.ignored_copies.first
    assert_equal "COPY-SEG-A-DUPLICATE", notice["copy_entry_segment"]
    assert_equal "SEG-A", notice["matched_segment"]
    assert_equal "same_name_and_plane_range", notice["match_basis"]
    assert_nil version.segment_evaluation("COPY-SEG-A-DUPLICATE")
    assert_equal 1, version.segment_count
  end

  def test_fresh_builder_can_continue_from_reopened_v1
    store = temp_store
    builder = InspectionReport::Builder.new
    v1 = builder.build_initial(InspectionReport::DemoScenario.v1_packet, id: "1",
                               created_at: InspectionReport::DemoScenario::V1_AT)
    v2 = builder.apply_supplement(v1, InspectionReport::DemoScenario.v2_packet, id: "2",
                                  created_at: InspectionReport::DemoScenario::V2_AT)
    store.save(v1)
    store.save(v2)

    reopened_v1 = store.open("1")
    assert_equal v1.counts, reopened_v1.counts
    refute_empty reopened_v1.effective_points

    fresh_builder = InspectionReport::Builder.new
    continued = fresh_builder.apply_supplement(
      reopened_v1, InspectionReport::DemoScenario.v2_packet, id: "2b",
      created_at: InspectionReport::DemoScenario::V2_AT
    )

    assert_equal v2.counts, continued.counts
    assert_equal %w[SEG-NOH SEG-OVER SEG-RANGE],
                 InspectionReport::VersionDiff.new(reopened_v1, continued).changed_segment_ids
    assert_same reopened_v1.station_report("W-000001"), continued.station_report("W-000001")
  end

  def test_demo_build_is_fast_for_one_thousand_stations
    start = Process.clock_gettime(Process::CLOCK_MONOTONIC)
    InspectionReport.run_demo
    elapsed = Process.clock_gettime(Process::CLOCK_MONOTONIC) - start
    assert_operator elapsed, :<, 10.0, "千工位构建耗时 #{elapsed.round(2)}s 超过 10s"
  end
end
