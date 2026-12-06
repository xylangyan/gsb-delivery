# coding: US-ASCII
# frozen_string_literal: false
require 'logger'
require 'stringio'

class TestLoggerDeferred < Test::Unit::TestCase
  include Logger::Severity

  def setup
    @io = StringIO.new
    @logger = Logger.new(@io)
    @logger.level = INFO
  end

  def log_lines
    @io.string.lines
  end

  def test_inherited_entry_filters_at_commit_time_base_level
    evaluations = 0
    entry = @logger.defer(INFO) { evaluations += 1; "inherited" }
    assert(entry.inherited?)
    assert_nil(entry.level)
    assert_equal(0, evaluations)

    @logger.level = WARN
    @logger.commit(entry)
    assert_equal(0, evaluations)
    assert_empty(log_lines)

    @logger.level = INFO
    @logger.commit(entry)
    assert_equal(1, evaluations)
    assert_match(/INFO -- : inherited/, log_lines.last)
  end

  def test_explicit_entry_filters_by_signed_level_not_receiver_override
    evaluations = 0
    inherited = @logger.defer(INFO) { evaluations += 1; "inherited" }
    explicit = nil
    @logger.with_level(INFO) do
      explicit = @logger.defer(INFO) { evaluations += 1; "explicit" }
    end
    assert(explicit.explicit?)
    assert_equal(INFO, explicit.level)

    @logger.level = WARN
    Fiber.new do
      @logger.with_level(DEBUG) do
        @logger.commit(inherited)
        @logger.commit(explicit)
        @logger.debug { evaluations += 1; "receiver" }
      end
    end.resume

    assert_equal(2, evaluations)
    assert_equal(2, log_lines.size)
    assert_match(/INFO -- : explicit/, log_lines[0])
    assert_match(/DEBUG -- : receiver/, log_lines[1])
  end

  def test_entry_signed_with_explicit_debug_records_debug
    entry = nil
    @logger.with_level(DEBUG) do
      entry = @logger.defer(DEBUG) { "signed-debug" }
    end
    assert(entry.explicit?)
    assert_equal(DEBUG, entry.level)

    @logger.level = INFO
    @logger.commit(entry)
    assert_match(/DEBUG -- : signed-debug/, log_lines.last)
  end

  def test_outer_commit_keeps_its_decision_after_block_changes_base
    evaluations = Hash.new(0)
    inherited_warn = @logger.defer(WARN) { evaluations[:warn] += 1; "warn" }
    @logger.level = INFO
    explicit_info = nil
    @logger.with_level(INFO) do
      explicit_info = @logger.defer(INFO) do
        evaluations[:info] += 1
        @logger.level = ERROR
        @logger.commit(inherited_warn)
        "info"
      end
    end

    # The outer commit was admitted at INFO. Its block raises the base level
    # to ERROR, so the nested inherited WARN is filtered at its own commit.
    @logger.commit(explicit_info)

    assert_equal(1, evaluations[:info])
    assert_equal(0, evaluations[:warn])
    assert_equal(1, log_lines.size)
    assert_match(/INFO -- : info/, log_lines.last)
    assert_equal(ERROR, @logger.level)
  end

  def test_formatter_may_write_through_normal_logger
    written = false
    @logger.formatter = proc do |severity, time, progname, message|
      unless written
        written = true
        @logger.debug("from-formatter")
      end
      "#{severity}:#{message}\n"
    end

    @logger.with_level(DEBUG) do
      @logger.commit(@logger.defer(INFO) { "outer" })
    end

    assert_equal(2, log_lines.size)
    assert_match(/DEBUG:from-formatter/, log_lines[0])
    assert_match(/INFO:outer/, log_lines[1])
  end

  def test_formatter_may_commit_another_entry
    written = false
    inner = @logger.defer(INFO) { "formatter-entry" }
    @logger.formatter = proc do |severity, time, progname, message|
      unless written
        written = true
        @logger.commit(inner)
      end
      "#{severity}:#{message}\n"
    end

    @logger.commit(@logger.defer(INFO) { "outer" })

    assert_equal(2, log_lines.size)
    assert_match(/INFO:formatter-entry/, log_lines[0])
    assert_match(/INFO:outer/, log_lines[1])
  end

  def test_nested_explicit_entry_keeps_signed_level_when_base_changes
    evaluations = Hash.new(0)
    @logger.level = INFO
    explicit_warn = nil
    @logger.with_level(WARN) do
      explicit_warn = @logger.defer(WARN) { evaluations[:warn] += 1; "signed-warn" }
    end
    inherited_warn = @logger.defer(WARN) { evaluations[:inherited] += 1; "inherited-warn" }

    @logger.with_level(INFO) do
      @logger.defer(INFO) do
        @logger.level = ERROR
        @logger.commit(explicit_warn)
        @logger.commit(inherited_warn)
        "outer"
      end.commit
    end

    assert_equal(1, evaluations[:warn])
    assert_equal(0, evaluations[:inherited])
    assert_equal(2, log_lines.size)
    assert_match(/WARN -- : signed-warn/, log_lines[0])
    assert_match(/INFO -- : outer/, log_lines[1])
  end

  def test_with_level_invalid_severity_does_not_change_override
    @logger.with_level(WARN) do
      assert_raise(ArgumentError) do
        @logger.with_level(:bogus) { flunk "must not run" }
      end
      assert_equal(WARN, @logger.level)
    end
    assert_equal(INFO, @logger.level)
  end

  def test_other_fiber_inherits_base_level_raised_in_message_block
    entry = nil
    @logger.with_level(INFO) do
      entry = @logger.defer(INFO) do
        @logger.level = ERROR
        "raised"
      end
    end

    Fiber.new do
      @logger.with_level(DEBUG) do
        @logger.commit(entry)
        assert_equal(DEBUG, @logger.level)
      end
      assert_equal(ERROR, @logger.level)
    end.resume

    assert_equal(ERROR, Fiber.new { @logger.level }.resume)
    assert_equal(ERROR, @logger.level)
  end

  def test_formatter_error_keeps_earlier_nested_logs_and_restores_overrides
    nested = @logger.defer(INFO) { "nested" }
    @logger.formatter = proc do |severity, time, progname, message|
      unless message == "nested"
        @logger.commit(nested)
        raise "formatter failed"
      end
      "#{severity}:#{message}\n"
    end

    entry = nil
    @logger.with_level(DEBUG) do
      entry = @logger.defer(INFO) { "outer" }
      assert_raise(RuntimeError) { @logger.commit(entry) }
      assert_equal(DEBUG, @logger.level)
    end
    assert_equal(INFO, @logger.level)

    assert_equal(1, log_lines.size)
    assert_match(/INFO:nested/, log_lines[0])
  end

  def test_block_error_does_not_change_receiver_override
    bad = @logger.defer(INFO) { raise "block failed" }
    receiver_level = nil

    Fiber.new do
      @logger.with_level(DEBUG) do
        receiver_level = @logger.level
        assert_raise(RuntimeError) { @logger.commit(bad) }
        assert_equal(DEBUG, @logger.level)
        @logger.debug("after")
      end
    end.resume

    assert_equal(DEBUG, receiver_level)
    assert_equal(INFO, @logger.level)
    assert_equal(1, log_lines.size)
    assert_match(/DEBUG -- : after/, log_lines[0])
  end

  def test_sample_inherited_and_explicit_entries_with_receiver_override
    evaluations = 0
    inherited_info = @logger.defer(INFO) { evaluations += 1; "entry-a" }
    explicit_info = nil
    @logger.with_level(INFO) do
      explicit_info = @logger.defer(INFO) { evaluations += 1; "entry-b" }
    end
    explicit_debug = nil
    @logger.with_level(INFO) do
      @logger.with_level(DEBUG) do
        explicit_debug = @logger.defer(DEBUG) { evaluations += 1; "entry-c" }
        assert_raise(RuntimeError) { raise "synthetic" }
      rescue RuntimeError
        assert_equal(DEBUG, @logger.level)
      end
      assert_equal(INFO, @logger.level)
    end
    assert_equal(INFO, @logger.level)

    @logger.level = WARN
    Fiber.new do
      @logger.with_level(DEBUG) do
        @logger.commit(inherited_info)
        @logger.commit(explicit_info)
        @logger.commit(explicit_debug)
        @logger.debug { evaluations += 1; "receiver" }
      end
    end.resume

    # entry-a is filtered by the WARN base level, and is never evaluated. entry-b and
    # entry-c use their signed levels. The receiver's own DEBUG still writes.
    assert_equal(3, evaluations)
    assert_equal(3, log_lines.size)
    assert_match(/INFO -- : entry-b/, log_lines[0])
    assert_match(/DEBUG -- : entry-c/, log_lines[1])
    assert_match(/DEBUG -- : receiver/, log_lines[2])

    # The producer now inherits WARN, so its plain INFO is filtered.
    @logger.info { evaluations += 1; "producer" }
    assert_equal(3, evaluations)
  end

  def test_inner_entries_keep_their_own_rules_after_base_raise
    evaluations = Hash.new(0)
    inherited_warn = @logger.defer(WARN) { evaluations[:inherited_warn] += 1; "warn" }
    explicit_info = nil
    @logger.with_level(INFO) do
      explicit_info = @logger.defer(INFO) do
        evaluations[:outer] += 1
        @logger.level = ERROR
        @logger.commit(inherited_warn)
        "outer-info"
      end
    end

    @logger.with_level(DEBUG) do
      @logger.commit(explicit_info)
    end

    assert_equal(1, evaluations[:outer])
    assert_equal(0, evaluations[:inherited_warn])
    assert_equal(1, log_lines.size)
    assert_match(/INFO -- : outer-info/, log_lines[0])
    assert_equal(ERROR, @logger.level)

    Fiber.new { assert_equal(ERROR, @logger.level) }.resume
  end

  def test_formatter_debug_still_written_inside_receiver_override
    @logger.level = WARN
    formatted = false
    @logger.formatter = proc do |severity, time, progname, message|
      unless formatted
        formatted = true
        @logger.debug("formatter-debug")
      end
      "#{severity}:#{message}\n"
    end

    entry = nil
    @logger.with_level(INFO) { entry = @logger.defer(INFO) { "outer-info" } }
    Fiber.new do
      @logger.with_level(DEBUG) { @logger.commit(entry) }
    end.resume

    assert_equal(2, log_lines.size)
    assert_match(/DEBUG:formatter-debug/, log_lines[0])
    assert_match(/INFO:outer-info/, log_lines[1])
  end

  def test_formatter_error_keeps_nested_log_then_other_fiber_inherits_new_base
    nested = @logger.defer(ERROR) { "nested-error" }
    @logger.formatter = proc do |severity, time, progname, message|
      unless message == "nested-error"
        @logger.commit(nested)
        @logger.level = ERROR
        raise "formatter failed"
      end
      "#{severity}:#{message}\n"
    end

    entry = @logger.defer(INFO) { "outer-info" }
    Fiber.new do
      @logger.with_level(DEBUG) do
        assert_raise(RuntimeError) { @logger.commit(entry) }
        assert_equal(DEBUG, @logger.level)
      end
      assert_equal(ERROR, @logger.level)
    end.resume

    assert_equal(1, log_lines.size)
    assert_match(/ERROR:nested-error/, log_lines[0])
    assert_equal(ERROR, Fiber.new { @logger.level }.resume)
  end

  def test_filtered_entry_block_is_never_evaluated
    evaluated = false
    entry = @logger.defer(DEBUG) { evaluated = true; "debug" }
    @logger.level = WARN
    @logger.commit(entry)
    refute(evaluated)
    assert_empty(log_lines)
  end

  def test_entry_commit_uses_signing_logger_by_default
    entry = @logger.defer(INFO) { "self-commit" }
    entry.commit
    assert_match(/INFO -- : self-commit/, log_lines.last)
  end

  def test_commit_rejects_foreign_entry
    assert_raise(ArgumentError) { @logger.commit(Object.new) }
  end
end
