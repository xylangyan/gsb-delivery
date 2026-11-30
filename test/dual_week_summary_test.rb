require_relative "test_helper"

class DualWeekSummaryTest < Minitest::Test
  NYC = {
    time_zone: "America/New_York",
    week_start: :sunday,
    shift_start: "01:30",
    occurrence: :second,
    label: "NYC"
  }.freeze

  HEADQUARTERS = {
    time_zone: "Etc/UTC",
    week_start: :monday,
    shift_start: "00:00",
    label: "HQ"
  }.freeze

  def test_new_york_fall_back_split_and_pending_receipt
    rows = [
      {row_id: 101, station: "NYC", reading: 10, observed_at: "2026-11-01 01:45:00 -04:00"},
      {row_id: 102, station: "NYC", reading: 20, observed_at: "2026-11-01 01:45:00 -05:00"},
      {row_id: 103, station: "NYC", reading: 30, observed_at: "2026-11-01 01:45:00"},
      {row_id: 104, station: "NYC", reading: 40, observed_at: "2026-11-01 01:10:00"}
    ]

    summary = rows.group_by_business_week(stations: {"NYC" => NYC}, headquarters: HEADQUARTERS)

    # The explicit offsets straddle the second 01:30 shift boundary.
    assert_equal(
      {Date.new(2026, 10, 25) => 50, Date.new(2026, 11, 1) => 20},
      summary[:station_totals]
    )

    # Both explicit-offset rows still land in the same headquarters week.
    assert_equal({Date.new(2026, 10, 26) => 70}, summary[:headquarters_totals])

    # Row 103 has no receipt yet, so it is neither in a station week nor headquarters.
    assert_equal [103], summary[:pending].map { |record| record[:row_id] }
    pending = summary[:pending].first
    assert_equal :ambiguous_local_time, pending[:reason]
    assert_equal(
      [
        {station_week: Date.new(2026, 10, 25), headquarters_week: Date.new(2026, 10, 26)},
        {station_week: Date.new(2026, 11, 1), headquarters_week: Date.new(2026, 10, 26)}
      ],
      pending[:assignments]
    )
    assert_equal 70, summary[:headquarters_grand_total]

    # Providing the old offset receipt moves row 103 into the later station week,
    # and it is counted in headquarters exactly once.
    summary.resolve(103, "-05:00")

    assert_equal(
      {Date.new(2026, 10, 25) => 50, Date.new(2026, 11, 1) => 50},
      summary[:station_totals]
    )
    assert_equal({Date.new(2026, 10, 26) => 100}, summary[:headquarters_totals])
    assert_empty summary[:pending]
    assert_equal 4, summary[:headquarters_counts][Date.new(2026, 10, 26)]
    assert_equal 2, summary[:station_counts][Date.new(2026, 11, 1)]
  end

  def test_stable_ambiguous_row_is_counted_once
    rows = [
      {row_id: 201, station: "NYC", reading: 7, observed_at: "2026-11-01 01:10:00"}
    ]

    summary = rows.group_by_business_week(stations: {"NYC" => NYC}, headquarters: HEADQUARTERS)

    record = summary[:included].first
    assert_equal :counted, record[:status]
    assert_equal 2, record[:stable_candidates].size
    assert_equal record[:station_week], record[:stable_candidates][0][:station_week]
    assert_equal record[:station_week], record[:stable_candidates][1][:station_week]
    assert_equal 7, summary[:station_totals][Date.new(2026, 10, 25)]
    assert_equal 7, summary[:headquarters_totals][Date.new(2026, 10, 26)]
    assert_empty summary[:pending]
  end

  def test_week_reconciliation_uses_shared_original_row_ids
    rows = [
      {row_id: 301, station: "NYC", reading: 4, observed_at: "2026-11-01 01:45:00 -04:00"},
      {row_id: 302, station: "NYC", reading: 6, observed_at: "2026-11-01 01:45:00 -05:00"}
    ]

    summary = rows.group_by_business_week(stations: {"NYC" => NYC}, headquarters: HEADQUARTERS)
    reconciliation = summary[:reconciliation_by_week]

    assert_equal(
      {total: 4, row_ids: [301]},
      reconciliation[:by_station_week][Date.new(2026, 10, 25)]
    )
    assert_equal(
      {total: 10, row_ids: [301, 302]},
      reconciliation[:by_headquarters_week][Date.new(2026, 10, 26)]
    )
    assert_equal(
      [301],
      summary[:week_pair_reconciliation][[Date.new(2026, 10, 25), Date.new(2026, 10, 26)]][:row_ids]
    )
    assert_equal(
      [302],
      summary[:week_pair_reconciliation][[Date.new(2026, 11, 1), Date.new(2026, 10, 26)]][:row_ids]
    )
    assert_equal [301, 302], summary[:differences].map { |record| record[:row_id] }
  end

  def test_skipped_local_time_is_reported_separately
    rows = [
      {row_id: 401, station: "NYC", reading: 5, observed_at: "2026-03-08 02:30:00"},
      {row_id: 402, station: "NYC", reading: 9, observed_at: "2026-11-01 01:45:00 -05:00"}
    ]

    summary = rows.group_by_business_week(stations: {"NYC" => NYC}, headquarters: HEADQUARTERS)

    assert_equal [401], summary[:skipped].map { |record| record[:row_id] }
    skipped = summary[:skipped].first
    assert_equal :nonexistent_local_time, skipped[:reason]
    assert_equal false, skipped[:valid_time]
    assert_equal [402], summary[:included].map { |record| record[:row_id] }
    assert_equal [401], summary[:excluded].map { |record| record[:row_id] }
  end

  def test_receipts_can_be_supplied_up_front
    rows = [
      {row_id: 501, station: "NYC", reading: 11, observed_at: "2026-11-01 01:45:00"}
    ]

    summary = rows.group_by_business_week(
      stations: {"NYC" => NYC},
      headquarters: HEADQUARTERS,
      receipts: {501 => "-04:00"}
    )

    assert_equal({Date.new(2026, 10, 25) => 11}, summary[:station_totals])
    assert_empty summary[:pending]
  end

  def test_explicit_offset_rows_ignore_station_shift_ambiguity
    rows = [
      {row_id: 601, station: "NYC", reading: 1, observed_at: "2026-11-01T05:45:00Z"},
      {row_id: 602, station: "NYC", reading: 2, observed_at: "2026-11-01T06:45:00Z"}
    ]

    summary = rows.group_by_business_week(stations: {"NYC" => NYC}, headquarters: HEADQUARTERS)

    assert_equal(
      {Date.new(2026, 10, 25) => 1, Date.new(2026, 11, 1) => 2},
      summary[:station_totals]
    )
    assert_equal({Date.new(2026, 10, 26) => 3}, summary[:headquarters_totals])
    assert_empty summary[:pending]
  end

  def test_ordinary_single_caliber_grouping_still_works
    user_a = create_user("2014-01-21")
    user_b = create_user("2014-03-14")

    assert_equal(
      {Date.parse("2014-01-01") => [user_a], Date.parse("2014-03-01") => [user_b]},
      [user_a, user_b].group_by_month(&:created_at)
    )
  end

  def test_group_by_week_accepts_dual_options
    rows = [
      {row_id: 701, station: "NYC", reading: 3, observed_at: "2026-11-01 01:45:00 -04:00"}
    ]

    summary = rows.group_by_week(
      stations: {"NYC" => NYC},
      headquarters: HEADQUARTERS
    ) { |row| row[:observed_at] }

    assert_instance_of Groupdate::DualWeekSummary, summary
    assert_equal({Date.new(2026, 10, 25) => 3}, summary.station_totals)
    assert_equal({Date.new(2026, 10, 26) => 3}, summary.headquarters_totals)
  end

  def test_flat_station_and_headquarters_options
    rows = [
      {row_id: 801, station: "NYC", reading: 8, observed_at: "2026-11-01 01:45:00 -04:00"}
    ]

    summary = rows.group_by_business_week(
      station_time_zone: "America/New_York",
      station_week_start: :sunday,
      station_shift_start: "01:30",
      headquarters_time_zone: "Etc/UTC",
      headquarters_week_start: :monday
    )

    assert_equal({Date.new(2026, 10, 25) => 8}, summary.station_totals)
    assert_equal({Date.new(2026, 10, 26) => 8}, summary.headquarters_totals)
  end

  def test_zone_abbreviation_suffix_is_an_explicit_offset
    rows = [
      {row_id: 951, station: "NYC", reading: 1, observed_at: "2026-11-01 01:45:00 EDT"},
      {row_id: 952, station: "NYC", reading: 2, observed_at: "2026-11-01 01:45:00 EST"}
    ]

    summary = rows.group_by_business_week(stations: {"NYC" => NYC}, headquarters: HEADQUARTERS)

    assert_equal({Date.new(2026, 10, 25) => 1, Date.new(2026, 11, 1) => 2}, summary[:station_totals])
    assert_empty summary[:pending]
  end

  def test_second_boundary_is_the_week_edge
    rows = [
      {row_id: 961, station: "NYC", reading: 1, observed_at: "2026-11-01T06:29:59Z"},
      {row_id: 962, station: "NYC", reading: 2, observed_at: "2026-11-01T06:30:00Z"}
    ]

    summary = rows.group_by_business_week(stations: {"NYC" => NYC}, headquarters: HEADQUARTERS)

    assert_equal({Date.new(2026, 10, 25) => 1, Date.new(2026, 11, 1) => 2}, summary[:station_totals])
  end

  def test_multiple_stations_report_per_station_totals
    rows = [
      {row_id: 981, station: "NYC", reading: 1, observed_at: "2026-11-01 01:45:00 -04:00"},
      {row_id: 982, station: "LAX", reading: 2, observed_at: "2026-11-01 03:00:00 -08:00"}
    ]
    lax = {time_zone: "America/Los_Angeles", week_start: :sunday, shift_start: "01:30"}

    summary = rows.group_by_business_week(
      stations: {"NYC" => NYC, "LAX" => lax},
      headquarters: HEADQUARTERS
    )

    assert_equal(
      {"NYC" => {Date.new(2026, 10, 25) => 1}, "LAX" => {Date.new(2026, 11, 1) => 2}},
      summary[:station_totals]
    )
    assert_equal({Date.new(2026, 10, 26) => 3}, summary[:headquarters_totals])
    assert_equal({Date.new(2026, 10, 25) => 1}, summary.station_totals("NYC"))
  end

  def test_custom_field_names
    rows = [
      {"line_no" => 971, "site_code" => "NYC", "usage" => 5, "clock" => "2026-11-01 01:45:00 -04:00"}
    ]

    summary = rows.group_by_business_week(
      stations: {"NYC" => NYC},
      headquarters: HEADQUARTERS,
      row_id_field: :line_no,
      station_field: :site_code,
      reading_field: :usage,
      time_field: :clock
    )

    assert_equal({Date.new(2026, 10, 25) => 5}, summary[:station_totals])
    assert_equal({Date.new(2026, 10, 26) => 5}, summary[:headquarters_totals])
  end

  def test_receipt_mismatch_is_excluded
    rows = [
      {row_id: 901, station: "NYC", reading: 1, observed_at: "2026-11-01 01:45:00"}
    ]

    summary = rows.group_by_business_week(
      stations: {"NYC" => NYC},
      headquarters: HEADQUARTERS,
      receipts: {901 => "+02:00"}
    )

    assert_equal [901], summary[:invalid].map { |record| record[:row_id] }
    assert_equal :offset_receipt_mismatch, summary[:invalid].first[:reason]
    assert_empty summary[:station_totals]
    assert_empty summary[:headquarters_totals]
  end

  def test_unknown_station_is_excluded_when_multiple
    rows = [
      {row_id: 1001, station: "BOS", reading: 1, observed_at: "2026-11-01 01:45:00 -05:00"}
    ]

    summary = rows.group_by_business_week(
      stations: {"NYC" => NYC, "LAX" => NYC},
      headquarters: HEADQUARTERS
    )

    assert_equal [1001], summary[:invalid].map { |record| record[:row_id] }
    assert_equal :unknown_station, summary[:invalid].first[:reason]
  end

  def test_requires_headquarters_for_multiple_stations
    error = assert_raises(ArgumentError) do
      [].group_by_business_week(stations: {"NYC" => NYC, "LAX" => NYC})
    end
    assert_equal "No headquarters calendar configured", error.message
  end
end
