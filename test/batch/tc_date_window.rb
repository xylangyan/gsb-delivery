require File.expand_path('helpers/xml_fixtures', __dir__)

class DateWindowTest < Test::Unit::TestCase
  include BatchHarvestTestHelpers
  BH = OAI::BatchHarvest

  def test_day_granularity_keeps_original_date_string
    window = BH::DateWindow.new(from: '2026-12-10', until: '2026-12-10', granularity: :day)

    assert_equal :day, window.granularity
    assert_equal '2026-12-10', window.from_wire
    assert_equal '2026-12-10', window.until_wire
    assert_equal({ 'from' => '2026-12-10', 'until' => '2026-12-10' }, window.params)
    refute window.crosses_midnight?
  end

  def test_day_granularity_renders_date_object_as_plain_date
    window = BH::DateWindow.new(from: Date.new(2026, 12, 10), until: Date.new(2026, 12, 10))

    assert_equal :day, window.granularity
    assert_equal '2026-12-10', window.from_wire
    assert_equal '2026-12-10', window.until_wire
  end

  def test_granularity_is_detected_from_time_values
    assert_equal :second, BH::DateWindow.detect('2026-12-10', '2026-12-11T00:00:00+08:00')
    assert_equal :second, BH::DateWindow.detect(Date.new(2026, 12, 10), Time.utc(2026, 12, 11))
    assert_equal :day, BH::DateWindow.detect('2026-12-10', '2026-12-11')
    assert_equal :day, BH::DateWindow.detect(nil, nil)
  end

  def test_second_window_crossing_local_midnight_keeps_one_instant_pair
    window = BH::DateWindow.new(
      from: '2026-12-10T23:59:00+08:00',
      until: '2026-12-11T00:01:00+08:00',
      granularity: :second
    )

    assert window.crosses_midnight?
    # The original offset literal is preserved on the wire ...
    assert_equal '2026-12-10T23:59:00+08:00', window.from_wire
    assert_equal '2026-12-11T00:01:00+08:00', window.until_wire
    # ... while both endpoints are the same absolute instants in UTC.
    assert_equal Time.utc(2026, 12, 10, 15, 59), window.from_point.canonical_utc
    assert_equal Time.utc(2026, 12, 10, 16, 1), window.until_point.canonical_utc
    assert_equal '2026-12-10T15:59:00Z', window.from_point.utc_wire
  end

  def test_second_window_with_time_objects_encodes_utc_like_oai_client
    window = BH::DateWindow.new(
      from: DateTime.new(2026, 12, 10, 23, 59, 0, '+08:00'),
      until: DateTime.new(2026, 12, 11, 0, 1, 0, '+08:00')
    )

    assert_equal :second, window.granularity
    assert_equal '2026-12-10T15:59:00Z', window.from_wire
    assert_equal '2026-12-10T16:01:00Z', window.until_wire
    assert window.crosses_midnight?
  end

  def test_destructive_utc_conversion_does_not_lose_original_offset
    point = BH::DatePoint.new('2026-12-10T23:59:00+08:00', :second)

    point.canonical_utc
    point.utc_wire
    point.local_date
    point.local_date

    assert_equal 28_800, point.instant.utc_offset
    assert_equal Date.new(2026, 12, 10), point.local_date
  end

  def test_window_json_round_trip_preserves_granularity_and_instants
    window = BH::DateWindow.new(
      from: '2026-12-10T23:59:00+08:00',
      until: '2026-12-11T00:01:00+08:00',
      granularity: :second
    )
    restored = BH::DateWindow.from_h(JSON.parse(JSON.generate(window.to_h)))

    assert_equal window.granularity, restored.granularity
    assert_equal window.fingerprint, restored.fingerprint
    assert_equal window.from_wire, restored.from_wire
    assert_equal window.until_wire, restored.until_wire
    assert restored.crosses_midnight?
  end

  def test_fingerprint_distinguishes_original_constraints
    day = BH::DateWindow.new(from: '2026-12-10', until: '2026-12-10', granularity: :day)
    second = BH::DateWindow.new(
      from: '2026-12-10T00:00:00+08:00', until: '2026-12-10T23:59:59+08:00', granularity: :second
    )
    other_day = BH::DateWindow.new(from: '2026-12-11', until: '2026-12-11', granularity: :day)

    assert_not_equal day.fingerprint, second.fingerprint
    assert_not_equal day.fingerprint, other_day.fingerprint
    assert_equal day.fingerprint, BH::DateWindow.from_h(JSON.parse(JSON.generate(day.to_h))).fingerprint
  end

  def test_invalid_granularity_rejected
    assert_raise(ArgumentError) do
      BH::DateWindow.new(from: '2026-12-10', granularity: :hour)
    end
  end
end
