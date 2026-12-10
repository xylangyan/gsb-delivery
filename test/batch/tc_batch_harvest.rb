require File.expand_path('helpers/xml_fixtures', __dir__)
require 'tmpdir'
require 'fileutils'

class BatchHarvestScenarioTest < Test::Unit::TestCase
  include BatchHarvestTestHelpers
  BH = OAI::BatchHarvest

  def setup
    @clock = fixed_clock
  end

  # -----------------------------------------------------------------------
  # The headline isolation scenario: a day archive and a second-granularity
  # archive share the same startup session AND return the same token literal.
  # The second archive's continuation fails once and retries; its retry must
  # stay on its own base URL/token and never page into the day archive.
  # -----------------------------------------------------------------------
  def test_day_and_second_batches_sharing_token_stay_independent
    transport = BH::ScriptedTransport.new(clock: @clock)

    transport.for('archive-sec').page(
      page_xml(records: [
        record_xml('oai:sec:1', '2026-12-10T15:59:30Z', '秒馆甲一'),
        record_xml('oai:sec:2', '2026-12-10T16:00:30Z', '秒馆甲二')
      ], token: 'DUP-TOKEN')
    ).fail(RuntimeError, 'connection reset by peer').page(
      page_xml(records: [record_xml('oai:sec:3', '2026-12-10T16:01:00Z', '秒馆甲三')])
    )

    transport.for('archive-day').page(
      page_xml(records: [record_xml('oai:day:1', '2026-12-10', '日馆乙一')],
               token: 'DUP-TOKEN', token_attributes: { 'completeListSize' => '3', 'cursor' => '1' })
    ).page(
      page_xml(records: [
        record_xml('oai:day:2', '2026-12-10', '日馆乙二'),
        record_xml('oai:day:3', '2026-12-10', '日馆乙三')
      ])
    )

    session = BH::Session.new(transport: transport, clock: @clock)
    day = session.start('archive-day', base_url: 'http://day.example/oai', batch_id: 'B-day',
                                      granularity: :day, from: '2026-12-10', until: '2026-12-10')
    sec = session.start('archive-sec', base_url: 'http://sec.example/oai', batch_id: 'B-sec',
                                       granularity: :second,
                                       from: '2026-12-10T23:59:00+08:00',
                                       until: '2026-12-11T00:01:00+08:00')

    session.run_all(sink: BH::AcknowledgingSink.new(clock: @clock))

    assert day.completed?
    assert sec.completed?

    # Independent dispatch records per batch.
    assert_equal 2, day.dispatches.length
    assert_equal 3, sec.dispatches.length # initial + failed continuation + retry

    # The failed attempt and its retry are separate records ...
    assert_equal 1, sec.failures.length
    failed_dispatch = sec.dispatches[1]
    retry_dispatch = sec.dispatches[2]
    assert_equal 'failed', failed_dispatch.status
    assert_equal 'succeeded', retry_dispatch.status
    assert_equal failed_dispatch.address, retry_dispatch.address
    assert_not_equal failed_dispatch.id, retry_dispatch.id
    assert_equal failed_dispatch.id, retry_dispatch.retry_of_id
    assert_equal 2, retry_dispatch.attempt

    # ... but every address stays inside its own archive scope despite the
    # identical token literal.
    assert day.dispatches[1].address.start_with?('http://day.example/oai')
    assert sec.dispatches[1].address.start_with?('http://sec.example/oai')
    assert_equal 'DUP-TOKEN', day.dispatches[1].resumption_token
    assert_equal 'DUP-TOKEN', sec.dispatches[1].resumption_token
    assert_equal 'DUP-TOKEN', retry_dispatch.resumption_token

    # The transport really received those exact addresses, in order.
    sec_requests = transport.requests_for('archive-sec')
    assert_equal 3, sec_requests.length
    assert_equal 'DUP-TOKEN', sec_requests[1].resumption_token
    assert_equal 'DUP-TOKEN', sec_requests[2].resumption_token
    assert sec_requests[0].address.include?('from=2026-12-10T23%3A59%3A00%2B08%3A00')

    # Date semantics: day keeps the original date; second keeps the instant.
    assert_equal '2026-12-10', day.window.from_wire
    assert_equal '2026-12-10', day.window.until_wire
    assert_equal '2026-12-10T23:59:00+08:00', sec.window.from_wire
    assert sec.window.crosses_midnight?

    # Entries and downstream receipts never cross batches.
    assert_equal %w[oai:day:1 oai:day:2 oai:day:3], day.entries.map(&:identifier)
    assert_equal %w[oai:sec:1 oai:sec:2 oai:sec:3], sec.entries.map(&:identifier)
    assert_equal 3, day.confirmations.length
    assert_equal 3, sec.confirmations.length
    assert day.confirmations.all? { |c| c.batch_id == 'B-day' }
    assert sec.confirmations.all? { |c| c.batch_id == 'B-sec' }
    assert_not_equal day.scope_key, sec.scope_key
  end

  # -----------------------------------------------------------------------
  # Paging boundary states: an empty page may still carry a credential and
  # must continue; a page with new entries may already be the last page.
  # -----------------------------------------------------------------------
  def test_empty_page_with_token_continues_and_entry_page_can_be_last
    transport = BH::ScriptedTransport.new(clock: @clock)
    transport.for('arc-edge').page(
      page_xml(records: [record_xml('oai:e:1', '2026-12-10')], token: 'T1')
    ).page(
      page_xml(records: [], token: 'T2') # actually empty, but credential present
    ).page(
      page_xml(records: [record_xml('oai:e:2', '2026-12-10'),
                         record_xml('oai:e:3', '2026-12-10')]) # new entries, no token = last
    )

    session = BH::Session.new(transport: transport, clock: @clock)
    batch = session.start('arc-edge', base_url: 'http://edge.example/oai', batch_id: 'B-edge',
                                      granularity: :day, from: '2026-12-10', until: '2026-12-10')
    batch.run

    pages = batch.pages
    assert_equal 3, pages.length
    assert pages[0].entries_on_last_page? == false
    assert pages[1].empty?
    assert pages[1].token?
    assert pages[1].empty_with_continuation?
    assert pages[2].entries_on_last_page?
    assert pages[2].last_page?
    assert batch.completed?
    assert_equal %w[oai:e:1 oai:e:2 oai:e:3], batch.entries.map(&:identifier)
    assert_equal 3, transport.requests_for('arc-edge').length
    assert_equal 'T1', transport.requests_for('arc-edge')[1].resumption_token
    assert_equal 'T2', transport.requests_for('arc-edge')[2].resumption_token
  end

  # -----------------------------------------------------------------------
  # Partial confirmation + client abort + reopen from offline receipts: only
  # the unconfirmed remainder of the stored page is delivered; the original
  # dispatched address is recoverable; the successful page is not re-fetched.
  # -----------------------------------------------------------------------
  def test_reopen_after_partial_confirmation_makes_up_only_remainder
    Dir.mktmpdir do |dir|
      ledger_path = File.join(dir, 'ledger.json')

      transport1 = BH::ScriptedTransport.new(clock: @clock)
      transport1.for('arc-resume').page(
        page_xml(records: %w[1 2 3 4].map { |n| record_xml("oai:r:#{n}", "2026-12-10") }, token: 'T1')
      )
      session1 = BH::Session.new(transport: transport1, clock: @clock)
      batch = session1.start('arc-resume', base_url: 'http://resume.example/oai',
                                          batch_id: 'B-resume', granularity: :day,
                                          from: '2026-12-10', until: '2026-12-10')

      sink = partial_confirm_then_abort_sink(%w[oai:r:1 oai:r:2])
      batch.run(sink: sink)

      assert batch.interrupted?
      assert_equal 4, batch.pages.first.entries.length
      assert_equal %w[oai:r:1 oai:r:2], batch.confirmed_entries.map(&:identifier)
      assert_equal %w[oai:r:3 oai:r:4], batch.unconfirmed_entries.map(&:identifier)
      original_address = batch.address_for_page(1)
      assert_include original_address, 'verb=ListRecords'
      assert_include original_address, 'from=2026-12-10'
      assert_equal 1, batch.dispatches.length
      session1.save_json(ledger_path)

      # A new client process reopens the batch from the real offline receipts.
      transport2 = BH::ScriptedTransport.new(clock: @clock)
      transport2.for('arc-resume').page(page_xml(records: [], token: 'T2')).page(
        page_xml(records: [record_xml('oai:r:5', '2026-12-10')])
      )
      session2 = BH::Session.load_json(ledger_path, transport: transport2, clock: @clock)
      reopened = session2.batch('B-resume')

      assert_equal 2, reopened.confirmations.length
      assert_equal original_address, reopened.address_for_page(1)

      make_up_sink = BH::CollectingSink.new { |entry, _page| { 'receipt_id' => "rcpt2-#{entry.identifier}" } }
      reopened.resume(sink: make_up_sink)

      # The stored page's remainder first, then the newly fetched final page.
      assert_equal %w[oai:r:3 oai:r:4 oai:r:5], make_up_sink.delivered.map(&:identifier)
      # Page 1 was already successfully received: only the two pending pages hit transport.
      assert_equal 2, transport2.requests_for('arc-resume').length
      assert_equal 'T1', transport2.requests_for('arc-resume')[0].resumption_token
      assert_equal 'T2', transport2.requests_for('arc-resume')[1].resumption_token
      assert reopened.completed?
      assert_equal 5, reopened.confirmations.length
      assert reopened.confirmations.all? { |c| c.batch_id == 'B-resume' }
      assert_equal %w[oai:r:1 oai:r:2 oai:r:3 oai:r:4 oai:r:5].sort,
                   reopened.confirmations.map { |c| c.occurrence.identifier }.sort
    end
  end

  # -----------------------------------------------------------------------
  # A later batch with new query parameters must never rewrite the frozen
  # addresses or dates of already dispatched old batches.
  # -----------------------------------------------------------------------
  def test_new_batch_never_mutates_old_dispatched_addresses_or_dates
    transport = BH::ScriptedTransport.new(clock: @clock)
    transport.for('arc-old').page(
      page_xml(records: [record_xml('oai:old:1', '2026-12-10')])
    )
    transport.for('arc-new').page(
      page_xml(records: [record_xml('oai:new:1', '2026-12-11')])
    )

    session = BH::Session.new(transport: transport, clock: @clock)
    old_batch = session.start('arc-old', base_url: 'http://old.example/oai', batch_id: 'B-old',
                                          granularity: :day, from: '2026-12-10', until: '2026-12-10')
    old_batch.run
    old_address = old_batch.addresses.dup
    old_summary = old_batch.summary

    new_batch = session.start('arc-new', base_url: 'http://new.example/oai', batch_id: 'B-new',
                                          granularity: :day, from: '2026-12-11', until: '2026-12-11')
    new_batch.run

    assert_equal old_address, session.batch('B-old').addresses
    assert_equal '2026-12-10', session.batch('B-old').window.from_wire
    assert_equal old_summary[:constraints][:from], session.batch('B-old').summary[:constraints][:from]
    assert_equal '2026-12-11', new_batch.window.from_wire
    assert old_batch.addresses.first.include?('from=2026-12-10&until=2026-12-10')
    assert new_batch.addresses.first.include?('from=2026-12-11&until=2026-12-11')
  end

  # -----------------------------------------------------------------------
  # One archive failing terminally leaves another archive's confirmed entries
  # and pages untouched; explicit recovery retries the same failed address.
  # -----------------------------------------------------------------------
  def test_failure_in_one_archive_does_not_disturb_other_and_recovery_retries_same_address
    handler = lambda do |dispatch, batch|
      case batch.archive_id
      when 'arc-bad'
        raise RuntimeError, 'archive bad is down' if dispatch.resumption_token
        page_xml(records: [record_xml('oai:bad:1', '2026-12-10')], token: 'TBAD')
      when 'arc-good'
        page_xml(records: [record_xml('oai:good:1', '2026-12-10'),
                           record_xml('oai:good:2', '2026-12-10')])
      end
    end
    transport = BH::ScriptedTransport.new(handler: handler, clock: @clock)
    session = BH::Session.new(transport: transport, clock: @clock, max_attempts: 2)

    bad = session.start('arc-bad', base_url: 'http://bad.example/oai', batch_id: 'B-bad',
                                   granularity: :day, from: '2026-12-10', until: '2026-12-10')
    good = session.start('arc-good', base_url: 'http://good.example/oai', batch_id: 'B-good',
                                    granularity: :day, from: '2026-12-10', until: '2026-12-10')
    session.run_all(sink: BH::AcknowledgingSink.new(clock: @clock))

    assert bad.failed?
    assert good.completed?
    assert_equal 1, bad.confirmations.length # the successfully received first entry
    assert_equal 'oai:bad:1', bad.confirmations.first.occurrence.identifier
    assert_equal 2, good.confirmations.length
    assert_equal 1, good.dispatches.length # its single successful page was never retried/refetched

    # Recovery after the archive is fixed: a new session over the same ledger
    # with a healthy handler; force-retry reuses the exact failed token URL.
    fixed_handler = lambda do |dispatch, batch|
      page_xml(records: [record_xml('oai:bad:2', '2026-12-10')]) if batch.archive_id == 'arc-bad'
    end
    recovered_session = BH::Session.with_ledger(session.ledger,
                                                transport: BH::ScriptedTransport.new(handler: fixed_handler, clock: @clock))
    bad_reopened = recovered_session.batch('B-bad')
    failed_address = bad.dispatches.last.address
    assert_include failed_address, 'resumptionToken=TBAD'

    bad_reopened.retry_failed(sink: BH::AcknowledgingSink.new(clock: @clock))

    assert bad_reopened.completed?
    retry_dispatch = bad_reopened.dispatches.last
    assert_equal 'retry', retry_dispatch.kind
    assert_equal failed_address, retry_dispatch.address
    assert_equal 2, bad_reopened.entries.length
    assert_equal 2, bad_reopened.confirmations.length
    # The good batch remains exactly as it was.
    assert_equal 2, session.batch('B-good').confirmations.length
    assert_equal 1, session.batch('B-good').dispatches.length
  end

  # -----------------------------------------------------------------------
  # An OAI protocol error document is a failed attempt (not an empty page)
  # and a later retry succeeds with the same continuation address.
  # -----------------------------------------------------------------------
  def test_oai_error_document_is_recorded_as_failed_attempt_then_retry_succeeds
    transport = BH::ScriptedTransport.new(clock: @clock)
    transport.for('arc-oai-error').page(
      page_xml(records: [record_xml('oai:z:1', '2026-12-10')], token: 'TZ')
    ).oai_error(code: 'badResumptionToken', message: 'token expired').page(
      page_xml(records: [record_xml('oai:z:2', '2026-12-10')])
    )

    session = BH::Session.new(transport: transport, clock: @clock)
    batch = session.start('arc-oai-error', base_url: 'http://z.example/oai', batch_id: 'B-z',
                                          granularity: :day, from: '2026-12-10', until: '2026-12-10')
    batch.run

    assert batch.completed?
    assert_equal 1, batch.failures.length
    assert_equal 'OAI::ResumptionTokenException', batch.failures.first.error_class
    assert_equal 2, batch.entries.length
    assert_equal 3, batch.dispatches.length # initial, failed continuation, retry
    assert_equal batch.dispatches[1].address, batch.dispatches[2].address
  end

  # -----------------------------------------------------------------------
  # Stepwise clients can fetch one page at a time and attach receipts later;
  # confirming by identifier binds the right physical occurrence.
  # -----------------------------------------------------------------------
  def test_stepwise_fetch_and_manual_confirmation
    transport = BH::ScriptedTransport.new(clock: @clock)
    transport.for('arc-step').page(
      page_xml(records: [record_xml('oai:s:1', '2026-12-10'),
                         record_xml('oai:s:2', '2026-12-10')], token: 'TS')
    )

    session = BH::Session.new(transport: transport, clock: @clock)
    batch = session.start('arc-step', base_url: 'http://s.example/oai', batch_id: 'B-step')

    page = batch.fetch_next_page
    assert_equal 2, page.entries.length
    assert page.token?

    receipt = batch.confirm_identifier('oai:s:1', datestamp: '2026-12-10', receipt: 'downstream-rcpt-1')
    assert_equal 'downstream-rcpt-1', receipt.receipt_id
    assert_equal 'B-step', receipt.batch_id
    assert_equal %w[oai:s:2], batch.unconfirmed_entries.map(&:identifier)

    batch.confirm(page.entries[1], receipt: { id: 'rcpt-2' })
    assert_equal 2, batch.confirmations.length
    assert_equal 0, batch.unconfirmed_entries.length
  end

  # -----------------------------------------------------------------------
  # A plain callable transport and scripts keyed by batch id both work through
  # the same seam.
  # -----------------------------------------------------------------------
  def test_callable_transport_and_batch_scoped_scripts
    calls = []
    callable_transport = lambda do |dispatch, batch|
      calls << [batch.archive_id, dispatch.address]
      page_xml(records: [record_xml('oai:call:1', '2026-12-10')])
    end
    session = BH::Session.new(transport: callable_transport, clock: @clock)
    batch = session.start('arc-call', base_url: 'http://call.example/oai', batch_id: 'B-call',
                                       granularity: :day, from: '2026-12-10', until: '2026-12-10')
    batch.run

    assert batch.completed?
    assert_equal ['oai:call:1'], batch.entries.map(&:identifier)
    assert_equal [['arc-call', batch.addresses.first]], calls

    scripted = BH::ScriptedTransport.new(clock: @clock)
    scripted.for('B-batch-key').page(
      page_xml(records: [record_xml('oai:bk:1', '2026-12-10')])
    )
    session2 = BH::Session.new(transport: scripted, clock: @clock)
    batch2 = session2.start('arc-bk', base_url: 'http://bk.example/oai', batch_id: 'B-batch-key',
                                      granularity: :day, from: '2026-12-10', until: '2026-12-10')
    batch2.run

    assert batch2.completed?
    assert_equal ['oai:bk:1'], batch2.entries.map(&:identifier)
  end

  # -----------------------------------------------------------------------
  # Concurrent collection of independent batches preserves every record.
  # -----------------------------------------------------------------------
  def test_concurrent_run_all_keeps_batches_isolated
    transport = BH::ScriptedTransport.new(clock: @clock)
    transport.for('arc-c1').page(page_xml(records: [record_xml('oai:c1:1', '2026-12-10')]))
    transport.for('arc-c2').page(page_xml(records: [record_xml('oai:c2:1', '2026-12-10')]))

    session = BH::Session.new(transport: transport, clock: @clock)
    session.start('arc-c1', base_url: 'http://c1.example/oai', batch_id: 'B-c1',
                           granularity: :day, from: '2026-12-10', until: '2026-12-10')
    session.start('arc-c2', base_url: 'http://c2.example/oai', batch_id: 'B-c2',
                           granularity: :day, from: '2026-12-10', until: '2026-12-10')
    session.run_all_concurrent

    assert session.batch('B-c1').completed?
    assert session.batch('B-c2').completed?
    assert_equal ['oai:c1:1'], session.batch('B-c1').entries.map(&:identifier)
    assert_equal ['oai:c2:1'], session.batch('B-c2').entries.map(&:identifier)
    assert_equal 1, transport.requests_for('arc-c1').length
    assert_equal 1, transport.requests_for('arc-c2').length
  end
end
