require File.expand_path('helpers/xml_fixtures', __dir__)
require 'tmpdir'
require 'fileutils'

class LedgerRecordsTest < Test::Unit::TestCase
  include BatchHarvestTestHelpers
  BH = OAI::BatchHarvest

  def setup
    @clock = fixed_clock
    @ledger = BH::Ledger.new(clock: @clock)
    @window = BH::DateWindow.new(from: '2026-12-10', until: '2026-12-10', granularity: :day)
    @batch = BH::BatchInfo.new(
      id: 'B1', archive_id: 'arc-a', base_url: 'http://a.example/oai', window: @window,
      created_at: @clock.iso8601
    )
    @ledger.add_batch(@batch)
  end

  def test_dispatch_failure_page_and_confirmation_are_independent_records
    dispatch = @ledger.add_dispatch(
      batch_id: 'B1', sequence: 1, logical_key: 'page:1', attempt: 1, kind: 'initial',
      address: 'http://a.example/oai?verb=ListRecords&from=2026-12-10&until=2026-12-10',
      params: { 'from' => '2026-12-10', 'until' => '2026-12-10' },
      dispatched_at: @clock.iso8601
    )
    failure = @ledger.add_failure(
      batch_id: 'B1', dispatch_id: dispatch.id, sequence: 1, attempt: 1,
      address: dispatch.address, error_class: 'RuntimeError', message: 'boom',
      occurred_at: @clock.iso8601
    )
    page = BH::PageParser.parse(
      page_xml(records: [record_xml('oai:a:1', '2026-12-10')]),
      batch: @batch, dispatch: dispatch, page_no: 1, clock: @clock
    )
    @ledger.add_page(page)
    @ledger.mark_dispatch_succeeded(dispatch.id, page.id)
    confirmation = @ledger.confirm_entry('B1', page.entries.first.id, receipt: { 'ok' => true })

    assert_equal BH::DispatchRecord, BH::DispatchedQuery
    assert_equal BH::FailureRecord, BH::RetryRecord
    assert_equal BH::PageRecord, BH::PageReceipt
    assert_equal BH::ConfirmationRecord, BH::ReceiptRecord
    assert_equal dispatch.id, failure.dispatch_id
    assert_equal dispatch.id, page.dispatch_id
    assert_equal page.entries.first.id, confirmation.entry_id
    assert_equal 'B1', confirmation.batch_id
    assert_equal 'arc-a', confirmation.occurrence.archive_id
    assert_equal 'oai:a:1', confirmation.occurrence.identifier
    assert_equal 1, @ledger.dispatches('B1').length
    assert_equal 1, @ledger.failures('B1').length
    assert_equal 1, @ledger.pages('B1').length
    assert_equal 1, @ledger.confirmations('B1').length
  end

  def test_confirmation_is_idempotent_per_batch_and_entry
    dispatch = @ledger.add_dispatch(batch_id: 'B1', sequence: 1, logical_key: 'page:1',
                                    attempt: 1, kind: 'initial',
                                    address: 'http://a/oai?verb=ListRecords',
                                    dispatched_at: @clock.iso8601)
    page = BH::PageParser.parse(page_xml(records: [record_xml('oai:a:1', '2026-12-10')]),
                                batch: @batch, dispatch: dispatch, page_no: 1, clock: @clock)
    @ledger.add_page(page)

    first = @ledger.confirm_entry('B1', page.entries.first.id, receipt: 'r1')
    second = @ledger.confirm_entry('B1', page.entries.first.id, receipt: 'r2')

    assert_equal first.id, second.id
    assert_equal 1, @ledger.confirmations('B1').length
  end

  def test_same_physical_occurrence_in_two_batches_has_independent_confirmations
    window_b = BH::DateWindow.new(from: '2026-12-01', until: '2026-12-31', granularity: :day)
    batch_b = BH::BatchInfo.new(id: 'B2', archive_id: 'arc-a',
                                base_url: 'http://a.example/oai', window: window_b)
    @ledger.add_batch(batch_b)

    make_page = lambda do |batch, batch_id|
      dispatch = @ledger.add_dispatch(batch_id: batch_id, sequence: 1, logical_key: 'page:1',
                                      attempt: 1, kind: 'initial',
                                      address: "http://a/oai?batch=#{batch_id}",
                                      dispatched_at: @clock.iso8601)
      page = BH::PageParser.parse(page_xml(records: [record_xml('oai:a:1', '2026-12-10')]),
                                  batch: batch, dispatch: dispatch, page_no: 1, clock: @clock)
      @ledger.add_page(page)
      page
    end

    page1 = make_page.call(@batch, 'B1')
    page2 = make_page.call(batch_b, 'B2')

    @ledger.confirm_entry('B1', page1.entries.first.id, receipt: 'receipt-b1')
    @ledger.confirm_entry('B2', page2.entries.first.id, receipt: 'receipt-b2')

    assert_equal 1, @ledger.confirmations('B1').length
    assert_equal 1, @ledger.confirmations('B2').length
    c1 = @ledger.confirmations('B1').first
    c2 = @ledger.confirmations('B2').first
    assert_equal 'B1', c1.batch_id
    assert_equal 'B2', c2.batch_id
    assert_equal c1.occurrence.key, c2.occurrence.key
    assert_not_equal c1.entry_id, c2.entry_id
    assert_equal [page1.entries.first.id], @ledger.confirmed_entry_ids('B1').to_a
    assert_equal [page2.entries.first.id], @ledger.confirmed_entry_ids('B2').to_a
  end

  def test_unconfirmed_entries_follow_page_and_position_order
    dispatch = @ledger.add_dispatch(batch_id: 'B1', sequence: 1, logical_key: 'page:1',
                                    attempt: 1, kind: 'initial',
                                    address: 'http://a/oai?verb=ListRecords',
                                    dispatched_at: @clock.iso8601)
    xml = page_xml(records: [
      record_xml('oai:a:1', '2026-12-10'),
      record_xml('oai:a:2', '2026-12-10'),
      record_xml('oai:a:3', '2026-12-10')
    ])
    page = BH::PageParser.parse(xml, batch: @batch, dispatch: dispatch, page_no: 1, clock: @clock)
    @ledger.add_page(page)
    @ledger.confirm_entry('B1', page.entries[0].id, receipt: 'r')

    remaining = @ledger.unconfirmed_entries('B1')
    assert_equal %w[oai:a:2 oai:a:3], remaining.map(&:identifier)
    assert_equal [1, 2], remaining.map(&:position)
  end

  def test_json_snapshot_round_trip_preserves_all_evidence
    dispatch = @ledger.add_dispatch(
      batch_id: 'B1', sequence: 1, logical_key: 'page:1', attempt: 1, kind: 'initial',
      address: 'http://a/oai?verb=ListRecords&from=2026-12-10',
      params: { 'from' => '2026-12-10' }, dispatched_at: @clock.iso8601
    )
    @ledger.add_failure(batch_id: 'B1', dispatch_id: dispatch.id, sequence: 1, attempt: 1,
                        address: dispatch.address, error_class: 'RuntimeError', message: 'x',
                        occurred_at: @clock.iso8601)
    page = BH::PageParser.parse(
      page_xml(records: [record_xml('oai:a:1', '2026-12-10')], token: 'TOK'),
      batch: @batch, dispatch: dispatch, page_no: 1, clock: @clock
    )
    @ledger.add_page(page)
    @ledger.confirm_entry('B1', page.entries.first.id, receipt: { id: 'r1', note: '确收' })

    Dir.mktmpdir do |dir|
      path = File.join(dir, 'ledger.json')
      @ledger.save_json(path)
      restored = BH::Ledger.load_json(path, clock: @clock)

      assert_equal ['B1'], restored.batch_ids
      assert_equal 1, restored.dispatches('B1').length
      assert_equal 'http://a/oai?verb=ListRecords&from=2026-12-10',
                   restored.dispatches('B1').first.address
      assert_equal 1, restored.failures('B1').length
      restored_page = restored.pages('B1').first
      assert_equal 'TOK', restored_page.token
      assert_include restored_page.raw_xml, 'oai:a:1'
      assert_equal 1, restored.confirmations('B1').length
      confirmation = restored.confirmations('B1').first
      assert_equal 'r1', confirmation.receipt_id
      assert_equal 'arc-a', confirmation.occurrence.archive_id
      assert_equal '确收', confirmation.receipt['note']
    end
  end

  def test_summary_exposes_constraints_addresses_confirmed_and_position
    dispatch = @ledger.add_dispatch(batch_id: 'B1', sequence: 1, logical_key: 'page:1',
                                    attempt: 1, kind: 'initial',
                                    address: 'http://a/oai?verb=ListRecords&from=2026-12-10&until=2026-12-10',
                                    params: { 'from' => '2026-12-10', 'until' => '2026-12-10' },
                                    dispatched_at: @clock.iso8601)
    page = BH::PageParser.parse(
      page_xml(records: [record_xml('oai:a:1', '2026-12-10')], token: 'NEXT'),
      batch: @batch, dispatch: dispatch, page_no: 1, clock: @clock
    )
    @ledger.add_page(page)

    summary = @ledger.summary('B1')
    assert_equal 'arc-a', summary[:archive_id]
    assert_equal 'day', summary[:constraints][:granularity]
    assert_equal '2026-12-10', summary[:constraints][:from]
    assert_equal 1, summary[:dispatches].length
    assert_equal 'NEXT', summary[:position][:continuation_token]
    assert_equal 1, summary[:pages].first[:entries]
    assert_equal false, summary[:position][:completed]
  end

  def test_unknown_batch_raises
    assert_raise(BH::UnknownBatchError) { @ledger.batch('nope') }
  end

  def test_batch_confirm_accepts_physical_occurrence_and_reports_receipt
    dispatch = @ledger.add_dispatch(batch_id: 'B1', sequence: 1, logical_key: 'page:1',
                                    attempt: 1, kind: 'initial',
                                    address: 'http://a/oai?verb=ListRecords',
                                    dispatched_at: @clock.iso8601)
    page = BH::PageParser.parse(page_xml(records: [record_xml('oai:a:1', '2026-12-10')]),
                                batch: @batch, dispatch: dispatch, page_no: 1, clock: @clock)
    @ledger.add_page(page)

    facade = BH::Batch.new(@ledger, @batch, clock: @clock)
    occurrence = BH::Occurrence.new(archive_id: 'arc-a', identifier: 'oai:a:1', datestamp: '2026-12-10')
    confirmation = facade.confirm(occurrence, receipt: { receipt_id: 'occ-rcpt' })

    assert_equal page.entries.first.id, confirmation.entry_id
    assert_equal 'B1', confirmation.batch_id
    assert_equal 'occ-rcpt', confirmation.receipt_id
    assert_equal confirmation, facade.confirmation_for(page.entries.first)
    assert_equal [page.entries.first.id], facade.confirmed_entry_ids.to_a
    assert_equal [], facade.remaining_entries
  end
end
