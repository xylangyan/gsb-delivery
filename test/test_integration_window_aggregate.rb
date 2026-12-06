require "helper"

class IntegrationWindowAggregateTestCase < SQLite3::TestCase
  def setup
    @db = SQLite3::Database.new(":memory:")
    @db.execute("create table weighings (id integer primary key, pallet text, weight integer)")
    [
      [1, "A", 4],
      [2, "A", 6],
      [3, "B", 2],
      [4, "A", nil],
      [5, "C", 5]
    ].each do |row|
      @db.execute("insert into weighings values (?, ?, ?)", row)
    end
    @db.execute("create table prices (pallet text, price integer)")
    @db.execute("insert into prices values ('A', 10), ('B', 20), ('C', 30)")
    PalletWindowAggregator.calls.clear
    CountingWindowAggregator.log.clear
  end

  def teardown
    @db.close
  end

  def narrow_sql(function)
    "select id, #{function}(pallet, weight) over (" \
      "order by id rows between 1 preceding and current row" \
      ") from weighings order by id"
  end

  def register_dsl(name = "pallet_total")
    @db.create_window_aggregate(name, 2) do
      step do |ctx, pallet, weight|
        rows = (ctx[:rows] ||= Hash.new { |hash, key| hash[key] = [] })
        rows[pallet] ||= []
        rows[pallet] << weight unless weight.nil?
      end

      inverse do |ctx, pallet, weight|
        ctx[:rows][pallet].delete(weight) unless weight.nil?
      end

      value do |ctx|
        (ctx[:rows] || {}).sum { |_pallet, weights| weights.compact.last.to_i }
      end

      finalize do |ctx|
        ctx.result = value
      end
    end
  end

  def test_window_functions_supported_is_boolean
    assert_includes [true, false], @db.window_functions_supported?
  end

  def test_create_window_aggregate_drives_a_rows_window
    register_dsl
    values = @db.execute(narrow_sql("pallet_total")).map(&:last)
    assert_equal [4, 6, 8, 2, 5], values
  end

  def test_define_window_aggregator_drives_the_four_actions
    @db.define_window_aggregator("pallet_total", PalletWindowAggregator.new)
    values = @db.execute(narrow_sql("pallet_total")).map(&:last)
    assert_equal [4, 6, 8, 2, 5], values

    actions = PalletWindowAggregator.calls.map(&:first).tally
    assert_equal 5, actions[:step]
    assert_equal 5, actions[:value]
    assert_equal 3, actions[:inverse] # only the rows that leave the two-row frame
    assert_equal 1, actions[:finalize]
  end

  def test_each_window_in_the_same_select_keeps_its_own_state
    register_dsl
    sql = "select " \
          "pallet_total(pallet, weight) over (" \
          "  order by id rows between 2 preceding and current row), " \
          "pallet_total(pallet, weight) over (" \
          "  order by id rows between 1 preceding and current row) " \
          "from weighings order by id"
    rows = @db.execute(sql)
    assert_equal [4, 6, 8, 8, 7], rows.map(&:first)
    assert_equal [4, 6, 8, 2, 5], rows.map(&:last)
  end

  def test_removing_one_weighing_keeps_the_pallet
    @db.define_window_aggregator("pallet_total", PalletWindowAggregator.new)
    # row 3 removes the first A=4 while the second A=6 is still in the frame
    values = @db.execute(narrow_sql("pallet_total")).map(&:last)
    assert_equal 8, values[2]
  end

  def test_value_callback_may_run_a_same_connection_readonly_subquery
    database = @db
    subquery_runs = 0
    price_counts = []
    @db.create_window_aggregate("with_lookup", 2) do
      step do |ctx, pallet, weight|
        rows = (ctx[:rows] ||= Hash.new { |hash, key| hash[key] = [] })
        rows[pallet] ||= []
        rows[pallet] << weight unless weight.nil?
      end

      inverse do |ctx, pallet, weight|
        ctx[:rows][pallet].delete(weight) unless weight.nil?
      end

      value do |ctx|
        subquery_runs += 1
        price_counts << database.get_first_value("select count(*) from prices")
        (ctx[:rows] || {}).sum { |_pallet, weights| weights.compact.last.to_i }
      end

      finalize { |ctx| ctx.result = nil }
    end

    values = @db.execute(narrow_sql("with_lookup")).map(&:last)
    assert_equal [4, 6, 8, 2, 5], values
    assert_equal 5, subquery_runs
    assert_equal [3, 3, 3, 3, 3], price_counts
  end

  def test_window_state_is_not_replayed_on_each_read
    @db.define_window_aggregator("counted", CountingWindowAggregator.new)
    CountingWindowAggregator.log.clear
    @db.execute(narrow_sql("counted"))
    counts = CountingWindowAggregator.log.tally
    assert_equal 5, counts[:step]
    assert_equal 5, counts[:value]
    assert_equal 3, counts[:inverse]
  end

  def test_two_interleaved_statements_keep_their_state_across_gc
    @db.define_window_aggregator("pallet_total", PalletWindowAggregator.new)
    left = @db.prepare(narrow_sql("pallet_total"))
    right = @db.prepare(narrow_sql("pallet_total"))

    left_values = []
    right_values = []
    5.times do
      left_values << left.step.last
      GC.start(full_mark: true, immediate_sweep: true)
      right_values << right.step.last
      GC.start(full_mark: true, immediate_sweep: true)
    end

    assert_equal [4, 6, 8, 2, 5], left_values
    assert_equal [4, 6, 8, 2, 5], right_values
    assert_nil left.step
    assert_nil right.step
    assert left.done?
    assert right.done?
  ensure
    left&.close
    right&.close
  end

  def test_exception_in_inverse_propagates_without_a_partial_row
    ExplodingWindowAggregator.reset!
    @db.define_window_aggregator("boom", ExplodingWindowAggregator.new)
    statement = @db.prepare(narrow_sql("boom"))

    assert_equal 4, statement.step.last
    assert_equal 6, statement.step.last
    error = assert_raises(ExplodingWindowAggregator::Boom) { statement.step }
    assert_equal "specified ruby failure on removal", error.message
  ensure
    statement&.close
  end

  def test_errored_instance_is_released_once_and_not_called_again
    ExplodingWindowAggregator.reset!
    @db.define_window_aggregator("boom", ExplodingWindowAggregator.new)
    statement = @db.prepare(narrow_sql("boom"))
    statement.step
    statement.step
    assert_raises(ExplodingWindowAggregator::Boom) { statement.step }

    actions_at_error = ExplodingWindowAggregator.calls.size
    statement.close
    GC.start(full_mark: true, immediate_sweep: true)

    assert statement.closed?
    assert_equal actions_at_error, ExplodingWindowAggregator.calls.size
    assert_equal 1, ObjectSpace.each_object(ExplodingWindowAggregator).count
  end

  def test_a_statement_opened_before_the_failure_runs_to_the_end
    @db.define_window_aggregator("pallet_total", PalletWindowAggregator.new)
    sibling = @db.prepare(narrow_sql("pallet_total"))
    sibling.step
    sibling.step

    ExplodingWindowAggregator.reset!
    @db.define_window_aggregator("boom", ExplodingWindowAggregator.new)
    failing = @db.prepare(narrow_sql("boom"))
    failing.step
    failing.step
    assert_raises(ExplodingWindowAggregator::Boom) { failing.step }
    failing.close

    assert_equal [8, 2, 5], 3.times.map { sibling.step.last }
    assert_nil sibling.step
    assert sibling.done?
  ensure
    sibling&.close
  end

  def test_a_new_statement_does_not_reuse_the_old_window_members
    @db.define_window_aggregator("pallet_total", PalletWindowAggregator.new)
    first = @db.prepare(narrow_sql("pallet_total"))
    5.times { first.step }
    first.close
    GC.start(full_mark: true, immediate_sweep: true)

    before = PalletWindowAggregator.calls.size
    second = @db.prepare(narrow_sql("pallet_total"))
    assert_equal [4, 6, 8, 2, 5], 5.times.map { second.step.last }
    new_oids = PalletWindowAggregator.calls[before..].map { |call| call[1] }.uniq
    assert_equal 1, new_oids.length
  ensure
    second&.close unless second&.closed?
  end

  def test_reset_after_a_failure_releases_the_instance
    ExplodingWindowAggregator.reset!
    @db.define_window_aggregator("boom", ExplodingWindowAggregator.new)
    statement = @db.prepare(narrow_sql("boom"))
    statement.step
    statement.step
    assert_raises(ExplodingWindowAggregator::Boom) { statement.step }
    statement.reset!
    GC.start(full_mark: true, immediate_sweep: true)

    assert_equal 1, ObjectSpace.each_object(ExplodingWindowAggregator).count
  ensure
    statement&.close
  end

  def test_early_stop_releases_window_state_without_reading_the_table
    @db.define_window_aggregator("pallet_total", PalletWindowAggregator.new)
    statement = @db.prepare(narrow_sql("pallet_total"))
    statement.step
    statement.step
    statement.close
    GC.start(full_mark: true, immediate_sweep: true)

    exact = ObjectSpace.each_object(PalletWindowAggregator).count { |object| object.class == PalletWindowAggregator }
    assert_equal 1, exact
  end

  def test_window_function_still_works_as_a_plain_aggregate
    @db.define_window_aggregator("pallet_total", PalletWindowAggregator.new)
    value = @db.get_first_value("select pallet_total(pallet, weight) from weighings")
    assert_equal 13, value
  end

  def test_unbounded_window_never_invokes_inverse
    @db.define_window_aggregator("counted", CountingWindowAggregator.new)
    CountingWindowAggregator.log.clear
    sql = "select counted(pallet, weight) over (" \
          "order by id rows between unbounded preceding and current row) from weighings order by id"
    @db.execute(sql)
    assert_nil CountingWindowAggregator.log.tally[:inverse]
  end

  def test_plain_create_aggregate_is_unchanged
    @db.create_aggregate("plain_sum", 1) do
      step { |ctx, value| ctx[:sum] = ctx[:sum].to_i + value.to_i }
      finalize { |ctx| ctx.result = ctx[:sum] }
    end
    assert_equal 17, @db.get_first_value("select plain_sum(weight) from weighings")
  end

  def test_missing_callbacks_are_rejected
    error = assert_raises(ArgumentError) do
      @db.create_window_aggregate("broken", 1) do
        step { |ctx, _value| }
        value { |ctx| 0 }
        finalize { |ctx| ctx.result = 0 }
      end
    end
    assert_equal "window aggregate requires a inverse callback", error.message
  end

  def test_template_missing_window_methods_is_rejected
    template = Object.new
    def template.step(*); end
    error = assert_raises(ArgumentError) do
      @db.define_window_aggregator("broken", template)
    end
    assert_equal "window aggregator must respond to #inverse", error.message
  end

  def test_old_sqlite_without_window_support_is_rejected_explicitly
    @db.define_singleton_method(:native_supports_window_functions?) { false }

    assert_raises(SQLite3::UnsupportedException) do
      @db.create_window_aggregate("nope", 1) do
        step { |ctx, _value| }
        inverse { |ctx, _value| }
        value { |ctx| 0 }
        finalize { |ctx| ctx.result = 0 }
      end
    end

    assert_raises(SQLite3::UnsupportedException) do
      @db.define_window_aggregator("nope2", PalletWindowAggregator.new)
    end

    # ordinary aggregates must stay available on the same connection
    @db.create_aggregate("plain_sum", 1) do
      step { |ctx, value| ctx[:sum] = ctx[:sum].to_i + value.to_i }
      finalize { |ctx| ctx.result = ctx[:sum] }
    end
    assert_equal 17, @db.get_first_value("select plain_sum(weight) from weighings")
  end

  def test_window_aggregator_survives_gc_compaction
    skip_unless_compaction_supported
    @db.define_window_aggregator("pallet_total", PalletWindowAggregator.new)
    gc_verify_compaction_references
    assert_equal [4, 6, 8, 2, 5], @db.execute(narrow_sql("pallet_total")).map(&:last)
  end

  class PalletWindowAggregator
    def self.calls
      @calls ||= []
    end

    def rows
      @rows ||= Hash.new { |hash, key| hash[key] = [] }
    end

    def step(pallet, weight)
      self.class.calls << [:step, object_id, pallet, weight]
      rows[pallet] << weight unless weight.nil?
    end

    def inverse(pallet, weight)
      self.class.calls << [:inverse, object_id, pallet, weight]
      rows[pallet].delete(weight) unless weight.nil?
    end

    def value
      self.class.calls << [:value, object_id]
      rows.sum { |_pallet, weights| weights.compact.last.to_i }
    end

    def finalize
      self.class.calls << [:finalize, object_id]
      rows.sum { |_pallet, weights| weights.compact.last.to_i }
    end
  end

  class CountingWindowAggregator
    LOG = []

    def self.log
      LOG
    end

    def rows
      @rows ||= Hash.new { |hash, key| hash[key] = [] }
    end

    def step(pallet, weight)
      LOG << :step
      rows[pallet] << weight unless weight.nil?
    end

    def inverse(pallet, weight)
      LOG << :inverse
      rows[pallet].delete(weight) unless weight.nil?
    end

    def value
      LOG << :value
      rows.sum { |_pallet, weights| weights.compact.last.to_i }
    end

    def finalize
      rows.sum { |_pallet, weights| weights.compact.last.to_i }
    end
  end

  class ExplodingWindowAggregator < PalletWindowAggregator
    class Boom < RuntimeError; end

    def self.reset!
      @inverse_count = 0
    end

    def self.inverse_count
      @inverse_count ||= 0
    end

    def inverse(pallet, weight)
      self.class.instance_variable_set(:@inverse_count, self.class.inverse_count + 1)
      raise Boom, "specified ruby failure on removal" if self.class.inverse_count == 1

      super
    end
  end
end
