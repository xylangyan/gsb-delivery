# frozen_string_literal: true

require 'minitest/autorun'
require 'influxdb2/replay'
require_relative 'replay_fixtures'

class PlannerTest < Minitest::Test
  def plan_with(overrides = {})
    ReplayFixtures.archive_path(overrides) do |path|
      archive = InfluxDB2::Replay::Archive.new(path)
      [archive, InfluxDB2::Replay::Planner.new(archive).plan]
    end
  end

  def test_keeps_minimum_batches_in_original_order_with_verbatim_bodies
    archive, plan = plan_with

    assert_equal %w[A2 B C E F], plan.kept_batches.map(&:id)
    assert_equal %w[A D G], plan.dropped_batches.map(&:id)
    assert plan.feasible
    assert plan.within_budget?
    assert_equal plan.kept_batches.sum(&:bytes), plan.total_bytes

    plan.kept_batches.each do |batch|
      original = archive.batch(batch.id)
      assert_equal original.body, batch.body
      assert_equal original.precision, batch.precision
    end
  end

  def test_alternative_integer_batch_preserves_float_rejection_without_first_batch
    _archive, plan = plan_with
    receipt = plan.receipt_reports.find { |report| report.receipt.batch_id == 'B' }

    assert_equal :satisfied, receipt.status
    assert_equal ['v'], receipt.rejected_fields
    refute_includes plan.kept_batches.map(&:id), 'A'
  end

  def test_every_checkpoint_matches_and_names_its_supplier
    _archive, plan = plan_with

    assert(plan.checkpoint_reports.all? { |report| report.status == :match })
    suppliers = plan.checkpoint_reports.map(&:supplier)
    assert_equal %w[C:1 F:1 A2:2 E:1], suppliers
  end

  def test_partial_batch_receipt_records_accept_and_reject_fields
    _archive, plan = plan_with
    receipt = plan.receipt_reports.find { |report| report.receipt.batch_id == 'F' }

    assert_equal :satisfied, receipt.status
    assert_equal [], receipt.accepted_fields
    assert_equal ['v'], receipt.rejected_fields

    line_one = plan.simulation.line_results[['F', 1]]
    assert_equal ['v'], line_one.accepted_fields
    assert_equal [], line_one.rejected_fields
  end

  def test_unrelated_noise_batch_is_never_a_candidate
    _archive, plan = plan_with
    refute_includes plan.kept_batches.map(&:id), 'G'
  end

  def test_field_narrowed_receipts_only_require_the_named_fields
    overrides = {
      receipts: [
        { 'batch_id' => 'F', 'line_no' => 1, 'expect' => 'accepted', 'fields' => ['v'] },
        { 'batch_id' => 'F', 'line_no' => 2, 'expect' => 'rejected', 'fields' => ['v'] }
      ]
    }
    _archive, plan = plan_with(overrides)

    assert plan.feasible
    assert(plan.receipt_reports.all? { |report| report.status == :satisfied })
  end

  def test_byte_budget_overflow_reports_affected_position
    _archive, plan = plan_with(byte_budget: 1)

    refute plan.feasible
    refute plan.within_budget?
    budget_issue = plan.affected.find { |position| position[:kind] == 'budget' }
    assert budget_issue
    assert_equal 1, budget_issue[:detail][/budget=(\d+)/, 1].to_i
  end

  def test_missing_fact_makes_the_case_infeasible_even_without_budget
    overrides = {
      checkpoints: [
        ReplayFixtures.checkpoint('m', { 'host' => 'a' }, 9999, 'v', 'integer', 42)
      ],
      byte_budget: nil
    }
    _archive, plan = plan_with(overrides)

    refute plan.feasible
    assert plan.within_budget?
    assert(plan.affected.any? { |position| position[:kind] == 'checkpoint' })
  end

  def test_planner_matches_exhaustive_minimum_byte_search
    archive, plan = plan_with

    mandatory = archive.receipts.map(&:batch_id).uniq
    all_ids = archive.batches.map(&:id)
    costs = archive.batches.to_h { |batch| [batch.id, batch.bytes] }

    minimum = (0..all_ids.length).flat_map { |size| all_ids.combination(size).to_a }
                             .select { |ids| (ids & mandatory).length == mandatory.length }
                             .map do |ids|
      sim = InfluxDB2::Replay::Planner.new(archive).send(:simulate, ids)
      sim.feasible? ? ids.sum { |id| costs[id] } : nil
    end.compact.min

    assert_equal minimum, plan.total_bytes
  end
end
