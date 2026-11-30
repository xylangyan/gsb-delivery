# frozen_string_literal: true

require 'webmock'
require_relative 'replay_endpoint'
require_relative 'runner'

module InfluxDB2
  module Replay
    # In-process transport for environments where bind(2) is unavailable.
    # WebMock intercepts the stock gem's Net::HTTP calls and routes them to a
    # ReplayEndpoint, so the ordinary influxdb-client still sends every batch
    # verbatim; only the network hop is replaced. Load this file explicitly
    # (it is not part of the default require set because it needs WebMock).
    class WebMockTransport
      BASE_URL = 'http://replay.local'

      def self.run(plan, archive)
        endpoint = ReplayEndpoint.new(
          resolver: ShardResolver.new(archive.shard_boundaries)
        )
        WebMock.enable!
        WebMock.stub_request(:any, /replay\.local/).to_return(lambda { |request|
          status, headers, body = endpoint.call(
            method: request.method.to_s.upcase,
            uri: request.uri.request_uri,
            body: request.body.to_s,
            headers: request.headers
          )
          { status: status, headers: headers, body: body }
        })
        Runner.new(server_url: BASE_URL).run(plan, archive)
      ensure
        WebMock.reset!
        WebMock.disable!
      end
    end
  end
end
