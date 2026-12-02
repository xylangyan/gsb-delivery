# frozen_string_literal: true

require 'logger'
require 'tmpdir'
require 'fileutils'

class TestEventIndex < Test::Unit::TestCase
  module FakeTime
    attr_writer :now

    def now
      defined?(@now) && @now ? @now : super
    end
  end

  def setup
    @dir = Dir.mktmpdir('logger-event')
    @log = File.join(@dir, 'weigh.log')
    File.open(@log, 'w') {}
  end

  def teardown
    FileUtils.remove_entry(@dir) if @dir && File.exist?(@dir)
  end

  def with_fake_time
    Time.singleton_class.prepend(FakeTime) unless Time.singleton_class < FakeTime
    yield
  ensure
    Time.now = nil
  end

  def daily_logger(clocks: { scale: 0 })
    Logger.new(@log, 'daily', skip_header: true,
               event_index: true, clocks: clocks)
  end

  def test_cross_day_entry_keeps_receipt_volume_and_occurrence_indices
    with_fake_time do
      # The volume's mtime is from yesterday; the receipt clock has crossed
      # midnight before the logger opens, so the first write rotates and both
      # records below are handed to the new volume.
      Time.now = Time.mktime(2026, 12, 2, 23, 59, 0)
      File.utime(Time.now, Time.now, @log)
      Time.now = Time.mktime(2026, 12, 3, 0, 5, 0)

      logger = daily_logger
      logger.add_event(Logger::INFO, 'weigh-2350',
                       occurred_at: Time.mktime(2026, 12, 2, 23, 50, 0),
                       clock: :scale)
      logger.add_event(Logger::INFO, 'weigh-0005',
                       occurred_at: Time.mktime(2026, 12, 3, 0, 5, 0),
                       clock: :scale)

      # The late event was received after midnight, so both lines landed in the
      # new active volume; the old volume keeps its original contents.
      live = logger.event_index.by_volume(@log)
      assert_equal([1, 2], live.map(&:line))
      assert_equal([1, 2], live.map(&:sequence))
      assert_equal([live[0].volume_id], [live[1].volume_id])

      assert_equal([1], logger.event_index.by_occurrence_date('2026-12-02').map(&:line))
      assert_equal([2], logger.event_index.by_occurrence_date('2026-12-03').map(&:line))

      sealed = File.join(@dir, 'weigh.log.20261202')
      assert_file.exist?(sealed)
      sealed_before = File.binread(sealed)

      # Roll the clock back one day.  Rotation is still driven by receipt time,
      # so this event also goes to the active volume; the sealed one is not
      # reopened.
      Time.now = Time.mktime(2026, 12, 2, 23, 55, 0)
      logger.add_event(Logger::INFO, 'weigh-late',
                       occurred_at: Time.mktime(2026, 12, 2, 23, 55, 0),
                       clock: :scale)
      assert_equal(sealed_before, File.binread(sealed))
      assert_equal([1, 2, 3], logger.event_index.by_volume(@log).map(&:line))
      assert_equal([1, 3], logger.event_index.by_occurrence_date('2026-12-02').map(&:line))
      assert_equal([2], logger.event_index.by_occurrence_date('2026-12-03').map(&:line))

      assert_equal([1, 2, 3], logger.event_index.entries.map(&:sequence))
      logger.close
    end
  end

  def test_unregistered_business_clock_is_not_given_a_measurement_date
    with_fake_time do
      Time.now = Time.mktime(2026, 12, 2, 23, 59, 0)
      File.utime(Time.now, Time.now, @log)
      Time.now = Time.mktime(2026, 12, 3, 0, 5, 0)
      logger = daily_logger(clocks: { scale: 0 })
      logger.add_event(Logger::INFO, 'known',
                       occurred_at: Time.mktime(2026, 12, 3, 0, 5, 0),
                       clock: :scale)
      logger.add_event(Logger::INFO, 'unknown',
                       occurred_at: Time.mktime(2026, 12, 2, 23, 50, 0),
                       clock: :shop_clock)

      report = logger.event_report
      assert_equal(1, report[:unregistered].size)
      entry = logger.event_index.unregistered.first
      assert_equal(:unregistered, entry.date_status)
      assert_nil(entry.occurred_on)
      assert_nil(entry.occurred_at)
      assert_equal([1], logger.event_index.by_occurrence_date('2026-12-03').map(&:line))
      logger.close
    end
  end

  def test_index_is_created_on_first_event_write_without_explicit_config
    with_fake_time do
      Time.now = Time.mktime(2026, 12, 3, 0, 5, 0)
      logger = Logger.new(@log, 'daily', skip_header: true)
      assert_nil(logger.event_index)
      logger.add_event(Logger::INFO, 'event', occurred_at: Time.now,
                       clock: :scale)
      refute_nil(logger.event_index)
      assert_equal([1], logger.by_volume(@log).map(&:line))
      logger.close
    end
  end

  def test_journal_reload_keeps_receipts_and_sealed_names
    with_fake_time do
      Time.now = Time.mktime(2026, 12, 2, 23, 59, 0)
      File.utime(Time.now, Time.now, @log)
      Time.now = Time.mktime(2026, 12, 3, 0, 5, 0)
      logger = daily_logger
      logger.add_event(Logger::INFO, 'one', occurred_at: Time.now, clock: :scale)
      logger.close

      index = Logger::EventIndex.new("#{@log}.events.jsonl", clocks: { scale: 0 })
      entry = index.by_sequence(1).first
      assert_equal(1, entry.line)
      assert_equal('2026-12-03', entry.occurred_on)
      assert_equal(Logger::EventIndex.new("#{@log}.events.jsonl", clocks: { scale: 0 }).next_sequence, 2)
    end
  end

  def test_size_rotation_keeps_each_entry_in_its_real_volume
    with_fake_time do
      Time.now = Time.mktime(2026, 12, 3, 0, 5, 0)
      logger = Logger.new(@log, 2, 60, skip_header: true, event_index: true)
      10.times do |i|
        logger.add_event(Logger::INFO, "row#{i}", occurred_at: Time.now,
                         clock: :scale)
      end
      sealed = Dir.glob("#{@log}.0")
      assert_equal(1, sealed.size)
      active_sequences = logger.by_volume(@log).map(&:sequence)
      sealed_sequences = logger.by_volume(sealed.first).map(&:sequence)
      assert_equal((1..10).to_a, (active_sequences + sealed_sequences).sort)
      assert_equal(10, active_sequences.last)
      assert_operator(active_sequences.size, :>=, 1)
      assert_operator(sealed_sequences.size, :>=, 1)
      logger.close
    end
  end

  def test_multiprocess_event_writes_get_distinct_receipts_and_lines
    with_fake_time do
      Time.now = Time.mktime(2026, 12, 3, 0, 5, 0)
      logger = Logger.new(@log, 'daily', skip_header: true,
                          event_index: File.join(@dir, 'events.jsonl'))
      20.times do
        logger.add_event(Logger::INFO, 'from-parent', occurred_at: Time.now,
                         clock: :scale)
      end
      logger.close

      pid = fork do
        child = Logger.new(@log, 'daily', skip_header: true,
                           event_index: File.join(@dir, 'events.jsonl'))
        5.times do
          child.add_event(Logger::INFO, 'from-child', occurred_at: Time.now,
                          clock: :scale)
        end
        child.close
        exit!(0)
      end
      Process.wait(pid)

      index = Logger::EventIndex.new(File.join(@dir, 'events.jsonl'))
      entries = index.entries
      assert_equal((1..25).to_a, entries.map(&:sequence))
      assert_equal((1..25).to_a, entries.map(&:line).sort)
      assert_equal(1, entries.map(&:volume_id).uniq.size)
    end
  end

  def test_add_without_event_options_keeps_original_behavior
    with_fake_time do
      Time.now = Time.mktime(2026, 12, 3, 0, 5, 0)
      logger = daily_logger
      logger.info('plain')
      # Plain logging is not indexed; the index only holds event-bearing writes.
      assert_equal([], logger.event_index.by_volume(@log))
      assert_match(/^I, \[2026-12-03T00:05:00\.000000 #\d+\]  INFO -- : plain$/,
                   File.read(@log))
      logger.close
    end
  end
end
