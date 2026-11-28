require "minitest/autorun"
require_relative "../lib/pgsync"

TaskStub = Struct.new(:table, :to_primary_key, :shared_fields)

# In-memory stand-in for the destination DataSource. It understands the exact
# INSERT / UPDATE / SELECT shapes emitted by Handover::Runner so resume logic
# can be tested without a running Postgres.
class FakeDestination
  attr_reader :commits, :rollbacks, :sql_log, :tables

  def initialize
    @tables = Hash.new { |h, k| h[k] = [] }
    @commits = 0
    @rollbacks = 0
    @sql_log = []
    @fail_commit_at = nil
    @attempt = 0
  end

  def fail_next_commit!
    @fail_next = true
  end

  def rows(table)
    @tables[table]
  end

  def transaction
    @attempt += 1
    snapshot = deep_snapshot
    begin
      result = yield
      if @fail_next
        @fail_next = false
        raise PG::ConnectionBad, "simulated disconnect before commit acknowledgement"
      end
      @commits += 1
      result
    rescue => e
      restore(snapshot)
      @rollbacks += 1
      raise
    end
  end

  def execute(sql, params = [])
    @sql_log << [sql, params]
    return [] if sql.start_with?("SET CONSTRAINTS")

    if (match = sql.match(/\AINSERT INTO (?:"\w+"\.)?"(\w+)" \(([^)]+)\) VALUES \(([^)]+)\)\z/))
      table, columns, _ = match.captures
      row = {}
      columns.split(", ").each_with_index do |column, index|
        row[column.delete('"')] = params[index]
      end
      @tables[table] << row
      []
    elsif (match = sql.match(/\AUPDATE (?:"\w+"\.)?"(\w+)" SET (.+) WHERE (.+)\z/m))
      table, assignments, _where = match.captures
      target = find_row(sql, params, table)
      assignments.split(", ").each do |assignment|
        column, placeholder = assignment.split(" = ")
        target[column.delete('"')] = params[placeholder.delete("$").to_i - 1]
      end
      []
    elsif (match = sql.match(/\ASELECT (.+) FROM (?:"\w+"\.)?"(\w+)" WHERE \(([^)]+)\) IN \((.*)\)\z/m))
      _columns, table, pk, _tuples = match.captures
      keys = extract_keys(sql, params)
      pk_columns = pk.split(", ").map { |c| c.delete('"') }
      @tables[table].select do |row|
        keys.any? { |values| pk_columns.each_with_index.all? { |column, index| row[column].to_s == values[index].to_s } }
      end
    else
      raise "unexpected SQL: #{sql}"
    end
  end

  private

  def find_row(sql, params, table)
    where = sql.match(/WHERE (.+)\z/m)[1]
    conditions = where.split(" AND ").map do |part|
      column, placeholder = part.split(" = ")
      [column.delete('"'), params[placeholder.delete("$").to_i - 1]]
    end.to_h
    @tables[table].find do |row|
      conditions.all? { |column, value| row[column].to_s == value.to_s }
    end
  end

  def extract_keys(sql, params)
    tuple_text = sql.match(/IN \((.*)\)\z/m)[1]
    tuple_text.split("), (").map do |tuple|
      placeholders = tuple.delete("()").split(", ")
      placeholders.map { |placeholder| params[placeholder.delete("$").to_i - 1] }
    end
  end

  def deep_snapshot
    @tables.transform_values { |rows| rows.map(&:dup) }
  end

  def restore(snapshot)
    @tables = Hash.new { |h, k| h[k] = [] }
    snapshot.each { |table, rows| @tables[table] = rows.map(&:dup) }
  end
end

