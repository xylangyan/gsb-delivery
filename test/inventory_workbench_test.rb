require "minitest/autorun"
require_relative "../lib/rover"

class InventoryWorkbenchTest < Minitest::Test
  def detail
    @detail ||= Rover::DataFrame.new({
      "location" => %w[L1 L1 L2 L2 L3],
      "shift" => %w[早 晚 早 晚 早],
      "qty" => [10, 20, 30, 40, 50]
    })
  end

  def test_kept_open_group_recomputes_after_row_edits
    df = Rover::DataFrame.new({"location" => %w[A A B], "qty" => [1, 2, 3]})
    group = df.group("location")
    assert_equal [{"location" => "A", "sum_qty" => 3}, {"location" => "B", "sum_qty" => 3}],
                 group.sum("qty").to_a

    df[:location][2] = "A"
    df[:qty][2] = 9

    assert_equal [{"location" => "A", "count" => 3}], group.count.to_a
    assert_equal [{"location" => "A", "sum_qty" => 12}], group.sum("qty").to_a
  end

  def test_group_output_keeps_first_appearance_order
    df = Rover::DataFrame.new({"location" => %w[B A B C A], "qty" => [1, 2, 3, 4, 5]})
    assert_equal %w[B A C], df.group(:location).count.to_a.map { |row| row["location"] }
    assert_equal [4, 7, 4], df.group(:location).sum(:qty).to_a.map { |row| row["sum_qty"] }
  end

  def test_frames_share_detail_vectors_through_public_entry
    workbench = Rover::InventoryWorkbench.new(detail)
    frame_a = workbench.add_frame("甲")
    frame_b = workbench.add_frame("乙")

    assert frame_a[:location].equal?(detail[:location])
    assert frame_b[:location].equal?(detail[:location])
    assert frame_a[:qty].equal?(detail[:qty])
  end

  def test_batch_qty_corrections_reconcile_both_frames_and_dimensions
    workbench = Rover::InventoryWorkbench.new(detail)
    workbench.add_frame("甲")
    workbench.add_frame("乙")
    workbench.tracker("甲", :location)
    workbench.tracker("乙", :location)
    workbench.tracker("甲", :location_shift)
    workbench.tracker("乙", :location_shift)

    workbench.correct_rows([{index: 0, "qty" => 12}, {index: 4, "qty" => 55}])

    expected_location = [
      {"location" => "L1", "count" => 2, "sum_qty" => 32},
      {"location" => "L2", "count" => 2, "sum_qty" => 70},
      {"location" => "L3", "count" => 1, "sum_qty" => 55}
    ]
    %w[甲 乙].each do |name|
      assert_equal expected_location, workbench.subtotals(name, :location).to_a
      assert_equal expected_location, workbench.incremental_subtotals(name, :location).to_a
    end

    expected_shift = [
      {"location" => "L1", "shift" => "早", "count" => 1, "sum_qty" => 12},
      {"location" => "L1", "shift" => "晚", "count" => 1, "sum_qty" => 20},
      {"location" => "L2", "shift" => "早", "count" => 1, "sum_qty" => 30},
      {"location" => "L2", "shift" => "晚", "count" => 1, "sum_qty" => 40},
      {"location" => "L3", "shift" => "早", "count" => 1, "sum_qty" => 55}
    ]
    assert_equal expected_shift, workbench.incremental_subtotals("甲", :location_shift).to_a
    assert_equal expected_shift, workbench.incremental_subtotals("乙", :location_shift).to_a
  end

  def test_membership_only_move_updates_groups_and_order
    workbench = Rover::InventoryWorkbench.new(detail)
    workbench.add_frame("甲")
    workbench.add_frame("乙")

    workbench.correct(3, "location" => "L1")

    expected = [
      {"location" => "L1", "count" => 3, "sum_qty" => 70},
      {"location" => "L2", "count" => 1, "sum_qty" => 30},
      {"location" => "L3", "count" => 1, "sum_qty" => 50}
    ]
    assert_equal expected, workbench.subtotals("甲", :location).to_a
    assert_equal expected, workbench.incremental_subtotals("乙", :location).to_a

    shift_rows = workbench.incremental_subtotals("甲", :location_shift).to_a
    assert_equal %w[L1 L1 L2 L3], shift_rows.map { |row| row["location"] }
    assert_equal [10, 60, 30, 50], shift_rows.map { |row| row["sum_qty"] }
  end

  def test_combined_value_and_membership_change
    workbench = Rover::InventoryWorkbench.new(detail)
    workbench.add_frame("甲")

    workbench.correct_rows([{index: 2, "location" => "L3", "qty" => 33}])

    expected = [
      {"location" => "L1", "count" => 2, "sum_qty" => 30},
      {"location" => "L3", "count" => 2, "sum_qty" => 83},
      {"location" => "L2", "count" => 1, "sum_qty" => 40}
    ]
    assert_equal expected, workbench.subtotals("甲", :location).to_a
    assert_equal expected, workbench.incremental_subtotals("甲", :location).to_a
  end

  def test_reassigning_one_frame_column_isolates_reference
    workbench = Rover::InventoryWorkbench.new(detail)
    frame_a = workbench.add_frame("甲")
    frame_b = workbench.add_frame("乙")
    workbench.tracker("甲", :location)
    workbench.tracker("乙", :location)

    frame_a[:location] = %w[J1 J1 J2 J1 J3]

    assert_equal %w[J1 J1 J2 J1 J3], frame_a[:location].to_a
    refute frame_a[:location].equal?(detail[:location])
    assert frame_b[:location].equal?(detail[:location])

    detail[:location][2] = "L9"
    detail[:qty][2] = 33
    workbench.note_changes([2])

    assert_equal [
      {"location" => "L1", "count" => 2, "sum_qty" => 30},
      {"location" => "L9", "count" => 1, "sum_qty" => 33},
      {"location" => "L2", "count" => 1, "sum_qty" => 40},
      {"location" => "L3", "count" => 1, "sum_qty" => 50}
    ], workbench.subtotals("乙", :location).to_a

    assert_equal [
      {"location" => "J1", "count" => 3, "sum_qty" => 70},
      {"location" => "J2", "count" => 1, "sum_qty" => 33},
      {"location" => "J3", "count" => 1, "sum_qty" => 50}
    ], workbench.subtotals("甲", :location).to_a
    assert_equal workbench.subtotals("甲", :location).to_a,
                 workbench.incremental_subtotals("甲", :location).to_a
  end

  def test_archived_reports_keep_issued_values
    workbench = Rover::InventoryWorkbench.new(detail)
    workbench.add_frame("甲")
    workbench.add_frame("乙")

    workbench.publish_report("initial-location", "甲", :location)
    workbench.publish_report("initial-shift", "乙", :location_shift)

    workbench.correct_rows([
      {index: 0, "location" => "L9", "qty" => 99},
      {index: 3, "location" => "L3", "qty" => 1}
    ])

    assert_equal [
      {"location" => "L1", "count" => 2, "sum_qty" => 30},
      {"location" => "L2", "count" => 2, "sum_qty" => 70},
      {"location" => "L3", "count" => 1, "sum_qty" => 50}
    ], workbench.report("initial-location").to_a

    assert_equal [
      {"location" => "L1", "shift" => "早", "count" => 1, "sum_qty" => 10},
      {"location" => "L1", "shift" => "晚", "count" => 1, "sum_qty" => 20},
      {"location" => "L2", "shift" => "早", "count" => 1, "sum_qty" => 30},
      {"location" => "L2", "shift" => "晚", "count" => 1, "sum_qty" => 40},
      {"location" => "L3", "shift" => "早", "count" => 1, "sum_qty" => 50}
    ], workbench.report("initial-shift").to_a
  end

  def test_archive_csv_round_trip
    archive = Rover::ReportArchive.new
    report = Rover::DataFrame.new({"location" => %w[A B], "sum_qty" => [3, 4]})
    archive.publish("r", report)

    path = File.join(Dir.tmpdir, "rover-report-#{Process.pid}.csv")
    archive.save_csv("r", path)
    begin
      reopened = Rover::ReportArchive.new.load_csv("r2", path)
      assert_equal report.to_a, reopened.fetch("r2").to_a
    ensure
      File.delete(path) if File.exist?(path)
    end
  end

  def test_incremental_tracker_matches_real_grouping_on_random_batches
    rng = Random.new(42)
    size = 300
    locations = %w[A B C D]
    df = Rover::DataFrame.new({
      "location" => size.times.map { locations[rng.rand(4)] },
      "shift" => size.times.map { %w[早 晚][rng.rand(2)] },
      "qty" => size.times.map { rng.rand(1..20) }
    })
    tracker = Rover::IncrementalGroup.new(df, ["location", "shift"], value: "qty")

    3.times do
      changed = Array.new(5) { rng.rand(size) }
      changed.each do |index|
        df[:location][index] = locations[rng.rand(4)] if rng.rand(2).zero?
        df[:qty][index] = rng.rand(1..20) if rng.rand(2).zero?
      end
      tracker.sync!(changed.uniq)

      counts = df.group("location", "shift").count
      sums = df.group("location", "shift").sum("qty")
      expected = counts.to_a.each_with_index.map do |row, index|
        row.merge("sum_qty" => sums["sum_qty"][index])
      end
      assert_equal expected, tracker.to_df.to_a
    end
  end
end
