require "minitest/autorun"
require "date"

$LOAD_PATH.unshift File.expand_path("../lib", __dir__)
require "rover"

class InspectionTreeTest < Minitest::Test
  COLUMNS = {
    region: :region,
    station: :station,
    alert_type: :alert_type,
    device: :device,
    record_id: :record_id,
    effective_start: :start,
    effective_end: :end
  }.freeze

  def build(rows, **options)
    full = rows.map do |row|
      {region: "R1", station: nil, device: nil, alert_type: nil,
       record_id: nil, supersedes: nil, start: nil, end: nil}.merge(row)
    end
    Rover::DataFrame.new(full).inspection_tree(**COLUMNS, **options)
  end

  def jan(day)
    Date.new(2026, 1, day)
  end

  def wide_window
    jan(1)..jan(5)
  end

  def test_groups_by_region_station_and_alert_type
    tree = build([
      {station: "S1", device: "D1", alert_type: "temp", record_id: "r1", start: jan(1), end: jan(1)},
      {station: "S1", device: "D2", alert_type: "volt", record_id: "r2", start: jan(1), end: jan(1)},
      {station: "S2", device: "D1", alert_type: "temp", record_id: "r3", start: jan(2), end: jan(2)}
    ], window: wide_window)

    region = tree.region("R1")
    assert_equal [:region], [region.level]
    assert_equal %w[S1 S2], region.children.keys
    s1 = tree.station(region, "S1")
    alert_types = s1.children.values.flat_map { |device| device.children.keys.map(&:first) }.uniq.sort
    assert_equal %w[temp volt], alert_types
  end

  def test_station_lists_moved_device_twice_but_region_counts_it_once
    tree = build([
      {station: "S1", device: "D1", alert_type: "temp", record_id: "r1", start: jan(1), end: jan(1)},
      {station: "S2", device: "D1", alert_type: "temp", record_id: "r2", start: jan(1), end: jan(1)},
      {station: "S1", device: "D2", alert_type: "volt", record_id: "r3", start: jan(1), end: jan(1)}
    ], window: wide_window)

    region = tree.region("R1")
    assert_equal 2, region.measure
    assert_equal 3, region.station_sum
    assert_equal 2, tree.station(region, "S1").measure
    assert_equal 1, tree.station(region, "S2").measure
    assert_equal({"D1" => %w[S1 S2]}, tree.cross_station_devices(region))
  end

  def test_same_device_id_in_two_regions_counts_twice
    rows = [
      {region: "R1", station: "S1", device: "D1", alert_type: "temp", record_id: "r1", start: jan(1), end: jan(1)},
      {region: "R2", station: "S9", device: "D1", alert_type: "temp", record_id: "r2", start: jan(1), end: jan(1)}
    ]
    tree = Rover::DataFrame.new(rows).inspection_tree(**COLUMNS, window: wide_window)

    assert_equal 1, tree.region("R1").measure
    assert_equal 1, tree.region("R2").measure
  end

  def test_expanding_device_shows_only_raw_rows_used_by_that_view
    tree = build([
      {station: "S1", device: "D1", alert_type: "temp", record_id: "r1", start: jan(1), end: jan(1)},
      {station: "S2", device: "D1", alert_type: "temp", record_id: "r2", start: jan(2), end: jan(2)}
    ], window: wide_window)

    station = tree.station(tree.region("R1"), "S1")
    device = station.children["D1"]
    assert_equal %w[r1], tree.rows_for(device)["record_id"].to_a

    representative = tree.representative_row(device)
    assert_equal 1, representative.size
    assert_equal %w[r1], representative["record_id"].to_a
  end

  def test_correction_moves_alarm_only_inside_its_segment
    rows = [
      {station: "B", device: "D1", alert_type: "temp", record_id: "r1", start: jan(1), end: jan(1)},
      {station: "A", device: "D1", alert_type: "temp", record_id: "r2", supersedes: "r1", start: jan(2), end: jan(2)}
    ]

    wide = build(rows, window: jan(1)..jan(2))
    region = wide.region("R1")
    assert_equal %w[A B], region.children.keys.sort
    assert_equal 1, region.measure
    assert_equal 2, region.station_sum

    narrow = build(rows, window: jan(1)..jan(1))
    assert_equal %w[B], narrow.region("R1").children.keys
    assert_equal 1, narrow.region("R1").measure
  end

  def test_half_open_window_excludes_end_day_attribution
    rows = [
      {station: "B", device: "D1", alert_type: "temp", record_id: "r1", start: jan(1), end: jan(1)},
      {station: "A", device: "D1", alert_type: "temp", record_id: "r2", supersedes: "r1", start: jan(2), end: jan(2)}
    ]

    tree = build(rows, window: jan(1)...jan(2))
    assert_equal %w[B], tree.region("R1").children.keys
  end

  def test_window_excludes_rows_outside_effective_range
    tree = build([
      {station: "S1", device: "D1", alert_type: "temp", record_id: "r1", start: jan(4), end: jan(4)}
    ], window: jan(1)..jan(2))

    assert_equal 0, tree.regions.size
  end

  def test_withdrawing_earliest_alarm_swaps_representative
    rows = [
      {station: "S1", device: "D1", alert_type: "temp", record_id: "r1", start: jan(1), end: jan(1)},
      {station: "S1", device: "D2", alert_type: "temp", record_id: "r2", start: jan(2), end: jan(2)},
      {station: "S1", device: "D2", alert_type: "volt", record_id: "r3", start: jan(3), end: jan(3)}
    ]

    wide = build(rows, window: jan(1)..jan(3))
    station = wide.station(wide.region("R1"), "S1")
    assert_equal 0, station.representative_index
    assert_equal 0, wide.region("R1").representative_index
    assert_equal 2, wide.region("R1").measure

    narrow = build(rows, window: jan(2)..jan(3))
    narrowed_station = narrow.station(narrow.region("R1"), "S1")
    assert_equal 1, narrowed_station.measure
    assert_equal 1, narrow.region("R1").measure
    assert_equal 1, narrowed_station.representative_index
    assert_equal 1, narrow.region("R1").representative_index
    assert_equal %w[r2], narrow.representative_row(narrowed_station)["record_id"].to_a

    # the earlier view keeps its own version
    assert_equal 0, station.representative_index
    assert_equal %w[r1], wide.representative_row(station)["record_id"].to_a
  end

  def test_narrow_window_keeps_device_count_while_swapping_station_representative
    rows = [
      {station: "S1", device: "D1", alert_type: "temp", record_id: "r1", start: jan(1), end: jan(1)},
      {station: "S1", device: "D1", alert_type: "temp", record_id: "r4", start: jan(2), end: jan(2)},
      {station: "S1", device: "D2", alert_type: "volt", record_id: "r2", start: jan(2), end: jan(2)},
      {station: "S1", device: "D2", alert_type: "volt", record_id: "r3", start: jan(3), end: jan(3)}
    ]

    wide = build(rows, window: jan(1)..jan(3))
    assert_equal 2, wide.region("R1").measure
    assert_equal %w[r1], wide.representative_row(wide.station(wide.region("R1"), "S1"))["record_id"].to_a

    narrow = build(rows, window: jan(2)..jan(3))
    station = narrow.station(narrow.region("R1"), "S1")
    assert_equal 2, narrow.region("R1").measure
    assert_equal 2, station.measure
    assert_equal %w[r4], narrow.representative_row(station)["record_id"].to_a
  end

  def test_duplicate_same_record_in_overlapping_windows_counts_once
    tree = build([
      {station: "S1", device: "D1", alert_type: "temp", record_id: "rX", start: jan(1), end: jan(2)},
      {station: "S1", device: "D1", alert_type: "temp", record_id: "rX", start: jan(2), end: jan(3)}
    ], window: jan(1)..jan(3))

    station = tree.station(tree.region("R1"), "S1")
    device = station.children["D1"]
    assert_equal 1, station.measure
    assert_equal 1, device.children.size
    alert = device.children.values.first
    assert_equal 2, alert.occurrences
    assert_equal 1, alert.measure
    assert_equal %w[rX rX], tree.rows_for(alert)["record_id"].to_a
  end

  def test_boolean_filter_only_uses_participating_rows
    df = Rover::DataFrame.new([
      {region: "R1", station: "S1", device: "D1", alert_type: "temp", record_id: "r1", start: jan(1), end: jan(1)},
      {region: "R1", station: "S2", device: "D2", alert_type: "temp", record_id: "r2", start: jan(1), end: jan(1)}
    ])
    full = df.inspection_tree(**COLUMNS, window: wide_window)
    filtered = df.inspection_tree(**COLUMNS, window: wide_window, filter: [true, false])

    assert_equal %w[S1 S2], full.region("R1").children.keys.sort
    assert_equal %w[S1], filtered.region("R1").children.keys
    assert_equal 1, filtered.region("R1").measure
    assert_equal %w[r1], filtered.rows_for(filtered.region("R1"))["record_id"].to_a

    # previously expanded result stays on its own version
    assert_equal 2, full.region("R1").children.size
  end

  def test_index_filter
    df = Rover::DataFrame.new([
      {region: "R1", station: "S1", device: "D1", alert_type: "temp", record_id: "r1", start: jan(1), end: jan(1)},
      {region: "R1", station: "S2", device: "D2", alert_type: "temp", record_id: "r2", start: jan(1), end: jan(1)}
    ])
    tree = df.inspection_tree(**COLUMNS, window: wide_window, filter: [1])

    assert_equal %w[S2], tree.region("R1").children.keys
  end

  def test_rollup_data_frame_reconciles_region_and_stations
    tree = build([
      {station: "S1", device: "D1", alert_type: "temp", record_id: "r1", start: jan(1), end: jan(1)},
      {station: "S2", device: "D1", alert_type: "temp", record_id: "r2", start: jan(1), end: jan(1)},
      {station: "S1", device: "D2", alert_type: "volt", record_id: "r3", start: jan(1), end: jan(1)}
    ], window: wide_window)

    rollup = tree.rollup
    assert_kind_of Rover::DataFrame, rollup

    region_rows = rollup[rollup["level"] == "region"]
    assert_equal [2], region_rows["device_count"].to_a
    assert_equal [3], region_rows["station_device_sum"].to_a
    assert_equal [3], region_rows["alert_signature_count"].to_a

    station_rows = rollup[rollup["level"] == "station"].sort_by { |row| row["station"] }
    assert_equal %w[S1 S2], station_rows["station"].to_a
    assert_equal [2, 1], station_rows["device_count"].to_a

    alert_rows = rollup[rollup["level"] == "alert_type"]
    s1_temp = alert_rows[(alert_rows["station"] == "S1") & (alert_rows["alert_type"] == "temp")]
    assert_equal [1], s1_temp["device_count"].to_a
    assert_equal %w[r1], s1_temp["representative_record_id"].to_a
  end

  def test_expansion_is_scoped_to_one_region
    tree = build([
      {region: "R1", station: "S1", device: "D1", alert_type: "temp", record_id: "r1", start: jan(1), end: jan(1)},
      {region: "R2", station: "S9", device: "D9", alert_type: "temp", record_id: "r9", start: jan(1), end: jan(1)}
    ], window: wide_window)

    rows = tree.rows_for(tree.region("R1"))
    assert_equal %w[r1], rows["record_id"].to_a

    rollup = tree.rollup
    assert_equal %w[R1 R2], rollup[rollup["level"] == "region"]["region"].to_a
  end

  def test_missing_columns_raise
    df = Rover::DataFrame.new([{"region" => "R1"}])
    error = assert_raises(ArgumentError) do
      df.inspection_tree(region: :region, station: :station, alert_type: :alert_type,
                         device: :device, record_id: :record_id)
    end
    assert_match(/Missing keys/, error.message)
  end

  def test_window_without_effective_start_raises
    df = Rover::DataFrame.new([
      {"region" => "R1", "station" => "S1", "alert_type" => "temp", "device" => "D1", "record_id" => "r1"}
    ])
    error = assert_raises(ArgumentError) do
      df.inspection_tree(region: :region, station: :station, alert_type: :alert_type,
                         device: :device, record_id: :record_id, window: jan(1)..jan(2))
    end
    assert_equal "effective_start column is required when window is given", error.message
  end

  def test_bad_filter_raises
    df = Rover::DataFrame.new([
      {"region" => "R1", "station" => "S1", "alert_type" => "temp", "device" => "D1",
       "record_id" => "r1", "start" => jan(1), "end" => jan(1)}
    ])
    assert_raises(ArgumentError) do
      df.inspection_tree(**COLUMNS, window: wide_window, filter: [true, false])
    end
    assert_raises(ArgumentError) do
      df.inspection_tree(**COLUMNS, window: wide_window, filter: [9])
    end
    assert_raises(ArgumentError) do
      df.inspection_tree(**COLUMNS, window: wide_window, filter: [true, "x"])
    end
  end

  def test_node_navigation
    tree = build([
      {station: "S1", device: "D1", alert_type: "temp", record_id: "r1", start: jan(1), end: jan(1)}
    ], window: wide_window)

    region = tree.regions.first
    station = tree.stations(region).first
    device = tree.devices(station).first
    alert = tree.alerts(device).first

    assert_equal :region, region.level
    assert_equal :station, station.level
    assert_equal :device, device.level
    assert_equal :alert, alert.level
    assert_raises(ArgumentError) { tree.stations(station) }
    assert_raises(KeyError) { tree.region("nope") }
  end

  def test_built_nodes_are_frozen
    tree = build([
      {station: "S1", device: "D1", alert_type: "temp", record_id: "r1", start: jan(1), end: jan(1)}
    ], window: wide_window)

    node = tree.regions.first
    assert node.frozen?
    assert node.children.frozen?
    assert node.row_indexes.frozen?
    assert_raises(FrozenError) { node.measure = 99 }
  end
end
