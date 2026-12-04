require_relative "test_helper"

class OperatingSummaryTest < Minitest::Test
  def setup
    skip if enumerable?
    super
    @time_zone = "America/New_York"
    @windows = {
      "A" => [
        utc.parse("2024-11-03 05:00:00")..utc.parse("2024-11-03 06:00:00"),
        utc.parse("2024-11-03 07:00:00")..utc.parse("2024-11-03 10:00:00")
      ],
      "B" => [utc.parse("2024-11-03 04:00:00")..utc.parse("2024-11-03 10:00:00")],
      "C" => [
        utc.parse("2024-11-03 08:00:00")..utc.parse("2024-11-03 09:00:00"),
        utc.parse("2024-11-03 09:00:00")..utc.parse("2024-11-03 10:00:00")
      ]
    }
  end

  def test_fall_back_buckets_and_provenance
    create_reading "A", "2024-11-03 05:00:00 UTC", 4
    create_reading "A", "2024-11-03 08:00:00 UTC", 6
    create_reading "A", "2024-11-03 09:00:00 UTC", 0
    create_reading "B", "2024-11-03 05:00:00 UTC", 1
    create_reading "B", "2024-11-03 06:00:00 UTC", 9

    result = summary

    a = result.for_device("A")
    assert_equal 5, a.size
    assert_equal [
      [utc.parse("2024-11-03 05:00:00"), 4, :recorded, utc.parse("2024-11-03 05:00:00")],
      [utc.parse("2024-11-03 06:00:00"), 0, :no_operating_evidence, nil],
      [utc.parse("2024-11-03 07:00:00"), 0, :no_operating_evidence, nil],
      [utc.parse("2024-11-03 08:00:00"), 6, :recorded, utc.parse("2024-11-03 08:00:00")],
      [utc.parse("2024-11-03 09:00:00"), 0, :recorded, utc.parse("2024-11-03 09:00:00")]
    ], a.map { |row| [row[:bucket].utc, row[:value], row[:source], row[:source_bucket]&.utc] }

    assert_equal "01:00", a[0][:label].strftime("%H:%M")
    assert_equal "01:00", a[1][:label].strftime("%H:%M")
    assert_equal(-4 * 3600, a[0][:bucket].utc_offset)
    assert_equal(-5 * 3600, a[1][:bucket].utc_offset)

    b = result.for_device("B")
    assert_equal 9, b.find { |row| row[:bucket].utc == utc.parse("2024-11-03 06:00:00") }[:value]
    row = b.find { |row| row[:bucket].utc == utc.parse("2024-11-03 07:00:00") }
    assert_equal 9, row[:value]
    assert_equal :carried_forward, row[:source]
    assert_equal utc.parse("2024-11-03 06:00:00"), row[:source_bucket].utc
  end

  def test_restart_resets_carry_and_missing_after_record
    create_reading "A", "2024-11-03 05:00:00 UTC", 4
    create_reading "A", "2024-11-03 08:00:00 UTC", 6

    windows = {
      "A" => [
        utc.parse("2024-11-03 05:00:00")...utc.parse("2024-11-03 06:00:00"),
        utc.parse("2024-11-03 07:00:00")..utc.parse("2024-11-03 10:00:00")
      ]
    }
    result = User.where(name: "A").group_by_hour(:created_at, time_zone: @time_zone, operating_windows: windows).sum(:score)

    assert_equal [4, 0, 0, 6, 6], result.map { |row| row[:value] }
    assert_equal [:recorded, :no_operating_evidence, :no_operating_evidence, :recorded, :carried_forward], result.map { |row| row[:source] }
    assert_equal utc.parse("2024-11-03 08:00:00"), result.last[:source_bucket].utc
  end

  def test_run_boundary_and_never_sampled_device
    create_reading "A", "2024-11-03 05:00:00 UTC", 4
    create_reading "B", "2024-11-03 06:00:00 UTC", 9

    result = summary

    a = result.for_device("A")
    assert_equal [4, 0, 0, 0, 0], a.map { |row| row[:value] }
    assert_equal [:recorded, :no_operating_evidence, :no_operating_evidence, :no_operating_evidence, :no_operating_evidence], a.map { |row| row[:source] }

    c = result.for_device("C")
    assert_equal [utc.parse("2024-11-03 08:00:00"), utc.parse("2024-11-03 09:00:00")], c.map { |row| row[:bucket].utc }
    c.each do |row|
      assert_equal 0, row[:value]
      assert_equal :no_operating_evidence, row[:source]
      assert_nil row[:source_bucket]
    end
  end

  def test_series_false
    create_reading "A", "2024-11-03 05:00:00 UTC", 4
    create_reading "A", "2024-11-03 08:00:00 UTC", 6
    create_reading "B", "2024-11-03 06:00:00 UTC", 9

    result = summary(series: false)
    assert_equal 2, result.for_device("A").size
    assert_equal 1, result.for_device("B").size
    assert_empty result.for_device("C")
  end

  def test_format_and_reverse_do_not_change_source
    create_reading "A", "2024-11-03 05:00:00 UTC", 4
    create_reading "A", "2024-11-03 08:00:00 UTC", 6
    create_reading "A", "2024-11-03 09:00:00 UTC", 12

    forward = summary
    backward = summary(reverse: true, format: "%-l %P")

    assert_equal "4 am", backward.first[:label]
    row = backward.find { |row| row[:bucket].utc == utc.parse("2024-11-03 08:00:00") }
    assert_equal :recorded, row[:source]
    assert_equal utc.parse("2024-11-03 08:00:00"), row[:source_bucket].utc

    assert_equal forward.for_device("A").map { |row| row[:value] }.reverse, backward.for_device("A").map { |row| row[:value] }
  end

  def test_no_operating_windows_matches_grouping
    create_reading "A", "2024-11-03 05:00:00 UTC", 4
    create_reading "A", "2024-11-03 08:00:00 UTC", 6
    create_reading "B", "2024-11-03 05:00:00 UTC", 1
    create_reading "B", "2024-11-03 06:00:00 UTC", 9

    expected = User.group(:name).group_by_hour(:created_at, time_zone: @time_zone).count
    actual = User.group(:name).group_by_hour(:created_at, time_zone: @time_zone, operating_windows: {}).count

    assert_equal expected, actual
  end

  def test_no_windows_option_uses_existing_grouping
    create_reading "A", "2024-11-03 05:00:00 UTC", 4
    create_reading "A", "2024-11-03 08:00:00 UTC", 6

    result = User.where(name: "A").group_by_hour(:created_at, time_zone: @time_zone).sum(:score)
    assert_equal 0, result[utc.parse("2024-11-03 06:00:00")]
    assert_equal 4, result[utc.parse("2024-11-03 05:00:00")]
  end

  private

  def summary(**options)
    User.group(:name).group_by_hour(:created_at, time_zone: @time_zone, operating_windows: @windows, **options).sum(:score)
  end

  def create_reading(name, created_at, score)
    create_user created_at, score
    user = User.last
    user.name = name
    user.save!
    user
  end
end
