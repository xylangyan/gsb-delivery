ENV["ADAPTER"] ||= "sqlite"

require_relative "test_helper"

class ArchiveReportTest < Minitest::Test
  FLOW = "收件流水"
  INTERVAL = "hour"
  HOUR = Time.utc(2026, 12, 6, 10, 0, 0)
  OTHER_HOUR = HOUR - 2 * 3600

  def setup
    super
    Rollup::Report.install!
    Rollup::Report::CategoryTotal.delete_all
    Rollup::Report::Bucket.delete_all
    Rollup::Report::Version.delete_all
    Rollup::Report::Manifest.delete_all

    seed_raw_buckets
    @classification = Rollup::Report::Classification.define do
      category "pending_verify", label: "待核", rule: :nullish, dimension: "档号"
      category "archive_1", label: "1档", rule: :text_eq, dimension: "档号", value: "1"
    end
    @publisher = Rollup::Report::Publisher.new(
      name: FLOW, interval: INTERVAL, classification: @classification
    )
    @publisher.accept_manifest!(
      "LIST-INITIAL", title: "初始批准归类", operations: []
    )
  end

  def seed_raw_buckets
    [
      { time: HOUR, dimensions: {}, value: 5 },
      { time: HOUR, dimensions: { "档号" => nil }, value: 7 },
      { time: HOUR, dimensions: { "档号" => 1 }, value: 2 },
      { time: HOUR, dimensions: { "档号" => "1" }, value: 3 },
      { time: OTHER_HOUR, dimensions: { "档号" => "9" }, value: 41 }
    ].each do |attributes|
      Rollup.create!(name: FLOW, interval: INTERVAL, **attributes)
    end
  end

  def precise(dimensions, time: HOUR)
    Rollup.where(name: FLOW, interval: INTERVAL, time: time)
         .where(dimensions: dimensions)
         .first
  end

  def same_hour?(record, hour)
    Rollup::Report.same_time?(record.time, hour)
  end

  def test_sqlite_json_dimension_adapter_is_enabled
    assert Rollup::Utils.dimensions_supported?
    assert Rollup::Utils.sqlite_json?
    assert_match(/CAST\(dimensions ->> \? AS TEXT\)/, Rollup::Utils.dimension_eq_sql)
    assert_match(/IS NULL/, Rollup::Utils.dimension_null_sql)
  end

  def test_two_original_read_ports_keep_each_old_shape_and_value
    assert_equal 5, precise({}).value
    assert_equal({}, precise({}).dimensions)

    assert_equal 7, precise({ "档号" => nil }).value
    assert_equal({ "档号" => nil }, precise({ "档号" => nil }).dimensions)

    assert_equal 2, precise({ "档号" => 1 }).value
    assert_equal({ "档号" => 1 }, precise({ "档号" => 1 }).dimensions)

    assert_equal 3, precise({ "档号" => "1" }).value
    assert_equal({ "档号" => "1" }, precise({ "档号" => "1" }).dimensions)

    nil_rows = Rollup.where_dimensions(档号: nil)
                     .where(name: FLOW, interval: INTERVAL, time: HOUR).to_a
    assert_equal [5, 7], nil_rows.map { |row| row.value.to_i }.sort
    assert_equal 12, nil_rows.sum(&:value).to_i

    one_rows = Rollup.where_dimensions(档号: 1)
                     .where(name: FLOW, interval: INTERVAL, time: HOUR).to_a
    assert_equal [2, 3], one_rows.map { |row| row.value.to_i }.sort
    shapes = one_rows.map { |row| row.dimensions["档号"] }
    assert_includes shapes, 1
    assert_includes shapes, "1"
    assert_equal 5, one_rows.sum(&:value).to_i
  end

  def test_v1_initial_classification_subtotals
    v1 = @publisher.version(1)
    assert_equal "LIST-INITIAL", v1.manifest_id
    assert_equal 12, v1.category_value("待核").to_i
    assert_equal 5, v1.category_value("1档").to_i
    assert_equal 4, v1.live_buckets.count { |bucket| same_hour?(bucket, HOUR) }
    assert_equal 41, v1.buckets.find { |bucket| same_hour?(bucket, OTHER_HOUR) }.value
    assert_equal 5, v1.buckets.count
  end

  def test_timeline_withdraw_string_correct_nil_then_withdraw_integer
    c2 = @publisher.accept_manifest!(
      "LIST-001-WITHDRAW-STRING",
      operations: [{ op: "withdraw_bucket", time: HOUR, dimensions: { "档号" => "1" } }]
    )
    v2 = c2.version
    assert_equal 2, v2.version_number
    assert_equal 1, c2.changes.size
    assert_equal '{"档号":"1"}', c2.changes.first[:fingerprint]
    assert_equal 3, c2.changes.first[:before][:value]
    assert_equal "withdrawn", c2.changes.first[:after][:state]
    assert_equal 12, v2.category_value("待核").to_i
    assert_equal 2, v2.category_value("1档").to_i
    assert_nil v2.precise_bucket(time: HOUR, dimensions: { "档号" => "1" })
    assert_equal 2, v2.precise_bucket(time: HOUR, dimensions: { "档号" => 1 }).value
    tombstone = v2.buckets.find { |bucket| bucket.fingerprint == '{"档号":"1"}' && same_hour?(bucket, HOUR) }
    assert_equal "withdrawn", tombstone.state
    assert_equal 3.0, tombstone.value

    c3 = @publisher.accept_manifest!(
      "LIST-002-CORRECT-INT-NIL",
      operations: [{ op: "set_bucket_value", time: HOUR, dimensions: { "档号" => 1 }, value: nil }]
    )
    v3 = c3.version
    assert_equal 3, v3.version_number
    assert_equal '{"档号":1}', c3.changes.first[:fingerprint]
    assert_equal 2, c3.changes.first[:before][:value]
    assert_nil c3.changes.first[:after][:value]
    assert_equal "live", c3.changes.first[:after][:state]
    one_total = v3.category("1档")
    assert_predicate one_total, :present?
    assert_nil one_total.value
    assert_equal 1, one_total.member_count
    integer_bucket = v3.precise_bucket(time: HOUR, dimensions: { "档号" => 1 })
    assert_predicate integer_bucket, :present?
    assert_nil integer_bucket.value
    assert_equal 12, v3.category_value("待核").to_i

    c4 = @publisher.accept_manifest!(
      "LIST-003-WITHDRAW-INT",
      operations: [{ op: "withdraw_bucket", time: HOUR, dimensions: { "档号" => 1 } }]
    )
    v4 = c4.version
    assert_equal 4, v4.version_number
    assert_nil v4.category("1档")
    assert_nil v4.category_value("1档")
    assert_equal 12, v4.category_value("待核").to_i
    live_fingerprints = v4.live_buckets.select { |bucket| same_hour?(bucket, HOUR) }.map(&:fingerprint).sort
    assert_equal ['{"档号":null}', "{}"], live_fingerprints
  end

  def test_duplicate_manifest_is_accepted_once
    operation = [{ op: "withdraw_bucket", time: HOUR, dimensions: { "档号" => "1" } }]
    first = @publisher.accept_manifest!("LIST-DUP", operations: operation)
    assert first.applied?
    assert_equal 2, first.version.version_number

    second = @publisher.accept_manifest!("LIST-DUP", operations: operation)
    assert_not_applied = second.applied?
    refute assert_not_applied
    assert_equal first.version.id, second.version.id
    assert_equal 2, Rollup::Report::Version.where(name: FLOW, interval: INTERVAL).count
    assert_equal 2, @publisher.manifest_count
    assert_equal 2, @publisher.version(2).category_value("1档").to_i
  end

  def test_multi_operation_manifest_is_one_version_and_failed_manifest_rolls_back
    result = @publisher.accept_manifest!(
      "LIST-BATCH",
      operations: [
        { op: "withdraw_bucket", time: HOUR, dimensions: { "档号" => "1" } },
        { op: "set_bucket_value", time: HOUR, dimensions: { "档号" => 1 }, value: nil }
      ]
    )
    assert_equal 2, result.changes.size
    assert_equal 2, result.version.version_number
    assert_nil result.version.category_value("1档")
    assert_equal 1, result.version.category("1档").member_count

    assert_raises(Rollup::Report::Error) do
      @publisher.accept_manifest!(
        "LIST-BAD",
        operations: [{ op: "withdraw_bucket", time: HOUR, dimensions: { "档号" => "missing" } }]
      )
    end
    assert_equal 2, Rollup::Report::Version.where(name: FLOW, interval: INTERVAL).count
    assert_equal 2, @publisher.manifest_count
    assert_equal "LIST-BATCH", Rollup::Report::Manifest.order(:id).last.manifest_id
  end

  def test_rebuild_replays_ledger_to_identical_versions
    @publisher.accept_manifest!("LIST-001", operations: [
      { op: "withdraw_bucket", time: HOUR, dimensions: { "档号" => "1" } }
    ])
    @publisher.accept_manifest!("LIST-002", operations: [
      { op: "set_bucket_value", time: HOUR, dimensions: { "档号" => 1 }, value: nil }
    ])
    @publisher.accept_manifest!("LIST-003", operations: [
      { op: "withdraw_bucket", time: HOUR, dimensions: { "档号" => 1 } }
    ])

    before = @publisher.export_replay
    rebuilt = @publisher.rebuild!
    assert_equal 4, rebuilt.version_number
    assert_equal before, @publisher.export_replay

    assert_equal 12, @publisher.version(1).category_value("待核").to_i
    assert_equal 5, @publisher.version(1).category_value("1档").to_i
    assert_equal 2, @publisher.version(2).category_value("1档").to_i
    assert_nil @publisher.version(3).category_value("1档")
    assert_nil @publisher.version(4).category("1档")
    assert_equal 41, @publisher.version(4).buckets.find { |bucket| same_hour?(bucket, OTHER_HOUR) }.value
    assert_equal 4, @publisher.manifest_count

    @publisher.rebuild!
    assert_equal 4, @publisher.current_version.version_number
    assert_equal 4, @publisher.manifest_count
  end

  def test_old_ports_and_raw_warehouse_remain_unchanged_after_corrections
    @publisher.accept_manifest!("LIST-001", operations: [
      { op: "withdraw_bucket", time: HOUR, dimensions: { "档号" => "1" } }
    ])
    @publisher.accept_manifest!("LIST-002", operations: [
      { op: "set_bucket_value", time: HOUR, dimensions: { "档号" => 1 }, value: nil }
    ])
    @publisher.accept_manifest!("LIST-003", operations: [
      { op: "withdraw_bucket", time: HOUR, dimensions: { "档号" => 1 } }
    ])

    assert_equal 5, Rollup.where(name: FLOW, interval: INTERVAL).count
    assert_equal 5, precise({}).value
    assert_equal 7, precise({ "档号" => nil }).value
    assert_equal 2, precise({ "档号" => 1 }).value
    assert_equal 3, precise({ "档号" => "1" }).value
    assert_equal 12, Rollup.where_dimensions(档号: nil)
                           .where(name: FLOW, interval: INTERVAL, time: HOUR).sum(:value).to_i
    assert_equal 5, Rollup.where_dimensions(档号: 1)
                           .where(name: FLOW, interval: INTERVAL, time: HOUR).sum(:value).to_i

    v1 = @publisher.version(1)
    assert_equal 5, v1.category_value("1档").to_i
    assert_equal 3, v1.precise_bucket(time: HOUR, dimensions: { "档号" => "1" }).value
    assert_equal 2, v1.precise_bucket(time: HOUR, dimensions: { "档号" => 1 }).value
  end

  def test_classification_snapshot_round_trips
    snapshot = @classification.snapshot
    rebuilt = Rollup::Report::Classification.from_snapshot(snapshot)
    assert_equal %w[pending_verify archive_1], rebuilt.categories.map(&:key)
    assert rebuilt.categories.first.matches?({})
    assert rebuilt.categories.first.matches?({ "档号" => nil })
    refute rebuilt.categories.first.matches?({ "档号" => 1 })
    assert rebuilt.categories.last.matches?({ "档号" => 1 })
    assert rebuilt.categories.last.matches?({ "档号" => "1" })
    refute rebuilt.categories.last.matches?({ "档号" => 2 })
  end
end
