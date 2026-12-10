require_relative "test_helper"

require_relative "../lib/rollup/ledger"

class LedgerReconciliationTest < Minitest::Test
  D = Date.new(2026, 1, 3)

  def setup
    super
    @store = Rollup::Ledger::MemoryStore.new
    @mirror = Rollup::Ledger::MemoryRollupMirror.new
    @ledger = Rollup::Ledger::DailyLedger.new(
      zone: "inventory", series_name: "inventory_daily",
      store: @store, mirror: @mirror
    )
  end

  def ledger_without_mirror
    Rollup::Ledger::DailyLedger.new(store: Rollup::Ledger::MemoryStore.new)
  end

  def test_empty_day_clears_stale_published_amount
    legacy = Rollup::Ledger::Publication.new(
      zone: "inventory", date: D, version: 1, state: :confirmed,
      value: 100, fingerprint: "legacy-pub"
    )
    @store.append_publication(legacy)
    @store.save_bucket(Rollup::Ledger::DayBucket.new(
      zone: "inventory", date: D, latest_version: 1, state: :confirmed,
      fingerprint: "legacy-pub", value: 100
    ))
    @mirror.write("inventory_daily", D, 100, state: :confirmed)

    report = @ledger.recalculate(D)

    assert_equal :empty, report.state
    assert_nil report.value
    assert report.empty?
    assert_equal 2, @ledger.publications(D).size
    assert_equal :empty, @ledger.latest_publication(D).state
    assert_nil @mirror.value("inventory_daily", D)
    bucket = @store.bucket("inventory", D)
    assert_equal :empty, bucket.state
    assert_equal 2, bucket.latest_version
  end

  def test_explicit_null_is_distinct_from_empty_day
    receipt = Rollup::Ledger::Receipt.null_day(id: "NULL-1", date: D)
    @ledger.submit_receipt(receipt)

    report = @ledger.recalculate(D)

    assert_equal :explicit_null, report.state
    assert report.explicit_null?
    assert_nil report.value
    refute report.empty?
    assert_equal ["NULL-1"], report.source_ids
    assert_nil @mirror.value("inventory_daily", D)
  end

  def test_zero_value_is_distinct_from_null_and_empty
    @ledger.submit_ticket(id: "Z-T1", amount: 60, occurred_at: Time.utc(2026, 1, 3, 9))
    @ledger.submit_ticket(id: "Z-T2", amount: -60, occurred_at: Time.utc(2026, 1, 3, 15))
    @ledger.submit_receipt(Rollup::Ledger::Receipt.slice(
      id: "Z-R1", date: D, count: 2, amount: 0
    ))

    report = @ledger.recalculate(D)

    assert_equal :zero, report.state
    assert report.zero?
    assert_equal 0, report.value
    assert_equal 2, report.count
    assert_equal 0, @mirror.value("inventory_daily", D)
  end

  def test_partially_verified_day_is_pending_not_empty
    @ledger.submit_receipt(Rollup::Ledger::Receipt.slice(
      id: "HALF-1", date: D, start_hour: 0, end_hour: 12, count: 1, amount: 100
    ))

    report = @ledger.recalculate(D)

    assert_equal :pending, report.state
    assert report.pending?
    refute report.coverage_complete?
    assert_equal 1, report.verified_periods.size
    assert_equal 1, report.unverified_periods.size
    uncovered = report.unverified_periods.first
    assert_equal "2026-01-03T12:00:00Z", uncovered[:start]
    assert_equal "2026-01-04T00:00:00Z", uncovered[:end]
    assert_equal 100, report.range_min
    assert_equal Float::INFINITY, report.range_max
    refute report.empty?
  end

  def test_full_day_without_evidence_is_empty_even_with_other_days
    other = Date.new(2026, 1, 4)
    @ledger.submit_receipt(Rollup::Ledger::Receipt.slice(
      id: "OTHER", date: other, amount: 5, count: 1
    ))

    report = @ledger.reconcile(D)

    assert_equal :empty, report.state
    assert report.coverage_complete?
  end

  def test_overlapping_receipts_are_joint_constraints_not_extra_transactions
    d = Date.new(2026, 1, 6)
    @ledger.submit_receipt(Rollup::Ledger::Receipt.slice(
      id: "OV-M", date: d, start_hour: 0, end_hour: 12, count: 2, amount: 200
    ))
    @ledger.submit_receipt(Rollup::Ledger::Receipt.slice(
      id: "OV-X", date: d, start_hour: 6, end_hour: 18, count: 3, amount: 300
    ))
    @ledger.submit_receipt(Rollup::Ledger::Receipt.slice(
      id: "OV-E", date: d, start_hour: 18, end_hour: 24, count: 0, amount: 0
    ))
    @ledger.submit_receipt(Rollup::Ledger::Receipt.slice(
      id: "OV-DAY", date: d, count: 5, amount: 500
    ))

    report = @ledger.recalculate(d)

    assert_equal :confirmed, report.state, report.conflicts.map(&:message)
    assert_equal 500, report.value
    assert_equal 5, report.count
    assert_equal 4, report.source_ids.size
    assert_equal 500, @mirror.value("inventory_daily", d)
  end

  def test_revoking_slice_keeps_total_provable_by_remaining_receipts_with_new_source
    d = Date.new(2026, 1, 7)
    @ledger.submit_ticket(id: "RV-A", amount: 100, occurred_at: Time.utc(2026, 1, 7, 9))
    @ledger.submit_ticket(id: "RV-B", amount: 500, occurred_at: Time.utc(2026, 1, 7, 15))
    morning = Rollup::Ledger::Receipt.slice(
      id: "RV-M", date: d, start_hour: 0, end_hour: 12,
      count: 1, amount: 100, ticket_ids: ["RV-A"]
    )
    afternoon = Rollup::Ledger::Receipt.slice(
      id: "RV-AFT", date: d, start_hour: 12, end_hour: 24,
      count: 1, amount: 500, ticket_ids: ["RV-B"]
    )
    hist1 = Rollup::Ledger::Receipt.historical(id: "RV-H1", date: d, count: 2, amount: 600)
    hist2 = Rollup::Ledger::Receipt.historical(id: "RV-H2", date: d, count: 2, amount: 600)
    [morning, afternoon, hist1, hist2].each { |r| @ledger.submit_receipt(r) }

    before = @ledger.recalculate(d)
    assert_equal :confirmed, before.state
    assert_equal 600, before.value
    assert_equal ["RV-M", "RV-AFT", "RV-H1", "RV-H2"].sort, before.source_ids.sort

    @ledger.revoke_receipt("RV-M")
    after = @ledger.recalculate(d)

    assert_equal :confirmed, after.state, after.conflicts.map(&:message)
    assert_equal 600, after.value
    assert_equal ["RV-AFT", "RV-H1", "RV-H2"].sort, after.source_ids.sort
    assert_includes after.revoked_ticket_ids, "RV-A"
    versions = @ledger.publications(d)
    assert_equal 2, versions.size
    assert_equal :confirmed, versions.last.state
    assert_equal ["RV-AFT", "RV-H1", "RV-H2"].sort,
                 versions.last.sources.map { |s| s[:id] || s["id"] }.sort
  end

  def test_revocation_underdetermines_value_keeps_history_and_shows_range
    d = Date.new(2026, 1, 8)
    ledger = ledger_without_mirror
    ledger.submit_ticket(id: "UD-P", amount: 500, occurred_at: Time.utc(2026, 1, 8, 15))
    ledger.submit_receipt(Rollup::Ledger::Receipt.slice(
      id: "UD-AFT", date: d, start_hour: 12, end_hour: 24,
      count: 1, amount: 500, ticket_ids: ["UD-P"]
    ))
    ledger.submit_receipt(Rollup::Ledger::Receipt.slice(
      id: "UD-MORN", date: d, start_hour: 0, end_hour: 12,
      count: 1, amount: 100, ticket_ids: ["UD-Q"]
    ))
    ledger.recalculate(d)
    ledger.revoke_receipt("UD-MORN", cancel_named_tickets: false)

    report = ledger.recalculate(d)

    assert_equal :pending, report.state
    assert_equal 500, report.range_min
    assert_equal Float::INFINITY, report.range_max
    assert_equal 1, report.unverified_periods.size
    history = ledger.publications(d)
    assert_equal 2, history.size
    assert_equal :confirmed, history.first.state
    assert_equal 600, history.first.value
    assert_equal :pending, history.last.state
    assert_equal 500, history.last.range_min
    assert_equal Float::INFINITY, history.last.range_max
  end

  def test_contradictory_receipts_list_real_conflict
    d = Date.new(2026, 1, 9)
    ledger = ledger_without_mirror
    ledger.submit_receipt(Rollup::Ledger::Receipt.slice(
      id: "CF-1", date: d, count: 2, amount: 600
    ))
    ledger.submit_receipt(Rollup::Ledger::Receipt.slice(
      id: "CF-2", date: d, count: 2, amount: 500
    ))

    report = ledger.recalculate(d)

    assert_equal :conflict, report.state
    assert report.conflict?
    assert_equal 1, report.conflicts.size
    assert_includes report.conflicts.first.message, "CF-2"
    publications = ledger.publications(d)
    assert_equal 1, publications.size
    assert_equal :conflict, publications.last.state
    assert_nil publications.last.value
  end

  def test_physical_ticket_contradiction_is_conflict_with_real_source
    d = Date.new(2026, 1, 10)
    ledger = ledger_without_mirror
    ledger.submit_ticket(id: "CF-T", amount: 400, occurred_at: Time.utc(2026, 1, 10, 10))
    ledger.submit_receipt(Rollup::Ledger::Receipt.slice(
      id: "CF-R", date: d, count: 1, amount: 600, ticket_ids: ["CF-T"]
    ))

    report = ledger.recalculate(d)

    assert_equal :conflict, report.state
    conflict = report.conflicts.first
    assert_equal :inconsistent_constraints, conflict.kind
    assert_equal "CF-R", conflict.details[:receipt_id]
    assert_equal 600, conflict.details[:constraint][:value]
    assert_includes conflict.message, "CF-R"
  end

  def test_cross_day_correction_publishes_only_proven_dates_atomically
    d1 = Date.new(2026, 1, 10)
    d2 = Date.new(2026, 1, 11)
    d3 = Date.new(2026, 1, 12)
    @store.save_bucket(Rollup::Ledger::DayBucket.new(
      zone: "inventory", date: d3, latest_version: 9, state: :confirmed,
      fingerprint: "keep-me", value: 7
    ))
    d3_writes_before = @store.write_count_for(d3)

    correction = Rollup::Ledger::Receipt.correction(id: "XD-1", segments: [
      {date: d1, start_hour: 18, end_hour: 24, count: 1, amount: 100},
      {date: d2, start_hour: 0, end_hour: 6, count: 2, amount: 200}
    ])
    batch = @ledger.correct(correction)

    assert_equal [d1, d2], batch.dates
    assert_equal [:pending, :pending], batch.outcomes.map { |o| o.report.state }
    d1_report = batch.outcomes[0].report
    d2_report = batch.outcomes[1].report
    assert_equal 100, d1_report.range_min
    assert_equal Float::INFINITY, d1_report.range_max
    assert_equal 1, d1_report.unverified_periods.size
    assert_equal 200, d2_report.range_min
    assert_equal Float::INFINITY, d2_report.range_max
    assert_equal 1, d2_report.unverified_periods.size
    assert_includes @store.written_dates, d1
    assert_includes @store.written_dates, d2
    assert_equal d3_writes_before, @store.write_count_for(d3)
    assert_equal "keep-me", @store.bucket("inventory", d3).fingerprint
    assert_equal 9, @store.bucket("inventory", d3).latest_version

    replay = @ledger.correct(correction)
    assert replay.outcomes.all?(&:skipped?)
    assert_equal d3_writes_before, @store.write_count_for(d3)
  end

  def test_replaying_old_signed_receipt_does_not_change_latest_version
    d = Date.new(2026, 1, 13)
    receipt = Rollup::Ledger::Receipt.slice(id: "REP-1", date: d, amount: 100, count: 1)
    @ledger.submit_receipt(receipt)
    first = @ledger.recalculate(d)
    assert_equal :confirmed, first.state
    versions_after_first = @ledger.publications(d).size

    @ledger.submit_receipt(receipt)
    batch = @ledger.publish_dates!([d])
    assert batch.outcomes.first.skipped?
    assert_equal versions_after_first, @ledger.publications(d).size

    second = Rollup::Ledger::Receipt.slice(id: "REP-2", date: d, amount: 100, count: 1)
    @ledger.submit_receipt(second)
    @ledger.recalculate(d)
    assert_equal 2, @ledger.publications(d).size

    @ledger.submit_receipt(receipt)
    @ledger.recalculate(d)
    assert_equal 2, @ledger.publications(d).size
    latest = @ledger.latest_publication(d)
    assert_equal 2, latest.version
    assert_equal [:confirmed], [latest.state]
    assert_includes latest.sources.map { |s| s[:id] }, "REP-2"
    assert_includes latest.sources.map { |s| s[:id] }, "REP-1"
  end

  def test_unchanged_days_are_not_rewritten
    d = Date.new(2026, 1, 14)
    @ledger.submit_receipt(Rollup::Ledger::Receipt.slice(
      id: "WR-1", date: d, amount: 10, count: 1
    ))
    @ledger.recalculate(d)
    writes_after_first = @store.write_count_for(d)
    assert_operator writes_after_first, :>=, 1

    @ledger.recalculate(d)
    assert_equal writes_after_first, @store.write_count_for(d)
  end

  def test_failed_day_writeback_rolls_back_entire_publication_batch
    d1 = Date.new(2026, 1, 15)
    d2 = Date.new(2026, 1, 16)
    flaky_store = FlakyStore.new(@store, fail_on: d2)
    ledger = Rollup::Ledger::DailyLedger.new(store: flaky_store, mirror: @mirror)
    correction = Rollup::Ledger::Receipt.correction(id: "FL-1", segments: [
      {date: d1, start_hour: 0, end_hour: 12, count: 1, amount: 10},
      {date: d2, start_hour: 12, end_hour: 24, count: 1, amount: 20}
    ])

    assert_raises(RuntimeError, /simulated lost write/) do
      ledger.correct(correction)
    end

    assert_empty @store.publications_for("inventory", d1)
    assert_empty @store.publications_for("inventory", d2)
    assert_nil @store.bucket("inventory", d1)
    assert_nil @store.bucket("inventory", d2)
  end

  def test_reopen_published_day_uses_original_signed_receipts
    d = Date.new(2026, 1, 17)
    receipt = Rollup::Ledger::Receipt.historical(
      id: "OPEN-1", date: d, amount: 300, count: 1, signer: "clerk-7"
    )
    @ledger.submit_receipt(receipt)
    @ledger.recalculate(d)

    account = @ledger.reopen(d)
    assert_equal ["OPEN-1"], account.original_receipts.map(&:id)
    assert account.verify_originals!
    assert_equal :confirmed, account.report.state
    assert_equal 300, account.report.value

    # A second signed receipt that jointly proves the same total updates the
    # true source chain without inventing another transaction.
    correction = Rollup::Ledger::Receipt.correction(id: "OPEN-C", segments: [
      {date: d, start_hour: 0, end_hour: 24, count: 1, amount: 300}
    ])
    batch = account.apply_correction(correction)
    assert_equal [d], batch.dates
    assert_equal :confirmed, @ledger.report(d).state
    assert_equal 300, @ledger.report(d).value
    assert_equal 2, @ledger.publications(d).size
    latest_sources = @ledger.latest_publication(d).sources.map { |s| s[:id] }
    assert_equal ["OPEN-1", "OPEN-C"].sort, latest_sources.sort
  end

  def test_audit_cross_checks_buckets_receipts_and_mirror
    d = Date.new(2026, 1, 18)
    @ledger.submit_receipt(Rollup::Ledger::Receipt.historical(
      id: "AUD-H1", date: d, amount: 120, count: 2
    ))
    @ledger.submit_receipt(Rollup::Ledger::Receipt.historical(
      id: "AUD-H2", date: d, amount: 120, count: 2
    ))
    @ledger.recalculate(d)

    report = @ledger.audit(d)
    assert report.ok?, report.discrepancies.inspect
    assert report.checks.any? { |c| c[:name] == "signed_receipts" && c[:ok] }
    assert report.checks.any? { |c| c[:name] == "physical_day_bucket" && c[:ok] }

    @mirror.write("inventory_daily", d, 999, state: :confirmed)
    broken = @ledger.audit(d)
    refute broken.ok?
    assert_includes broken.discrepancies.map { |x| x[:kind] }, :storage_mismatch
  end

  def test_invalid_signature_is_rejected
    receipt = Rollup::Ledger::Receipt.slice(id: "BAD-SIG", date: D, amount: 1)
    receipt.sign!
    receipt.signature = "deadbeef"
    assert_raises(Rollup::Ledger::InvalidSignature) { @ledger.submit_receipt(receipt) }
  end

  def test_hash_style_inputs_are_accepted
    ledger = ledger_without_mirror
    ledger.submit_receipt(
      id: "HASH-1", kind: "slice",
      coverages: [{date: D, start_hour: 0, end_hour: 24, count: 1, amount: 42}]
    )
    report = ledger.recalculate(D)
    assert_equal :confirmed, report.state
    assert_equal 42, report.value
  end
end

class FlakyStore
  def initialize(delegate, fail_on:)
    @delegate = delegate
    @fail_on = fail_on
  end

  def transaction(&block)
    @delegate.transaction(&block)
  end

  def method_missing(name, *args, &block)
    if name == :save_bucket
      bucket = args.first
      raise "simulated lost write for #{bucket.date}" if bucket.date == @fail_on
    end
    @delegate.public_send(name, *args, &block)
  end

  def respond_to_missing?(name, include_private = false)
    @delegate.respond_to?(name, include_private) || super
  end
end
