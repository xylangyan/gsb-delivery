# coding: UTF-8
# frozen_string_literal: false
require 'logger'
require 'tmpdir'
require 'fileutils'

class TestLoggerGroupCommit < Test::Unit::TestCase
  def setup
    @dir = Dir.mktmpdir
    @format_calls = []
  end

  def teardown
    FileUtils.remove_entry(@dir) if @dir
  end

  def formatter
    proc do |severity, time, progname, msg|
      @format_calls << msg
      "#{msg}\n"
    end
  end

  def logger_for(path, limit)
    Logger.new(path, 1, limit, skip_header: true, formatter: formatter)
  end

  def write_seed(path, bytes)
    File.binwrite(path, "x" * bytes)
  end

  def read(path)
    File.binread(path)
  end

  def test_group_rotates_whole_group_to_a_fresh_volume
    path = File.join(@dir, 'receipt.log')
    write_seed(path, 8)
    logger = logger_for(path, 12)

    receipt = logger.add_group do |group|
      group.info('甲')
      group.info('ok')
    end

    assert_predicate(receipt, :committed?)
    assert_equal(7, receipt.bytesize)
    assert_equal(12, receipt.limit)
    assert_equal(12, receipt.capacity)
    assert_equal(0, receipt.offset)
    assert_equal(2, receipt.written_count)
    assert_equal("甲\nok\n".b, read(path))
    assert_equal("x" * 8, read(path + '.0'))
    assert_equal(File.stat(path).ino, receipt.inode)
    assert_equal("甲\nok\n", receipt.payload)
  end

  def test_next_group_exactly_fitting_appends_to_same_volume
    path = File.join(@dir, 'receipt.log')
    write_seed(path, 8)
    logger = logger_for(path, 12)

    first = logger.add_group do |group|
      group.info('甲')
      group.info('ok')
    end
    second = logger.add_group do |group|
      group.info('next')
    end

    assert_predicate(second, :committed?)
    assert_equal(5, second.bytesize)
    assert_equal(first.inode, second.inode)
    assert_equal(7, second.offset)
    assert_equal("甲\nok\nnext\n".b, read(path))
  end

  def test_stale_writer_measures_the_current_volume
    path = File.join(@dir, 'receipt.log')
    write_seed(path, 8)
    writer_a = logger_for(path, 12)
    writer_b = logger_for(path, 12)

    writer_a.add_group do |group|
      group.info('甲')
      group.info('ok')
    end
    # writer_b still holds the handle it opened before the rotation
    receipt = writer_b.add_group do |group|
      group.info('next')
    end

    assert_predicate(receipt, :committed?)
    assert_equal(File.stat(path).ino, receipt.inode)
    assert_equal(7, receipt.offset)
    assert_equal("甲\nok\nnext\n".b, read(path))
  end

  def test_two_writers_contending_for_the_same_space
    path = File.join(@dir, 'receipt.log')
    write_seed(path, 8)
    writer_a = logger_for(path, 14)
    writer_b = logger_for(path, 14)

    receipts = [writer_a, writer_b].map do |logger|
      logger.add_group do |group|
        group.info('aaaaa')
      end
    end

    assert(receipts.all? { |receipt| receipt.committed? })
    # Exactly one group fits the remaining six bytes of the seed volume; the
    # other rotates and lands whole on a fresh volume. Either writer may go
    # first, but no group may be split.
    volumes = {
      File.stat(path).ino => read(path),
      File.stat(path + '.0').ino => read(path + '.0'),
    }
    assert_equal(["aaaaa\n", "x" * 8 + "aaaaa\n"].sort,
                 volumes.values.sort)
    receipts.each do |receipt|
      content = volumes.fetch(receipt.inode)
      assert_equal(receipt.payload, content[receipt.offset, receipt.bytesize])
    end
  end

  def test_group_larger_than_one_volume_reports_sizes
    path = File.join(@dir, 'receipt.log')
    write_seed(path, 8)
    logger = logger_for(path, 12)
    big = '0' * 19

    receipt = logger.add_group do |group|
      group.info(big)
    end

    assert_predicate(receipt, :too_large?)
    assert_equal(20, receipt.bytesize)
    assert_equal(12, receipt.capacity)
    assert_equal(12, receipt.limit)
    assert_equal(0, receipt.written_count)
    assert_equal("x" * 8, read(path))
    assert_file.not_exist?(path + '.0')

    raised = assert_raise(Logger::GroupTooLargeError) do
      logger.add_group! { |group| group.info(big) }
    end
    assert_equal(receipt.bytesize, raised.receipt.bytesize)
    assert_equal(receipt.capacity, raised.receipt.capacity)
  end

  def test_level_filter_and_lazy_block
    path = File.join(@dir, 'receipt.log')
    write_seed(path, 8)
    logger = logger_for(path, 12)
    logger.level = Logger::INFO
    evaluated = 0

    receipt = logger.add_group do |group|
      group.debug { evaluated += 1; 'low' }
      group.info('ok')
    end

    assert_predicate(receipt, :committed?)
    assert_equal(2, receipt.entry_count)
    assert_equal(1, receipt.selected_count)
    assert_equal(0, evaluated)
    assert_equal("x" * 8 + "ok\n", read(path))
  end

  def test_format_failure_leaves_group_unwritten_and_unrotated
    path = File.join(@dir, 'receipt.log')
    write_seed(path, 8)
    logger = logger_for(path, 12)
    before = read(path)
    logger.formatter = proc do |severity, time, progname, msg|
      @format_calls << msg
      raise 'formatter exploded' if msg == 'bad'
      "#{msg}\n"
    end

    receipt = logger.add_group do |group|
      group.info('good')
      group.info('bad')
      group.info('later')
    end

    assert_predicate(receipt, :format_error?)
    refute_predicate(receipt, :committed?)
    assert_equal(0, receipt.written_count)
    assert_equal("formatter exploded", receipt.error.message)
    assert_equal(before, read(path))
    assert_file.not_exist?(path + '.0')
    # Formatting stops at the failing line; later lines are never formatted.
    assert_equal(['good', 'bad'], @format_calls)
  end

  def test_selected_messages_are_formatted_exactly_once
    path = File.join(@dir, 'receipt.log')
    write_seed(path, 8)
    logger = logger_for(path, 22)

    receipt = logger.add_group do |group|
      group.info { 'first' }
      group.warn('second')
    end

    assert_predicate(receipt, :committed?)
    assert_equal(['first', 'second'], @format_calls)
    assert_equal("x" * 8 + "first\nsecond\n", read(path))
  end

  def test_entries_supplied_without_a_block
    path = File.join(@dir, 'receipt.log')
    write_seed(path, 8)
    logger = logger_for(path, 20)
    logger.level = Logger::INFO

    receipt = logger.add_group([Logger::DEBUG, 'skip'], [Logger::INFO, 'take'])

    assert_predicate(receipt, :committed?)
    assert_equal(2, receipt.entry_count)
    assert_equal(1, receipt.selected_count)
    assert_equal("x" * 8 + "take\n", read(path))
  end

  def test_group_accepts_hash_entries
    path = File.join(@dir, 'receipt.log')
    write_seed(path, 8)
    logger = logger_for(path, 20)

    receipt = logger.add_group({severity: Logger::INFO, message: 'from hash'})

    assert_predicate(receipt, :committed?)
    assert_equal("x" * 8 + "from hash\n", read(path))
  end

  def test_group_accepts_nested_and_severity_keyed_entries
    path = File.join(@dir, 'receipt.log')
    write_seed(path, 8)
    logger = logger_for(path, 20)

    nested = logger.add_group([[Logger::INFO, 'a'], [Logger::WARN, 'b']])
    assert_equal(2, nested.entry_count)
    assert_equal("x" * 8 + "a\nb\n", read(path))

    keyed = logger.add_group({Logger::INFO => 'c', Logger::WARN => 'd'})
    assert_equal(2, keyed.entry_count)
    assert_equal("x" * 8 + "a\nb\nc\nd\n", read(path))
  end

  def test_group_with_no_selected_entries_does_not_touch_the_file
    path = File.join(@dir, 'receipt.log')
    write_seed(path, 8)
    logger = logger_for(path, 12)
    logger.level = Logger::WARN

    receipt = logger.add_group { |group| group.info('ignored') }

    assert_predicate(receipt, :committed?)
    assert_equal(0, receipt.written_count)
    assert_equal(0, receipt.bytesize)
    assert_equal("x" * 8, read(path))
  end

  def test_group_level_override_does_not_change_logger_level
    path = File.join(@dir, 'receipt.log')
    write_seed(path, 8)
    logger = logger_for(path, 22)
    logger.level = Logger::DEBUG

    receipt = logger.add_group(level: Logger::WARN) do |group|
      group.info('dropped')
      group.warn('kept')
    end

    assert_predicate(receipt, :committed?)
    assert_equal(1, receipt.selected_count)
    assert_equal("x" * 8 + "kept\n", read(path))
    assert_equal(Logger::DEBUG, logger.level)
  end

  def test_proc_message_is_lazy_and_formatted_once
    path = File.join(@dir, 'receipt.log')
    write_seed(path, 8)
    logger = logger_for(path, 20)
    logger.level = Logger::WARN
    evaluated = 0

    receipt = logger.add_group do |group|
      group.info(proc { evaluated += 1; 'low' })
      group.warn('high')
    end

    assert_predicate(receipt, :committed?)
    assert_equal(1, receipt.selected_count)
    assert_equal(0, evaluated)
    assert_equal("x" * 8 + "high\n", read(path))
  end

  def test_null_logger_accepts_groups_without_writing
    logger = Logger.new(nil)
    logger.level = Logger::DEBUG

    receipt = logger.add_group { |group| group.info('ignored') }

    assert_predicate(receipt, :committed?)
    assert_equal(0, receipt.written_count)
    assert_equal(1, receipt.selected_count)
  end
end
