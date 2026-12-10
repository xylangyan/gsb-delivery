require File.expand_path('helpers/xml_fixtures', __dir__)
require 'faraday/adapter/test'

class OaiClientTransportTest < Test::Unit::TestCase
  include BatchHarvestTestHelpers
  BH = OAI::BatchHarvest

  def test_transport_drives_real_oai_client_through_injected_faraday
    xml = page_xml(records: [record_xml('oai:client:1', '2026-12-10', '客户端条目')])
    stubs = Faraday::Adapter::Test::Stubs.new
    stubs.get('/oai') do |env|
      query = URI.decode_www_form(URI.parse(env.url.to_s).query).to_h
      assert_equal 'ListRecords', query['verb']
      assert_equal 'oai_dc', query['metadataPrefix']
      [200, { 'Content-Type' => 'text/xml' }, xml]
    end
    http = Faraday.new(url: 'http://client.example') { |builder| builder.adapter :test, stubs }
    client = OAI::Client.new('http://client.example/oai', http: http)
    transport = BH::OaiClientTransport.new(client)

    clock = fixed_clock
    ledger = BH::Ledger.new(clock: clock)
    window = BH::DateWindow.new(from: '2026-12-10', until: '2026-12-10', granularity: :day)
    info = BH::BatchInfo.new(id: 'Bc', archive_id: 'arc-client',
                             base_url: 'http://client.example/oai', window: window)
    ledger.add_batch(info)
    batch = BH::Batch.new(ledger, info, transport: transport, clock: clock)

    page = batch.fetch_next_page
    assert_equal 1, page.entries.length
    assert_equal 'oai:client:1', page.entries.first.identifier
    assert page.last_page?
    assert batch.completed? == false # fetch_next_page alone does not flip batch state
  end

  def test_full_run_works_with_oai_client_transport
    records_xml = [record_xml('oai:c:1', '2026-12-10'), record_xml('oai:c:2', '2026-12-10')]
    first = page_xml(records: records_xml, token: 'CT')
    second = page_xml(records: [record_xml('oai:c:3', '2026-12-10')])

    stubs = Faraday::Adapter::Test::Stubs.new
    call_count = 0
    stubs.get('/oai') do |env|
      call_count += 1
      query = URI.decode_www_form(URI.parse(env.url.to_s).query).to_h
      body = query['resumptionToken'] == 'CT' ? second : first
      [200, { 'Content-Type' => 'text/xml' }, body]
    end
    http = Faraday.new(url: 'http://client2.example') { |builder| builder.adapter :test, stubs }
    client = OAI::Client.new('http://client2.example/oai', http: http)

    session = BH::Session.new(transport: BH::OaiClientTransport.new(client), clock: fixed_clock)
    batch = session.start('arc-client2', base_url: 'http://client2.example/oai', batch_id: 'Bc2',
                                         granularity: :day, from: '2026-12-10', until: '2026-12-10')
    batch.run

    assert batch.completed?
    assert_equal 3, batch.entries.length
    assert_equal 2, call_count
    assert_equal 2, batch.dispatches.length
    assert batch.dispatches.last.address.include?('resumptionToken=CT')
  end
end
