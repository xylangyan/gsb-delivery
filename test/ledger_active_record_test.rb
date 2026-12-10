require_relative "test_helper"

require_relative "../lib/rollup/ledger"

class LedgerActiveRecordTest < Minitest::Test
  D = Date.new(2026, 2, 1)

  def setup
    super
    Rollup::Ledger::ActiveRecordStore::Schema.create!
    [
      Rollup::Ledger::ActiveRecordStore::PublicationRecord,
      Rollup::Ledger::ActiveRecordStore::BucketRecord,
      Rollup::Ledger::ActiveRecordStore::ReceiptRecord,
      Rollup::Ledger::ActiveRecordStore::TicketRecord,
      Rollup::Ledger::ActiveRecordStore::RevocationRecord
    ].each { |klass| klass.delete_all }
  end

  def build_ledger(store: nil, mirror: nil)
    Rollup::Ledger::DailyLedger.new(
      zone: "inventory",
      series_name: "inventory_daily",
      store: store || Rollup::Ledger::ActiveRecordStore::Store.new,
      mirror: mirror || Rollup::Ledger::ActiveRecordStore::RollupMirror.new
    )
  end

  def test_ar_store_persists_publication_bucket_and_physical_rollup
    ledger = build_ledger
    ledger.submit_receipt(Rollup::Ledger::Receipt.slice(
      id: "AR-1", date: D, count: 1, amount: 250, signer: "clerk-ar"
    ))

    report = ledger.recalculate(D)

    assert_equal :confirmed, report.state, report.conflicts.map(&:message)
    assert_equal 250, report.value

    publication = Rollup::Ledger::ActiveRecordStore::PublicationRecord.find_by(date: D.iso8601)
    assert_equal 1, publication.version
    assert_equal "confirmed", publication.state
    assert_equal "250", publication.value

    bucket = Rollup::Ledger::ActiveRecordStore::BucketRecord.find_by(date: D.iso8601)
    assert_equal "confirmed", bucket.state
    assert_equal "250", bucket.value
    assert_equal publication.fingerprint, bucket.fingerprint

    physical_value = ActiveRecord::Base.connection.select_value(
      "SELECT value FROM rollups WHERE name = 'inventory_daily' AND interval = 'day' " \
      "AND date(time) = '#{D.iso8601}'"
    )
    assert_equal 250.0, physical_value

    # A fresh ledger backed by the same physical database rebuilds from stored
    # signed receipts and reaches the same published result.
    reloaded = build_ledger
    again = reloaded.recalculate(D)
    assert_equal :confirmed, again.state
    assert_equal 250, again.value
    assert_equal 1, Rollup::Ledger::ActiveRecordStore::PublicationRecord.where(date: D.iso8601).count
  end

  def test_ar_transaction_rolls_back_all_days_when_one_write_is_lost
    d1 = Date.new(2026, 2, 2)
    d2 = Date.new(2026, 2, 3)

    flaky_store = FlakyArStore.new
    ledger = build_ledger(store: flaky_store)
    correction = Rollup::Ledger::Receipt.correction(id: "AR-XD", segments: [
      {date: d1, start_hour: 0, end_hour: 12, count: 1, amount: 10},
      {date: d2, start_hour: 12, end_hour: 24, count: 1, amount: 20}
    ])

    assert_raises(RuntimeError, /simulated lost day write/) do
      ledger.correct(correction)
    end

    assert_equal 0, Rollup::Ledger::ActiveRecordStore::PublicationRecord
      .where(date: [d1.iso8601, d2.iso8601]).count
    assert_equal 0, Rollup::Ledger::ActiveRecordStore::BucketRecord
      .where(date: [d1.iso8601, d2.iso8601]).count
    assert_equal 0, Rollup.where(name: "inventory_daily").count
  end

  def test_audit_detects_physical_storage_drift_in_sqlite
    ledger = build_ledger
    ledger.submit_receipt(Rollup::Ledger::Receipt.historical(
      id: "AR-AUD", date: D, count: 2, amount: 120
    ))
    ledger.recalculate(D)

    assert ledger.audit(D).ok?

    Rollup.where(name: "inventory_daily", interval: "day").update_all(value: 999)
    report = ledger.audit(D)

    refute report.ok?
    assert_includes report.discrepancies.map { |d| d[:kind] }, :storage_mismatch
  end

  def test_revocation_updates_ar_state_and_source_chain
    ledger = build_ledger
    ledger.submit_ticket(id: "AR-T1", amount: 100, occurred_at: Time.utc(2026, 2, 4, 9))
    ledger.submit_ticket(id: "AR-T2", amount: 500, occurred_at: Time.utc(2026, 2, 4, 15))
    d = Date.new(2026, 2, 4)
    ledger.submit_receipt(Rollup::Ledger::Receipt.slice(
      id: "AR-M", date: d, start_hour: 0, end_hour: 12, count: 1, amount: 100, ticket_ids: ["AR-T1"]
    ))
    ledger.submit_receipt(Rollup::Ledger::Receipt.slice(
      id: "AR-A", date: d, start_hour: 12, end_hour: 24, count: 1, amount: 500, ticket_ids: ["AR-T2"]
    ))
    ledger.submit_receipt(Rollup::Ledger::Receipt.historical(
      id: "AR-H", date: d, count: 2, amount: 600
    ))
    ledger.recalculate(d)

    ledger.revoke_receipt("AR-M")
    report = ledger.recalculate(d)

    assert_equal :confirmed, report.state, report.conflicts.map(&:message)
    assert_equal 600, report.value
    assert_equal ["AR-A", "AR-H"].sort, report.source_ids.sort
    assert_equal 2, Rollup::Ledger::ActiveRecordStore::PublicationRecord.where(date: d.iso8601).count
    assert_equal true, Rollup::Ledger::ActiveRecordStore::TicketRecord
      .find_by(ticket_id: "AR-T1").revoked
  end
end

class FlakyArStore < Rollup::Ledger::ActiveRecordStore::Store
  def save_bucket(bucket)
    raise "simulated lost day write for #{bucket.date}" if bucket.date == Date.new(2026, 2, 3)
    super
  end
end
