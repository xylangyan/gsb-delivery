# frozen_string_literal: true

require 'minitest/autorun'
require 'webmock/minitest'
require 'influxdb2/replay'
require_relative 'replay_fixtures'

# Drives the unmodified influxdb-client gem through its real Net::HTTP layer.
# WebMock intercepts the requests and routes them to a ReplayEndpoint, which
# applies exactly the same logic as the socket ReplayServer; this keeps the
# stock client sending verbatim bodies even where bind(2) is unavailable.
class ReplayEndpointIntegrationTest < Minitest::Test
  BASE_URL = 'http://replay.local'

  def mount_endpoint(endpoint)
    @seen_requests = []
    stub_request(:any, /replay\.local/).to_return(lambda { |request|
      @seen_requests << request
      target = request.uri.request_uri
      status, headers, body = endpoint.call(
        method: request.method.to_s.upcase,
        uri: target,
        body: request.body.to_s,
        headers: request.headers
      )
      { status: status, headers: headers, body: body }
    })
  end

  def test_gem_client_replay_reproduces_checkpoints_and_receipts
    ReplayFixtures.archive_path do |path|
      archive = InfluxDB2::Replay::Archive.new(path)
      plan = InfluxDB2::Replay::Planner.new(archive).plan
      assert plan.feasible

      endpoint = InfluxDB2::Replay::ReplayEndpoint.new(
        resolver: InfluxDB2::Replay::ShardResolver.new(archive.shard_boundaries)
      )
      mount_endpoint(endpoint)

      result = InfluxDB2::Replay::Runner.new(server_url: BASE_URL).run(plan, archive)

      assert result.all_facts_hold?
      assert_equal %w[B F], result.write_errors.map(&:batch_id)
      assert result.write_errors.all? { |error| error.code == '400' }

      checkpoint = archive.checkpoints.first
      observed = result.checkpoint_results.find { |item| item.checkpoint.equal?(checkpoint) }
      assert_equal :match, observed.status
      assert_equal 3, observed.value

      receipt_b = result.receipt_results.find { |item| item.receipt.batch_id == 'B' }
      assert_equal :satisfied, receipt_b.status
      assert_equal ['v'], receipt_b.rejected_fields

      log_request = endpoint.requests.find do |entry|
        (entry[:lines] || []).any? { |line| line[:rejected_fields].any? }
      end
      assert log_request
    end
  end

  def test_gem_sends_each_kept_body_verbatim_in_archive_order
    ReplayFixtures.archive_path do |path|
      archive = InfluxDB2::Replay::Archive.new(path)
      plan = InfluxDB2::Replay::Planner.new(archive).plan
      mount_endpoint(InfluxDB2::Replay::ReplayEndpoint.new(
        resolver: InfluxDB2::Replay::ShardResolver.new(archive.shard_boundaries)
      ))

      InfluxDB2::Replay::Runner.new(server_url: BASE_URL).run(plan, archive)

      writes = @seen_requests.select { |request| request.uri.path == '/api/v2/write' }
      assert_equal plan.kept_batches.length, writes.length
      plan.kept_batches.each_with_index do |batch, index|
        request = writes[index]
        assert_equal batch.body, request.body
        assert_equal batch.precision, request.uri.query_values['precision']
        assert_equal batch.bucket, request.uri.query_values['bucket']
        assert_equal batch.org, request.uri.query_values['org']
      end
    end
  end

  def test_server_round_trips_float_and_string_through_gem_query_api
    endpoint = InfluxDB2::Replay::ReplayEndpoint.new
    mount_endpoint(endpoint)

    client = InfluxDB2::Client.new(BASE_URL, 'token', use_ssl: false, logger: false)
    write_api = client.create_write_api
    write_api.write_raw('m,host=a ratio=1.5,note="ok" 100', precision: 'ns', bucket: 'b', org: 'o')

    directive = Base64.strict_encode64(JSON.generate(
      bucket: 'b', org: 'o', measurement: 'm',
      tags: { 'host' => 'a' }, time_ns: 100, field: 'ratio', type: 'float'
    ))
    tables = client.create_query_api.query(
      query: "// replay-directive:#{directive}\nfrom(bucket: \"b\")", org: 'o'
    )
    record = tables.flat_map(&:records).first
    assert_in_delta 1.5, record.values['_value']
    assert_equal 'ratio', record.values['_field']
  ensure
    client&.close!
  end

  def test_endpoint_reports_partial_write_conflict_and_keeps_earlier_line
    endpoint = InfluxDB2::Replay::ReplayEndpoint.new
    status, _headers, _body = endpoint.call(
      method: 'POST',
      uri: '/api/v2/write?bucket=b&org=o&precision=ns',
      body: "m,host=c v=1i 1700\nm,host=c v=1.5 1700"
    )
    assert_equal 400, status

    status2, = endpoint.call(
      method: 'POST',
      uri: '/api/v2/write?bucket=b&org=o&precision=ns',
      body: 'm,host=c v=2i 1700'
    )
    assert_equal 204, status2
  end
end