class HandoverRunnerTest < Minitest::Test
  def setup
    @destination = FakeDestination.new
    @tasks = [
      TaskStub.new(PgSync::Table.new("public", "deliveries"), ["id"], %w[id store_id receipt_store_id receipt_no]),
      TaskStub.new(PgSync::Table.new("public", "receipts"), %w[store_id receipt_no], %w[store_id receipt_no s1_id s2_id s3_id]),
      TaskStub.new(PgSync::Table.new("public", "scans"), ["id"], %w[id delivery_id])
    ]
    @manifest = build_manifest
  end

  def build_manifest
    rows = [
      {"id" => "deliveries:id=1", "table" => "deliveries", "key" => {"id" => 1},
       "values" => {"id" => 1, "store_id" => 9, "receipt_store_id" => 9, "receipt_no" => 7}},
      {"id" => "receipts:store_id=9|receipt_no=7", "table" => "receipts", "key" => {"store_id" => 9, "receipt_no" => 7},
       "values" => {"store_id" => 9, "receipt_no" => 7, "s1_id" => 1, "s2_id" => 2, "s3_id" => 3}},
      {"id" => "scans:id=1", "table" => "scans", "key" => {"id" => 1}, "values" => {"id" => 1, "delivery_id" => 1}},
      {"id" => "scans:id=2", "table" => "scans", "key" => {"id" => 2}, "values" => {"id" => 2, "delivery_id" => 1}},
      {"id" => "scans:id=3", "table" => "scans", "key" => {"id" => 3}, "values" => {"id" => 3, "delivery_id" => 1}}
    ]

    transactions = [
      {
        "index" => 0, "row_count" => 1,
        "ops" => [{"kind" => "insert", "table" => "deliveries", "row_id" => rows[0]["id"], "key" => {"id" => 1},
                   "stash_columns" => %w[receipt_store_id receipt_no]}],
        "stashed_after" => [
          {"table" => "deliveries", "key" => {"id" => 1}, "column" => "receipt_store_id"},
          {"table" => "deliveries", "key" => {"id" => 1}, "column" => "receipt_no"}
        ]
      },
      {
        "index" => 1, "row_count" => 5,
        "ops" => [
          {"kind" => "insert", "table" => "scans", "row_id" => "scans:id=1", "key" => {"id" => 1}},
          {"kind" => "insert", "table" => "scans", "row_id" => "scans:id=2", "key" => {"id" => 2}},
          {"kind" => "insert", "table" => "scans", "row_id" => "scans:id=3", "key" => {"id" => 3}},
          {"kind" => "insert", "table" => "receipts", "row_id" => rows[1]["id"], "key" => {"store_id" => 9, "receipt_no" => 7}},
          {"kind" => "update", "table" => "deliveries", "row_id" => rows[0]["id"], "key" => {"id" => 1},
           "fill_columns" => %w[receipt_store_id receipt_no]}
        ].each { |op| op["stash_columns"] ||= []; op["fill_columns"] ||= [] },
        "stashed_after" => []
      }
    ]

    PgSync::Handover::Manifest.new(
      "run_id" => "handover-test", "row_limit" => 4, "cost" => 2,
      "rows" => rows, "transactions" => transactions
    )
  end

  def runner
    PgSync::Handover::Runner.new(destination: @destination, manifest: @manifest, tasks: @tasks)
  end

  def test_executes_every_transaction_and_converges
    runner.execute
    assert_equal 2, @destination.commits
    assert runner.assert_complete!

    delivery = @destination.rows("deliveries").first
    assert_equal 7, delivery["receipt_no"]
    assert_equal 9, delivery["receipt_store_id"]
    assert_equal 3, @destination.rows("scans").size
  end

  def test_post_commit_deficiencies_match_manifest
    runner.execute(start_index: 0)
    assert_empty runner.open_deficiencies
  end

  def test_resumes_from_committed_boundary
    runner.execute(start_index: 0)
    # reset to exactly the post-transaction-1 boundary
    @destination.tables.clear
    PgSync::Handover::Runner.new(destination: @destination, manifest: @manifest, tasks: @tasks).execute(start_index: 0)
    @destination.tables["receipts"].clear
    @destination.tables["scans"].clear
    @destination.tables["deliveries"].first["receipt_no"] = nil
    @destination.tables["deliveries"].first["receipt_store_id"] = nil

    resumed = runner
    assert_equal 0, resumed.resume_index
    resumed.execute
    assert resumed.assert_complete!
  end

  def test_unknown_state_names_offending_row_and_stops
    @destination.tables["deliveries"] <<
      {"id" => 1, "store_id" => 9, "receipt_store_id" => 99, "receipt_no" => 77}
    error = assert_raises(PgSync::Handover::Runner::StateMismatch) { runner.resume_index }
    assert_match "deliveries", error.message
    assert_match "Stopping", error.message
  end

  def test_failed_transaction_is_rolled_back_and_resumable
    @destination.fail_next_commit!
    assert_raises(PG::ConnectionBad) { runner.execute }
    assert_empty @destination.tables["deliveries"]
    # nothing committed, so the next run restarts at the first boundary
    assert_equal(-1, runner.resume_index)
    runner.execute
    assert runner.assert_complete!
  end

  def test_manifest_round_trip
    Dir.mktmpdir do |directory|
      file = File.join(directory, "handover.json")
      @manifest.save(file)
      loaded = PgSync::Handover::Manifest.load(file)
      assert_equal @manifest.cost, loaded.cost
      assert_equal @manifest.transactions.size, loaded.transactions.size
      assert_equal @manifest.rows.first["values"], loaded.rows.first["values"]
    end
  end
end
