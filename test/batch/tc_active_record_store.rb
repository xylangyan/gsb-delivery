require File.expand_path('helpers/xml_fixtures', __dir__)
require 'tmpdir'
require 'oai/batch_harvest/active_record_store'

class ActiveRecordStoreTest < Test::Unit::TestCase
  include BatchHarvestTestHelpers
  BH = OAI::BatchHarvest

  def setup
    BH::ArLedger.connect!(adapter: 'sqlite3', database: ':memory:')
    BH::ArLedger.reset_schema!
    @clock = fixed_clock
  end

  def test_persist_and_restore_normalized_evidence
    transport = BH::ScriptedTransport.new(clock: @clock)
    transport.for('arc-ar').page(
      page_xml(records: [
        record_xml('oai:ar:1', '2026-12-10', '阿一'),
        record_xml('oai:ar:2', '2026-12-10', '阿二')
      ], token: 'TOK-AR')
    ).page(
      page_xml(records: [record_xml('oai:ar:3', '2026-12-10', '阿三')])
    )

    session = BH::Session.new(transport: transport, clock: @clock)
    batch = session.start('arc-ar', base_url: 'http://ar.example/oai', batch_id: 'B-ar',
                                    granularity: :day, from: '2026-12-10', until: '2026-12-10')
    batch.run(sink: BH::AcknowledgingSink.new(clock: @clock))

    assert BH::ArLedger.persist!(session.ledger)

    assert_equal 1, BH::Ar::BatchRow.count
    assert_equal 2, BH::Ar::DispatchRow.count
    assert_equal 2, BH::Ar::PageRow.count
    assert_equal 3, BH::Ar::EntryRow.count
    assert_equal 3, BH::Ar::ConfirmationRow.count

    continuation = BH::Ar::DispatchRow.find_by(batch_id: 'B-ar', sequence: 2)
    assert_include continuation.address, 'resumptionToken=TOK-AR'
    assert_equal 'day', BH::Ar::BatchRow.find('B-ar').granularity
    assert_equal '2026-12-10', BH::Ar::BatchRow.find('B-ar').from_wire

    restored = BH::ArLedger.restore(clock: @clock)
    restored_session = BH::Session.with_ledger(restored, clock: @clock)
    restored_batch = restored_session.batch('B-ar')
    assert restored_batch.completed?
    assert_equal %w[oai:ar:1 oai:ar:2 oai:ar:3], restored_batch.entries.map(&:identifier)
    assert_equal 'TOK-AR', restored_batch.pages.first.token
    assert_equal 3, restored_batch.confirmations.length
    assert_equal 'arc-ar', restored_batch.confirmations.first.occurrence.archive_id

    # The restored ledger can drive another recovery segment with a new transport.
    more = BH::ScriptedTransport.new(clock: @clock)
    more.for('arc-ar').page(page_xml(records: [record_xml('oai:ar:4', '2026-12-11')]))
    resumed_session = BH::Session.with_ledger(restored, transport: more, clock: @clock)
    # B-ar is already complete; running again must not refetch anything.
    resumed_session.batch('B-ar').run
    assert_equal 0, more.requests_for('arc-ar').length
  end

  def test_persist_includes_failure_records
    transport = BH::ScriptedTransport.new(clock: @clock)
    transport.for('arc-fail').page(
      page_xml(records: [record_xml('oai:f:1', '2026-12-10')], token: 'TF')
    ).fail(RuntimeError, 'db down').page(
      page_xml(records: [record_xml('oai:f:2', '2026-12-10')])
    )

    session = BH::Session.new(transport: transport, clock: @clock)
    batch = session.start('arc-fail', base_url: 'http://f.example/oai', batch_id: 'B-f')
    batch.run

    BH::ArLedger.persist!(session.ledger)
    assert_equal 1, BH::Ar::FailureRow.count
    row = BH::Ar::FailureRow.first
    assert_equal 'RuntimeError', row.error_class
    assert_include row.address, 'resumptionToken=TF'

    restored = BH::ArLedger.restore
    assert_equal 1, restored.failures('B-f').length
    assert_equal 'RuntimeError', restored.failures('B-f').first.error_class
  end
end
