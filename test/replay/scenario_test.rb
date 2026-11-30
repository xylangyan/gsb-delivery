# frozen_string_literal: true

require 'json'
require 'tmpdir'
require 'minitest/autorun'
require 'influxdb2/replay'

# Scenario tests mirroring the incident narrative in the task description.
class ReplayScenarioTest < Minitest::Test
  def build_archive(overrides)
    {
      'defaults' => { 'bucket' => 'b', 'org' => 'o', 'precision' => 'ns' },
      'byte_budget' => nil,
      'shard_boundaries' => [],
      'batches' => overrides[:batches],
      'checkpoints' => overrides[:checkpoints],
      'receipts' => overrides[:receipts]
    }
  end

  def plan_for(document)
    Dir.mktmpdir('replay-scenario') do |dir|
      path = File.join(dir, 'archive.json')
      File.write(path, JSON.generate(document))
      archive = InfluxDB2::Replay::Archive.new(path)
      [archive, InfluxDB2::Replay::Planner.new(archive).plan]
    end
  end

  def test_integer_lock_batch_is_required_even_though_its_value_is_overwritten
    document = build_archive(
      batches: [
        { 'id' => 'P', 'body' => 'm,host=a v=1i 1500' },
        { 'id' => 'Q', 'body' => 'm,host=b v=2.5 1600' },
        { 'id' => 'R', 'body' => 'm,host=a v=3i 1500' }
      ],
      checkpoints: [
        { 'bucket' => 'b', 'org' => 'o', 'measurement' => 'm',
          'tags' => { 'host' => 'a' }, 'time_ns' => 1500,
          'field' => 'v', 'type' => 'integer', 'value' => 3 }
      ],
      receipts: [
        { 'batch_id' => 'Q', 'line_no' => 1, 'expect' => 'rejected' }
      ]
    )

    _archive, plan = plan_for(document)

    assert plan.feasible
    assert_includes plan.kept_batches.map(&:id), 'P'
    receipt = plan.receipt_reports.first
    assert_equal :satisfied, receipt.status
    assert_equal ['v'], receipt.rejected_fields
  end

  def test_alternative_integer_batch_chosen_after_field_by_field_checkpoint_check
    document = build_archive(
      batches: [
        { 'id' => 'P',
          'body' => "m,host=a v=1i 1500\nm,host=k f=2.5 1500" },
        { 'id' => 'Alt',
          'body' => "m,host=z v=0i 1500\nm,host=z temp=99i 1500" },
        { 'id' => 'Q', 'body' => 'm,host=b v=2.5 1600' },
        { 'id' => 'S', 'body' => 'm,host=z temp=9i 1500' },
        { 'id' => 'T', 'body' => 'm,host=k f=7i 1500' }
      ],
      checkpoints: [
        { 'bucket' => 'b', 'org' => 'o', 'measurement' => 'm',
          'tags' => { 'host' => 'z' }, 'time_ns' => 1500,
          'field' => 'temp', 'type' => 'integer', 'value' => 9 },
        { 'bucket' => 'b', 'org' => 'o', 'measurement' => 'm',
          'tags' => { 'host' => 'k' }, 'time_ns' => 1500,
          'field' => 'f', 'type' => 'integer', 'value' => 7 }
      ],
      receipts: [
        { 'batch_id' => 'Q', 'line_no' => 1, 'expect' => 'rejected' }
      ]
    )

    _archive, plan = plan_for(document)

    assert plan.feasible
    kept = plan.kept_batches.map(&:id)
    assert_includes kept, 'Alt'
    refute_includes kept, 'P'
    assert(plan.checkpoint_reports.all? { |report| report.status == :match })
    suppliers = plan.checkpoint_reports.map(&:supplier)
    assert_includes suppliers, 'S:1'
    assert_includes suppliers, 'T:1'
  end

  def test_accepted_and_field_narrowed_receipts_are_reconciled
    document = build_archive(
      batches: [
        { 'id' => 'W', 'body' => 'm,host=a v=1i,note="x" 1500' },
        { 'id' => 'X', 'body' => 'm,host=a v=2i 1500' }
      ],
      checkpoints: [
        { 'bucket' => 'b', 'org' => 'o', 'measurement' => 'm',
          'tags' => { 'host' => 'a' }, 'time_ns' => 1500,
          'field' => 'v', 'type' => 'integer', 'value' => 2 }
      ],
      receipts: [
        { 'batch_id' => 'W', 'line_no' => 1, 'expect' => 'accepted' },
        { 'batch_id' => 'W', 'line_no' => 1, 'expect' => 'accepted', 'fields' => ['note'] }
      ]
    )

    _archive, plan = plan_for(document)

    assert plan.feasible
    assert(plan.receipt_reports.all? { |report| report.status == :satisfied })
  end

  def test_dropping_the_only_integer_lock_turns_receipt_and_checkpoint_infeasible
    document = build_archive(
      batches: [
        { 'id' => 'Q', 'body' => 'm,host=b v=2.5 1600' },
        { 'id' => 'R', 'body' => 'm,host=a v=3i 1500' }
      ],
      checkpoints: [
        { 'bucket' => 'b', 'org' => 'o', 'measurement' => 'm',
          'tags' => { 'host' => 'a' }, 'time_ns' => 1500,
          'field' => 'v', 'type' => 'integer', 'value' => 3 }
      ],
      receipts: [
        { 'batch_id' => 'Q', 'line_no' => 1, 'expect' => 'rejected' }
      ]
    )

    _archive, plan = plan_for(document)

    refute plan.feasible
    assert(plan.affected.any? { |position| position[:kind] == 'receipt' })
    assert(plan.affected.any? { |position| position[:kind] == 'checkpoint' })
  end
end
