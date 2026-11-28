require "minitest/autorun"
require_relative "../lib/pgsync"

# Pure-Ruby tests for the handover planner. They model the delivery / receipt
# / scan scenario from the specification without needing a database.
class HandoverPlannerTest < Minitest::Test
  def build_model(sealed:)
    fk_receipt = PgSync::Handover::FkRef.new(
      name: "deliveries_receipt_fk", columns: %w[receipt_store_id receipt_no],
      ref_table: "receipts", ref_columns: %w[store_id receipt_no],
      match_full: true, deferrable: true
    )
    fk_store = PgSync::Handover::FkRef.new(
      name: "deliveries_store_fk", columns: %w[store_id],
      ref_table: "stores", ref_columns: %w[id], match_full: false, deferrable: false
    )
    scan_fks = %w[s1_id s2_id s3_id].map.with_index(1) do |column, index|
      PgSync::Handover::FkRef.new(
        name: "receipts_scan#{index}_fk", columns: [column],
        ref_table: "scans", ref_columns: %w[id], match_full: false, deferrable: true
      )
    end
    delivery_fk = PgSync::Handover::FkRef.new(
      name: "scans_delivery_fk", columns: %w[delivery_id],
      ref_table: "deliveries", ref_columns: %w[id], match_full: false, deferrable: false
    )

    rows = []
    rows << PgSync::Handover::RowModel.new(
      id: "deliveries:id=1", table: "deliveries", key: {"id" => 1},
      values: {"id" => 1, "store_id" => 9, "receipt_store_id" => 9, "receipt_no" => 7},
      edges: [
        PgSync::Handover::Edge.new(fk: fk_receipt, target_row_id: "receipts:store_id=9|receipt_no=7", external: false),
        PgSync::Handover::Edge.new(fk: fk_store, target_row_id: nil, external: true)
      ]
    )
    rows << PgSync::Handover::RowModel.new(
      id: "receipts:store_id=9|receipt_no=7", table: "receipts",
      key: {"store_id" => 9, "receipt_no" => 7},
      values: {"store_id" => 9, "receipt_no" => 7, "s1_id" => 1, "s2_id" => 2, "s3_id" => 3},
      edges: scan_fks.each_with_index.map do |fk, index|
        PgSync::Handover::Edge.new(fk: fk, target_row_id: "scans:id=#{index + 1}", external: false)
      end
    )
    (1..3).each do |index|
      rows << PgSync::Handover::RowModel.new(
        id: "scans:id=#{index}", table: "scans", key: {"id" => index},
        values: {"id" => index, "delivery_id" => 1},
        edges: [PgSync::Handover::Edge.new(fk: delivery_fk, target_row_id: "deliveries:id=1", external: false)]
      )
    end

    hard_groups = sealed ? {"deliveries" => [%w[receipt_store_id receipt_no]]} : {}
    PgSync::Handover::Model.new(
      rows: rows,
      not_null: {
        "deliveries" => %w[id store_id],
        "receipts" => %w[store_id receipt_no],
        "scans" => %w[id delivery_id]
      },
      hard_groups: hard_groups,
      max_null_checks: {"receipts" => [{columns: %w[s1_id s2_id s3_id], max: 1}]},
      primary_keys: {"deliveries" => %w[id], "receipts" => %w[store_id receipt_no], "scans" => %w[id]}
    )
  end

  def assert_valid_plan(plan, limit)
    assert plan.transactions.all? { |tx| tx.row_count <= limit }
    plan.transactions.each do |tx|
      tx.ops.each do |op|
        assert_includes %i[insert update], op.kind
      end
    end
    # the last boundary must leave no deficiencies
    assert_empty plan.transactions.last.stashed_after
  end

  def test_unsealed_costs
    model = build_model(sealed: false)
    [[2, 2], [4, 1], [5, 0]].each do |limit, expected_cost|
      plan = PgSync::Handover::Planner.new(model, row_limit: limit).plan
      assert_equal expected_cost, plan.cost, "limit #{limit}"
      assert_valid_plan(plan, limit)
    end
  end

  def test_sealed_four_row_limit
    model = build_model(sealed: true)
    plan = PgSync::Handover::Planner.new(model, row_limit: 4).plan
    assert_equal 1, plan.cost
    assert_valid_plan(plan, 4)
  end

  def test_sealed_two_row_limit_is_infeasible
    model = build_model(sealed: true)
    error = assert_raises(PgSync::Handover::InfeasiblePlanError) do
      PgSync::Handover::Planner.new(model, row_limit: 2).plan
    end
    tables = error.rows.map { |row| row[:table] }
    assert_includes tables, "deliveries"
    assert error.reasons.any? { |reason| reason.include?("complete on every write") }, error.reasons.inspect
  end

  def test_match_full_columns_are_staged_together
    model = build_model(sealed: false)
    plan = PgSync::Handover::Planner.new(model, row_limit: 2).plan
    insert = plan.transactions.flat_map(&:ops).find { |op| op.kind == :insert && op.row_id.start_with?("deliveries") }
    if insert.stash_columns.any?
      assert_equal %w[receipt_no receipt_store_id], insert.stash_columns.sort
    end
  end

  def test_receipt_check_never_allows_two_nulls
    model = build_model(sealed: false)
    plan = PgSync::Handover::Planner.new(model, row_limit: 4).plan
    plan.transactions.each do |tx|
      receipt_insert = tx.ops.find { |op| op.kind == :insert && op.row_id.start_with?("receipts") }
      if receipt_insert
        staged = receipt_insert.stash_columns & %w[s1_id s2_id s3_id]
        assert staged.size <= 1
      end
    end
  end

  def test_every_transaction_boundary_is_reported
    model = build_model(sealed: false)
    plan = PgSync::Handover::Planner.new(model, row_limit: 4).plan
    cumulative = Hash.new { |h, k| h[k] = :absent }
    plan.transactions.each do |tx|
      tx.ops.each do |op|
        cumulative[op.row_id] =
          if op.kind == :insert
            op.stash_columns
          else
            []
          end
      end
      expected = model.rows.flat_map do |row|
        state = cumulative[row.id]
        next [] if state == :absent
        state.select { |column| !row.values[column].nil? }.map do |column|
          PgSync::Handover::CellRef.new(row.table, row.key, column)
        end
      end
      assert_equal expected.map(&:to_s).sort, tx.stashed_after.map(&:to_s).sort
    end
  end

  def test_larger_handover_with_shared_delivery
    model = build_large_model(deliveries: 2, receipts_per_delivery: 2)
    started = Process.clock_gettime(Process::CLOCK_MONOTONIC)
    plan = PgSync::Handover::Planner.new(model, row_limit: 6).plan
    elapsed = Process.clock_gettime(Process::CLOCK_MONOTONIC) - started
    assert plan.transactions.all? { |tx| tx.row_count <= 6 }
    assert_empty plan.transactions.last.stashed_after
    assert elapsed < 5, "planner took too long: #{elapsed}s"
    # a generous limit still finds a zero-cost ordering
    big = PgSync::Handover::Planner.new(model, row_limit: model.rows.size).plan
    assert_equal 0, big.cost
  end

  private

  def build_large_model(deliveries:, receipts_per_delivery:)
    rows = []
    store_fk = PgSync::Handover::FkRef.new(
      name: "deliveries_store_fk", columns: %w[store_id],
      ref_table: "stores", ref_columns: %w[id], match_full: false, deferrable: false
    )
    receipt_fk = PgSync::Handover::FkRef.new(
      name: "deliveries_receipt_fk", columns: %w[receipt_store_id receipt_no],
      ref_table: "receipts", ref_columns: %w[store_id receipt_no],
      match_full: true, deferrable: true
    )
    delivery_fk = PgSync::Handover::FkRef.new(
      name: "scans_delivery_fk", columns: %w[delivery_id],
      ref_table: "deliveries", ref_columns: %w[id], match_full: false, deferrable: false
    )
    scan_fks = %w[s1_id s2_id s3_id].map.with_index(1) do |column, index|
      PgSync::Handover::FkRef.new(
        name: "receipts_scan#{index}_fk", columns: [column],
        ref_table: "scans", ref_columns: %w[id], match_full: false, deferrable: true
      )
    end

    scan_id = 1
    deliveries.times do |delivery_index|
      delivery_id = delivery_index + 1
      receipt_no_base = delivery_index * receipts_per_delivery
      receipt_edges = []

      receipts_per_delivery.times do |receipt_index|
        receipt_no = receipt_no_base + receipt_index + 1
        scan_ids = 3.times.map { scan_id += 1 }
        receipt_id = "receipts:store_id=9|receipt_no=#{receipt_no}"

        rows << PgSync::Handover::RowModel.new(
          id: receipt_id, table: "receipts", key: {"store_id" => 9, "receipt_no" => receipt_no},
          values: {"store_id" => 9, "receipt_no" => receipt_no,
                   "s1_id" => scan_ids[0], "s2_id" => scan_ids[1], "s3_id" => scan_ids[2]},
          edges: scan_fks.each_with_index.map do |fk, index|
            PgSync::Handover::Edge.new(fk: fk, target_row_id: "scans:id=#{scan_ids[index]}", external: false)
          end
        )

        scan_ids.each do |sid|
          rows << PgSync::Handover::RowModel.new(
            id: "scans:id=#{sid}", table: "scans", key: {"id" => sid},
            values: {"id" => sid, "delivery_id" => delivery_id},
            edges: [PgSync::Handover::Edge.new(fk: delivery_fk, target_row_id: "deliveries:id=#{delivery_id}", external: false)]
          )
        end
        receipt_edges << PgSync::Handover::Edge.new(fk: receipt_fk, target_row_id: receipt_id, external: false)
      end

      first_receipt_no = receipt_no_base + 1
      rows << PgSync::Handover::RowModel.new(
        id: "deliveries:id=#{delivery_id}", table: "deliveries", key: {"id" => delivery_id},
        values: {"id" => delivery_id, "store_id" => 9, "receipt_store_id" => 9, "receipt_no" => first_receipt_no},
        edges: [receipt_edges.first, PgSync::Handover::Edge.new(fk: store_fk, target_row_id: nil, external: true)]
      )
    end

    PgSync::Handover::Model.new(
      rows: rows,
      not_null: {"deliveries" => %w[id store_id], "receipts" => %w[store_id receipt_no], "scans" => %w[id delivery_id]},
      hard_groups: {},
      max_null_checks: {"receipts" => [{columns: %w[s1_id s2_id s3_id], max: 1}]},
      primary_keys: {"deliveries" => %w[id], "receipts" => %w[store_id receipt_no], "scans" => %w[id]}
    )
  end
end
