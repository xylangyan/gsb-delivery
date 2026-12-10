# frozen_string_literal: true

require_relative "test_helper"

class StoreAndDiffTest < Minitest::Test
  include InspectionReportTestSupport

  def setup
    @temp_dirs = []
  end

  def teardown
    @temp_dirs.each { |dir| FileUtils.remove_entry(dir) }
  end

  def temp_store
    dir = Dir.mktmpdir("gsb-store-")
    @temp_dirs << dir
    InspectionReport::VersionStore::FileStore.new(File.join(dir, "store"))
  end

  def test_memory_store_saves_opens_and_lists_versions
    store = InspectionReport::VersionStore::Memory.new
    v1, v2, _diff = build_example_versions

    store.save(v1)
    store.save(v2)

    assert_equal %w[1 2], store.ids
    assert_same v1, store.open("1")
    assert_equal "2", store.latest.id
    assert_equal 2, store.size
    assert_raises(KeyError) { store.open("missing") }
  end

  def test_file_store_persists_both_versions_and_reopens_independently
    store = temp_store
    v1, v2, _diff = build_example_versions
    store.save(v1)
    store.save(v2)

    assert File.file?(File.join(store.root, "versions", "1.yaml"))
    assert File.file?(File.join(store.root, "versions", "2.yaml"))
    assert_equal %w[1 2], store.ids

    reopened_v1 = store.open("1")
    reopened_v2 = store.open("2")

    assert_equal v1.counts, reopened_v1.counts
    assert_equal v2.counts, reopened_v2.counts
    assert_equal v1.segment_count, reopened_v1.segment_count
    assert_equal v2.segment_count, reopened_v2.segment_count

    assert_equal "SEG-NOH", reopened_v1.segment_evaluation("SEG-NOH").segment
    assert_equal "pending", reopened_v1.segment_evaluation("SEG-NOH").status
    assert_equal "pass", reopened_v2.segment_evaluation("SEG-NOH").status

    index = store.index
    assert_equal 2, index.size
    latest_entry = index.find { |entry| entry["id"] == "2" }
    assert_equal 6, latest_entry["counts"]["pass"]
    assert_equal 1, latest_entry["parent_id"].to_i
  end

  def test_stored_yaml_contains_no_anchors_or_aliases
    store = temp_store
    v1, v2, _diff = build_example_versions
    store.save(v1)
    store.save(v2)

    Dir.glob(File.join(store.root, "versions", "*.yaml")).each do |path|
      content = File.read(path)
      refute_match(/&[0-9]+/, content, "#{path} 出现 YAML 锚点")
      refute_match(/\*[0-9]+/, content, "#{path} 出现 YAML 别名")
    end
  end

  def test_diff_between_reopened_versions_lists_real_changes
    store = temp_store
    v1, v2, _diff = build_example_versions
    store.save(v1)
    store.save(v2)

    diff = InspectionReport::VersionDiff.new(store.open("1"), store.open("2"))
    data = diff.to_h

    assert_equal "1", data["from_version"]
    assert_equal "2", data["to_version"]
    assert_equal %w[SEG-NOH SEG-OVER SEG-RANGE], data["segment_changes"].map { |change| change["segment"] }
    assert_equal({ "total" => 0, "pass" => 3, "pending" => -1, "returned" => -2 }, data["count_deltas"])

    noh = data["segment_changes"].find { |change| change["segment"] == "SEG-NOH" }
    height_change = noh["check_changes"].find { |change| change["condition_id"] == "COND-SEG-NOH-height" }
    assert_equal "missing", height_change["old_verdict"]
    assert_equal "ok", height_change["new_verdict"]

    over = data["segment_changes"].find { |change| change["segment"] == "SEG-OVER" }
    mileage = over["check_changes"].find { |change| change["condition_id"] == "COND-SEG-OVER-mileage" }
    assert_equal ["P-O2"], mileage["old_offending_point_ids"]
    assert_empty mileage["new_offending_point_ids"]

    range = data["segment_changes"].find { |change| change["segment"] == "SEG-RANGE" }
    interval_change = range["check_changes"].find { |change| change["condition_id"] == "COND-SEG-RANGE-mileage" }
    assert_equal({ "min" => 160, "max" => 180 }, interval_change["old_expected_interval"])
    assert_equal({ "min" => 160, "max" => 190 }, interval_change["new_expected_interval"])

    assert_equal 1, data["copy_events"].size
    assert_equal "COPY-SIGN-20261211-01", data["copy_events"].first["copy_sheet_id"]

    # JSON 与 YAML 均可序列化重开核对结果。
    json = JSON.parse(diff.to_json)
    assert_equal 3, json["status_transitions"].size
    yaml_data = InspectionReport.yaml_load(InspectionReport.yaml_dump(diff.to_h))
    assert_equal 3, yaml_data["segment_changes"].size
  end

  def test_report_and_diff_json_are_valid_and_round_trip
    v1, v2, diff = build_example_versions

    [v1, v2].each do |version|
      parsed = JSON.parse(version.to_json)
      assert_equal version.id, parsed["id"]
      assert_equal version.counts["total"], parsed["counts"]["total"]
      restored = InspectionReport::ReportVersion.from_h(parsed)
      assert_equal version.counts, restored.counts
    end

    parsed_diff = JSON.parse(diff.to_json)
    assert_equal diff.changed_segment_ids, parsed_diff["segment_changes"].map { |change| change["segment"] }
  end

  def test_text_report_contains_every_key_number_and_trace
    v1, v2, diff = build_example_versions
    report_v1 = InspectionReport::Render.text(v1)
    report_v2 = InspectionReport::Render.text(v2)
    diff_text = InspectionReport::Render.diff_text(diff)

    assert_includes report_v1, "100"
    assert_includes report_v1, "140"
    assert_includes report_v1, "160"
    assert_includes report_v1, "180"
    assert_includes report_v1, "P-A1/P-A2"
    assert_includes report_v1, "P-O2=205"
    assert_includes report_v1, "缺少离地高度观测"
    assert_includes report_v1, "通过 3"
    assert_includes report_v1, "待核 1"
    assert_includes report_v1, "退回 2"
    assert_includes report_v1, "JOINT-20261211-A-B"
    assert_includes report_v1, "合签范围"

    assert_includes report_v2, "COPY-SIGN-20261211-01"
    assert_includes report_v2, "同名同平面范围"
    assert_includes report_v2, "[100, 160]"
    assert_includes report_v2, "通过 6"
    assert_includes report_v2, "待核 0"
    assert_includes report_v2, "退回 0"

    assert_includes diff_text, "SEG-NOH"
    assert_includes diff_text, "待核 → 通过"
    assert_includes diff_text, "退回 → 通过"

    range_detail = v2.to_h.fetch("segments").find { |segment| segment["segment"] == "SEG-RANGE" }
    assert_equal "APR-GSB1109-62430", range_detail["approval_id"]
    assert_includes InspectionReport::Render.text(v2), "APR-GSB1109-62430"
  end
end
