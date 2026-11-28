require_relative "test_helper"

# End-to-end handover tests. They build the delivery / receipt / scan
# scenario from the specification in both databases and drive the real
# pgsync executable, so all Postgres checks and triggers stay active.
class HandoverSyncTest < Minitest::Test
  TABLES = %w[scans receipts deliveries stores].freeze

  def setup
    [conn1, conn2].each do |conn|
      conn.exec("DROP TABLE IF EXISTS scans CASCADE")
      conn.exec("DROP TABLE IF EXISTS receipts CASCADE")
      conn.exec("DROP TABLE IF EXISTS deliveries CASCADE")
      conn.exec("DROP TABLE IF EXISTS stores CASCADE")
      create_schema(conn)
    end
  end

  def teardown
    TABLES.each do |table|
      [conn1, conn2].each { |conn| conn.exec("DROP TABLE IF EXISTS #{table} CASCADE") }
    end
  end

  def create_schema(conn, sealed: false, trigger: false)
    conn.exec(<<~SQL)
      CREATE TABLE stores (id integer PRIMARY KEY);
      CREATE TABLE deliveries (
        id integer PRIMARY KEY,
        store_id integer NOT NULL REFERENCES stores(id),
        receipt_store_id integer,
        receipt_no integer
        #{trigger ? ", touched boolean" : ""}
        #{sealed ? ", CHECK (receipt_store_id IS NOT NULL AND receipt_no IS NOT NULL)" : ""},
        FOREIGN KEY (receipt_store_id, receipt_no)
          REFERENCES receipts(store_id, receipt_no) MATCH FULL DEFERRABLE INITIALLY DEFERRED
      );
      CREATE TABLE receipts (
        store_id integer,
        receipt_no integer,
        s1_id integer,
        s2_id integer,
        s3_id integer,
        PRIMARY KEY (store_id, receipt_no),
        FOREIGN KEY (s1_id) REFERENCES scans(id) DEFERRABLE INITIALLY DEFERRED,
        FOREIGN KEY (s2_id) REFERENCES scans(id) DEFERRABLE INITIALLY DEFERRED,
        FOREIGN KEY (s3_id) REFERENCES scans(id) DEFERRABLE INITIALLY DEFERRED,
        CHECK (num_nulls(s1_id, s2_id, s3_id) <= 1)
      );
      CREATE TABLE scans (
        id integer PRIMARY KEY,
        delivery_id integer NOT NULL REFERENCES deliveries(id)
      );
    SQL

    if trigger
      conn.exec(<<~SQL)
        CREATE OR REPLACE FUNCTION mark_touched() RETURNS trigger AS $$
        BEGIN
          NEW.touched := true;
          RETURN NEW;
        END;
        $$ LANGUAGE plpgsql;
        CREATE TRIGGER deliveries_touched BEFORE INSERT ON deliveries
          FOR EACH ROW EXECUTE FUNCTION mark_touched();
      SQL
    end
  end

  def seed_source
    insert(conn1, "stores", [{"id" => 9}])
    insert(conn1, "deliveries", [{"id" => 1, "store_id" => 9, "receipt_store_id" => 9, "receipt_no" => 7}])
    insert(conn1, "receipts", [{"store_id" => 9, "receipt_no" => 7, "s1_id" => 1, "s2_id" => 2, "s3_id" => 3}])
    insert(conn1, "scans", [
      {"id" => 1, "delivery_id" => 1},
      {"id" => 2, "delivery_id" => 1},
      {"id" => 3, "delivery_id" => 1}
    ])
    # the receiver already registered store 9, which the plan may reuse
    insert(conn2, "stores", [{"id" => 9}])
  end

  def manifest_path
    File.join(Dir.mktmpdir, "handover.json")
  end

  def run_handover(limit, sealed: false)
    [conn1, conn2].each_with_index do |conn, index|
      conn.exec("DROP TABLE IF EXISTS scans CASCADE")
      conn.exec("DROP TABLE IF EXISTS receipts CASCADE")
      conn.exec("DROP TABLE IF EXISTS deliveries CASCADE")
      conn.exec("DROP TABLE IF EXISTS stores CASCADE")
      create_schema(conn, sealed: sealed, trigger: index == 1)
    end
    seed_source
    file = manifest_path
    output = assert_works "deliveries,receipts,scans --handover #{limit} --handover-manifest #{file}", config: true
    [output, file]
  end

  def assert_destination_matches_source
    %w[deliveries receipts scans].each do |table|
      source_rows = conn1.exec("SELECT * FROM #{table}").to_a.map { |row| row.reject { |column, _| column == "touched" } }
      dest_rows = conn2.exec("SELECT * FROM #{table}").to_a.map { |row| row.reject { |column, _| column == "touched" } }
      assert_equal source_rows.sort_by(&:to_s), dest_rows.sort_by(&:to_s)
    end
  end

  def test_unsealed_costs_and_convergence
    [[2, 2], [4, 1], [5, 0]].each do |limit, expected_cost|
      output, file = run_handover(limit)
      assert_match(/minimum cost #{expected_cost}/, output)
      refute File.exist?(file), "manifest should be removed after completion"
      assert_destination_matches_source
      assert_equal [{"touched" => true}], conn2.exec("SELECT touched FROM deliveries").to_a
    end
  end

  def test_limit_two_stages_match_full_columns_together
    output, = run_handover(2)
    assert_match(/minimum cost 2/, output)
    assert_match(/staging NULL on receipt_no, receipt_store_id/, output)
    assert_match(/deficiencies after commit:/, output)
  end

  def test_sealed_four_row_limit
    output, = run_handover(4, sealed: true)
    assert_match(/minimum cost 1/, output)
    assert_destination_matches_source
  end

  def test_sealed_two_row_limit_reports_row_and_blocking_constraint
    [conn1, conn2].each do |conn|
      conn.exec("DROP TABLE IF EXISTS scans CASCADE")
      conn.exec("DROP TABLE IF EXISTS receipts CASCADE")
      conn.exec("DROP TABLE IF EXISTS deliveries CASCADE")
      conn.exec("DROP TABLE IF EXISTS stores CASCADE")
      create_schema(conn, sealed: true)
    end
    seed_source
    output, status = run_command("deliveries,receipts,scans --handover 2 --handover-manifest #{manifest_path}", config: true)
    refute status.success?
    assert_match(/deliveries/, output)
    assert_match(/complete on every write/, output)
  end
  def test_rerun_after_completion_is_rejected_and_names_row
    run_handover(5)
    # a fresh handover must not overwrite rows it did not create in this run
    output, status = run_command("deliveries,receipts,scans --handover 5 --handover-manifest #{manifest_path}", config: true)
    refute status.success?
    assert_match(/already exist/i, output)
    assert_match(/deliveries/, output)
  end

  def test_normal_sync_unchanged_without_handover
    seed_source
    assert_works "deliveries,receipts,scans --defer-constraints", config: true
    assert_destination_matches_source
  end

  def test_resume_from_a_committed_boundary_against_real_postgres
    [conn1, conn2].each_with_index do |conn, index|
      conn.exec("DROP TABLE IF EXISTS scans CASCADE")
      conn.exec("DROP TABLE IF EXISTS receipts CASCADE")
      conn.exec("DROP TABLE IF EXISTS deliveries CASCADE")
      conn.exec("DROP TABLE IF EXISTS stores CASCADE")
      create_schema(conn, trigger: index == 1)
    end
    seed_source

    source = PgSync::DataSource.new("pgsync_test1", name: "from", debug: false)
    destination = PgSync::DataSource.new("pgsync_test2", name: "to", debug: false)
    tasks = handover_tasks

    model = PgSync::Handover::Introspector.new(source: source, destination: destination, tasks: tasks).build
    plan = PgSync::Handover::Planner.new(model, row_limit: 2).plan
    full_manifest = PgSync::Handover::Manifest.from(model, plan)

    # simulate a disconnect after the first transaction committed
    partial = PgSync::Handover::Manifest.new(full_manifest.data.merge(
      "transactions" => [full_manifest.transactions.first]
    ))
    PgSync::Handover::Runner.new(destination: destination, manifest: partial, tasks: tasks).execute(start_index: 0)

    # reconnect with the original plan and continue from the matched boundary
    resumed = PgSync::Handover::Runner.new(destination: destination, manifest: full_manifest, tasks: tasks)
    assert_equal 0, resumed.resume_index
    resumed.execute
    assert resumed.assert_complete!
    assert_destination_matches_source
  ensure
    source&.close
    destination&.close
  end

  private

  HandoverTask = Struct.new(:table, :to_primary_key, :shared_fields, :opts)

  def handover_tasks
    [
      HandoverTask.new(PgSync::Table.new("public", "deliveries"), ["id"],
        %w[id store_id receipt_store_id receipt_no], {sql: nil}),
      HandoverTask.new(PgSync::Table.new("public", "receipts"), %w[store_id receipt_no],
        %w[store_id receipt_no s1_id s2_id s3_id], {sql: nil}),
      HandoverTask.new(PgSync::Table.new("public", "scans"), ["id"],
        %w[id delivery_id], {sql: nil})
    ]
  end
end
