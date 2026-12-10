require "bundler/setup"
Bundler.require(:default)
require "minitest/autorun"
require "pgsync"

class WorkOrderPlannerTest < Minitest::Test
  def test_filter_normalization
    assert_equal "ready OR urgent", PgSync::WorkOrderPlanner.normalize_filter("WHERE ready OR urgent")
    assert_equal "ready OR urgent", PgSync::WorkOrderPlanner.normalize_filter(" where ready OR urgent ")
    assert_equal "ready OR urgent", PgSync::WorkOrderPlanner.normalize_filter("ready OR urgent")
    assert_equal " WHERE ready OR urgent", PgSync::WorkOrderPlanner.filter_clause("WHERE ready OR urgent")
    assert_equal " WHERE ready or urgent", PgSync::WorkOrderPlanner.filter_clause("WHERE ready or urgent")
    assert_equal "", PgSync::WorkOrderPlanner.filter_clause("")
  end

  def test_filter_rejects_order_limit_and_grouping
    assert_raises(PgSync::Error) do
      PgSync::WorkOrderPlanner.normalize_filter("WHERE ready ORDER BY seq")
    end
    assert_raises(PgSync::Error) do
      PgSync::WorkOrderPlanner.normalize_filter("WHERE ready LIMIT 10")
    end
    assert_raises(PgSync::Error) do
      PgSync::WorkOrderPlanner.normalize_filter("WHERE ready GROUP BY store")
    end
  end

  def test_store_selection
    assert_equal ["1", "2"], PgSync::WorkOrderPlanner.parse_stores("1, 2")
    assert_equal [], PgSync::WorkOrderPlanner.parse_stores("")
  end

  def test_receipt_is_stable_per_work_order
    assert_equal PgSync::WorkOrderPlanner.receipt_id("WO-1"), PgSync::WorkOrderPlanner.receipt_id("WO-1")
    refute_equal PgSync::WorkOrderPlanner.receipt_id("WO-1"), PgSync::WorkOrderPlanner.receipt_id("WO-2")
  end

  def test_stream_name_includes_filter
    opts = {batch_rows: 2, sql: "WHERE ready OR urgent"}
    task = PgSync::Task.new(
      source: nil,
      destination: nil,
      config: {},
      table: PgSync::Table.new("public", "deliveries"),
      opts: opts
    )
    task.to_primary_key = %w[store seq]
    task.from_primary_key = %w[store seq]
    fields = [{name: "store"}, {name: "seq"}, {name: "ready"}, {name: "urgent"}]
    task.from_columns = fields
    task.to_columns = fields
    sync = PgSync::WorkOrderSync.new(task: task, opts: opts)
    sync.send(:initialize_definition)

    assert_equal "public.deliveries ready OR urgent", sync.instance_variable_get(:@stream_name)
  end

  def test_reserved_prefix_is_rejected
    opts = {batch_rows: 2}
    task = PgSync::Task.new(
      source: nil,
      destination: nil,
      config: {},
      table: PgSync::Table.new("public", "deliveries"),
      opts: opts
    )
    task.to_primary_key = %w[store seq]
    task.from_primary_key = %w[store seq]
    fields = [{name: "store"}, {name: "seq"}, {name: "pgsync_receipt"}]
    task.from_columns = fields
    task.to_columns = fields
    task.to_primary_key = %w[store seq]
    sync = PgSync::WorkOrderSync.new(task: task, opts: opts)
    sync.send(:initialize_definition)

    error = assert_raises(PgSync::Error) { sync.send(:validate_task!) }
    assert_match "reserved pgsync_ prefix", error.message
  end
end
